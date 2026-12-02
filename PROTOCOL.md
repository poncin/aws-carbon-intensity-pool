# Contribution protocol

This protocol keeps contributions comparable and keeps spend private. Pull requests that do not follow it fail the automated check.

## Principles

1. **Coefficients only.** A contribution holds emission coefficients and their standard errors. It holds no spend, no account ids and no emissions totals. Account counts appear only as bands (`<10`, `10-49`, `50-199`, `200-999`, `1000+`).
2. **Public list prices only.** Spend must be valued at public prices: Cost Explorer usage priced with the AWS Price List API (the default), or, experimentally, FOCUS usage priced the same way. At least 95% of spend must have a public price. Net, amortized or discounted costs are refused: they would distort the coefficients and reveal commercial terms.
3. **One AWS carbon model version per pool.** AWS restates history when it changes its methodology, so coefficients from different versions are never mixed.
4. **Own data only.** A contribution is fitted on the contributor's own data, never with the pooled prior. `export` enforces this.

## What you need

- The AWS Organizations management (payer) account, with `ce:GetCostAndUsage`, `ce:GetDimensionValues`, `pricing:GetProducts` and `sustainability:GetEstimatedCarbonEmissions`. No export or table is needed.
- Optionally, instead of Cost Explorer: a FOCUS export from AWS Data Exports, queryable in Databricks or Athena. This source is experimental (never run on a real export): run `check` on the pull to compare it with Cost Explorer, say in your pull request that you used it, and use it only with a usage-type column (`x_UsageType` in FOCUS 1.0 with AWS columns), without which the file does not pool.
- 12 months of history. The minimum is 6, and all months must fall under the same carbon model version.
- Sign-off from your organization to publish the file under CC BY 4.0. The file reveals which services and Regions you use, but no amounts.

## Steps

1. **Pull** carbon and spend for the window:
   `python aws_carbon_model.py pull --start YYYY-MM --end YYYY-MM`
   Check the log:
   - At least 95% of spend should be at list price; see the largest usage without a public price.
   - License-free usage should be valued at Cost Explorer's public on-demand cost in every month, with no warning naming a month or a service where it is missing.
   - No AWS Marketplace product should appear among the largest "Other" services.
2. **Fit** with default settings, including its 50 bootstrap draws (`export` refuses fewer than 30):
   `python aws_carbon_model.py fit --data data --out model`
   - **Read the acceptance checks.** An EC2 or S3 calibration far above its 10% target (25% or more) usually means the spend data has a problem, so fix it before contributing. A few points above it is the model's known limit (EC2 15% and S3 11% in-sample on the reference estate, 19% and 15% on held-out accounts): say so in your pull request.
   - **Keep the default options**, so the pooled coefficients mean the same thing in every file: EC2 and S3 split by component (feature names such as `AmazonEC2:compute` and `AmazonEC2:ebs@Other`), previous-generation families apart and dated by their move to Nitro hardware with `--moved` at its default, Region multipliers from EC2 and S3 and the Other bucket's own, nonfunctional Regions such as Bahrain left out, and the grid prior on the Region multipliers, under which Regions with fewer than 10 accounts are not exported.
   - **Options that pool anyway.** `--weight-power` changes how rows are weighted, not what a coefficient means; the default, 0.5, is what `diagnose` ranked first on the reference estate. EC2 coefficients stay in kg per list-price dollar with `--ec2-unit hours` too. Say in your pull request if you used either.
   - **Options that do not.** With `--ec2-split family`, `launch` or `age`, the split features (`AmazonEC2:r6i`, `AmazonEC2:compute-r-age6-8`) pool only with files that used the same split. With `pull --waf requests`, WAF's feature `awswaf:requests` pools only with files valued the same way.
   - **Script version.** Pull with script 0.3.19 or later, from pages saved by 0.3.8 or later (`--fresh` otherwise): 0.3.9 stopped valuing license-free usage at the lowest Price List price over products sharing its usage type, which undervalued load balancers, EFS throughput and data transfer, and so inflated their coefficients; 0.3.11 prices the engine premium out of ElastiCache and MemoryDB node hours and leaves out licenses billed as usage of their own; 0.3.15 prices the license out of RDS for SQL Server's mirrored standby (`MirrorUsage`); 0.3.19 fits HPC instances, priced per host, apart from general purpose (`AmazonEC2:compute` no longer holds them). Fit with 0.3.3 or later: earlier versions fitted the families moved to Nitro hardware within `-xen`, where 0.3.3 gives them `-pg` features from the year after their move.
3. **Export** under a pseudonymous id of 3 to 40 lower-case letters, digits and hyphens:
   `python aws_carbon_model.py export --model model/model.json --contributor <your-id>`
   This writes `contributions/<version>/<your-id>.json`. Read the file before publishing it. It holds fewer coefficients than the fit: a service or Region seen in fewer than 3 accounts (Regions: 10, under the grid prior) is left out, and so is a coefficient the bootstrap does not pin down, at zero in more than 5% of draws or missing from more than a fifth of them. On the reference estate the file keeps about 40 service coefficients per scope group, with Elastic Load Balancing and EBS's Scope 2 among those left out; the pool's users get those from the other files, or from their own fit.
4. **Validate:** `python aws_carbon_model.py validate contributions/<version>/<your-id>.json`
5. **Open a pull request** that adds or updates only that file. Keep code changes in separate pull requests.

## Review

The automated check:
- validates every changed contribution against the schema and this protocol, using the validator from the target branch;
- reports how much the change moves each pooled value, net of the shift common to all values, in the run summary.

Maintainers also check that:
- moves above 20% are explained, for example by a service the pool had little data on;
- an update to an existing file comes from its original contributor;
- the window is recent: within the last 18 months.

On merge, `pooled/<version>/prior.json` and `pooled/<version>/report.md` are rebuilt automatically.

## Using the pool

```bash
python aws_carbon_model.py fit --data data --out model --prior pooled/<version>/prior.json --self <your-id>
```

`--self` makes the fit use the pooled values computed without your own contribution, so your data is not counted twice. `validation.json` reports your holdout error with and without the pool (`prior_gain`). `--prior-strength 0.5` halves the pool's weight if it costs you accuracy on your own mix. Services you have never used get the pooled coefficient in `predict`, marked `pooled`.

## How pooling works

For each scope group, the contributions are fitted jointly on the log scale:

```
log alpha[company, Region]  = A[Region]  + u[company]
log beta[company, service]  = B[service] - u[company] + g[company]
```

- `u` absorbs each company's own normalization.
- `g` absorbs its overall level, for example a license-heavy service mix.
- Services billed only in the global pseudo-Region (CloudFront, Route 53) carry no `u`.

Observations are weighted by their standard errors plus a between-company spread per service. The spread is estimated by the method of moments, floored at 5%, and blended with the spread pooled over all services.

## Versions

- Folders under `contributions/` and `pooled/` are named after the AWS carbon model version (for example `v3.0.1`).
- When AWS publishes a new version, a new folder starts empty. Contributions to the old folder stay for reference.
- The file format has its own `schema_version`. The tool version must match on major and minor numbers.
