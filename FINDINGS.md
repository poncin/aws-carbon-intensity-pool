# Findings

> **Assumptions and interpretations, not knowledge of how AWS runs its servers.** Everything here is inferred from the outside: the emissions AWS Sustainability reports per account, Region and month, set against the same accounts' usage valued at public list prices. Nothing comes from AWS, and nothing relies on how AWS actually operates its data centres: which servers and racks host which instances, how full a fleet is, when hardware is written off or moved, or how its allocation is implemented beyond the [published methodology](https://sustainability.aboutamazon.com/aws-customer-carbon-footprint-methodology.pdf). The coefficients measure what AWS reports per list-price dollar, not physical emissions. The explanations offered for them (racks written off after six years, fleets filling up, idle capacity spread over users, moves onto Nitro hardware, Bedrock's emissions spread over its revenue) are hypotheses that fit the figures and the published methodology. AWS has not confirmed them, and other explanations may fit as well. The figures describe one estate under one AWS carbon model version (v3.0.1), and can change when AWS revises its data or its method. AWS's [model 4.0](https://sustainability.aboutamazon.com/aws-customer-carbon-footprint-methodology-2026.pdf), live by early 2027 with history recalculated back to January 2022, changes how EC2, S3, Bedrock and services built on others are allocated, so several readings are expected to change: [the last section on the real estate](#expected-under-carbon-model-40) lists which.

What the model found on one real estate and on simulated companies: accuracy, the coefficients and what they say about how AWS allocates carbon, and the options tried to close the remaining gaps. The [README](README.md) says how to use the tool, [SPEC.md](SPEC.md) how it is built. Figures come from the latest fit (script 0.3.20, November 2025 to October 2026) unless a paragraph says otherwise; a refit moves them.

## On a real estate

One company: several hundred accounts across about 30 Regions, November 2025 to October 2026, AWS carbon model v3.0.1, 99.9% of usage at public list price. The pull reconciles to Cost Explorer's own monthly totals to the dollar. Amounts are left out on purpose.

### Accuracy

As WAPE (weighted absolute percentage error) on each account's 12-month total, with the default options, weight power 0.5 included, which `diagnose` ranks first:

| | Error | Target |
| --- | --- | --- |
| Other bucket, accounts held out of the fit (5 folds) | 22%, against 85% for a flat ratio per Region | 20% better than the ratio: **met**, 74% better |
| S3, fitted months | 11%; 15% on held-out accounts | under 10%: just above |
| EC2, fitted months | 15%; 19% on held-out accounts | under 10%: not yet |

The Other bucket carries 62% of the carbon for 45% of the spend, at 0.09 kg/$ against 0.04 for EC2 and 0.06 for S3. The path to these figures: from 125% held-out error on whole services to 22%, through EC2 and S3 components, Bedrock kept out of the long tail, Marketplace-billed Bedrock models in the pull, per-Region Bedrock, a long-tail threshold of 0.3%, then 0.2%, instead of 1%, and Region multipliers of their own for EC2 and S3. Fitting the Other bucket on account-month totals was tried and dropped. Separate multipliers for Other, first dropped when they were fitted together with EC2's, came back once EC2 and S3 had multipliers of their own, which took held-out EC2 from 27% to 22%.

### What the coefficients say

