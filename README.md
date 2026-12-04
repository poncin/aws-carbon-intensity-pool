# AWS carbon intensity pool

Predict the carbon footprint of a new AWS project from its forecast spend per service and Region, and improve the estimates by pooling coefficients across companies. No company shares its spend.

AWS Sustainability reports emissions per account, Region and month, but breaks out only EC2, S3 and CloudFront; every other service is reported as "Other". This tool learns, from a company's own estate, an emission intensity per service (kgCO2e per dollar of public list price) and a multiplier per Region. Companies then share those coefficients, never their spend, to fill each other's gaps on services they rarely use.

- [SPEC.md](SPEC.md): the specification: data sources, preparation rules, estimation, acceptance criteria, limitations.
- [FINDINGS.md](FINDINGS.md): what the model found on a real estate and on simulated companies: accuracy, coefficients and what they say, options tried. The readings are interpretations from outside AWS, not knowledge of how it runs its servers.
- [PROTOCOL.md](PROTOCOL.md): how to contribute coefficients.

> Not affiliated with or endorsed by Amazon Web Services. The model reproduces AWS's own allocation method from the outside: use it to estimate what AWS Sustainability will report for a project, not for official GHG reporting.

## How it works

AWS gives location-based emissions in Scope 1 (fuel and refrigerants on site), Scope 2 (electricity drawn, at the local grid's average intensity) and Scope 3 (embodied emissions of hardware and buildings, and upstream energy). It allocates each cluster's emissions to racks by planned power draw, racks to services by their usage unit (normalized instance-hours for EC2, gigabytes stored for S3), and services to accounts by usage, or by undiscounted revenue for services built on others such as RDS or Bedrock ([methodology](https://sustainability.aboutamazon.com/aws-customer-carbon-footprint-methodology.pdf), section 4; summarized in [SPEC.md](SPEC.md#how-aws-allocates-carbon)). That is AWS's model 3.0; [model 4.0](https://sustainability.aboutamazon.com/aws-customer-carbon-footprint-methodology-2026.pdf), live by early 2027, allocates more finely (see [When AWS changes its carbon model](#when-aws-changes-its-carbon-model)). So, for each account, Region, month and carbon bucket (EC2, S3, CloudFront, Other):

```
emissions = alpha[Region] × Σ beta[service] × list-price spend[service]
```

- **beta** is a service's intensity in kgCO2e per list-price dollar. **alpha** is the Region multiplier: grid, data-centre efficiency and price level, with a spend-weighted mean of 1. It is fitted on the EC2 and S3 rows, which AWS reports where they run; the Other bucket gets multipliers of its own (`eu-west-1@Other`).
- **Two scope groups**, Scope 2 and Scope 1 + 3, are fitted separately, since electricity follows the grid and hardware does not: alternating non-negative least squares with a light ridge penalty, and a bootstrap over accounts for the uncertainty.
- **Public list prices only.** Cost Explorer's usage quantities are valued at public on-demand prices from the AWS Price List API, so discounts, Reserved Instances, Savings Plans and private pricing neither distort the coefficients nor leak through them. Spot counts at on-demand price; licenses and engine premiums are priced out, since they carry no carbon; AWS WAF under Shield Advanced, billed $0, takes its standard price.
- **EC2 and S3 are split by usage component.** EC2: `AmazonEC2:compute` (general purpose), `:compute-graviton`, `:compute-burst`, `:compute-c`, `:compute-r` (memory-optimized), `:compute-storage`, `:compute-hpc`, `:accelerated`, `:highmem` (u-, x), `:ebs`, `:snapshot`, `:nat`, `:transfer`, `:other`. S3: `AmazonS3:storage`, `:express`, `:infrequent`, `:instant-archive`, `:archive`, `:deep-archive`, `:requests`, `:transfer`, `:other`. EC2's volumes, snapshots, NAT and transfer also get a coefficient in the Other bucket (`AmazonEC2:ebs@Other`), since AWS may report them there. Previous-generation EC2 families, those not on AWS's [list of instances built on the Nitro System](https://docs.aws.amazon.com/ec2/latest/instancetypes/ec2-nitro-instances.html), are fitted apart, dated by AWS's moves of them onto Nitro hardware.
- **Bedrock gets a coefficient per Region** (`AmazonBedrock/eu-west-1`), with no multiplier on top, and Bedrock models billed through AWS Marketplace are pulled too (`BedrockMarketplace`). **Small services share a `LONG_TAIL` coefficient.**
- **Regions with little usage lean on their grid.** Each multiplier is pulled towards a target from its grid's carbon intensity ([`grid/grid_intensity.csv`](grid/)) and the Region's price level, as far as its own data is thin; `predict` uses the target, with a band, for a Region you never used. Nonfunctional Regions are left out: Bahrain (me-south-1), out of service since spring 2026, by default.
- **Pooling.** Each company exports its coefficients on the log scale with standard errors. `combine` fits a random-effects model that aligns each company's scale and overall level and estimates how much services differ between companies. Each company then refits with the pooled values as a prior, leaving its own contribution out.

## Accuracy

On one real estate (several hundred accounts across about 30 Regions, 12 months), as the weighted absolute percentage error on each account's 12-month total:

| | Error | Target |
| --- | --- | --- |
| Other bucket, on accounts held out of the fit | 22%, against 85% for a flat ratio per Region | 20% better than the ratio: **met** |
| S3 | 11%; 15% on held-out accounts | under 10%: just above |
| EC2 | 15%; 19% on held-out accounts | under 10%: not yet |

On ten simulated companies, the pool cut a project's error from 10% to 4%, most of all on services a company never used. `fit` prints the same checks for your own data. Coefficients, readings and what was tried are in [FINDINGS.md](FINDINGS.md).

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
python aws_carbon_model.py diagnose --data data          # which options and weighting fit your data
python aws_carbon_model.py fit --data data --out model
python aws_carbon_model.py predict --model model/model.json --project examples/project.csv
```

CloudShell has 2 GiB of memory and 1 GB of storage in your home folder; the pull, fit and diagnose stay within both for estates of several hundred accounts. If the disk fills, `pip cache purge` frees pip's download cache, and `du -sh ~/.local ~/.cache data/*` shows what else takes space.

### Pull

`pull` writes `data/carbon.csv`, `data/spend.csv.gz`, and each Region's price level from the Price List in `data/region_prices.csv`. It values each account's monthly usage, per Region, service and usage type, at the public on-demand price: instance and node hours at the Price List's lowest price (licenses and engine premiums out), other usage at Cost Explorer's public on-demand cost (`PublicOnDemandCost`) where it gives one, else the Price List, and the billed cost only where neither has a price. Its log reports:

- the share of spend at list price (at least 95% is needed to export) and the largest usage without a public price, all of it in `data/unpriced.csv`;
- how much of the usage to value at Cost Explorer's public on-demand cost found one, overall and by month, with a warning for any month or service where it is missing;
- the licenses billed as usage of their own that were left out, and the Price List valuation against AWS's cost with its largest gaps, per usage type in `data/pricing_check.csv` (licenses, engine premiums, Spot and Shield-protected WAF show as gaps on purpose);
- the EC2 and S3 component mix, the share of EC2 instance spend in normalized hours with each component's list price per normalized hour, and the largest Other services.

Every Cost Explorer request is saved, compressed, in `data/checkpoint/`. If the session ends, for example on CloudShell's 20 to 30 minute inactivity timeout, run the same command again and it resumes; once complete, the same command rebuilds `data/spend.csv.gz` from the saved pages, for example after an update of the script.

| Option | Effect |
| --- | --- |
| `--skip-carbon` | refresh spend only, keeping `carbon.csv` |
| `--fresh` | start over, discarding saved pages (needed for a pull saved before 0.3.8) |
| `--workers` | services queried in parallel (default 4) |
| `--no-marketplace` | leave out the Bedrock models billed through AWS Marketplace |
| `--waf requests` | value AWS WAF on its requests rather than at list price, as the feature `awswaf:requests` (see SPEC.md, data preparation rules) |
| `--checkpoint` | build from pages saved in another folder, so a variant of a pull needs no new queries: `pull --start 2025-11 --end 2026-10 --skip-carbon --waf requests --out data_waf --checkpoint data/checkpoint`, then copy `data/carbon.csv` into `data_waf` |
| `--profile`, `--price-cache` | AWS profile of the management account; where prices are cached (`~/.cache/aws-carbon-intensity-pool/`) |

`python aws_carbon_model.py check --data data` compares the saved pull with Cost Explorer's own monthly totals and lists usage billed by other entities such as AWS Marketplace. With `--accounts 1234 5678` (ids or their last digits) it shows those accounts' carbon by bucket next to everything they are billed for, then their EC2 carbon by Region and month next to the instance usage types they ran, with hours, normalized hours and dedicated hosts; `--offline` skips the Cost Explorer requests and shows only the latter.

**FOCUS instead of Cost Explorer (experimental).** `pull --source focus --focus-table <table>` with `--engine athena` (`--athena-database`, `--athena-workgroup`, `--athena-output`) or `databricks` reads usage from an AWS Data Exports FOCUS table instead; `--focus-where` adds a SQL condition. It values usage through the same code as the Cost Explorer source, with `ListCost` in the role of the public on-demand cost, and logs the same figures. It has been tested on synthetic tables only. It needs AWS's usage types: FOCUS 1.0 with AWS columns has `x_UsageType`, AWS documents no such column in its FOCUS 1.2 export, and without one EC2 and S3 cannot be split by component, so such a pull fits whole services only and does not pool (`--focus-usage-type` names another column). Check `FOCUS_COLUMNS` at the top of the script against your table, then run `check --data data`, which compares a FOCUS pull's billed cost with Cost Explorer's by month and service. Say in a contribution's pull request that it came from FOCUS.

### When AWS changes its carbon model

AWS recalculates the whole history under each new version of its methodology and stops serving the old one.

- **Keep the old figures.** The tool reads only the API, so your saved `carbon.csv` is the only copy of the old version: keep it, and download a copy out of CloudShell, which deletes a home folder left unused for 120 days. AWS's own route to keep every version is a carbon emissions export to S3 (Data Exports), created before the new version is released.
- **Pull the new version into a new folder**, reusing the saved spend pages: `pull --start 2025-11 --end 2026-10 --out data_v4 --checkpoint data/checkpoint`.
- **Versions never mix.** `fit` uses the newest version in `carbon.csv` and warns if it holds several (`--model-version` picks one); models, contributions and the pool are kept apart by version.
- **Model 4.0**, live by early 2027 with history recalculated back to January 2022, reports RDS, SageMaker and Bedrock on their own and changes how EC2, S3 and services built on others are allocated ([methodology](https://sustainability.aboutamazon.com/aws-customer-carbon-footprint-methodology-2026.pdf), section 4). Until the script's buckets follow it, `pull` warns and counts those services in Other.

### Fit

`fit` writes `model/model.json` with `coefficients.csv` (5 to 95% bootstrap intervals), `regions.csv`, `intensity.csv` and `validation.json`, and prints its acceptance checks: the error on held-out accounts against a flat per-Region ratio, the EC2 and S3 calibration, and the services whose coefficients are too uncertain to rely on.

`diagnose` compares, in a few minutes and without writing files, seven fit options under three weightings (`--weight-power` 0.5, the default, 1 and 0): whole services or components; one multiplier set for every bucket, or EC2 and S3 multipliers with the Other bucket's own; previous-generation instances apart or not, their moves to Nitro hardware dated or not; EC2 instances by component, by launch period or by family age. The best option has the lowest held-out Other error; within half a point, the lowest held-out EC2 error; tied on both, the defaults. It prints that option's coefficients and multipliers with the `fit` flags to reproduce it, carbon per dollar by bucket, month and Region, the accounts EC2 and Other fit worst, and which spend explains each bucket's carbon, account by account. A contribution keeps the default options ([PROTOCOL.md](PROTOCOL.md)), which are those that did best on the real estate.

| Option (`fit`, `diagnose`, `regions`, `amortization`) | Effect |
| --- | --- |
| `--weight-power` | row weighting: 0.5 by default, 1 or 0 |
| `--months` | the last N months (12 by default; 0 for all) |
| `--ec2-unit hours` | EC2 instances in normalized hours (an xlarge hour counts 8), each valued at the average list price per normalized hour of its Region and component |
| `--ec2-split family` | a coefficient per family with 0.2% of EC2 spend and 10 accounts (`AmazonEC2:r6i`), pulled towards its component's average by `--family-spread` (0.5; 0 fits families freely) |
| `--ec2-split launch`, `age` | each component split by its families' launch period (up to 2016, 2017–19, 2020–22, from 2023) or by the family's age when the hours run (0–1, 2–5, 6–8, 9 and more years) |
| `--no-ec2-era` | previous-generation families together with Nitro ones |
| `--moved`, `--no-ec2-migration` | dates of moves to Nitro hardware beyond AWS's announced waves; the default, `x1=2025,x1e=2025`, is replaced, so repeat it (`--moved r4=2026,x1=2025,x1e=2025`); a year of 0 removes a family and `none` keeps the announced waves only. `--no-ec2-migration` ignores every date |
| `--shared-alpha --alpha-buckets all` | one multiplier set for every bucket |
| `--no-grid-prior` | Region multipliers without the grid prior |
| `--exclude-regions` | nonfunctional Regions left out (me-south-1 by default); `predict` refuses them |
| `--coverage`, `--min-accounts` | long-tail thresholds: under 0.2% of Other spend or in fewer than 10 accounts |
| `--min-spend` | noise floor per account-Region-month-bucket row ($10); compare valuation options with 0 |
| `--prior`, `--self`, `--prior-strength` | fit with the pool, leaving your own contribution out; how strongly the pool pulls |

Two more analyses use the same data. `regions` shows the fitted multipliers next to the grid-based targets and holds each Region out in turn (`--top`, 15 by default), predicting its carbon as a Region you never used. `amortization` fits EC2 instance coefficients period by period (`--period`, 6 months by default), Scope 2 apart from Scope 1 + 3, on the EC2 and S3 buckets only so that 36 months fit in CloudShell, to test whether old hardware carries less once its racks are written off. Each component's Nitro, previous-generation and moved rows show together, with the 5 to 95% interval of the last-to-first ratio; periods with fewer than 10 accounts or under 0.2% of the period's EC2 spend for a feature are left blank, and `--ec2-split family` runs it family by family. Cost Explorer keeps 14 months unless multi-year data is enabled (Cost Management preferences, up to 38 months, within 48 hours); then `pull --start 2023-11 --end 2026-10 --out data36` and `amortization --data data36`.

### Predict

`predict --project` takes a CSV of project lines:

- **Spend lines**, `region, service, monthly_spend_usd`. The service is an AWS product code (`AmazonEC2`, split by your own component mix) or a component (`AmazonEC2:compute-r`, `AmazonS3:infrequent`); a Bedrock line takes its Region's coefficient, and a service with no coefficient of its own takes the long tail's.
- **EC2 instance lines**, `region, service, instance, monthly_hours` (`eu-west-3,,m7i.xlarge,730`). The hours are normalized and valued at your list price per normalized hour for that component and Region, as in the fit, so within a component the generation a project picks matters only through the parts the model separates. A family the model has no hours for takes your instances' mix; an HPC size counts as the whole host it runs on (an hpc7a.12xlarge as a 96xlarge), as AWS prices it.
- **Give spend without licenses.** Coefficients are per license-free dollar: give EC2 as instance lines, RDS at an open-source engine's price, ElastiCache and MemoryDB at Valkey's, and AWS WAF at its standard price even behind Shield Advanced, where it is billed $0. With a model whose pull used `--waf requests`, give WAF as `awswaf:requests`: requests a month × $0.60 per million, plus premium requests (Bot Control, Fraud Control) × $5 per million.
- **Previous-generation instances** are compared with their current successor for the same hours (t2 with t3, m4 with m5, r4 with r5, x1 with x2idn, i3 with i4i). Where the model carries one at under half its successor's carbon, as for t2 after its move, `predict` warns, and `--physical` prices the line as the successor; r4, which kept its carbon after its move, gets no warning. `--year` places instances in that year's brackets for a model fitted with `--ec2-split age`.
- **Network-optimized variants** (r5dn, r6idn, m5zn) take their component's coefficient, though two of the few workloads running mostly them carried about three times as much ([FINDINGS.md](FINDINGS.md#what-is-left)): an estimate for them may run low.

The output gives each line's Scope 2 and Scope 1 + 3 kgCO2e, where its coefficient comes from, a low-confidence flag, and a 5 to 95% band per line and for the total; `--out` writes it to CSV.

**From an AWS Pricing Calculator export.** `--project` also takes an [AWS Pricing Calculator](https://calculator.aws/) CSV export as it is (My estimate → Export → CSV). Each row becomes a project line, its Region and service names mapped to the model's codes, at the row's monthly cost. An EC2 row that names an instance type becomes an instance line (instances × 730 hours × utilization), so its carbon follows hours whatever pricing option the estimate uses; on an on-demand row, what it costs beyond the instances goes to EBS. NAT gateways, priced under VPC in the calculator, count as EC2 as in your bill. Rows priced under a Savings Plan, a reservation or Spot are flagged, since their cost is below list price; choose On-Demand for them. The `item` column names the estimate row each line comes from.

**From a Pricing Calculator workload estimate, by API.** `--estimate` reads a saved estimate from the Pricing Calculator in the Billing and Cost Management console, and is the closer of the two: where an export gives each row's cost at whatever pricing option it used, the API gives its usage lines (service code, usage type, Region, monthly quantity), which `predict` values exactly as `pull` values your usage, WAF on the model's `--waf` basis. Lines are summed by the estimate's groups, which the `item` column names; `estimate_usd` gives the calculator's own cost of each line, next to `monthly_spend_usd`, the spend as the model values it.

```bash
python aws_carbon_model.py predict --model model/model.json --list-estimates            # ids of the account's workload estimates
python aws_carbon_model.py predict --model model/model.json --estimate <id> --out project_co2.csv
python aws_carbon_model.py predict --model model/model.json --test-estimate                # a first check of the API
```

- **Access.** Workload estimates belong to the account that saved them, member accounts included: run `predict` with that account's credentials (`--profile`), which need `bcm-pricing-calculator:GetWorkloadEstimate`, `ListWorkloadEstimateUsage`, `ListWorkloadEstimates` and `pricing:GetProducts`. Cost Explorer must be enabled for the Pricing Calculator to work. Workload estimates cost nothing; bill estimates, which model a whole consolidated bill, are not read.
- **From the public calculator.** Save the estimate there with a shareable link, then in the console open Pricing Calculator → Workload estimates → Create, and Add → Previously saved estimates with that link; Savings Plans and reservations are not imported, which suits the model. Choose before-discount rates, so usage the Price List cannot price takes AWS's public cost rather than your discounted one.
- **Checking.** `--test-estimate` creates a small workload estimate of known usage in Paris (an m7i.xlarge Linux instance and an Application Load Balancer all month, 100 GB of gp3, 1,000 GB in S3 Standard, a db.r6g.large PostgreSQL instance), reads it back, prints what came back with four checks (location, monthly quantities, status, cost against the Price List), deletes it (`--keep-test-estimate` keeps it) and predicts it: `predict` reads quantities as monthly (730 hours a month, as the calculator does) and a location as a Region code or name, else the usage type's prefix, and the test checks both on your account. It also needs `bcm-pricing-calculator:CreateWorkloadEstimate`, `BatchCreateWorkloadEstimateUsage` and `DeleteWorkloadEstimate`. For a real estimate, `--estimate-lines lines.csv` writes the same view of its usage lines, and the log compares the estimate's cost with the Price List value of its usage, service by service: near 100% at before-discount rates for usage without a license, above it for licenses, engine premiums and load balancers.

### For agents: the MCP server (experimental)

**Experimental, and mainly scaffolding:** not yet run against AWS or with Ops Agent, and its tools will change. [mcp_server/](mcp_server/README.md) serves `predict` as read-only MCP tools, for AWS Ops Agent and other MCP clients: a project's estimate, the change between two versions of it, the same project in other Regions, and coefficient lookups. It works from the runtime model (`runtime-model`), which holds each feature's share of its bucket instead of spend, so the estimates are identical and no spend leaves your machine. A proof of concept deploys it on Amazon Bedrock AgentCore from CloudShell.

## Contributing coefficients

See [PROTOCOL.md](PROTOCOL.md). In short: fit on 12 months of list-price data, `export`, `validate`, and open a pull request adding `contributions/<AWS carbon model version>/<your-id>.json`. The check reports how much your file moves the pooled values. On merge, `pooled/<version>/prior.json` and `report.md` are rebuilt.

## Commands

| Command | What it does |
| --- | --- |
| `pull` | Carbon from the AWS Sustainability API, and spend at public list price from Cost Explorer and the Price List API (or, experimental, a FOCUS table), into `carbon.csv` and `spend.csv.gz` |
| `fit` | Fits both scope groups, cross-validates on held-out accounts, bootstraps intervals; `--prior` uses the pool |
| `diagnose` | Compares fit options on your data quickly, to find why a fit fails |
| `check` | Compares the saved pull, from Cost Explorer or FOCUS, with Cost Explorer's totals, lists Marketplace billing, inspects accounts |
| `amortization` | EC2 instance coefficients period by period, Scope 2 apart from Scope 1+3, to test hardware write-off |
| `regions` | Region multipliers against grid intensity and price level, and each Region held out and predicted from its grid |
| `predict` | Monthly kgCO2e for a project CSV, an AWS Pricing Calculator CSV export, or a Pricing Calculator workload estimate read by API |
| `runtime-model` | Writes the model without spend (shares within each bucket, account bands) for the MCP server and pipelines |
| `export` | Writes the shareable contribution file: coefficients and standard errors only |
| `validate` | Checks contribution files against the protocol and the JSON schema |
| `combine` | Pools contribution files into `prior.json`, with a Markdown report and a comparison mode |
| `simulate` | Synthetic data for one or several companies, with known coefficients |

## Repository layout

```
aws_carbon_model.py               the whole tool, one file
SPEC.md                           model specification
FINDINGS.md                       results on a real estate and on synthetic data
PROTOCOL.md                       contribution rules
schema/contribution.schema.json   contribution file schema
grid/grid_intensity.csv           grid carbon intensity per AWS Region, with sources
contributions/<version>/<id>.json one file per contributor and AWS carbon model version
pooled/<version>/                 prior.json and report.md, rebuilt on every merge
examples/                         a sample project and a synthetic contribution
mcp_server/                       experimental: MCP server scaffolding for agents, AgentCore deployment, Ops Agent skill
tests/                            tests on simulated companies and stubbed AWS responses
```

## Licenses

Code: [MIT](LICENSE). Contribution files and pooled data: [CC BY 4.0](LICENSE-DATA.md).
