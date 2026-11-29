# Contributions

One file per contributor and AWS carbon model version: `contributions/<version>/<contributor-id>.json`.

Each file is produced by `python aws_carbon_model.py export` and checked by `python aws_carbon_model.py validate`.
It holds coefficients and standard errors only. See [PROTOCOL.md](../PROTOCOL.md) before contributing, and
[LICENSE-DATA.md](../LICENSE-DATA.md) for the license that applies to these files.