kgCO2e per list-price dollar, Scope 1 to 3, at a Region multiplier of 1, from the fit above (each fit's `coefficients.csv` has the 5 to 95% bootstrap intervals, per scope group; summed over both, they span about ±10–20% for the main EC2 components). Ranges are given where fits differ. The readings are interpretations, not measurements.

**EC2: carbon follows instance-hours.**

| Component | kg/$ | Reading |
| --- | --- | --- |
| Accelerated (GPU and other accelerators) | 0.10 | the most power per dollar, from few accounts |
| Storage-optimized (i, d, h) | 0.070; i3 0.088 | dense local disks draw power and embody hardware beyond what the price says |
| Compute-optimized (c) | 0.069 | high-clocked CPUs: more power for the price |
| Memory-optimized (r, z) | 0.067 | DRAM-heavy servers |
| High-memory hosts (u-, x2) | 0.055 | priced at a premium, so less carbon per dollar |
| General purpose (m) | 0.049 | |
| Graviton | 0.047 | close to x86 general purpose: lower price and lower power roughly cancel |
| Burstable (t3, t4g) | 0.014 | oversubscribed CPUs: many instances share one server |
| Previous generation moved to Nitro hardware | x1, x1e 0 since their move (with the thinnest moved parts, `AmazonEC2:pg`); m3, m4 0.015; t2 0.007, zero since mid-2025; r3, r4 0.059 | an allocation effect: the hours still draw power |
| EBS volumes, snapshots | 0.012 and 0.007, plus 0.016 and 0.024 in the Other bucket | not EC2's usage unit |
| Data transfer, NAT | about 0, plus 0.014 for transfer and 0.050 for NAT in the Other bucket | |

**S3: carbon follows gigabytes stored.** Per dollar, the cheaper classes look several times dirtier; per gigabyte, they are about the same, as allocation by GB-month implies, until the archive tiers.

| Class | kg/$ | g CO2e per GB-month, at list price |
| --- | --- | --- |
| Standard | 0.057 | 1.3, at about $0.023 per GB-month |
| Infrequent access | 0.170 | 2.1, at about $0.0125 |
| Glacier Instant Retrieval | 0.33 | 1.3, at about $0.004 |
| Glacier Flexible Retrieval | 0.095 | 0.3, at about $0.0036 |
| Glacier Deep Archive | 0.000 | none reported |
| Requests, transfer | 0.000 | no stored bytes, no carbon |

**Other services: infrastructure consumed per dollar of revenue.** Ranges cover the fits compared so far.

| Kind | Services, kg/$ |
| --- | --- |
| Thin layers over compute and storage | DynamoDB 0.46, Athena 0.41, Redshift 0.18–0.25, SageMaker 0.13–0.21, ECS on Fargate 0.12–0.18, EFS 0.12–0.16, OpenSearch 0.08–0.14, VPC (NAT, endpoints, Transit Gateway) 0.08–0.13 |
| Mixed | Lambda about 0.34 (to be confirmed), ElastiCache about 0.10, AppStream about 0.08, FSx 0.06–0.08, RDS 0.035–0.07, Glue, EKS, Backup and Transfer Family about 0.05, DocumentDB about 0.04 |
| Priced for software, security or calls | WAF about 0 (0.004, mostly web ACL and rule fees billed $0 under Shield Advanced), Config 0, ELB 0–0.03; CloudWatch, GuardDuty, KMS and Route 53 trade weight between fits (GuardDuty 0.001–0.028, CloudWatch 0.026–0.055), their sum stable; CloudTrail 0.20 and Certificate Manager 0.43, both low confidence |

**Bedrock: an allocation effect, not physics.**

| | kg/$ |
| --- | --- |
| Amazon Bedrock, billed by AWS, Ireland | 32.6 [29.8–48.3] |
| Amazon Bedrock, billed by AWS, Frankfurt | 1.5 [1.3–1.9] |
| Bedrock models billed through AWS Marketplace, any Region | 0.00 [at most 0.04] |
| Amazon Bedrock, the Regions with too little of its use for their own coefficient, together | 61 [10–68], on a sliver of its spend |

32 kg would take on the order of 100 kWh of electricity at a European grid's intensity, while a dollar of GPU time buys well under one kWh. The figures fit AWS spreading each Region's Bedrock fleet emissions, inference of Marketplace-billed models included, over that Region's AWS-billed Bedrock revenue. For a GenAI project, the Region and the way the models are billed dominate what AWS will report; for a Region without its own coefficient, `predict` gives your Regions' average with a band spanning them, not the small Regions' pooled value; that value, 61 kg/$, says an unseen Region can sit beyond the band. Bedrock was a third of this estate's Other carbon on a fraction of a percent of its spend, and its growth likely explains why Other's carbon per dollar rose from about 0.07 to 0.10–0.17 during 2026 while EC2 and S3 stayed flat. Refit regularly. Fitting on the last 6 months instead of 12 did not help on held-out accounts (EC2 18–21% against 17–21%, S3 slightly worse), with fewer accounts behind each coefficient, so 12 months stays the default (`--months 6` to compare).

**Regions: the grid, mostly.** Scope 2 multipliers, spend-weighted mean 1, from an earlier fit with one multiplier set for every bucket, which covers more Regions; the default, fitted on EC2 and S3 alone, keeps the same order (Paris 0.38, São Paulo 0.18, London 0.79, N. Virginia 0.89, Frankfurt 0.99, Ireland 1.06, Ohio 1.10, Sydney 1.8, Singapore 1.9):

| Low-carbon grids | Middle | Fossil-heavy grids |
| --- | --- | --- |
| Canada 0.01, Stockholm 0.02, São Paulo 0.15, Oregon 0.32, Paris 0.43 | N. Virginia 0.66, London 0.99, Frankfurt 0.99, Ireland 1.03, Ohio 1.34 | Singapore 1.5, Sydney 1.9, Mumbai 2.9, Cape Town 3.4 |

Hydro (Canada, Sweden, Brazil, the US Northwest) and nuclear (France) come lowest, coal-heavy grids highest. Scope 1 + 3 multipliers sit near 1 in the European Regions (Ireland 1.03, Paris 1.00, London 1.02, Frankfurt 0.89), as embodied carbon should, and spread wider elsewhere (São Paulo 0.34, Sydney 0.58, Ohio 0.85, Singapore 1.25). Three exceptions: N. Virginia is low on both scopes, which its grid does not explain; Bahrain came out near 19: its data centres were damaged in March and April 2026 and the Region went out of service, so its fixed emissions presumably fell on the little usage left, and it is now left out of the fit; and Regions running only landing-zone services (Config, GuardDuty, CloudTrail) had unreliable multipliers; they now lean on the grid prior.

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

Normalized hours did not help, so the gap is not price per hour differing between families of a component. 98% of instance spend has normalized hours, and list price per normalized hour runs from $0.011 (HPC, the whole host), $0.022 (burstable) and $0.025 (compute-optimized, Graviton) to $0.028 (general purpose), $0.037 (memory-optimized), $0.045 (storage-optimized) and $0.068 (high-memory hosts). Families fit far better in-sample but not on held-out accounts: with 35 family coefficients, part of the gain was the fit learning individual accounts (m6i came out at 0.3 g per normalized hour against 1.7 to 1.8 for m5 and m7i). What did help was fitting the Region multipliers on EC2 and S3 alone: when they also had to fit the Other bucket, which carries twice EC2's carbon, they bent away from EC2. Then the previous-generation families. Three accounts with the same high-memory spend carried carbon in a ratio of about 1 to 1.6 to 4; `check --offline --accounts` showed why. The two low ones run X1e and X1, launched in 2017 and 2016 on Xen-era hardware; the high one runs X2idn, launched in 2021 on Nitro, for the same hours, and X2idn accounts agree with each other (1.5 times the hours, 1.4 times the carbon). One X1e account's carbon also fell nine-fold within the year at constant hours, in both scopes, which no write-off explains and a move onto other hosts would. Fitted apart, previous-generation families carry far less than their Nitro counterparts (see the EC2 table above), I3, still on its own hardware, and R3 and R4 excepted. Held-out EC2 error went from 22% to 18%, the Other bucket unchanged; S3 moved from 9% to 10% through the shared multipliers. Dating the moves to Nitro hardware leaves these 12-month scores unchanged to the percent: every move predates the window except x1 and x1e's, which falls within it, and their accounts' totals fit as well either way. Over 36 months, dating separates the regimes.

HPC instances are priced per host. Until 0.3.19 they sat in general purpose, counted by their nominal size. They made up most of one Region's general-purpose normalized hours at well under half their price per normalized hour, which put that Region's general-purpose price per normalized hour 40% below the all-Region average and undervalued `predict`'s instance lines there by about 40%. They now have a component of their own, and thin HPC usage joins `:other-instances`, never general purpose: that Region's general-purpose price came back within 3% of the all-Region average, and no acceptance score moved by more than half a point (held-out EC2 19.1% against 18.7%, S3 14.7% against 14.4%). The AWS Price List confirms the pricing: hpc7a's 24xlarge, 48xlarge and 96xlarge cost the same.

Over 36 months (`amortization`, November 2023 to October 2026, half-year by half-year, several hundred accounts with EC2 or S3), hardware follows a life cycle. Scope 1+3 per dollar falls first and furthest on families launched 2014–2019 (m5 to 0.40 of its first value against 0.71 for Scope 2, c5 to 0.04 against 0.51, t3 and z1d to zero from 2025H2), as racks written off after six years would, while families from 2020–22 stay flat in both scopes (r6i 0.83 and 0.87, c6i 1.02 and 1.08), and so does i3, whose racks AWS kept deploying until 2022. Families launched in 2023 start two to three times higher and fall by 60–70% within two years (m7i 0.098 to 0.037 kg/$, r7i 0.078 to 0.032, m7g 0.136 to 0.039) as their fleets fill, as if a rack type's idle capacity landed on its users once its first 12 months are over. Every family's Scope 2 also dips in 2025 and recovers in 2026, from yearly emission factors or 2025's restatement from utility invoices.

Scope 2 falls on old fleets too, which write-off does not explain; AWS's moves onto Nitro hardware may explain part of it. t2 carries 0.036–0.038 kg/$ in Scope 2 until mid-2024, 0.022 in 2024H2 as its hosts move, 0.014 in 2025H1 and nothing from 2025H2, in both scopes; x1 and x1e, in no announced wave, carry nothing from 2026. Once moved, these hours seem charged neither their original racks, retired and written off, nor their new hosts, whose emissions then fall on the families native to them. m4 keeps 0.050–0.056 through 2024, then reports nothing in Scope 1+3 and a quarter of that in Scope 2; r3 and r4 carry 0.10–0.12 both before and after their wave, two to three times Nitro memory-optimized families (few accounts, a small share of spend). i3, in no wave, keeps 0.035–0.046 throughout. AWS's figures thus seem to follow when, and whether, each host moved, which the waves only approximate, and they favour old hardware, written off or moved: moving from m5 to m7i can raise reported carbon at first, and t2 reports less than t3 for the same work.

Nitro families fall too: over the 36 months, Scope 1+3 per dollar drops to 0.59 of its first value for general purpose, 0.54 for compute-optimized, 0.44 for Graviton and to zero for burstable (t3, which never moved; Scope 2 to 0.27), against 0.97 for memory-optimized. Age at the time of use does not explain it: split by the family's age when the hours run, brackets fall as much (to 0.43–0.56 within ages 2–5), and over the last 12 months older brackets carry as much as younger ones (m5 in its 9th year 0.049 kg/$ against 0.045 for families aged 2–5; memory-optimized aged 6–8 0.078 against 0.060; compute-optimized 0.065–0.066 at every age). The decline is a change over time across the fleet (fleet growth, grid factors, allocation), mostly a 2025 dip with a partial recovery in 2026 in Scope 2, not a write-off by family age. On held-out accounts the age split does no better than the default (EC2 18–22% against 17–21%), so it stays an option. Its first run had raised held-out Other error to 27%, though the split touches EC2 features only: a thin high-memory part had joined `AmazonEC2:other`, whose Other-bucket copy brought instance spend into the Other fit. Kept apart since 0.3.3, Other is back at 22%, and the launch-period split gained two points on held-out EC2 (18–22%). Periods with fewer than 10 accounts or under 0.2% of the period's EC2 spend for a feature had produced swings of up to 28-fold; `amortization` now leaves them blank.

Network-optimized variants do not explain the gap either. Compared with what its own instance mix predicts in Ireland (component intensities from the 140 accounts without network-optimized hours), the one workload EC2 fits worst, run in two accounts mostly on Spot r5dn and r6idn (memory-optimized, local disks, 100 Gbps networking), carries three times as much, and so does an account running m5zn. But m5n and c5n users fit like every other account, r5dn's other heavy users go both ways (1.6 and 0.8 times their prediction), and accounts without any of these variants already spread from 0.65 to 1.46 times theirs (10th to 90th percentile). Three workloads cannot tell a variant from a workload, and a part of its own would need 10 accounts, so the variants stay in their components. Most of the EC2 gap is spread across accounts, beyond what spend shows.

Pooled coefficients from other companies would mostly help the services and Regions this estate rarely uses.

### Pricing Calculator workload estimates

On the reference account, `predict --test-estimate` passed its four checks: every line came back in Paris (`eu-west-3`), quantities read back as sent, so per month, every line was valid, and EC2, EBS and S3 cost their Price List value at before-discount rates. RDS for PostgreSQL came back at 106% of its Price List value and the Application Load Balancer at 180%, above the Price List's lowest load balancer price; `predict` values the first at the Price List and the second at the estimate's cost.

### Expected under carbon model 4.0

Readings of the [model 4.0 methodology](https://sustainability.aboutamazon.com/aws-customer-carbon-footprint-methodology-2026.pdf) (section 4), to check against the first fit under it:

- **Bedrock:** its carbon comes from the EC2 capacity it uses, split across models and token usage types by price. The methodology's example is a model this estate buys through AWS Marketplace, so Marketplace-billed models should carry carbon and Ireland's 32.6 kg/$ should fall. Bedrock is also reported on its own, so it will be measured rather than inferred, as will RDS and SageMaker.
- **S3:** classes on the same hardware share its carbon by price-weighted usage, so Infrequent Access per dollar should come close to Standard; the Glacier classes, on hardware of their own, may not.
- **Families moved onto Nitro hardware:** a family's carbon is pooled over every server that hosts it, so t2, x1 and x1e should carry their hosts' carbon instead of nearly nothing.
- **Less common variants:** a family's idle capacity is spread over its running instances, the r5dn pattern stated as a rule, so a coefficient per family may now beat the components.
- **CPU utilization:** part of an instance's carbon scales with the account's CPU use, which spend does not show, so some spread between EC2 accounts will remain.
- **Services built on others:** a coefficient becomes the platform resources a service consumes per dollar. Within a service, carbon still follows price-weighted usage, so the model's form holds.
- **Thinly used Regions:** the ramp-up of new Regions and services is shared by all users of a usage type, so fewer extreme multipliers.
- **Unchanged:** a rack's hardware carbon still stops after its planned life, so old racks still carry less Scope 3.

## On synthetic data

Ten simulated companies, 40 to 600 accounts each, 12 months, with different Region and service mixes and a 10% company-specific spread per service, fitted with weight power 1, the default before 0.3.16. Each company is fitted on its own data, then with the pool of the nine others. The project spends $1,000 a month on every pooled service in the company's main Region:

| Mean over the ten companies | Own data only | With the pool |
| --- | --- | --- |
| Project total, error | 10% | 4% |
| Per service line, services the company never used | 51% | 12% |
| Per service line, all services | 52% | 32% |
| Holdout error on the company's own Other bucket | 1.9% | 2.7% |

On a separate simulated estate where AWS allocates EC2 by normalized hours, two families of the same component cost $0.024 and $0.048 per hour, and accounts mix them freely, EC2 instances fitted on dollars miss account totals by 15%; fitted on normalized hours, by 0.7%, the noise level. Where carbon per hour differs between the families instead (half as much on the dearer one), both units miss, by 31% and 15%, and a coefficient per family gets 0.7%.

For the three smallest companies (40 to 73 accounts), the project total goes from 13% to 7% error and the per-line error from 87% to 42%. The remaining per-line error sits in services with very little spend in the simulation (KMS, VPC, SQS, CloudWatch at $30 to $200 a month), whose coefficients neither a company nor the pool can pin down. The pool matters most for services a company rarely runs and for small estates; on a company's existing mix it costs a little accuracy, shown in `validation.json` (`prior_gain`), and `--prior-strength` weakens it.
