# AWS carbon intensity pool

Predict the carbon footprint of a new AWS project from its forecast spend per service and Region, and improve the estimates by pooling coefficients across companies. No company shares its spend.

AWS Sustainability reports emissions per account, Region and month, but breaks out only EC2, S3 and CloudFront; every other service is reported as "Other". This project learns, from a company's own estate, an emission intensity per service (kgCO2e per dollar of public list price) and a multiplier per Region. Companies then share those coefficients, never their spend, to fill each other's gaps on services they rarely use.

The full specification (data sources, preparation rules, estimation, acceptance criteria, limitations) is in [SPEC.md](SPEC.md).

> Not affiliated with or endorsed by Amazon Web Services. The model reproduces AWS's own allocation method from the outside: use it to estimate what AWS Sustainability will report for a project, not for official GHG reporting.

## What AWS reports, physically

AWS Sustainability gives location-based emissions in three scopes:

- **Scope 1**: fuel burned on site (backup generators) and refrigerant leaks.
- **Scope 2, location-based**: the electricity the data centres draw, times the average carbon intensity of the local grid. A Region on hydro or nuclear power emits a fraction of one on coal for the same work.
- **Scope 3**: the embodied emissions of servers, network gear and buildings (manufacturing and transport, amortized over their service life, 6 years for server racks), plus the upstream emissions of the fuel and electricity. Embodied carbon does not depend on the local grid.

