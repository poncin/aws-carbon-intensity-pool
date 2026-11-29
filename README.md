# AWS carbon intensity pool

Predict the carbon footprint of a new AWS project from its forecast spend per service and Region, and improve the estimates by pooling coefficients across companies. No company shares its spend.

AWS Sustainability reports emissions per account, Region and month, but breaks out only EC2, S3 and CloudFront; every other service is reported as "Other". This project learns, from a company's own estate, an emission intensity per service (kgCO2e per dollar of public list price) and a multiplier per Region. Companies then share those coefficients, never their spend, to fill each other's gaps on services they rarely use.

> Not affiliated with or endorsed by Amazon Web Services. The model reproduces AWS's own allocation method from the outside: use it to estimate what AWS Sustainability will report for a project, not for official GHG reporting.

## How it works

For each account, Region, month and carbon bucket (EC2, S3, CloudFront, Other):

```
emissions = alpha[Region] × Σ beta[service] × list-price spend[service]
```

- **beta** is a service's intensity in kgCO2e per list-price USD; **alpha** is the Region multiplier (grid intensity, data-centre efficiency).
- Two scope groups are fitted separately: Scope 2 location-based, and Scope 1 + Scope 3 location-based. Hardware and buildings do not follow the local grid the way electricity does.
- Fitting uses alternating non-negative least squares over all accounts, a light ridge penalty and a bootstrap over accounts for uncertainty. EC2 and S3, reported directly, anchor the Region multipliers.
- **EC2 and S3 are split by usage component.** AWS allocates EC2 carbon by normalized instance-hours and S3 carbon by GB-month stored, so a dollar of EBS, data transfer or S3 requests carries very different carbon from a dollar of instances or stored data. EC2 becomes `AmazonEC2:compute` and, by instance family, `:compute-graviton`, `:compute-burst`, `:compute-c`, `:compute-r`, `:compute-storage`, plus `:accelerated`, `:highmem`, `:ebs`, `:snapshot`, `:nat`, `:transfer` and `:other`. S3 becomes `AmazonS3:storage`, `:express`, `:infrequent`, `:instant-archive`, `:archive`, `:deep-archive`, `:requests`, `:transfer` and `:other`. A component under 0.3% of its service's spend (`--coverage`) joins `:compute` (instance families) or `:other`; an Other service under 0.3% of Other spend joins `LONG_TAIL`, which on real data cut the held-out error from 28% to 22% compared with 1%.
- **The Other bucket has Region multipliers of its own** (`eu-west-1@Other`...). Its carbon per dollar varies by Region differently from EC2's and S3's: London runs low for EC2 and high for Other, for one. EC2 and S3 share one multiplier per Region, fitted on their rows; `--shared-alpha` uses one multiplier for every bucket, fitted on EC2 and S3 rows where they hold at least 10% of a Region's spend (`--alpha-buckets all`: on every row).
- **Bedrock gets a coefficient per Region** (`AmazonBedrock/eu-west-1`...), with no Region multiplier on top; Regions with under 2% of its spend or fewer than 3 accounts share `AmazonBedrock/other-regions`. On real data its carbon per AWS-billed dollar ran from 30 to over 100 kg in Ireland and Ohio to under 2 kg in Frankfurt, which looks like AWS sharing out each Region's Bedrock GPU emissions by AWS-billed Bedrock spend; models billed through AWS Marketplace carry almost none. In `predict`, a Bedrock line takes its Region's coefficient; in a Region without one, your Regions' spend-weighted average, with a band spanning them. `--no-regional` keeps one coefficient.
- `--other-level account` fits the Other bucket on account-month totals over every Region, multipliers held fixed. On real data it did worse than the default per-Region fit with the Other bucket's own multipliers.
- **EC2 volumes, snapshots, NAT and transfer may be reported under Other.** They also get a coefficient in the Other bucket (`AmazonEC2:ebs@Other`...), and the fit decides where their carbon lands. `predict` adds up both.
- **Pooling.** Each company exports its coefficients on the log scale with standard errors. `combine` fits a random-effects model that aligns each company's scale and overall level, and estimates how much services differ between companies. Each company then refits with the pooled values as a prior, leaving its own contribution out.

**Public list prices only.** By default, Cost Explorer usage quantities are valued at public on-demand prices from the AWS Price List API, with APIs only and no tables. A FOCUS export's `ListCost` works too. Either way, discounts, Reserved Instances, Savings Plans and private pricing neither distort the coefficients nor leak through them.

## Results on synthetic data

Ten simulated companies, 40 to 600 accounts each, with different Region and service mixes and a 10% company-specific spread per service:

| | Own data only | With the pool |
| --- | --- | --- |
| New project spanning every pooled service: error on its total, mean over companies | 24% | 1.3% |
| Same project, error per service line, mean | 77% | 9% |
| Holdout error on each company's own Other bucket, mean | 1.9% | 2.0% |

