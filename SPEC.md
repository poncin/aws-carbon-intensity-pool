# AWS carbon estimation model: specification

Updated 2026-12-01 (script 0.3.20): usage valued at Cost Explorer's public on-demand cost where the lowest Price List price would undervalue it, licenses and engine premiums priced out, Shield-protected AWS WAF at its standard price, WAF valued on its requests tested and kept as an option, HPC instances fitted apart, weight power 0.5 by default, and Pricing Calculator workload estimates read by API and checked on a real account; since 0.3.6, previous-generation EC2 families fitted apart and dated by their move to Nitro hardware, a grid prior for the Region multipliers, and the 36-month findings. The [README](README.md) has the quick start and the coefficient tables; [PROTOCOL.md](PROTOCOL.md) has the contribution rules.

## Purpose

Estimate the carbon footprint of a new AWS project from its forecast spend per service and Region, before it runs.

AWS Sustainability reports emissions per account, Region and month, but breaks out only EC2, S3 and CloudFront. Every other service is grouped as "Other", so a project built on managed services (RDS, Redshift, EKS, SageMaker, Bedrock) cannot be assessed upfront.

The model learns, from a company's own estate, an emission coefficient per service and a multiplier per Region, in kgCO2e per dollar of list-price consumption. A project's estimate is its forecast spend multiplied by those coefficients. Companies can pool their coefficients, never their spend, to cover the services each of them rarely uses.

- **In scope:** AWS only, monthly granularity, location-based method (LBM), service level, with EC2 and S3 split by usage component.
- **Out of scope for now:** market-based reporting (same pipeline, different target column), other hyperscalers, individual resources.

The model emulates AWS's own allocation method. Its output predicts what AWS Sustainability will report for the project, not physical emissions.

## Data sources

Two datasets are joined on account × Region × month: carbon from AWS Sustainability is the target, and spend at public list price is the input. A pooled prior from other companies is optional.