AWS computes these per cluster and month, then allocates them down a chain ([methodology](https://sustainability.aboutamazon.com/aws-customer-carbon-footprint-methodology.pdf), section 4):

1. **Cluster to racks**, by each rack type's planned power draw. Shared network equipment and idle capacity are included, so they spread over the racks.
2. **Racks to services**, by each service's own usage unit: normalized instance-hours for EC2, GB stored for S3.
3. **Services to accounts**: by usage for services with racks of their own (EC2, S3...); by *equivalent revenue*, usage-based revenue without discounts, for services built on top of them (RDS, Redshift, WAF, Bedrock...). Residuals are spread pro rata.

Each step shapes the model:

- **Two scope groups, Scope 2 and Scope 1 + 3**, because electricity follows the grid and hardware does not.
- **A Region multiplier** carries the grid, the data-centre efficiency and the Region's price level: a dearer Region shows less carbon per dollar for the same work.
- **EC2 by instance family, S3 by storage class.** A dollar of EC2 buys normalized instance-hours at a price that varies by family; a dollar of S3 buys gigabytes at a price that varies by class. Data transfer and requests have no usage unit of their own, so they should carry almost nothing.
- **One coefficient per service for everything else.** Under revenue-based allocation, carbon is proportional to list-price spend within a service and Region: the coefficient is how much compute and storage the service consumes per dollar of its revenue.
- **Revenue-based allocation can produce intensities no physics would**, when a shared fleet's emissions are spread over a small revenue. Bedrock is the case found so far.

## The model

For each account, Region, month and carbon bucket (EC2, S3, CloudFront, Other):

```
emissions = alpha[Region] × Σ beta[service] × list-price spend[service]
```

- **beta** is a service's intensity in kgCO2e per list-price USD; **alpha** is the Region multiplier (spend-weighted mean 1), fitted on the EC2 and S3 rows, which AWS reports where they run; the Other bucket gets multipliers of its own (`eu-west-1@Other`), since its carbon per dollar varies between Regions for reasons beyond the grid. `--shared-alpha --alpha-buckets all` gives one set for every bucket instead. Both scope groups are fitted separately, by alternating non-negative least squares with a light ridge penalty and a bootstrap over accounts for uncertainty.
- **Public list prices only.** Cost Explorer usage quantities are valued at public on-demand prices from the AWS Price List API (APIs only, no tables), or a FOCUS export's `ListCost` is used. Discounts, Reserved Instances, Savings Plans and private pricing neither distort the coefficients nor leak through them. Spot is valued at on-demand, and a usage type sold under several operating systems or engines at its lowest price, because licenses carry no carbon.
- **EC2 and S3 are split by usage component.** EC2: `AmazonEC2:compute` (general purpose), `:compute-graviton`, `:compute-burst`, `:compute-c`, `:compute-r` (memory-optimized), `:compute-storage`, `:accelerated`, `:highmem` (u-, x), `:ebs`, `:snapshot`, `:nat`, `:transfer`, `:other`. S3: `AmazonS3:storage`, `:express`, `:infrequent`, `:instant-archive`, `:archive`, `:deep-archive`, `:requests`, `:transfer`, `:other`. EC2's volumes, snapshots, NAT and transfer also get a coefficient in the Other bucket (`AmazonEC2:ebs@Other`...), since AWS may report them there; `predict` adds up both.
- **EC2 instances can also be counted in normalized instance-hours or split by instance family.** AWS allocates EC2 carbon by normalized instance-hours (an hour of a large counts 4, an xlarge 8, a 24xlarge 192), so `--ec2-unit hours` counts instances that way, from the usage type (`BoxUsage:m7i.xlarge`). Each hour is valued at the average list price per normalized hour of its Region and component, so coefficients stay in kg per dollar. `--ec2-split family` gives each instance family with 0.2% of EC2 spend and 10 accounts a coefficient of its own (`AmazonEC2:r6i`); smaller families keep their component. Each family is pulled towards its component's average as far as its own data is thin (`--family-spread`, the expected spread around that average, 0.5 by default; 0 fits families freely), so a family seen in a dozen accounts cannot land far from its siblings by chance. By default, instance families built for Xen-era hardware, those not on AWS's [list of instances built on the Nitro System](https://docs.aws.amazon.com/ec2/latest/instancetypes/ec2-nitro-instances.html) (x1, x1e, m4, t2, c4, r4, i3...), are fitted apart from Nitro ones in each component (`AmazonEC2:highmem-xen`); small ones share `AmazonEC2:xen` (`--no-ec2-era` keeps them together). AWS has since [moved most of them onto Nitro hardware](https://aws.amazon.com/about-aws/whats-new/2022/11/aws-nitro-system-supports-previous-generation-instances), host by host and transparently to customers: M1, M2 and M3 in 2022; C1, C3, I2, R3 and T1 in 2023; C4, M4, R4 and T2 in 2024. AWS's figures carry their hours near zero in both scopes afterwards, an allocation effect (the hours still draw power), so from the year after its wave a family's hours are fitted apart again: `AmazonEC2:compute-burst-pg` holds t2 from 2025, `AmazonEC2:compute-burst-xen` t2 until 2024, and small moved parts share `AmazonEC2:pg`. The waves are approximate dates, and AWS's figures follow when each host moved: x1 and x1e, in no announced wave, carry nothing from 2026 on the real estate, so they count as moved from 2026 by default. `--moved` sets such dates, replacing that default (`--moved r4=2026,x1=2025,x1e=2025`; a year of 0 removes a family; `--moved none` keeps the announced waves only), and `--no-ec2-migration` ignores them all; i3, d2, h1, p2, p3, g3 and f1 keep `-xen`. `predict` compares a previous-generation instance with its current successor for the same hours (t2 with t3, m4 with m5, r4 with r5, x1 with x2idn, i3 with i4i) and warns where the model carries it at under half the successor's carbon, as for t2 after its move; r4, which kept its carbon after its wave on the real estate, gets no warning. `predict --physical` prices such lines as the successor. Thin high-memory and accelerated parts share `AmazonEC2:other-instances`, never `AmazonEC2:other`, which also has a coefficient in the Other bucket. `--ec2-split launch` splits each component by its families' launch period instead (up to 2016, 2017–19, 2020–22, from 2023: `AmazonEC2:compute-r-2020-22`), pulled towards the component's average like families. `--ec2-split age` splits it by the family's age when the hours run (0–1, 2–5, 6–8, 9 and more years: `AmazonEC2:compute-r-age6-8`), pooled over families, since over 36 months carbon per dollar follows a life cycle: high while a family's fleet fills, flat in mid-life, falling towards zero once its racks pass AWS's six-year write-off. `predict --year 2027` places a project's instances in the brackets of that year.
- **Regions with little or no usage lean on their grid.** A Region's Scope 2 multiplier should be its grid's carbon intensity divided by its list-price level (a dollar buys fewer kWh where prices are higher); Scope 1 and 3, mostly hardware and buildings, follow the price level alone. `fit` scales these to the Regions you use well (10 accounts or more) and measures how far those sit from them, then pulls each multiplier towards its target as a prior of that spread, against the noise of the Region's own rows and its number of accounts: a Region you use heavily keeps its own value, a landing-zone Region with a few accounts leans on its grid, and `predict` uses the target, with a band, for a Region you do not use at all (before, it took the average Region). Grid intensities are in [`grid/grid_intensity.csv`](grid/), from Ember, the EIA, Environment and Climate Change Canada and Australia's NGA factors; `pull` saves each Region's price level from the Price List API in `data/region_prices.csv`. `regions` shows the fitted multipliers next to the grid-based ones and holds each Region out in turn, predicting its carbon as a Region you never used. `--no-grid-prior` turns it off.
- **Nonfunctional Regions are left out**: Bahrain (me-south-1) by default, out of service since the drone strikes of March and April 2026. With most of its usage gone, the Region's fixed emissions landed on the few charges still billed there. `--exclude-regions` sets the list; `predict` refuses those Regions.
- **Testing hardware write-off.** `amortization` fits EC2 instance coefficients period by period (half-years by default, `--period 3` for quarters), Scope 2 apart from Scope 1+3, on the EC2 and S3 buckets only so that 36 months fit in CloudShell. AWS writes server racks off over 6 years: if that is why old hardware carries little, Scope 1+3 per dollar falls over time for families AWS no longer deploys while Scope 2 stays flat, and Nitro families stay flat in both. Brackets give the last-to-first ratio's 5 to 95% bootstrap interval; a period with fewer than 10 accounts or under 0.2% of the period's EC2 spend for a feature is left blank, fitted with that feature's other thin periods. Families moved to Nitro hardware get `-pg` rows from the year after their wave, which say nothing about write-off. `--ec2-split family` runs it family by family. Cost Explorer keeps 14 months unless multi-year data is enabled (Cost Management preferences, up to 38 months, within 48 hours); then `pull --start 2023-11 --end 2026-10 --out data36` and `amortization --data data36`. Instances are valued in dollars and split by component by default: on the real estate below, hours did no better.
- **Bedrock gets a coefficient per Region** (`AmazonBedrock/eu-west-1`...), with no multiplier on top. Regions with under 2% of its spend or fewer than 3 accounts share `/other-regions`. Bedrock models billed through AWS Marketplace ("Claude ... (Amazon Bedrock Edition)") are pulled too, as `BedrockMarketplace`.
- **Small services share a `LONG_TAIL` coefficient**: those under 0.2% of Other spend or in fewer than 10 accounts (`--coverage`, `--min-accounts`); a component under 0.2% of its service, or in fewer than 10 accounts, joins `:compute`, `:xen`, `:pg` or `:other-instances` if it is instance usage, `:other` otherwise. Bedrock services never join the tail.
- **Pooling.** Each company exports its coefficients on the log scale with standard errors. `combine` fits a random-effects model that aligns each company's scale and overall level and estimates how much services differ between companies. Each company then refits with the pooled values as a prior, leaving its own contribution out.

## Results on a real estate

One company: several hundred accounts across about 30 Regions, November 2025 to October 2026, AWS carbon model v3.0.1, 99.9% of usage at public list price. The pull reconciles to Cost Explorer's own monthly totals to the dollar. Amounts are left out on purpose.

**Accuracy**, as WAPE (weighted absolute percentage error) on each account's 12-month total, with the default options:

| | Error | Target |
| --- | --- | --- |
| Other bucket, accounts held out of the fit (5 folds) | 22%, against 85% for a flat ratio per Region | 20% better than the ratio: **met**, 74% better |
| S3, fitted months | 10% | under 10%: at the threshold |
| EC2, fitted months | 15%; 18% on held-out accounts | under 10%: not yet |

The Other bucket carries 62% of the carbon for 45% of the spend, at 0.09 kg/$ against 0.04 for EC2 and 0.06 for S3. The path to these figures: from 125% held-out error on whole services to 22%, through EC2 and S3 components, Marketplace-billed Bedrock models in the pull, per-Region Bedrock, and a 0.3% long-tail threshold instead of 1%.

### What the coefficients say

kgCO2e per list-price dollar, Scope 1 to 3, at a Region multiplier of 1; brackets are the 5 to 95% bootstrap interval. They come from the fit with a 1% long-tail threshold, which EC2, S3, Bedrock and the multipliers barely depend on; ranges are given where fits differ. The readings are interpretations, not measurements.

**EC2: carbon follows instance-hours.**

| Component | kg/$ | Reading |
| --- | --- | --- |
| Storage-optimized (i, d, h) | 0.088 [0.073–0.102] | dense local disks draw power and embody hardware beyond what the price says |
| Memory-optimized (r, z) | 0.069 [0.063–0.082] | DRAM-heavy servers |
| Graviton | 0.048 [0.040–0.059] | close to x86 general purpose: lower price and lower power roughly cancel |
| General purpose and other | 0.046 [0.039–0.057] | |
| High-memory hosts (u-, x) | 0.041 [0.034–0.054] | priced at a premium, so less carbon per dollar |
| Compute-optimized (c) | 0.04–0.07 | not well separated from general purpose yet |
| Burstable (t) | 0.016 [0.000–0.025] | oversubscribed CPUs: many instances share one server |
| EBS volumes, snapshots, data transfer | 0.007–0.010 | not EC2's usage unit; volumes add 0.014 in the Other bucket |

**S3: carbon follows gigabytes stored.** Per dollar, the cheaper classes look several times dirtier; per gigabyte, they are about the same, as allocation by GB-month implies.

| Class | kg/$ | g CO2e per GB-month, at about $0.023, $0.0125 and $0.004 per GB-month |
| --- | --- | --- |
| Standard | 0.060 [0.057–0.070] | 1.4 |
| Infrequent access | 0.170 [0.129–0.194] | 2.1 |
| Glacier Instant Retrieval | 0.32 [0.28–0.40] | 1.3 |
| Requests, transfer | 0.000 | no stored bytes, no carbon |

**Other services: infrastructure consumed per dollar of revenue.** Ranges cover the fits compared so far.

| Kind | Services, kg/$ |
| --- | --- |
| Thin layers over compute and storage | Redshift 0.18–0.24, ECS on Fargate 0.12–0.18, EFS 0.12–0.16, OpenSearch 0.08–0.13, VPC (NAT, endpoints, Transit Gateway) 0.08–0.13, SageMaker about 0.13 |
| Mixed | RDS 0.035–0.067, FSx 0.06–0.08, Glue about 0.05, Lambda about 0.2 (to be confirmed) |
| Priced for software, security or calls | WAF about 0, CloudWatch 0–0.03, ELB 0–0.02; KMS, GuardDuty, Config and Route 53 not yet well identified |

**Bedrock: an allocation effect, not physics.**

| | kg/$ |
| --- | --- |
| Amazon Bedrock, billed by AWS, Ireland | 32.6 [29.9–48.1] |
| Amazon Bedrock, billed by AWS, Frankfurt | 1.5 [1.4–2.0] |
| Bedrock models billed through AWS Marketplace, any Region | 0.00 [at most 0.04] |

32 kg would take on the order of 100 kWh of electricity at a European grid's intensity, while a dollar of GPU time buys well under one kWh. The figures fit AWS spreading each Region's Bedrock fleet emissions, inference of Marketplace-billed models included, over that Region's AWS-billed Bedrock revenue. For a GenAI project, the Region and the way the models are billed dominate what AWS will report; for a Region without its own coefficient, `predict` gives your Regions' average with a band spanning them. Bedrock was a third of this estate's Other carbon on a fraction of a percent of its spend, and its growth likely explains why Other's carbon per dollar rose from about 0.07 to 0.10–0.17 during 2026 while EC2 and S3 stayed flat. Refit regularly. Fitting on the last 6 months instead of 12 did not help on held-out accounts (EC2 18–21% against 17–21%, S3 slightly worse), with fewer accounts behind each coefficient, so 12 months stays the default (`--months 6` to compare).

**Regions: the grid, mostly.** Scope 2 multipliers, spend-weighted mean 1, from the fit with one multiplier set for every bucket; fitted on EC2 and S3 alone they keep the same order (Paris 0.42, São Paulo 0.17, Ireland 1.05, Frankfurt 1.04, Singapore 1.8, Sydney 1.8), with N. Virginia at 0.89 and London at 0.79:

| Low-carbon grids | Middle | Fossil-heavy grids |
| --- | --- | --- |
| Canada 0.01, Stockholm 0.02, São Paulo 0.15, Oregon 0.32, Paris 0.43 | N. Virginia 0.66, London 0.99, Frankfurt 0.99, Ireland 1.03, Ohio 1.34 | Singapore 1.5, Sydney 1.9, Mumbai 2.9, Cape Town 3.4 |

Hydro (Canada, Sweden, Brazil, the US Northwest) and nuclear (France) come lowest, coal-heavy grids highest. Scope 1 + 3 multipliers sit near 1 wherever real workloads run (Ireland 1.00, Paris 0.99, Frankfurt 0.93, Ohio 1.04, Singapore 1.09, Sydney 1.14), as embodied carbon should. Three exceptions: N. Virginia is low on both scopes, which its grid does not explain; Bahrain came out near 19: its data centres were damaged in March and April 2026 and the Region went out of service, so its fixed emissions fell on the little usage left, and it is now left out of the fit; and Regions running only landing-zone services (Config, GuardDuty, CloudTrail) had unreliable multipliers; they now lean on the grid prior.

### What is left

EC2 is the gap. What was tried, scored on held-out accounts:

| EC2 option | Fitted accounts | Held-out accounts |
| --- | --- | --- |
| Multipliers shared with Other (the earlier default) | 21–22% | 27–30% |
| Instances in normalized hours | 21–24% | 29–30% |
| A coefficient per instance family | 12–14% | 24–28% |
| Families pulled towards their component | 15–20% | 24–25% |
| Multipliers from EC2 and S3 only | 19–20% | 22–26% |
| Same, Xen-era instances apart | 15–16% | 17–21% |
| Same, by launch period | 15% | 18–22% |
| Same, Xen-era apart, by family age | 14–15% | 18–22% |
| Same, Xen-era apart, moved families dated (the default now) | 15–16% | 17–21% |

Normalized hours did not help, so the gap is not price per hour differing between families of a component. Families fit far better in-sample but not on held-out accounts: with 35 family coefficients, part of the gain was the fit learning individual accounts (m6i came out at 0.3 g per normalized hour against 1.7 to 1.8 for m5 and m7i; m4 and t2 at zero). What did help was fitting the Region multipliers on EC2 and S3 alone: when they also had to fit the Other bucket, which carries twice EC2's carbon, they bent away from EC2. Burstable t3, in 307 accounts, carries almost nothing (0.001 kg/$). The largest remaining misses are accounts running high-memory instances: three with the same $280k of them carry 5, 8 and 20 t. `check --offline --accounts` showed why. The two at 5 and 8 t run X1e and X1, launched in 2017 and 2016 on Xen-era hardware; the one at 20 t runs X2idn, launched in 2021 on Nitro, for the same hours. X2idn accounts agree with each other: 1.5 times the hours, 1.4 times the carbon. Old hardware carrying little looked like written-off embodied carbon, and m4 and t2 also came out near zero; but one X1e account's carbon fell from 0.9 to 0.1 t a month at constant hours, and Scope 2 was near zero too, which no write-off explains. AWS's move of previous-generation instances onto Nitro hardware does (see above): once moved, an instance type's hours seem no longer charged their original racks' power and hardware, nor their new host's. Fitted apart, Xen-era families carry 0.002 kg/$ for X1, X1e, R4 and C4 together against 0.055 for Nitro high-memory instances, 0.015 for M4 and M3 against 0.049 for Nitro general purpose, and 0.007 for T2 against 0.014; I3 is the exception (0.088), hardware AWS kept deploying for years. Held-out EC2 error went from 22% to 18%, the Other bucket unchanged; S3 moved from 9% to 10% through the shared multipliers.

Over 36 months (`amortization`, half-year by half-year), hardware follows a life cycle. Scope 1+3 per dollar falls first and furthest on families launched 2014–2019 (m5 to 0.40 of its first value against 0.71 for Scope 2, c5 to 0.04, t3 and z1d to zero), as racks written off after six years would, while families from 2020–22 stay flat (r6i, c6i) and so does i3, deployed until 2022. Scope 2 falls on old fleets too, which write-off does not explain but AWS's Nitro migration partly does. Dated by wave (0.3.4), t2 carries 0.036–0.038 kg/$ in Scope 2 until mid-2024, 0.022 in 2024H2 as its hosts move, 0.014 in 2025H1 and nothing from 2025H2; x1 and x1e, in no announced wave, carry nothing from 2026. m4 keeps 0.050–0.056 through 2024, then reports nothing in Scope 1+3 and a quarter of that in Scope 2; r3 and r4 carry 0.10–0.12 both before and after their wave, two to three times Nitro memory-optimized families (from 19 accounts). i3, in no wave, keeps 0.035–0.046 throughout. AWS's figures thus follow when, and whether, each host moved, which the waves only approximate. Families launched in 2023 start two to three times higher and fall by 60–70% within two years as their fleets fill, since a rack type's idle capacity lands on its users after its first year. AWS's figures thus favour old hardware, written off or moved. Nitro families fall too: over the 36 months, Scope 1+3 per dollar drops to 0.59 of its first value for general purpose, 0.54 for compute-optimized, 0.44 for Graviton and to zero for burstable (t3, which never moved; Scope 2 to 0.27), against 0.97 for memory-optimized. Age at the time of use does not explain it: within ages 2–5, brackets fall as much, and over the last 12 months older brackets carry as much as younger ones (m5 in its 9th year 0.049 kg/$ against 0.045 for families aged 2–5; memory-optimized aged 6–8 0.078 against 0.060). The decline is a change over time across families of every age. On held-out accounts the age split does no better than the default (EC2 18–22% against 17–21%), so it stays an option. In its first run, held-out Other error rose from 22% to 27%, though the split changes only EC2 features: a thin high-memory part had joined `AmazonEC2:other`, whose Other-bucket copy brought instance spend into the Other fit. Kept apart since 0.3.3, Other is back at 22%, and the launch-period split gained two points on held-out EC2. Pooled coefficients from other companies would mostly help the services and Regions this estate rarely uses.

## Results on synthetic data

Ten simulated companies, 40 to 600 accounts each, 12 months, with different Region and service mixes and a 10% company-specific spread per service. Each company is fitted on its own data, then with the pool of the nine others. The project spends $1,000 a month on every pooled service in the company's main Region:

| Mean over the ten companies | Own data only | With the pool |
| --- | --- | --- |
| Project total, error | 10% | 4% |
| Per service line, services the company never used | 51% | 12% |
| Per service line, all services | 52% | 32% |
| Holdout error on the company's own Other bucket | 1.9% | 2.7% |

On a separate simulated estate where AWS allocates EC2 by normalized hours, two families of the same component cost $0.024 and $0.048 per hour, and accounts mix them freely, EC2 instances fitted on dollars miss account totals by 15%; fitted on normalized hours, by 0.7%, the noise level. Where carbon per hour differs between the families instead (half as much on the dearer one), both units miss, by 31% and 15%, and a coefficient per family gets 0.7%.

For the three smallest companies (40 to 73 accounts), the project total goes from 13% to 7% error and the per-line error from 87% to 42%. The remaining per-line error sits in services with very little spend in the simulation (KMS, VPC, SQS, CloudWatch at $30 to $200 a month), whose coefficients neither a company nor the pool can pin down. The pool matters most for services a company rarely runs and for small estates; on a company's existing mix it costs a little accuracy, shown in `validation.json` (`prior_gain`), and `--prior-strength` weakens it.

## Quick start

```bash
pip install -r requirements.txt

# Try the whole pipeline on synthetic data
python aws_carbon_model.py simulate --out demo --companies 4 --accounts 300
for c in company-01 company-02 company-03 company-04; do
  python aws_carbon_model.py fit --data demo/$c --out demo/model-$c
  python aws_carbon_model.py export --model demo/model-$c/model.json --contributor $c --out demo/contributions/v3.0.1/$c.json
done
python aws_carbon_model.py validate demo/contributions/v3.0.1/*.json
python aws_carbon_model.py combine demo/contributions/v3.0.1/*.json --out demo/prior.json --report demo/report.md
python aws_carbon_model.py fit --data demo/company-04 --out demo/model-04-pooled --prior demo/prior.json --self company-04
python aws_carbon_model.py predict --model demo/model-04-pooled/model.json --project examples/project.csv
```

## With your own data

You need the AWS Organizations management (payer) account. Its credentials need `ce:GetCostAndUsage`, `ce:GetDimensionValues`, `pricing:GetProducts` and `sustainability:GetEstimatedCarbonEmissions`. Nothing else is set up: no export, no table.

```bash
pip install -r requirements.txt
pip install --upgrade boto3        # the Sustainability API needs a 2026 boto3
python aws_carbon_model.py pull --start 2025-11 --end 2026-10
python aws_carbon_model.py fit --data data --out model
python aws_carbon_model.py predict --model model/model.json --project examples/project.csv
```

`pull` values each account's monthly usage, per Region, service and usage type, at the public on-demand price. The log reports the share of spend at list price (at least 95% is needed to export), the largest usage without a public price (all of it in `data/unpriced.csv`), the EC2 and S3 component mix, the share of EC2 instance spend counted in normalized hours with the list price per normalized hour of each component, and the largest "Other" services. Prices are cached in `~/.cache/aws-carbon-intensity-pool/`. Every Cost Explorer request is saved, compressed, in `data/checkpoint/`: if the session ends, for example on CloudShell's 20 to 30 minute inactivity timeout, run the same command again and it resumes. Once complete, rerunning the same command rebuilds `data/spend.csv.gz` from the saved pages, for example after an update of the script; add `--skip-carbon` to keep `carbon.csv` as it is. `--workers` sets how many services are queried in parallel (default 4); `--fresh` starts over; `--no-marketplace` leaves out the Bedrock models billed through AWS Marketplace.

`python aws_carbon_model.py check --data data` compares the saved pull with Cost Explorer's own monthly totals, lists usage billed by other entities such as AWS Marketplace, and with `--accounts 1234 5678` (ids or their last digits) shows those accounts' carbon by bucket next to everything they are billed for, then their EC2 carbon by Region and month next to the instance usage types they ran, with hours, normalized hours and dedicated hosts. `--offline` skips the Cost Explorer requests and shows only the latter, from the saved pull.

CloudShell has 2 GiB of memory and 1 GB of storage in your home folder. The pull, fit and diagnose stay within both for estates of several hundred accounts. If the disk fills, `pip cache purge` frees pip's download cache, and `du -sh ~/.local ~/.cache data/*` shows what else takes space.

To use a FOCUS export instead (Databricks or Athena), add `--source focus --focus-table <table>`, after checking `FOCUS_COLUMNS` at the top of the script against your table.

`fit` prints its acceptance checks: the holdout error against a flat per-Region ratio, an EC2 and S3 calibration check, and the services whose coefficients are too uncertain to rely on. `python aws_carbon_model.py diagnose --data data` compares, in a few minutes and without writing files, six fit options under three weightings: whole services or components, one multiplier set for every bucket or EC2 and S3 multipliers with the Other bucket's own, Xen-era instances apart or not (`--ec2-era`), EC2 instances by component, by launch period or by the family's age at the time of use (`--ec2-split`). Section 1 gives the share of EC2 instance spend on Xen-era families. Normalized hours (`--ec2-unit hours`) stay available in `fit`. EC2 is scored on held-out accounts too. It also gives EC2's error by scope group, each family's coefficient per dollar and per normalized hour, grouped by component, and the accounts EC2 fits worst with their largest EC2 spend. The best option is the one with the lowest held-out Other error; within half a point, the lowest held-out EC2 error. It shows carbon per dollar by bucket, month and Region, the coefficients and multipliers of the best option with the `fit` flags to reproduce it, and, account by account, which spend explains each bucket's carbon. The defaults are the option that did best on the real estate above.

In `predict`, a project line names a service (`AmazonEC2`, split by your own component mix) or a component (`AmazonEC2:compute-r`, `AmazonS3:infrequent`); a Bedrock line takes its Region's coefficient. An EC2 line can instead give `instance` and `monthly_hours` (`eu-west-3,,m7i.xlarge,730` under `region,service,instance,monthly_hours`): the hours are normalized and valued at your list price per normalized hour for that component and Region, as in the fit, so the estimate does not depend on which generation the project picks, unless the model has a coefficient per family. A family or component the model has no hours for takes your own instances' mix.

`--project` also takes an [AWS Pricing Calculator](https://calculator.aws/) CSV export as it is (My estimate → Export → CSV). Each estimate row becomes a project line: its Region name and service name are mapped to the model's codes, at the row's monthly cost. An EC2 row that names an instance type becomes an instance line (type, number of instances × 730 hours × utilization), so its carbon follows hours whatever pricing option the estimate uses; on an on-demand row, what it costs beyond the instances goes to EBS. NAT gateways, priced under VPC in the calculator, count as EC2 as in your bill. Rows priced under a Savings Plan, a reservation or Spot are flagged: their monthly cost is below list price, so their carbon would be underestimated; choose On-Demand for them. The output's `item` column names the estimate row each line comes from. A service with no coefficient of its own takes the long tail's, and the output marks low-confidence lines and gives a 5 to 95% band per line and for the total.

## Contributing coefficients

See [PROTOCOL.md](PROTOCOL.md). In short: fit on 12 months of list-price data, `export`, `validate`, and open a pull request adding `contributions/<AWS carbon model version>/<your-id>.json`. The check reports how much your file moves the pooled values. On merge, `pooled/<version>/prior.json` and `report.md` are rebuilt.

## Commands

| Command | What it does |
| --- | --- |
| `pull` | Carbon from the AWS Sustainability API, and spend at public list price from Cost Explorer and the Price List API (or FOCUS), into `carbon.csv` and `spend.csv.gz` |
| `fit` | Fits both scope groups, cross-validates on held-out accounts, bootstraps intervals; `--prior` uses the pool |
| `diagnose` | Compares fit options on your data quickly, to find why a fit fails |
| `check` | Compares the saved pull with Cost Explorer's totals, lists Marketplace billing, inspects accounts |
| `amortization` | EC2 instance coefficients period by period, Scope 2 apart from Scope 1+3, to test hardware write-off |
| `regions` | Region multipliers against grid intensity and price level, and each Region held out and predicted from its grid |
| `predict` | Monthly kgCO2e for a project CSV (`region, service, monthly_spend_usd`, services as AWS product codes or components; or `region, instance, monthly_hours` for EC2), or for an AWS Pricing Calculator CSV export; `--year` for the family-age brackets, `--physical` to price families moved to Nitro hardware as their successor |
| `export` | Writes the shareable contribution file: coefficients and standard errors only |
| `validate` | Checks contribution files against the protocol and the JSON schema |
| `combine` | Pools contribution files into `prior.json`, with a Markdown report and a comparison mode |
| `simulate` | Synthetic data for one or several companies, with known coefficients |

## Repository layout

```
aws_carbon_model.py               the whole tool, one file
SPEC.md                           model specification
PROTOCOL.md                       contribution rules
schema/contribution.schema.json   contribution file schema
grid/grid_intensity.csv           grid carbon intensity per AWS Region, with sources
contributions/<version>/<id>.json one file per contributor and AWS carbon model version
pooled/<version>/                 prior.json and report.md, rebuilt on every merge
examples/                         a sample project and a synthetic contribution
tests/                            tests on simulated companies and stubbed AWS responses
```

## Licenses

Code: [MIT](LICENSE). Contribution files and pooled data: [CC BY 4.0](LICENSE-DATA.md).
