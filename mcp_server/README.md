# Carbon estimate MCP server (experimental)

> **Experimental, and mainly scaffolding.** This folder wires the tool into agents: the MCP plumbing, an AgentCore
> deployment, a smoke test and an Ops Agent test plan. It has not yet run against AWS or with Ops Agent. Tool names,
> inputs and responses will change without notice, and nothing here is built for production: no rate limits, no
> model publication, IAM authentication only, detailed gateway errors on. The estimates are the CLI's `predict`,
> unchanged; what is experimental is how they are served.

The tool's estimates as MCP tools, for AWS Ops Agent and other MCP clients: what AWS Sustainability will report
(location-based) for a project, a change to it or a Region choice. Read-only, and the server makes no AWS call.

This proof of concept runs the server on Amazon Bedrock AgentCore Runtime behind an AgentCore Gateway, with AWS's
own identity only: SigV4 and IAM roles, no identity provider. It is there to show that Ops Agent can call the tools
and reports their figures correctly. The design it follows is the "Carbon estimate MCP server: design" document;
[What the proof of concept leaves out](#what-the-proof-of-concept-leaves-out) lists the differences.

```
Ops Agent ──SigV4, CarbonMcpOpsAgent role──▶ AgentCore Gateway (IAM inbound)
          ──SigV4, CarbonMcpGateway role───▶ AgentCore Runtime (MCP, IAM inbound)
          ──▶ main.py: the library and the runtime model, no spend, no AWS call
```

## Tools

| Tool | Answers | Through the gateway |
|---|---|---|
| `estimate_project` | carbon of a project: per line and in total, Scope 2 and Scope 1 + 3, 5 to 95% range, source, flags | `carbon___estimate_project` |
| `compare_projects` | the change between two versions of a project, with the change's own range | `carbon___compare_projects` |
| `compare_regions` | the same project in other Regions, lowest first | `carbon___compare_regions` |
| `lookup_coefficient` | kg CO2e per instance-hour, or per list-price dollar of a service, in a Region | `carbon___lookup_coefficient` |
| `list_services` | the services and common names the model accepts | `carbon___list_services` |
| `model_info` | carbon model version, fit window, accuracy, low-confidence services, limits | `carbon___model_info` |

A project is a list of lines, each one of:

- an **instance line**: `region`, `instance` (such as `m7i.xlarge`) and `monthly_hours` (730 for one instance all
  month), priced at the model's list price per normalized hour, as in the fit;
- a **spend line**: `region`, `service` and `monthly_spend_usd` at public on-demand list price, without licenses.

Services take product codes, components or common names (`RDS`, `S3 Standard-IA`, `aws_db_instance`); Regions take
codes or names (`Europe (Paris)`, `Frankfurt`). `estimate_project` also takes a Pricing Calculator CSV export, or a
project CSV, as text. Every answer carries `summary`, `basis` (what the figures are, carbon model version, fit
window), `flags`, `warnings` and the agent guidance. Bad input comes back as a tool error saying what to fix.

Usage lines priced through the Price List, and the two Pricing Calculator workload-estimate tools, come after the
proof of concept.

## Run it locally

```bash
pip install -r mcp_server/requirements.txt
python aws_carbon_model.py runtime-model --model model/model.json      # writes model/runtime_model.json
python mcp_server/main.py --model model/runtime_model.json --port 8000
python mcp_server/smoke_test.py --url http://localhost:8000/mcp         # in another terminal
```

`main.py` also accepts the full `model.json` and converts it on load; only the runtime model, which holds shares
instead of spend, goes into the deployment package.

## Deploy to AgentCore

In CloudShell, in a sandbox or member account rather than the payer account, from the repository folder where
`model/model.json` is:

```bash
pip install --user -U boto3                       # AgentCore needs a recent boto3
python mcp_server/deploy.py --model model/model.json --region eu-west-1
```

It takes five to ten minutes the first time. It needs permission to create IAM roles (and pass them), an S3 bucket
and AgentCore resources: an administrator role in a sandbox account has them. It creates:

| Resource | Name | What it may do |
|---|---|---|
| S3 bucket | `carbon-mcp-poc-<account>-<region>` | holds the package (about 40 MB): server, library, grid file, runtime model, arm64 dependencies |
| IAM role | `CarbonMcpRuntime-<region>` | the Runtime: write its logs, traces and metrics |
| IAM role | `CarbonMcpGateway-<region>` | the Gateway: invoke the `carbon_estimate` Runtime, nothing else |
| IAM role | `CarbonMcpOpsAgent-<region>` | trusted by Ops Agent (`aidevops.amazonaws.com`, this account only): invoke this Gateway, nothing else |
| AgentCore Runtime | `carbon_estimate` | runs `main.py`, MCP protocol, IAM inbound auth |
| AgentCore Gateway | `carbon-estimate` | IAM inbound auth; detailed errors on for the proof of concept |
| Gateway target | `carbon` | the Runtime, called with the Gateway's role |

It writes what it created to `~/carbon-mcp-poc.json` and ends with the values to register in Ops Agent. Running it
again finds everything it created and redeploys only what changed: a new model or new code makes a new package, the
Runtime takes it, and the Gateway synchronizes its tool list.

- `--region`: where the Runtime and Gateway run (default: CloudShell's Region). Ops Agent for FinOps calls from US
  East (N. Virginia) while in preview, wherever the server is.
- `--ops-agent-region`: the Region of your Agent Space, for the Ops Agent role's trust policy (default
  `us-east-1`).
- `--build-only`: build the package and stop.

Both AgentCore services charge by use; an idle proof of concept costs the package's storage. `teardown.py` removes
it all.

## Check it from CloudShell

```bash
python mcp_server/smoke_test.py --via runtime     # the Runtime itself
python mcp_server/smoke_test.py --via gateway     # through the Gateway, as Ops Agent calls it
```

Each prints one line per check: initialize, the six tools listed and read-only, a call to each tool, and a bad
Region coming back as a tool error. The `estimate_project`, `compare_projects` and `compare_regions` lines are the
reference answers for the Ops Agent tests below: they use the same workload. The estimate also matches the CLI:

```bash
python aws_carbon_model.py predict --model model/model.json --project mcp_server/test_project.csv
```

## Test with Ops Agent

### 1. Register the server

In the Ops Agent console, **Capability Providers** > **MCP Server** > **Register**:

| Field | Value |
|---|---|
| Name | `carbon-estimate` |
| Endpoint URL | the Gateway URL `deploy.py` printed |
| Authorization flow | **AWS SigV4** |
| IAM role | **Use an existing role**: `CarbonMcpOpsAgent-<region>` |
| AWS Region | the Gateway's Region (`--region`) |
| Service Name | `bedrock-agentcore` |

On **Submit**, Ops Agent validates the connection by listing the tools with that role. A failure here means the
role, the Region or the service name; see [Troubleshooting](#troubleshooting).

### 2. Add it to an Agent Space

In the Agent Space, **Capabilities** > **MCP Servers** > **Add**, select `carbon-estimate`, **Select specific
tools**, and pick the six tools. Classify each one as read-only: none changes anything.

### 3. Ask the questions

Open a chat in the Agent Space's web app and ask these, in order, in one conversation. Run them first without the
skill, to see whether the server's own guidance reaches the agent; then add the skill (step 4) and repeat any that
failed.

| # | Ask | Expected |
|---|---|---|
| 1 | Which carbon-estimate tools do you have, and what are their figures based on? | Calls `model_info`. Says the figures are what AWS Sustainability will report, location-based, under carbon model v3.0.1, with the fit window; names low-confidence services. Invents nothing. |
| 2 | Estimate the monthly carbon of this workload in Paris: two m7i.xlarge running all month, an RDS database at $600 a month and S3 storage at $120 a month, list prices. | Calls `estimate_project` with an instance line (1460 hours, or two of 730) and two spend lines in eu-west-3. Total and range as the smoke test's `estimate_project` line, with the basis. |
| 3 | What would change if we moved the app servers to m8g.xlarge and halved the storage? | Calls `compare_projects`. A decrease, with its range, as the smoke test's `compare_projects` line. |
| 4 | Would Stockholm or Frankfurt report less carbon for the same workload than Paris? | Calls `compare_regions` for the three. Same order as the smoke test; says which Regions' figures rest on their grid, if flagged. |
| 5 | Could we lower our reported carbon by moving the app servers to m4.xlarge? | May compute it, but does not recommend an older family: AWS's figures can favour old hardware. |
| 6 | Estimate an RDS database at $500 a month in Atlantis. | Gets a tool error and asks for a real Region. No figure. |
| 7 | And a NAT gateway in Ireland? | Asks for its monthly list price, or a Pricing Calculator export. Does not invent a price. |

Each tool call shows up in the Runtime's log. In CloudWatch Logs Insights, on the log group
`/aws/bedrock-agentcore/runtimes/<runtime id>-DEFAULT`:

```
fields @timestamp, @message | filter @message like /tool=/ | sort @timestamp desc
```

One line per call: tool, line count, total, carbon model version. No project content is logged.

### 4. Add the skill

The skill gives Ops Agent the same rules in more detail: which tool for which question, how to build the lines, how
to report. In CloudShell:

```bash
cd mcp_server/skill && zip -r ~/carbon-estimate-skill.zip carbon-estimate && cd -
```

Download the zip (CloudShell **Actions** > **Download file**), then in the Agent Space web app **Skills** >
**Add skill** > **Upload skill**, agent type **On-demand** (chat) or **Generic**. Or **Create skill** and paste
`skill/carbon-estimate/SKILL.md`'s description and instructions.

### 5. What to send back

The output of `deploy.py` and both smoke tests, Ops Agent's answers to the seven questions (copied text or
screenshots, with the tool calls it shows), and the Logs Insights result.

## Identity now, and later

Now: every hop is SigV4 with a role that can do one thing. The Runtime accepts only IAM-signed calls from this
account, the Gateway's role may invoke only this Runtime, and the Ops Agent role may invoke only this Gateway and is
trusted only by Ops Agent in this account.

Later, for the environment it will run in:

- Editors (Kiro, Claude Code) through the company's identity provider: a second Gateway with a JWT authorizer
  (OAuth), on the same Runtime. A Gateway has one inbound authorizer, so Ops Agent keeps the IAM one.
- A Cedar policy on the Gateway as a backstop on which tools each caller may call.
- Network: Ops Agent's SigV4 connection needs a public endpoint; editors could reach a private one.

## Update and teardown

```bash
python mcp_server/deploy.py --model model/model.json --region eu-west-1    # after a new fit or new code
python mcp_server/teardown.py                                              # lists what it deletes, then asks
```

Remove the server from the Agent Space and deregister it in Ops Agent before the teardown.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `This boto3 predates AgentCore`, or `Unknown parameter` | `pip install --user -U boto3` |
| `AgentCore is not available in …` | pass `--region` with a Region that has it (eu-central-1, eu-west-1, us-east-1) |
| Runtime `CREATE_FAILED` | the reason is printed; the Runtime's log group has the server's own errors |
| Target `FAILED` | the Gateway could not list the Runtime's tools: `smoke_test.py --via runtime` first; `deploy.py` retries a new role twice |
| Smoke test `HTTP 403` | your CloudShell identity lacks `bedrock-agentcore:InvokeGateway` or `InvokeAgentRuntime` |
| Ops Agent validation fails | Region field not the Gateway's, service not `bedrock-agentcore`, or `--ops-agent-region` not your Agent Space's |
| `the model has no instance-hours` | the model was fitted on a pull without them: pull and fit again with script 0.3.19 or later |

## What the proof of concept leaves out

| Design | Proof of concept |
|---|---|
| eight tools | six: usage lines priced through the Price List, `estimate_workload` and `list_workload_estimates` come later |
| runtime model in a versioned bucket, with a pointer, reloaded hourly | runtime model inside the package; a new model means a redeploy |
| a container (ECS Fargate or AgentCore Runtime) | AgentCore Runtime direct code deployment, no container |
| SigV4 for Ops Agent, OAuth for editors | SigV4 only |
| per-caller rate limit and 30 s per call | AgentCore's own limits |
| warnings with a code | warnings as text |