The pool matters most for services a company rarely runs, and for small estates. On a company's existing mix it is neutral. Each company sees the trade-off for its own data in `validation.json`, and can weaken the pool with `--prior-strength`.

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

`pull` values each account's monthly usage, per Region, service and usage type, at the public on-demand price; Spot usage is valued at the matching on-demand price. Where a usage type sells under several products (operating systems, database engines), it takes the lowest price, because licenses carry no carbon.

The log reports the share of spend at list price; at least 95% is needed to export. It also lists the largest usage without a public price (all of it goes to `data/unpriced.csv`), and the largest "Other" services, so you can spot AWS Marketplace products. Prices are cached in `~/.cache/aws-carbon-intensity-pool/`. Every Cost Explorer request is saved, compressed, in `data/checkpoint/`: if the session ends, for example on CloudShell's 20 to 30 minute inactivity timeout, run the same command again and it resumes. Once complete, rerunning rebuilds `data/spend.csv.gz` without any AWS request, for example after an update of the script. `--workers` sets how many services are queried in parallel (default 4); `--fresh` starts over.

Models that Amazon Bedrock runs but AWS Marketplace bills, such as "Claude … (Amazon Bedrock Edition)", are pulled too, at their billed per-token price, as one `BedrockMarketplace` service: their carbon is in your Other bucket. `--no-marketplace` leaves them out.

`python aws_carbon_model.py check --data data` compares the saved pull with Cost Explorer's own monthly totals, lists usage billed by other entities such as AWS Marketplace, and with `--accounts 1234 5678` (ids or their last digits) shows those accounts' carbon by bucket next to everything they are billed for.

CloudShell has 2 GiB of memory and 1 GB of storage in your home folder. The pull, fit and diagnose stay within both for estates of several hundred accounts. If the disk fills, `pip cache purge` frees pip's download cache, and `du -sh ~/.local ~/.cache data/*` shows what else takes space.

To use a FOCUS export instead (Databricks or Athena), add `--source focus --focus-table <table>`, after checking `FOCUS_COLUMNS` at the top of the script against your table.

`fit` prints its acceptance checks:
- the holdout error against a flat per-Region ratio;
- an EC2 and S3 calibration check;
- the services whose coefficients are too uncertain to rely on.

If a check fails, `python aws_carbon_model.py diagnose --data data` compares, in a few minutes and without writing files: carbon per dollar by bucket and month, the EC2 and S3 component mix, and the fit with whole services, with components, and with the Other-bucket copies, each with three weightings (`--weight-power` 1, 0.5 and 0). It prints the coefficients of the option that does best on held-out accounts. Use the winning settings with `fit`, for example `--weight-power 0.5` or `--no-cross-bucket`.

In `predict`, a project line can name a component (`AmazonEC2:ebs`) or the whole service (`AmazonEC2`), which is split by your own component mix.

## Contributing coefficients

See [PROTOCOL.md](PROTOCOL.md). In short: fit on 12 months of list-price data, `export`, `validate`, and open a pull request adding `contributions/<AWS carbon model version>/<your-id>.json`. The check reports how much your file moves the pooled values. On merge, `pooled/<version>/prior.json` and `report.md` are rebuilt.

## Commands

| Command | What it does |
| --- | --- |
| `pull` | Carbon from the AWS Sustainability API, and spend at public list price from Cost Explorer and the Price List API (or FOCUS), into `carbon.csv` and `spend.csv.gz` |
| `fit` | Fits both scope groups, cross-validates on held-out accounts, bootstraps intervals; `--prior` uses the pool |
| `diagnose` | Compares fit options on your data quickly, to find why a fit fails |
| `check` | Compares the saved pull with Cost Explorer's totals, lists Marketplace billing, inspects accounts |
| `predict` | Monthly kgCO2e for a project CSV (`region, service, monthly_spend_usd`, services as AWS product codes) |
| `export` | Writes the shareable contribution file: coefficients and standard errors only |
| `validate` | Checks contribution files against the protocol and the JSON schema |
| `combine` | Pools contribution files into `prior.json`, with a Markdown report and a comparison mode |
| `simulate` | Synthetic data for one or several companies, with known coefficients |

## Repository layout

```
aws_carbon_model.py               the whole tool, one file
schema/contribution.schema.json   contribution file schema
contributions/<version>/<id>.json one file per contributor and AWS carbon model version
pooled/<version>/                 prior.json and report.md, rebuilt on every merge
examples/                         a sample project and a synthetic contribution
tests/                            end-to-end tests on simulated companies
```

## Licenses

Code: [MIT](LICENSE). Contribution files and pooled data: [CC BY 4.0](LICENSE-DATA.md).
