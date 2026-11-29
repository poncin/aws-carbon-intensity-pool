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
- **Pooling.** Each company exports its coefficients on the log scale with standard errors. `combine` fits a random-effects model that aligns each company's scale and overall level, and estimates how much services differ between companies. Each company then refits with the pooled values as a prior, leaving its own contribution out.

**Public list prices only.** Spend comes from a FOCUS export (`ListCost`), so discounts, Reserved Instances, Savings Plans and private pricing neither distort the coefficients nor leak through them.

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

You need the AWS Organizations management (payer) account, read access to the AWS Sustainability API, and a [FOCUS 1.2 export](https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-focus-1-2-aws.html) from AWS Data Exports, queryable in Databricks or Athena.

```bash
pip install -r requirements-pull.txt
python aws_carbon_model.py pull --start 2025-11 --end 2026-10 --profile payer \
    --focus-table my_catalog.finops.focus_aws                     # Databricks
#   --engine athena --athena-database finops --focus-table focus_aws   # or Athena
python aws_carbon_model.py fit --data data --out model
python aws_carbon_model.py predict --model model/model.json --project examples/project.csv
```

Check the column names at the top of `aws_carbon_model.py` (`FOCUS_COLUMNS`) against your table first. `pull` reports the share of usage without a list price and lists the largest "Other" services, so you can spot AWS Marketplace products and exclude them with `--focus-where`.

`fit` prints its acceptance checks:
- the holdout error against a flat per-Region ratio;
- an EC2 and S3 calibration check;
- the services whose coefficients are too uncertain to rely on.

## Contributing coefficients

See [PROTOCOL.md](PROTOCOL.md). In short: fit on 12 months of list-price data, `export`, `validate`, and open a pull request adding `contributions/<AWS carbon model version>/<your-id>.json`. The check reports how much your file moves the pooled values. On merge, `pooled/<version>/prior.json` and `report.md` are rebuilt.

## Commands

| Command | What it does |
| --- | --- |
| `pull` | Carbon from the AWS Sustainability API and list-price spend from FOCUS, into `carbon.csv` and `spend.csv` |
| `fit` | Fits both scope groups, cross-validates on held-out accounts, bootstraps intervals; `--prior` uses the pool |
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
