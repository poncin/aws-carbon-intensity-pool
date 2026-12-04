---
name: carbon-estimate
description: Estimates the carbon AWS Sustainability will report (location-based) for an AWS project, an
  infrastructure change or a Region choice, with the carbon-estimate MCP tools. Use this skill when asked about the
  carbon, CO2, emissions or footprint of AWS resources, of a design or Pricing Calculator estimate, of a migration
  (for example to Graviton) or of moving a workload to another Region.
---

# Carbon estimates with the carbon-estimate tools

The tools return what AWS Sustainability will report for given lines, estimated from one company's fitted model. They
make no AWS call and do not look at the account: you give them the lines.

The tools are experimental: when a figure is meant for a report or a decision, say that it comes from an experimental
tool.

## Which tool

| Question | Tool |
|---|---|
| Carbon of a project or a set of resources | `carbon___estimate_project` |
| Change between today and a proposal (rightsizing, Graviton, fewer hours, less storage) | `carbon___compare_projects` |
| Which Region would report the least carbon | `carbon___compare_regions` |
| Carbon per instance-hour or per list-price dollar | `carbon___lookup_coefficient` |
| Which service names are accepted | `carbon___list_services` |
| What the figures rest on, their accuracy and limits | `carbon___model_info` |

## Building the lines

- **EC2:** an instance line, with `instance` (for example `m7i.xlarge`) and `monthly_hours`. One instance running
  all month is 730 hours; three instances are 2190.
- **Other services:** a spend line, with `service` and `monthly_spend_usd` at the public on-demand list price,
  without licenses (RDS at an open-source engine's price). Common names work (`RDS`, `S3 Standard-IA`,
  `aws_db_instance`); `list_services` gives the rest.
- **Region:** a code (`eu-west-3`) or a name (`Europe (Paris)`, `Frankfurt`); `global` for CloudFront.
- **A Pricing Calculator export** (My estimate > Export > CSV) can be passed whole as `calculator_csv`.
- Never invent a price. If a spend line's price is unknown, ask for it, or ask for the Pricing Calculator export.
- Put the user's own label for each line in `item`.

## Reporting

1. Say what the figures are: what AWS Sustainability will report, location-based, under the carbon model version in
   `basis`. Not physical emissions, not market-based.
2. Give every figure with its range (`range_kg`), and tonnes a year when it helps.
3. Name the lines in `flags.low_confidence`, and say when a Region's multiplier comes from its grid
   (`region_from_grid_prior`, `multiplier_from_grid_prior`): those figures are less certain.
4. Never recommend moving to, or staying on, older instance families (`flags.previous_generation`) to lower reported
   carbon. Recommend what reduces usage, or moves it to a Region with a lower figure.
5. Network-optimized variants (`flags.network_optimized_may_run_low`) can report up to three times their estimate:
   say so.
6. Compare figures only under the same carbon model version. AWS's carbon model 4.0 changes the figures when it
   launches.
7. Quote `summary` as it stands when a single sentence is enough.
8. A tool error says what was wrong with the input (an unknown Region, a missing field): fix the input or ask, and
   call again.