| Dataset | Role | Grain | Access |
| --- | --- | --- | --- |
| AWS Sustainability | Target: emissions in MTCO2e, Scope 1, Scope 2 LBM, Scope 3 LBM | account × Region × month × {EC2, S3, CloudFront, Other} | [GetEstimatedCarbonEmissions](https://docs.aws.amazon.com/sustainability/latest/APIReference/API_GetEstimatedCarbonEmissions.html) |
| Cost Explorer + Price List (default) | Input: usage quantities valued at public on-demand prices, with Cost Explorer's public on-demand cost (`PublicOnDemandCost`) where the Price List would undervalue usage or has no price | account × Region × month × service × usage type | GetCostAndUsage and the [Price List API](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html); no export or table |
| AWS Marketplace models run by Bedrock | Input: "Claude ... (Amazon Bedrock Edition)" and similar, at their billed per-token price | account × Region × month × model | GetCostAndUsage, billing entity AWS Marketplace |
| FOCUS export (optional, experimental) | Input: usage quantities by usage type, ListCost in the role of Cost Explorer's public on-demand cost | account × Region × month × service × usage type | [FOCUS 1.0](https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-focus-1-0-aws-columns.html) or [1.2](https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-focus-1-2-aws.html) with AWS columns, in Databricks or Athena; never run on a real export |
| Pooled coefficients (optional) | Prior: other companies' coefficients, no spend | service and Region | `pooled/<version>/prior.json` in this repository |

- **Service granularity is the gap.** AWS breaks out only EC2, S3 and CloudFront; all other services are reported as Other ([key concepts](https://docs.aws.amazon.com/sustainability/latest/userguide/key-concepts.html)). The API reports them under the names AmazonEC2, AmazonS3, AmazonCloudFront and Other.
- **History of the source.** The Customer Carbon Footprint Tool went live in March 2022; Region granularity and Data Exports came in April 2025, location-based figures and CloudFront broken out in June 2025, Scope 3 categories and methodology 3.0.0 in October 2025. AWS Sustainability, a service of its own with this API, launched on 31 March 2026 and replaced the tool on 30 June 2026; water withdrawals (annual, console and API only) were added in July 2026. Release notes now appear only in the AWS Sustainability console.
- **Latency.** AWS publishes each month's carbon between the 15th and the 21st of the following month.
- **Provisional months.** Recent months use estimated energy and incomplete Scope 1 data; AWS restates the previous year from utility invoices by June (2025 was restated in methodology 3.0.1, back to January 2022). In 2026, Scope 2 for Mumbai and Calgary was underestimated from January to April, corrected from May, with 2026 to be republished by the end of the year. A republication under the same model version is not caught by the version check: pull carbon again after one.
- **Marketplace.** AWS says coverage of services that run on AWS infrastructure but are billed through Marketplace "is being expanded". Until then, all of a Bedrock fleet's emissions land on AWS-billed Bedrock usage, since every in-scope emission is allocated to some account; refit when coverage changes.
- **Public list prices only.** Cost Explorer reports what the company pays, so its usage quantities are valued at public on-demand prices instead. This removes EDP, Reserved Instance, Savings Plan, Spot and private-pricing effects and makes coefficients comparable between companies. At least 95% of spend must find a public price to export a contribution. With FOCUS, ListUnitPrice can be missing for some offerings ([conformance gaps](https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-focus-1-2-aws-conformance.html)); such usage keeps its billed cost, as usage with no public price at all does in the Cost Explorer pull, and `pull` reports its share.
- **Marketplace-billed Bedrock models.** Claude, OpenAI and other models sold "(Amazon Bedrock Edition)" are billed by the AWS Marketplace entity, outside the AWS-billed pull, while Bedrock runs them. They are pulled separately so the fit can decide whether their carbon lands in the account (on real data it does not).
- **Global services.** CloudFront, Route 53 and other global services are reported under a Global Region, whose multiplier is fixed at 1.
- **Restatements.** AWS recalculates history when it changes methodology. Every carbon row keeps its model version, and a training run uses one version only.
- **Access.** Everything is read through APIs from the AWS Organizations management account, so it covers all member accounts. `check` reconciles the saved pull with Cost Explorer's own monthly totals.

## How AWS allocates carbon

The model's structure follows AWS's methodology ([section 4](https://sustainability.aboutamazon.com/aws-customer-carbon-footprint-methodology.pdf)):

- **Scope 1** is fuel burned on site and refrigerant leaks; **Scope 2 LBM** is the electricity drawn, times the average carbon intensity of the local grid; **Scope 3** is the embodied emissions of servers, network gear and buildings, amortized evenly over their planned service life (6 years for server racks, 50 for buildings), plus upstream fuel and energy. Racks retired early keep being amortized until their planned date; racks kept beyond it carry no embodied carbon from then on. Scope 2 follows the grid; embodied carbon does not.
- **Cluster to racks**, by each rack type's planned power draw. Shared network equipment and idle capacity are included, so they spread over the racks.
- **Racks to services**, by each service's usage unit: normalized instance-hours for EC2, GB stored for S3.
- **Services to accounts**: by usage for services with racks of their own; by equivalent revenue (usage-based revenue without discounts) for services built on others. Residuals are spread pro rata.

Consequences for the model:

| AWS mechanism | Model consequence |
| --- | --- |
| Grid intensity drives Scope 2, not embodied carbon | Two scope groups, each with its own multipliers and coefficients |
| EC2 allocated by normalized instance-hours per rack type | EC2 split by instance group, with previous-generation families apart and dated by their move to Nitro hardware; normalized hours, families, launch periods and family age as options; volumes, snapshots and transfer separate |
| S3 allocated by GB stored | S3 split by storage class; requests and transfer separate |
| Other services allocated by equivalent revenue | One coefficient per service: carbon proportional to list-price spend |
| A shared fleet's emissions spread over a small revenue | Coefficients far beyond physics; Bedrock gets one per Region |

## Model formulation

Each observation is one account, Region, month and carbon bucket:

```math
y_{a,r,m,b} = \alpha_r \sum_{s \in S_b \setminus U} \beta_s \, x_{a,r,m,s} \;+\; \sum_{s \in S_b \cap U} \beta_s \, x_{a,r,m,s} \;+\; \varepsilon_{a,r,m,b}
```

| Symbol | Meaning | Unit |
| --- | --- | --- |
| y | Reported emissions for account a, Region r, month m, bucket b | kgCO2e |
| x | List-price spend on feature s (a service, or a component of EC2 or S3); with `--ec2-unit hours`, EC2 instances in normalized instance-hours valued at the average list price per normalized hour of the Region and feature | USD |
| β_s | Intensity of feature s in an average Region (estimated) | kgCO2e per USD |
| α_r | Region multiplier: grid intensity, data-centre efficiency, Region price level (estimated); the Other bucket's rows use their own (r@Other) | none, spend-weighted mean 1 |
| S_b | Features feeding bucket b | — |
| U | Features without a Region multiplier: global services, and Bedrock, which has a coefficient per Region instead | — |

Features:

- **EC2** (bucket EC2): `AmazonEC2:compute` (general purpose), `:compute-graviton`, `:compute-burst` (t), `:compute-c`, `:compute-r` (r, z), `:compute-storage` (i, d, h), `:compute-hpc` (hpc6a, hpc6id, hpc7a, hpc7g), `:accelerated` (GPU and other accelerators), `:highmem` (u-, x), `:ebs`, `:snapshot`, `:nat`, `:transfer`, `:other`, from the usage type. Each instance component has a Nitro part, a Xen-era part (`:compute-r-xen`) and a part moved to Nitro hardware (`:compute-r-pg`); thin parts share `:xen`, `:pg`, `:compute` or `:other-instances` (design choice 5).
- **S3** (bucket S3): `AmazonS3:storage`, `:express`, `:infrequent`, `:instant-archive`, `:archive`, `:deep-archive`, `:requests`, `:transfer`, `:other`.
- **EC2 extras in Other**: `AmazonEC2:ebs@Other`, `:snapshot@Other`, `:nat@Other`, `:transfer@Other`, `:other@Other` repeat those components' spend in the Other bucket, since AWS may report their carbon there. A project's EBS line counts both.
- **Bedrock** (bucket Other): `AmazonBedrock/<Region>`, `AmazonBedrockAgentCore/<Region>`, `BedrockMarketplace/<Region>`, for Regions with at least 2% of the service's spend in 3 accounts or more; the rest share `/other-regions`.
- **Other services**: one feature each above 0.2% of Other spend and in at least 10 accounts; the rest share `LONG_TAIL`.

Key design choices:

1. **A pooled regression, not one per account.** All accounts share the same coefficients, which gives thousands of equations per month for a few dozen unknowns.
2. **Two scope groups, fitted separately**: Scope 2 LBM, and Scope 1 + Scope 3 LBM, each with its own α and β.
3. **Region multipliers from EC2 and S3; the Other bucket gets its own.** EC2 and S3 carbon is reported where the usage runs, so their rows measure each Region cleanly; their multipliers are the grid (Paris 0.41, São Paulo 0.18, Singapore 1.9). The Other bucket carries twice EC2's carbon and varies between Regions for reasons beyond the grid (fleet allocation, shared services), so a single set fitted on every row bends towards Other and away from EC2: on the real estate, held-out EC2 error was 27–30% with one shared set against 22–26% with multipliers from EC2 and S3, the Other bucket fitting as well or better with its own (`eu-west-1@Other`, normalized separately). `--shared-alpha --alpha-buckets all` restores one set.
4. **EC2 instances in dollars by default, in normalized hours as an option.** AWS allocates a rack's EC2 carbon by normalized instance-hours, so two accounts running the same hours on families that cost differently should carry the same carbon. `--ec2-unit hours` normalizes each instance-hour by size (large 4, xlarge 8, 24xlarge 192) and values it at the average list price per normalized hour of its Region and feature: each Region's feature keeps its total spend, so β stays in kg per dollar and α keeps the Region's price level, as for every other bucket. With pure hours instead, the EC2 rows would need multipliers of their own. On the real estate, hours did no better than dollars (22% against 21%), so dollars stay the default.
5. **Previous-generation families apart, dated by their move to Nitro hardware.** Each instance component is split into its Nitro and Xen-era parts (families not on AWS's Nitro list, a closed set: x1, x1e, m4, t2, c4, r4, i3...), since old hardware carries far less carbon per dollar on the real estate (`--no-ec2-era` keeps them together). AWS has since moved most of these families onto Nitro hardware, host by host and transparently to customers: M1, M2 and M3 in 2022; C1, C3, I2, R3 and T1 in 2023; C4, M4, R4 and T2 in 2024 (re:Invent 2022, CMP404). From the year after its wave, a family's hours form a third part (`compute-burst-pg` for t2 from 2025), so `-xen` keeps the families still on their own hardware (i3, d2, h1, p2, p3, g3, f1) and the moved ones' hours from before. x1 and x1e, in no announced wave, count as moved from 2026, as observed (`--moved x1=2025,x1e=2025`, the default; `--moved` corrects or adds dates, `--moved none` keeps the announced waves only, `--no-ec2-migration` ignores the dates). A part under 0.2% of EC2 spend or in fewer than 10 accounts collapses into `xen`, `pg`, `compute` or `other-instances`, never into `other`, whose Other-bucket copy would bring instance spend into the Other fit.
6. **Finer EC2 splits, as options.** `--ec2-split family` gives each large instance family a coefficient of its own, which captures carbon per hour differing between families, whatever the unit. Each family is pulled towards its component's spend-weighted average by a prior of relative spread `--family-spread` (0.5), weighed against the fit's own residual noise inflated by the rows per account: a family measured on hundreds of accounts barely moves, one seen in a dozen leans on its siblings. `--ec2-split launch` splits each component by its families' launch period, and `--ec2-split age` by the family's age when the hours run (0–1, 2–5, 6–8, 9 and more years since launch), so an m5 hour of 2024 and one of 2026 fall in different brackets; brackets are pooled over families and pulled towards the component's average like families. Moved families' hours stay in their part. None of these did better than the default on held-out accounts.
7. **Bedrock per Region, without multiplier.** On real data its carbon per AWS-billed dollar differed 20-fold between Ireland and Frankfurt, far beyond any grid difference; a single coefficient times a multiplier forced the multipliers of whole Regions out of shape.
8. **A grid prior for the Region multipliers.** Location-based Scope 2 is energy times the grid's average intensity, and a dollar buys energy in inverse proportion to the Region's list-price level, so a Region's Scope 2 multiplier should be close to k · grid intensity / price level; Scope 1 and 3, mostly hardware and buildings, close to k′ / price level. k and the spread around it are estimated on the log scale from the Regions with 10 accounts or more (spend-weighted, spread floored at 15%), separately for the Other bucket's own multipliers. Each multiplier is then pulled towards its target as by a prior of that spread, weighed against the residual noise of the Region's own rows and its number of accounts. Grid intensities come from public sources per Region (country, or US state, Canadian province, Australian state where the national average would mislead); price levels from the median on-demand price of m5, m6i and m7i large instances relative to us-east-1. Regions with fewer than 10 accounts are not exported, since their multipliers lean on the prior.
9. **Scale fixed by normalization.** α × β can be rescaled freely, so α is normalized to a spend-weighted mean of 1 over real Regions.

A project's estimate applies the same formula to its forecast spend, summed over both scope groups:

```math
\hat{E} = \sum_{r} \Big( \alpha_r \sum_{s \notin U} \beta_s \, x_{r,s} + \sum_{s \in U} \beta_{s} \, x_{r,s} \Big)
```

A whole service (`AmazonEC2`) is split by the company's own component mix. An EC2 line can give an instance type and hours instead: x = hours × size factor × the list price per normalized hour of its feature in that Region (or the all-Region price times the Region's price index), as in the fit; a previous-generation instance that the model carries at under half its current successor's carbon for the same hours (t2 against t3 after its move) is flagged, and `predict --physical` prices it as the successor. A Bedrock line takes its Region's coefficient; in a Region without one, the company's Regions' spend-weighted average, with a 5 to 95% band spanning them. A service without a coefficient takes `LONG_TAIL`, or the pooled value when a prior is used. An AWS Pricing Calculator CSV export can serve as the project: Region and service names are mapped to codes, EC2 rows that name an instance type become instance lines, and rows priced under a commitment are flagged, since the model expects on-demand list prices. A Pricing Calculator workload estimate read by API (`predict --estimate`) is closer: its usage lines carry service code, usage type, location and monthly quantity, so they go through the pull's own valuation (`value_usage`), EC2 instance hours as instance lines, and the estimate's cost serves as AWS's public cost only when the estimate uses before-discount rates. A line's Region is its location when that is a Region code or name, else its usage type's prefix (none: us-east-1); CloudFront is placed in the Global Region, as in the pull. Neither the location's format nor the quantities' period is documented by AWS: `predict --test-estimate` creates an estimate of known usage, reads it back and checks both, and the log compares each service's estimated cost with the Price List value of its usage. On the reference account, the API gave Region codes and monthly quantities, and at before-discount rates the estimate's cost of EC2 instances, EBS and S3 matched the Price List exactly; PostgreSQL came out 6% above the cheapest engine and an Application Load Balancer 80% above the cheapest load balancer, both handled by the valuation. A project line's `estimate_usd` gives the estimate's own cost next to the spend as the model values it: below it for licensed hours, and for instances where the company's price per normalized hour of the component in that Region is below the chosen family's (an m7i hour at a fleet average of m5a, m6a and m6i, 8% lower in the test). A Region without usage of your own takes its grid-based multipliers, with a band from their spread, or the pooled multiplier when a prior covers it.

## Data preparation rules

Spend must reflect consumption at list price, not what the company pays, or discounts will be mistaken for low carbon intensity.

| Charge | Rule (Cost Explorer + Price List) |
| --- | --- |
| All usage, whatever covers it: on-demand, Savings Plan, Reserved Instance | Usage quantity × public on-demand price of its usage type |
| Spot usage | Priced at the matching on-demand instance (Fargate Spot at Fargate) |
| EC2 and RDS instance hours (RDS: `InstanceUsage`, `Multi-AZUsage`, `Multi-AZClusterUsage`, and SQL Server's mirrored standby, `MirrorUsage`), sold under several operating systems, engines and pre-installed software | Lowest public price of the usage type: licenses carry no carbon |
| ElastiCache and MemoryDB node hours, priced by engine on the same nodes | Lowest public price of the usage type (Valkey's), so the coefficients do not depend on a contributor's engine mix |
| Licenses billed as usage of their own (`AmazonRDSOCPULicenseFees`, `SQLServerLicenseUsage`: RDS for SQL Server's unbundled license fees) | Left out, listed in the log |
| AWS WAF on resources protected by Shield Advanced (`ShieldProtected-` usage types): web ACLs, rules and requests included in the subscription, billed $0, with no public price in the Price List or in Cost Explorer | The standard WAF price of the same usage type: the inspection work is the same as outside Shield, so the WAF coefficient is comparable between estates with and without the subscription. Shield's own fee is a flat subscription and stays as `AWSShield` |
| AWS WAF with `pull --waf requests` (an option, not the default) | Valued on its requests, as `awswaf:requests`: every request at $0.60 per million (`Request` and every `RequestV2-Tier` meter, plain or `Capped-`), its price before and after February 2027, and premium requests (Bot Control, Fraud Control) at $5 per million more, AWS's rate from that date. Left out: web ACLs, rules, rule groups, the capacity surcharge of web ACLs above 1,500 WCU (each request is metered once, under its web ACL's tier: on the reference estate, 97% of the higher tiers' requests sat in account-month-Regions where they exceeded the base tiers' requests, so the higher tiers are not surcharges on requests counted elsewhere; and the Shield-protected meters moved from plain to `Capped-` between March and June 2026), body-inspection surcharges, CAPTCHA, Challenge, subscriptions, and from 2027 protected-resource hours. On the reference estate, web ACL and rule fees were 98% of WAF's Price List value and requests under 1%, so at list price WAF's coefficient measures configuration rather than traffic. Tested there with the noise floor off (`--min-spend 0`), so that both fits kept the same rows: WAF's requests took no carbon (a coefficient of 0, against 0.004 kg per list-price dollar for WAF at list price), and the Other bucket's held-out error was 24.4% against 24.0% at list price; the test counted only the base tiers' requests, about half of them, as before 0.3.15. AWS's figures follow WAF's configuration, which is in nearly every account and Region of a landing zone, better than its traffic, so list price stays the default |
| Other usage | Cost Explorer's public on-demand cost where it gives a positive one: tiers as AWS applies them, and products that share a usage type at their own price (Application, Network and Gateway Load Balancers; EFS reads and writes), which the lowest price over them would undervalue; else the Price List's first paid tier |
| EC2 instance usage (BoxUsage, SpotUsage, DedicatedUsage, UnusedBox) | Instance family recorded (also for dedicated hosts); also in normalized instance-hours: usage quantity × the size's factor (nano 0.25, large 4, xlarge 8, N-xlarge 8N); a bare-metal size counts as the sized instance of the same list price; an HPC size counts in proportion to its list price against its family's largest size, so a size sold at the host's price counts as the whole host (AWS's smaller HPC sizes are the host with cores turned off, memory and network unchanged); dedicated-host hours, CPU credits and EBS-optimized fees stay in dollars |
| Usage the Price List cannot price | Cost Explorer's public on-demand cost of it (`PublicOnDemandCost`, since November 2026); without one, billed cost, listed in `data/unpriced.csv`; at least 95% of spend must be at list price |
| Check of the repricing | Where both exist, the Price List valuation next to Cost Explorer's public on-demand cost, usage type by usage type, and which of the two it was valued at, in `data/pricing_check.csv`. On one month of the real estate, licenses showed as the expected gaps (SQL Server Enterprise hours priced at 13–17% of AWS's cost, Windows at 60–80%), and the lowest-price rule undervalued Elastic Load Balancing (56%), EFS Elastic Throughput (56%) and S3 data transfer out (4%), which are now valued at AWS's cost. Over 12 months the figures held: instance hours at 88% of AWS's cost, other usage 98.5%. AWS's cost was there for 87–89% of license-free usage at Price List value, steady month to month; AWS WAF, the largest Other service, had next to none (1%): 99% of its Price List value was on resources protected by Shield Advanced, billed $0 with no public cost, its largest usage types being web ACL and rule fees rather than requests; it is now valued at the Price List on purpose, out of the coverage count, which reached 99.9%. Refitted on that valuation, Elastic Load Balancing's coefficient fell by a quarter, and ElastiCache's by as much until its engine premium was priced out (it then came back within a tenth of its earlier value) |
| Commitment purchases and fees, credits, tax, refunds | Excluded by record type (only Usage, DiscountedUsage, SavingsPlanCoveredUsage) |
| Support plans, AWS Countdown | Excluded by service name |
| AWS Marketplace | Excluded by billing entity, except models run by Bedrock, pulled at billed per-token price |
| CloudFront | Mapped to the Global Region, where AWS Sustainability reports it |

**FOCUS source (experimental, tested on synthetic tables only).** The query keeps ChargeCategory `Usage` (on-demand, Savings Plan and Reserved Instance covered alike, as Cost Explorer's usage record types) without corrections, from AWS as provider or invoice issuer, and returns PricingQuantity, ListCost and BilledCost by month, account, Region, service code (`x_ServiceCode`) and usage type. The rows then go through the same valuation as Cost Explorer's (`value_usage`), with ListCost in the role of Cost Explorer's public on-demand cost: instance and node hours at the Price List's lowest public price per usage type, so a Windows or SQL Server license in ListCost does not count; other usage at its ListCost; ListCost where the Price List has no price; billed cost where ListUnitPrice is null; licenses billed on their own left out. Components, families and normalized hours follow from the usage type, as for Cost Explorer. Rows whose PublisherName is not AWS are AWS Marketplace products: Bedrock models among them become `BedrockMarketplace` at billed cost, the rest are left out, as are support plans. The usage type comes from `x_UsageType` (FOCUS 1.0 with AWS columns), detected from the table's columns; AWS documents no usage-type column in its FOCUS 1.2 export, and without one services stay whole and are valued at ListCost, licenses included. `check` compares a FOCUS pull's billed cost with Cost Explorer's, by month and service code. The SQL is tested by running it, translated from Spark and Athena SQL, on a synthetic table in DuckDB; what AWS puts in PublisherName, InvoiceIssuerName and ListCost for Marketplace, Spot and free-tier usage is not confirmed.

Further rules:

- **Components.** A component under 0.2% of its service's spend, or in fewer than 10 accounts, joins `:compute`, `:xen`, `:pg` or `:other-instances` if it is instance usage, `:other` otherwise. Thin HPC joins `:other-instances`, never `:compute`, since its price per normalized hour would distort general purpose's.
- **Long tail.** Other services under 0.2% of the bucket's spend or in fewer than 10 accounts share `LONG_TAIL`. With a pooled prior, services the pool covers keep their own coefficient. Bedrock services never join the tail.
- **Noise floor.** Account × Region × month × bucket rows under $10 of spend are dropped, with their carbon, as are rows with emissions but no matching spend; the run log reports their emissions together ("Emissions without matching spend"). A valuation that removes spend spread thinly over many rows also removes rows: on the reference estate, WAF valued on its requests left about one row in seven above the floor, so options that change the valuation are compared with `--min-spend 0`.
- **Units.** Emissions converted from MTCO2e to kgCO2e; spend in USD at list price.
- **AWS WAF pricing from February 2027 (open).** AWS removes WAF's web ACL, rule, rule group, capacity, body inspection, CAPTCHA and Challenge charges on February 1, 2027, and charges protected resources by the hour, requests at $0.60 per million as before, and premium requests. A WAF coefficient fitted at the earlier prices would not apply to a project priced at the new ones, and a window spanning the change would mix the two. `pull --waf requests`, which values WAF the same way on both sides of the change, fitted no better (see the data preparation rules), so WAF stays at list price. At 0.004 kg per list-price dollar, a project's WAF line weighs little; the valuation is to be revisited on the first months under the new pricing, whose usage types are not known yet.
- **Known residual bias.** Pricing each usage type at its lowest public price removes most license effects, and licenses billed as usage of their own are left out where their service or usage type names them (`LicenseUsage`, `LicenseFees`). A license under another name still inflates spend without adding carbon.

## Estimation method

The coefficients are fitted by alternating non-negative least squares, separately for each scope group, over a 12-month window of one carbon model version.

1. **Initialize α_r** from the observed EC2 intensity of each Region (EC2 emissions ÷ EC2 spend), normalized to a mean of 1.
2. **Fit β with α fixed.** Non-negative least squares on all buckets stacked together, with a light ridge penalty scaled to each feature's own information, pulling each β towards the pooled intensity. Features without multiplier enter unscaled.
3. **Fit α with β fixed.** One closed-form update per Region, shrunk lightly towards its EC2-based starting value so that Regions with little data stay stable.
4. **Normalize and repeat** steps 2 and 3 until the coefficients move by less than 0.0001%, or 100 iterations.

The fit works on sufficient statistics per Region (one cross-product matrix per Region), computed once per fit, so 50 bootstrap draws on several hundred thousand rows run in minutes within CloudShell's 2 GiB.

**Weights.** Each row is weighted by 1 / (spend + median spend)^p, p = 0.5 by default (`--weight-power`). p = 1 makes every row count alike, which pins down small services better; p = 0 is plain least squares, where the largest rows count most. On the real estate, p = 0.5 is a point better on held-out Other accounts (22% against 23%) and p = 1 two points better on held-out EC2 (17% against 19%) and a point on S3; `diagnose` ranks options by held-out Other error first, so p = 0.5 has been the default since 0.3.16 (p = 1 before).

**Uncertainty.** Each coefficient gets a 90% interval from a bootstrap that resamples whole accounts, 50 times by default. A coefficient whose interval, both scope groups summed, is wider than its value is flagged low confidence, unless the whole interval stays under a tenth of its bucket's average intensity: a coefficient confidently near zero (t2 after its move, S3 requests) is not flagged. Services that always appear together (KMS, GuardDuty, CloudWatch, Config in every account) are flagged one by one although their sum is stable; a project's own 5–95% band, from the same draws, is the better guide.

**With the pool.** Each company shares its coefficients on the log scale with their standard errors, never its spend. The pool is a random-effects model that aligns each company's scale and overall level and estimates how much each service differs between companies, by the method of moments, floored at 5% for services and 2% for Regions, and blended with the spread pooled over all services. Refitting with the pool changes only the shrinkage targets:

- **What gets pulled.** Each service and Region the pool covers is pulled towards the pooled value, aligned to the company, instead of towards the average.
- **How hard.** The pull grows with the pool's precision and shrinks with the company's own: a service measured to ±2% barely moves; one measured to ±50% takes mostly the pooled value. `--prior-strength` scales it.
- **Unused services.** Services the company has never used get the pooled coefficient directly.
- **No double counting.** The company's own contribution is left out of the pool it uses (`--self`).

## Validation and acceptance

The model is worth using only if it predicts unseen accounts' Other emissions clearly better than a flat ratio per Region.

- **Holdout by account.** Accounts are split into 5 folds. Each fold is predicted by a model trained on the other four, so no account is ever scored on its own data.
- **Metric.** Weighted absolute percentage error (WAPE) per account on the Other bucket, totalled over the window: sum of absolute errors ÷ sum of actual emissions.
- **Baseline.** Other emissions ÷ Other spend per Region, computed on the same training folds.
- **Calibration check.** EC2 and S3 are reported directly, so their in-sample fit tests the Region multipliers, the components and the price cleaning.

| Criterion | Threshold | Real estate, 12 months, p = 0.5 |
| --- | --- | --- |
| Other bucket WAPE vs baseline | At least 20% lower | 22% against 85%: 74% lower, **met** |
| S3 in-sample WAPE | Under 10% | 11% (15% on held-out accounts): just above |
| EC2 in-sample WAPE | Under 10% | 15%, 19% on held-out accounts: not met |
| Service flagged low confidence | 90% interval wider than the estimate, and reaching a tenth of its bucket's average | KMS, GuardDuty, CloudWatch and Elastic Load Balancing among others |

Services flagged low confidence still get a coefficient; project estimates that rely on them carry a warning. A failing check does not block export; PROTOCOL.md says when a calibration miss calls for checking the spend data before contributing.

**Pool check.** A company fitting with the pool gets its holdout error with and without it (`prior_gain` in `validation.json`), using pooled values computed without its own contribution.

**Tools.** `diagnose` compares fit options on the company's data in a few minutes and shows which spend explains each bucket's carbon, account by account. `check` compares the saved pull with Cost Explorer's totals, lists Marketplace billing, and shows chosen accounts' carbon next to everything they are billed for.

## Findings on a real estate

One company: several hundred accounts across about 30 Regions, 12 months, carbon model v3.0.1, 99.9% of usage at public list price, the pull reconciled to Cost Explorer to the dollar. The [README](README.md#results-on-a-real-estate) has the coefficient tables.

- **The Other bucket dominates:** 62% of the carbon for 45% of the spend.
- **EC2 follows instance-hours.** Accelerated (0.10 kg/$), storage-optimized (0.070; i3 0.088), compute-optimized (0.069) and memory-optimized (0.067) instances carry the most, burstable (0.014) the least among Nitro families; previous-generation families moved to Nitro hardware carry little (x1 and x1e nothing since their move, t2 0.007 and zero since mid-2025, m3 and m4 0.015), r3 and r4 excepted (0.059); EBS, snapshots and transfer are near zero in the EC2 bucket.
- **HPC instances are priced per host.** Until 0.3.19 they sat in general purpose, counted by their nominal size. On the reference estate they made up most of one Region's general-purpose normalized hours at well under half their price per normalized hour, which put that Region's general-purpose price per normalized hour 40% below the all-Region average and undervalued `predict`'s instance lines there by about 40%. They now have a component of their own, and thin HPC usage joins `:other-instances`, never general purpose: that Region's general-purpose price came back within 3% of the all-Region average, and no acceptance score moved by more than half a point (held-out EC2 19.1% against 18.7%, S3 14.7% against 14.4%). The AWS Price List confirms the pricing: hpc7a's 24xlarge, 48xlarge and 96xlarge cost the same.
- **Normalized hours do not explain EC2's error.** 98% of instance spend has normalized hours; list price per normalized hour runs from $0.011 (HPC, the whole host), $0.022 (burstable) and $0.025 (compute-optimized, Graviton) to $0.028 (general purpose), $0.037 (memory-optimized), $0.045 (storage-optimized) and $0.068 (high-memory hosts). Fitted on hours, EC2's error is 22% against 21% on dollars, and the other buckets do not move.
- **S3 follows gigabytes.** Per dollar, infrequent access (0.17) and Glacier Instant Retrieval (0.33) look several times dirtier than standard (0.057); per GB-month, all three are 1.3 to 2.1 g CO2e. Glacier Flexible Retrieval carries about 0.3 g per GB-month and Deep Archive none. Requests and transfer carry nothing.
- **Other services follow infrastructure per dollar of revenue:** DynamoDB (0.46 kg/$), Athena (0.41), Lambda (0.34), Redshift, SageMaker, Fargate, EFS, OpenSearch and VPC high; WAF (0.004 kg/$, mostly web ACL and rule fees billed $0 under Shield Advanced), CloudWatch and ELB (0.02–0.03) low.
- **Bedrock is an allocation effect.** AWS-billed Bedrock carries 32.6 kg/$ in Ireland and 1.5 in Frankfurt; Marketplace-billed models carry none. 32 kg would take about 100 kWh of electricity, while a dollar of GPU time buys well under one kWh. The figures fit AWS spreading each Region's Bedrock fleet emissions, Marketplace-billed inference included, over that Region's AWS-billed Bedrock revenue. It is a third of the estate's Other carbon on a fraction of a percent of its spend, and likely why Other's carbon per dollar rose from about 0.07 to 0.10–0.17 during 2026.
- **Region multipliers follow the grid.** Scope 2: Canada 0.01, Stockholm 0.02, São Paulo 0.15–0.18, Oregon 0.32, Paris 0.41–0.43, Ireland and Frankfurt about 1, Sydney 1.8–1.9, Mumbai 2.9, Cape Town 3.4. Scope 1 + 3 stays near 1 in the European Regions and spreads wider elsewhere (São Paulo 0.34, Singapore 1.27). N. Virginia (low on both scopes), Bahrain (about 19, before it was left out as nonfunctional) and Regions running only landing-zone services are exceptions.

The path from a 125% held-out error on whole services to 22%: EC2 and S3 components, Bedrock kept out of the long tail, Marketplace-billed models in the pull, Bedrock per Region, and a long-tail threshold of 0.3%, then 0.2%, instead of 1%. Fitting the Other bucket on account-month totals was tried and dropped. Separate multipliers for Other, first dropped when they were fitted together with EC2's, came back once EC2 and S3 had multipliers of their own: they took held-out EC2 from 27% to 22%.

- **Hardware follows a life cycle (36 months, November 2023 to October 2026, several hundred accounts with EC2 or S3).** Fitted half-year by half-year (`amortization`), Scope 1+3 per dollar falls first and furthest on families launched 2014–2019: m5 to 0.40 of its first value against 0.71 for Scope 2, c5 to 0.04 against 0.51, t3 and z1d to zero from 2025H2, as written-off racks would. Families launched 2020–22 stay flat in both scopes (r6i 0.83 and 0.87, c6i 1.02 and 1.08), and so does i3, whose racks AWS kept deploying until 2022. Unlike the write-off, Scope 2 falls on old fleets too. AWS's move of previous-generation instances onto Nitro hardware explains part of it. Dated by wave, t2 carries 0.036–0.038 kg/$ in Scope 2 until mid-2024, 0.022 in 2024H2 as its hosts move, 0.014 in 2025H1 and nothing from 2025H2, in both scopes; x1 and x1e, in no announced wave, carry nothing from 2026. Once moved, these hours seem charged neither their original racks, retired and written off, nor their new hosts, whose emissions then fall on the families native to them. The waves are approximate dates, and not every move shows: m4 keeps 0.050–0.056 through 2024, then reports nothing in Scope 1+3 but a quarter of that in Scope 2; r3 and r4 carry 0.10–0.12 in Scope 2 both before and after their wave, two to three times Nitro memory-optimized families (few accounts, a small share of spend). i3, in no wave, keeps 0.035–0.046 throughout. Families launched in 2023 start two to three times higher and fall by 60–70% within two years (m7i 0.098 to 0.037 kg/$, r7i 0.078 to 0.032, m7g 0.136 to 0.039), as their fleets fill: a rack type's idle capacity lands on its users once its first 12 months are over. Every family's Scope 2 also dips in 2025 and recovers in 2026, from yearly emission factors or 2025's restatement from utility invoices. AWS's figures therefore reward old hardware, written off or moved: moving from m5 to m7i can raise reported carbon at first, and t2 reports less than t3 for the same work.
- **Nitro families decline over time, whatever their age.** Over the 36 months, Scope 1+3 per dollar falls to 0.59 of its first value for general purpose, 0.54 for compute-optimized, 0.44 for Graviton and to zero for burstable (t3, which never moved, with Scope 2 at 0.27), against 0.97 for memory-optimized. Split by the family's age when the hours run (`--ec2-split age`), brackets fall as much (to 0.43–0.56 within ages 2–5), and across the last 12 months older brackets carry as much as younger ones: m5 in its 9th year 0.049 kg/$ against 0.045 for general-purpose families aged 2–5, memory-optimized aged 6–8 0.078 against 0.060, compute-optimized 0.065–0.066 at every age. So the decline is a change over time across the fleet (fleet growth, grid factors, allocation), not a write-off by family age. On held-out accounts over 12 months, the age split does no better than the default (EC2 18–22% against 17–21%), so it stays an option. In its first run, held-out Other error rose from 22% to 27%, though the split touches EC2 features only: a thin high-memory part had joined `AmazonEC2:other`, whose Other-bucket copy brought instance spend into the Other fit. Kept apart since 0.3.3, Other is back at 22%, and the launch-period split gained two points on held-out EC2 (18–22%). Periods with fewer than 10 accounts or under 0.2% of the period's EC2 spend for a feature had produced swings of up to 28-fold; `amortization` now leaves them blank. Dating the moved families leaves the 12-month scores unchanged (every move predates the window) but separates the regimes over 36 months.

## Limitations

The model reproduces AWS's allocation, so it is reliable for workloads that resemble the training estate and weak for those that do not.

- **It emulates an allocation, not physics.** The coefficients learn AWS's allocation, artifacts included; Bedrock's is the largest found so far, and AWS may change it.
- **EC2 is fitted best with multipliers of its own.** On held-out accounts, EC2's error is 27–30% with multipliers shared with the Other bucket, 29–30% in normalized hours, 24–28% with a coefficient per instance family (12–14% in-sample: partly overfitting), 22–26% with Region multipliers fitted on EC2 and S3 alone, 17–21% with Xen-era instance families fitted apart as well, the default since (moved families dated apart give the same), 18–22% by launch period and by family age. The largest remaining misses are accounts running high-memory instances: three with the same high-memory spend carry carbon in a ratio of about 1 to 1.6 to 4. The two low ones run X1 and X1e (2016–2017, Xen-era hardware), the high one X2idn (2021, Nitro), for the same hours, while X2idn accounts agree with each other. Xen-era families carry little (m4 and t2 also near zero) in both scopes, which written-off embodied carbon alone would not do; one X1e account's carbon also fell nine-fold over the year at constant hours, as a move to other hosts would.
- **Bedrock in a Region without its own coefficient cannot be predicted.** The estimate spans the company's Regions, from about 1.5 to about 33 kg/$ on the real estate, and AWS's figure can sit beyond: the Regions with too little Bedrock use for their own coefficient carry 61 kg/$ together [10–68], on a sliver of its spend, which `predict` leaves aside for that reason.
- **Sparse services are poorly constrained.** A service few accounts use, or with little spend, gets a wide interval, and a project dominated by such services gets a wide estimate. In simulation, services of $30 to $200 a month stay off by a factor of 1.5 to 4, with or without the pool.
- **Co-occurring services share credit.** Services that always appear together can trade intensity; their combined estimate is stable even when the split is not.
- **Regions with only landing-zone services** have multipliers driven by a few security and governance services; with fewer than 10 accounts they lean on the grid prior, whose accuracy `regions` measures by holding Regions out.
- **Time.** Carbon per dollar drifts as AWS's fleets and allocations change; refit monthly. On the real estate, the last 6 months (May to October 2026, slightly fewer accounts) did no better than 12 on held-out accounts: EC2 18–21% against 17–21%, S3 11–15% against 10–12%, Other 21% against 22% (against a harder flat-ratio baseline, 106% instead of 85%). The main EC2 coefficients moved by under 10% between the two windows, since 2026 recovered from 2025's dip; co-occurring landing-zone services traded weight (GuardDuty 0.028 to 0.001 kg/$, CloudWatch 0.030 to 0.055) while their sum held, and the age split degraded to 23–34% on held-out EC2. 12 months stays the default. The whole history back to January 2022 is under methodology 3.0.1, but Cost Explorer keeps 14 months by default (38 with multi-year data enabled), and a longer window averages different regimes (Bedrock's growth, old fleets winding down).
- **Hardware write-off is a hypothesis.** The methodology amortizes racks evenly over a planned 6-year life, keeps amortizing early-retired racks until their planned date, and gives racks kept beyond it no embodied carbon. Scope 1+3 also holds buildings (50 years) and upstream energy, which do not age out. `amortization` tests the write-off over 36 months: Scope 1+3 per dollar should fall for families no longer deployed while Scope 2 should not. The evidence rests on Nitro families that never moved (m5, c5, t3 and z1d fall in Scope 1+3 well ahead of Scope 2; i3 stays flat): moved previous-generation families fall in both scopes, from the move, and say nothing about the write-off. Amazon shortened the financial useful life of a subset of servers and networking equipment, mostly AWS's, from 6 to 5 years from January 2025; the methodology document of October 2025 still gives 6 years for racks, and whether the carbon model followed is not stated.
- **Moved previous-generation families can report near zero for accounting reasons.** t2, x1 and x1e, and m4 in Scope 1+3, still draw power, but AWS's figures carry them near zero since their move; r4 keeps its carbon. `predict` reproduces AWS's figure, and compares every previous-generation instance with its current successor for the same hours: below half the successor's carbon (t2 against t3 after its move), it warns, and `predict --physical` prices the line as the successor (t2 as t3, m4 as m5, c4 as c5, r4 as r5, i2 as i3en, x1 as x2idn, x1e as x2iedn, i3 as i4i, d2 as d3, h1 as d3en). The comparison comes from the fitted model, not the wave list, so a moved family still carrying its carbon (r4 here) gets no warning, and an unannounced move (x1) does. A later AWS methodology revision could change this.
- **Nonfunctional Regions.** A Region out of service carries its fixed emissions on whatever is still billed there (Bahrain from March 2026); such Regions are left out (`--exclude-regions`).
- **Carbon per dollar moves with a family's age, but mostly with time.** High while a new family's fleet fills (2023 launches start two to three times higher); after that, the 12-month cross-section shows no fall with age, and the 36-month decline hits families of every age. A fit with one coefficient per component averages over a window, so refit regularly (a 6-month window did no better than 12, see Time). `--ec2-split age` gives each component one coefficient per age of the family when the hours run (0–1, 2–5, 6–8, 9 and more years since launch), pooled over families, and `predict --year` places a project's instances in the bracket of its year. Launch years are to the year, from AWS announcements and the EC2 instance types guide's document history (checked to November 2026, Graviton5's M9g, C9g, R9g and T9g included); racks within a family are bought over several years, so age is a proxy for the age of the racks. Moved families' hours after their wave are not split by age.
- **Instances without a numbered size,** a bare-metal type with no priced sibling in the pull or dedicated hosts, stay valued in dollars.
- **Marketplace-billed models are valued at billed price,** taken as their public per-token price; a private offer would distort it.
- **Methodology restatements.** A new AWS carbon model version can shift coefficients; the model is refitted on the new version rather than mixed across versions.
- **A small pool estimates spreads roughly.** With ten companies, how much a service differs between companies is known only approximately.

## Implementation

The tool and its protocol live in this repository: one Python file, a contribution schema, tests on simulated companies and stubbed AWS responses, and an automated check on contributions.

```mermaid
flowchart LR
  S[AWS Sustainability API<br/>carbon per account, Region, month, bucket] -->|pull| C[(carbon.csv)]
  CE[Cost Explorer usage<br/>valued with the Price List API] -->|pull| P[(spend.csv.gz)]
  MP[AWS Marketplace<br/>models run by Bedrock] -->|pull| P
  C --> F[fit]
  P --> F
  PR[(pooled prior.json<br/>optional)] --> F
  F --> M[(model.json)]
  M -->|predict| E[project estimate<br/>kgCO2e per month, 5 to 95% band]
  PC[project file, Pricing Calculator export<br/>or workload estimate by API] -->|predict| E
  M -->|export| X[(contribution file<br/>coefficients only)]
  X -->|pull request, combine| PR
```

| Command | What it does |
| --- | --- |
| `pull` | Carbon from the AWS Sustainability API, and Cost Explorer usage valued at public prices (or, experimental, FOCUS usage valued the same way), from the payer account; checkpointed and resumable |
| `fit` | Fits both scope groups with holdout and bootstrap; `--prior` and `--self` use the pool |
| `diagnose` | Compares fit options and weightings (previous-generation families apart or not, their moves dated or not, EC2 by component, launch period or family age), and shows which spend explains each bucket's carbon |
| `check` | Reconciles the pull (Cost Explorer or FOCUS) with Cost Explorer, lists Marketplace billing, inspects accounts (`--offline`: their EC2 by Region, month and scope, and the instance types they ran) |
| `amortization` | EC2 instance coefficients period by period, Scope 2 apart from Scope 1+3, to test hardware write-off |
| `regions` | Region multipliers against grid intensity and price level, and each Region held out and predicted from its grid |
| `predict` | kgCO2e per month for a project file of Region, service or component, and list-price spend; or, for EC2, instance type and hours; or an AWS Pricing Calculator CSV export, or a Pricing Calculator workload estimate by API (`--estimate`, `--test-estimate` to check the API on an account); `--year` for family-age brackets, `--physical` to price previous-generation instances as their successor |
| `export` | The shareable file: coefficients and standard errors, no spend |
| `validate` | Checks a contribution against the protocol and the schema |
| `combine` | Pools contributions into `prior.json` and a readable report |
| `simulate` | Synthetic companies with known coefficients, for testing |

**Running in CloudShell.** CloudShell gives 2 GiB of memory, 1 GB of home storage and a 20 to 30 minute inactivity timeout ([specifications](https://docs.aws.amazon.com/cloudshell/latest/userguide/vm-specs.html)). `pull` saves every Cost Explorer page, compressed, and resumes after a timeout; once complete, it rebuilds the spend file without any AWS request. The spend file is streamed to disk and read as categories, and the fit drops rows by zero weight rather than copying the matrix.

**How contributions flow.** A company opens a pull request adding `contributions/<carbon model version>/<id>.json`. The check validates it with the target branch's validator and reports how much it moves each pooled value. On merge, `pooled/<version>/prior.json` and a report are rebuilt.

**Test results on synthetic data** (ten companies of 40 to 600 accounts, 12 months, different Region and service mixes, a 10% company-specific spread per service, weight power 1; a project spending $1,000 a month on every pooled service):

| Mean over the ten companies | Own data only | With the pool |
| --- | --- | --- |
| Project total, error | 10% | 4% |
| Per service line, services the company never used | 51% | 12% |
| Per service line, all services | 52% | 32% |
| Holdout error on the company's own Other bucket | 1.9% | 2.7% |

For the three smallest companies, the project total goes from 13% to 7% error.

On a simulated estate where EC2 carbon follows normalized hours and two families of the same component cost $0.024 and $0.048 per hour, EC2 account totals are off by 15% when instances are fitted on dollars and by 0.7%, the noise level, on normalized hours; a project's m7i.xlarge in Paris is predicted at 1.37 kg a month against 1.40. Where carbon per hour differs between the two families instead (half as much on the dearer one), dollars miss by 31%, hours by 15%, and a coefficient per family fits to 0.7%. The AWS calls are tested against the AWS SDK's request and response definitions and have run on a real organization, the Pricing Calculator's included (`predict --test-estimate`).

## Roadmap

1. **EC2 below 10%.** Tried: normalized hours (no gain), a coefficient per instance family (in-sample gain, little held out), multipliers from EC2 and S3 alone (22% held out), Xen-era families apart (17–21% held out, the default now, unchanged with moved families dated apart), launch period and family age (18–22% held out each). The remaining misses are high-memory and memory-optimized accounts. A 6-month window does no better than 12. Next: the high-memory accounts.
2. **Bedrock with AWS.** Ask AWS to confirm how Bedrock emissions are allocated between Regions and between AWS- and Marketplace-billed usage.
3. **First contribution.** The first company's fit (script 0.3.19) is ready; it is exported once publication is approved.
4. **Recruit contributors.** Invite companies with large AWS estates to fit on their own data and open pull requests; around ten makes the pool pay off on rare services.
5. **Operate.** Refit monthly after each carbon refresh, start a new folder when AWS publishes a new carbon model version, and add the estimate to the project intake template.

## Sources

- [GetEstimatedCarbonEmissions, AWS Sustainability API reference](https://docs.aws.amazon.com/sustainability/latest/APIReference/API_GetEstimatedCarbonEmissions.html)
- [AWS Sustainability key concepts](https://docs.aws.amazon.com/sustainability/latest/userguide/key-concepts.html)
- [AWS customer carbon footprint methodology, Model 3.0 (October 2025)](https://sustainability.aboutamazon.com/aws-customer-carbon-footprint-methodology.pdf) and [how AWS estimates the embodied emissions of IT hardware](https://aws.amazon.com/blogs/infrastructure-sustainability/how-aws-estimates-embodied-emissions-of-it-hardware-the-science-and-technology-behind-the-latest-customer-carbon-footprint-methodology)
- [Updated carbon methodology for the Customer Carbon Footprint Tool](https://aws.amazon.com/blogs/aws-cloud-financial-management/updated-carbon-methodology-for-the-aws-customer-carbon-footprint-tool)
- [AWS Data Exports carbon emissions table](https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-carbon-emissions.html)
- [FOCUS 1.2 with AWS columns](https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-focus-1-2-aws.html) and its [conformance gaps](https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-focus-1-2-aws-conformance.html)
- [AWS Price List API: GetProducts](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html)
- [Standardized cost and rate columns in CUR 2.0 and Cost Explorer (November 2026)](https://aws.amazon.com/about-aws/whats-new/2026/11/aws-cur-cost-explorer/) and [GetCostAndUsage metrics](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_GetCostAndUsage.html)
- [EC2 instance types guide, document history](https://docs.aws.amazon.com/ec2/latest/instancetypes/doc-history.html): launch dates of instance families
- [AWS CloudShell compute environment](https://docs.aws.amazon.com/cloudshell/latest/userguide/vm-specs.html)
- [AWS Nitro System now supports previous generation of instances](https://aws.amazon.com/about-aws/whats-new/2022/11/aws-nitro-system-supports-previous-generation-instances) and [re:Invent 2022 CMP404, the migration waves](https://d1.awsstatic.com/events/Summits/reinvent2022/CMP404_AWS-Nitro-Enhancing-security-and-future-proofing-your-instances.pdf)
- Amazon.com, Inc., Form 10-K for 2025, note 1 (use of estimates) and the property and equipment note: useful lives of servers and networking equipment
- [Classmethod: billing classification of Bedrock models in Cost Explorer](https://dev.classmethod.jp/en/articles/bedrock-grok-4-6-cost-explorer-credit/)
- [AWS Shield pricing](https://aws.amazon.com/shield/pricing) and [AWS WAF pricing](https://aws.amazon.com/waf/pricing): WAF included for Shield-protected resources, and WAF's pricing from February 2027
- [Amazon RDS for SQL Server pricing](https://aws.amazon.com/rds/sqlserver/pricing/): license fees billed apart under unbundled pricing
- [Amazon EC2 Hpc7a instances](https://aws.amazon.com/blogs/aws/new-amazon-ec2-hpc7a-instances-powered-by-4th-gen-amd-epyc-processors-optimized-for-high-performance-computing): smaller sizes as the whole host with fewer cores
- [Pricing Calculator API: ListWorkloadEstimateUsage](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_AWSBCMPricingCalculator_ListWorkloadEstimateUsage.html) and [workload estimates](https://docs.aws.amazon.com/cost-management/latest/userguide/pc-workload-estimate.html)
