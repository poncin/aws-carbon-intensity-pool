# Contribution protocol

This protocol keeps contributions comparable and keeps spend private. Pull requests that do not follow it fail the automated check.

## Principles

1. **Coefficients only.** A contribution holds emission coefficients and their standard errors. It holds no spend, no account ids and no emissions totals. Account counts appear only as bands (`<10`, `10-49`, `50-199`, `200-999`, `1000+`).
2. **Public list prices only.** Spend must be valued at public prices: Cost Explorer usage priced with the AWS Price List API (the default), or FOCUS `ListCost`. At least 95% of spend must have a public price. Net, amortized or discounted costs are refused: they would distort the coefficients and reveal commercial terms.
3. **One AWS carbon model version per pool.** AWS restates history when it changes its methodology, so coefficients from different versions are never mixed.
4. **Own data only.** A contribution is fitted on the contributor's own data, never with the pooled prior. `export` enforces this.

## What you need

- The AWS Organizations management (payer) account, with `ce:GetCostAndUsage`, `ce:GetDimensionValues`, `pricing:GetProducts` and `sustainability:GetEstimatedCarbonEmissions`. No export or table is needed.
- Optionally, instead of Cost Explorer: a FOCUS 1.2 export from AWS Data Exports, queryable in Databricks or Athena.
- 12 months of history. The minimum is 6, and all months must fall under the same carbon model version.
- Sign-off from your organization to publish the file under CC BY 4.0. The file reveals which services and Regions you use, but no amounts.

## Steps

1. **Pull** carbon and spend for the window:
   `python aws_carbon_model.py pull --start YYYY-MM --end YYYY-MM`
   Check the log:
   - At least 95% of spend should be at list price; see the largest usage without a public price.
   - No AWS Marketplace product should appear among the largest "Other" services.
2. **Fit** with default settings, keeping at least 50 bootstrap draws:
   `python aws_carbon_model.py fit --data data --out model`
   Read the acceptance checks. A failing EC2 or S3 calibration usually means the spend data has a problem, so fix it before contributing. `diagnose` shows which fit option works on your data, but fit your contribution with the default options, so the pooled coefficients mean the same thing in every file (Xen-era families apart and those AWS moved to Nitro hardware dated apart, `--moved` at its default, Region multipliers from EC2 and S3, the Other bucket's own, nonfunctional Regions such as Bahrain left out, the grid prior on the Region multipliers, under which Regions with fewer than 10 accounts are not exported); keep EC2 and S3 split by component, so your file pools with others (feature names such as `AmazonEC2:compute` and `AmazonEC2:ebs@Other`). EC2 coefficients stay in kg per list-price dollar with `--ec2-unit hours` too, so files fitted either way pool together; say in your pull request if you used it. With `--ec2-split family`, family features (`AmazonEC2:r6i`) pool only with companies that used it as well. From script 0.3.3, hours of families AWS moved to Nitro hardware are fitted apart from the year after their wave (`AmazonEC2:compute-burst-pg`), while the `-xen` features of earlier files also hold them: refit with 0.3.3 before contributing.
3. **Export** under a pseudonymous id of 3 to 40 lower-case letters, digits and hyphens:
   `python aws_carbon_model.py export --model model/model.json --contributor <your-id>`
   This writes `contributions/<version>/<your-id>.json`. Read the file before publishing it.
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
