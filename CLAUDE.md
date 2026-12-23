# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A tool that learns, from one company's AWS estate, an emission coefficient per service (kgCO2e per dollar of **public list price**) and a multiplier per Region, so a new project's carbon footprint can be predicted from forecast spend. Companies pool coefficients, never spend. It reproduces AWS's own allocation method from the outside: output predicts what AWS Sustainability will report, not physical emissions.

Read [SPEC.md](SPEC.md) before changing the model — it is the specification, not a summary, and every design choice is argued there with the evidence behind it. [FINDINGS.md](FINDINGS.md) holds the measured results and coefficient tables, [PROTOCOL.md](PROTOCOL.md) the contribution rules.

## Commands

```bash
pip install -r requirements.txt                  # numpy, pandas, scipy
pip install pytest jsonschema boto3 duckdb sqlglot   # tests need these too; mcp for the MCP server tests

pytest -q                                        # the whole suite, as CI runs it
pytest tests/test_components.py -q               # one file
pytest tests/test_components.py::test_name -q    # one test
pytest -q -k "instance_hours or migration"       # by expression
```

There is no linter, formatter or type checker configured, and no packaging — `aws_carbon_model.py` is run directly.

The pipeline end to end, on synthetic data, needing no AWS account (this is also what `tests/test_pipeline.py` drives):

```bash
python aws_carbon_model.py simulate --out demo --companies 4 --accounts 300
python aws_carbon_model.py fit --data demo/company-01 --out demo/model-01
python aws_carbon_model.py export --model demo/model-01/model.json --contributor company-01 --out demo/contributions/v3.0.1/company-01.json
python aws_carbon_model.py combine demo/contributions/v3.0.1/*.json --out demo/prior.json
python aws_carbon_model.py predict --model demo/model-01/model.json --project examples/project.csv
```

Tests stub AWS at the botocore layer (`tests/test_ce_source.py`, `test_estimate.py`, `test_mcp_deploy.py`); nothing in the suite reaches the network. `tests/test_mcp_server.py` and `test_mcp_deploy.py` self-skip via `pytest.importorskip("mcp")`, and CI does not install `mcp`, so they do not run there.

## Architecture

**One file holds the whole tool.** `aws_carbon_model.py` is ~5,500 dense lines divided by `# ---` banner comments; grep for `^# ---` to get the map. The sections, in order: constants → pull (Sustainability) → pull (Cost Explorer + Price List) → check → pull (FOCUS) → dataset → estimation → prior from the pool → validation → fit → diagnose → predict → Pricing Calculator exports → workload estimates by API → export/validate → combine → simulate → CLI. `main()` dispatches thirteen subcommands built with argparse at the bottom.

**The spine is `Settings` → `prepare()` → `Dataset` → `fit_group()`.** `Settings` (a dataclass, ~line 2082) is every modelling option with its default and a comment saying why; `--flag` names on `fit`, `diagnose`, `regions` and `amortization` map onto its fields. `prepare()` joins carbon to spend, decides which features exist, and returns a `Dataset` — a design-matrix bundle whose field comments are the authoritative description of the fit's inputs. Changing modelling behaviour nearly always means a `Settings` field threaded through `prepare()`, not a new code path.

**The model.** Each row is one account × Region × month × carbon bucket (EC2, S3, CloudFront, Other); the prediction is `alpha[Region] × Σ beta[feature] × list-price spend`. Two scope groups (Scope 2, and Scope 1 + 3) are fitted **separately**, since electricity follows the grid and embodied hardware does not — any change touching coefficients has to hold for both. `fit_bilinear` alternates non-negative least squares on beta with a closed-form update of alpha until convergence, working on per-Region cross-product matrices so bootstraps stay inside CloudShell's 2 GiB.

**Feature names are load-bearing, and their grammar spans the whole file.** `prepare()` mints them, `predict` resolves project lines against them, `export`/`combine` pool them by exact name, and the MCP server surfaces them:

| Form | Meaning |
| --- | --- |
| `AmazonEC2:compute-r`, `AmazonS3:infrequent` | a usage component of EC2 or S3 |
| `AmazonEC2:ebs@Other` | the same spend repeated in the Other bucket, since AWS may report it there |
| `AmazonEC2:compute-r-xen`, `-pg` | families still on Xen-era hardware; families moved to Nitro, from the year after their wave |
| `AmazonBedrock/eu-west-1` | a per-Region coefficient, carrying **no** Region multiplier |
| `eu-west-1@Other` | the Other bucket's own Region multiplier |
| `LONG_TAIL` | services under 0.2% of Other spend or in fewer than 10 accounts |

Thin components collapse into `:compute`, `:xen`, `:pg` or `:other-instances` — **never** into `:other`, whose `@Other` copy would drag instance spend into the Other fit. That trap has been hit before (FINDINGS.md records it costing 5 points of held-out error).

**The AWS carbon model version partitions everything.** AWS restates its whole history on each methodology release, so figures from different versions are never mixed: `contributions/<version>/` and `pooled/<version>/` are per-version directories, a fit uses one version of `carbon.csv`, and `combine`/`fit --prior` refuse a prior whose version differs from the data. Everything here is fitted under **v3.0.1**; AWS's model 4.0 is published but not yet live, and is roadmap item 1 in SPEC.md.

**Artifacts.** `pull` writes `data/carbon.csv`, `data/spend.csv.gz`, `data/region_prices.csv` and a resumable, compressed `data/checkpoint/` of every Cost Explorer page. `fit` writes `model/model.json` plus CSVs and `validation.json`. `runtime-model` rewrites model.json with each feature's share of its bucket instead of spend and account counts as bands — predictions identical, no spend inside; `export` refuses to run on one.

**`mcp_server/` is separate and experimental.** It imports `aws_carbon_model` as a library, serves `predict` as six read-only MCP tools over a runtime model, and makes no AWS call. The library contract it relies on: functions raise `EstimateError` rather than calling `SystemExit`, return warnings via `collect_warnings()`, resolve loose names (`resolve_service`, `resolve_region`), and expose bootstrap draws through `predict_project(..., return_draws=True)`. Preserve that contract when touching those functions — the CLI still uses `SystemExit` at the top level, so keep the two apart.

## Invariants

- **Spend is always public list price.** Coefficients are per license-free, undiscounted dollar. Discounts, RIs, Savings Plans and Spot must never reach a coefficient — that is what makes files from different companies comparable and keeps commercial terms private. Licenses and engine premiums are priced out; Spot is priced at on-demand.
- **A contribution leaks no spend.** Coefficients and standard errors only, account counts as bands. `export` and `validate` enforce this; the schema is `schema/contribution.schema.json`.
- **`pooled/` is generated.** CI rebuilds `pooled/<version>/prior.json` and `report.md` from `contributions/` on every push to main (the recurring "Rebuild pooled priors" commits). Never hand-edit those files; change the inputs or `combine`.
- **Contribution pull requests carry no code.** CI fails a PR that touches both `contributions/` and anything else, and validates contributions with the **target branch's** validator, so a PR cannot approve itself.
- **Bump `SCRIPT_VERSION`** (top of the file) for a change that alters what a pull or fit produces, and record the change in SPEC.md's dated header — PROTOCOL.md pins minimum script versions for contributors, citing specific valuation fixes by version.
- Keep amounts out of committed documentation: FINDINGS.md reports a real estate's coefficients and errors, never its spend.
