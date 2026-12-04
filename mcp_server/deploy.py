"""Deploys the carbon-estimate MCP server on AgentCore Runtime behind an AgentCore Gateway, for a proof of concept.

EXPERIMENTAL scaffolding: written against the AgentCore API definitions, not yet run against AWS. Use a sandbox
account, and teardown.py when done.

    python mcp_server/deploy.py --model model/model.json                 # build, upload, create or update everything
    python mcp_server/deploy.py --model model/model.json --build-only    # the package alone, to check it

Run it in CloudShell (or anywhere with AWS credentials) in a sandbox or member account, not the payer account: it
makes no Cost Explorer or billing call, and the server needs none. Each step finds what an earlier run created and
updates it, so running it again after a change redeploys. What it creates, all named carbon-mcp / CarbonMcp:

- an S3 bucket holding the deployment package (the server, the library, the grid file, the runtime model and the
  arm64 dependencies). The package carries the runtime model only, without spend: the full model never leaves here;
- three IAM roles: the Runtime's (logs, traces, metrics), the Gateway's (invoke this Runtime only) and the one Ops
  Agent signs its calls with (invoke this Gateway only);
- the AgentCore Runtime (MCP protocol, IAM inbound auth), the AgentCore Gateway (IAM inbound auth) and its target
  (the Runtime, called with the Gateway's role).

Identity is the native AWS one throughout: SigV4 and IAM roles, no identity provider. It writes what it created to
~/carbon-mcp-poc.json, which smoke_test.py and teardown.py read.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

PREFIX = "carbon-mcp"
RUNTIME_NAME = "carbon_estimate"   # Runtime names take letters, digits and underscores
GATEWAY_NAME = "carbon-estimate"
TARGET_NAME = "carbon"             # tools reach the agent as carbon___estimate_project
ZIPPED_LIMIT, UNZIPPED_LIMIT = 250e6, 750e6
TOOLS = ["estimate_project", "compare_projects", "compare_regions", "lookup_coefficient", "list_services",
         "model_info"]


def say(msg: str):
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# Package
# ---------------------------------------------------------------------------

def guidance() -> str:
    """The server's guidance text, read from main.py without importing it (the MCP SDK need not be installed here)."""
    tree = ast.parse((HERE / "main.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "GUIDANCE" for t in node.targets):
            return ast.literal_eval(node.value)
    raise SystemExit("GUIDANCE not found in main.py")


def write_runtime_model(model_path: Path, out: Path) -> dict:
    import aws_carbon_model as m
    full = json.loads(Path(model_path).read_text())
    rt = m.runtime_model(full)
    assert rt.get("runtime") and all(0 <= v <= 1 for v in rt["feature_spend"].values()), "spend left in the model"
    out.write_text(json.dumps(rt, separators=(",", ":")))
    return rt


def build_package(model_path: Path, work: Path, platform: str | None = "manylinux2014_aarch64") -> Path:
    """The direct-code-deployment zip: the dependencies at the root, then main.py and what it reads.
    platform=None builds for this machine instead, to run the package here as a check."""
    reqs = (HERE / "requirements.txt").read_text()
    deps = work / f"deps-{platform or 'local'}-{hashlib.sha256(reqs.encode()).hexdigest()[:10]}"
    if not deps.exists():
        say(f"Installing dependencies for {platform or 'this machine'} (a minute)")
        cmd = [sys.executable, "-m", "pip", "install", "-q", "--no-cache-dir", "--disable-pip-version-check",
               "-r", str(HERE / "requirements.txt"), "--target", str(deps) + ".tmp"]
        if platform:
            cmd += ["--platform", platform, "--only-binary=:all:", "--python-version", "3.13", "--implementation", "cp"]
        shutil.rmtree(str(deps) + ".tmp", ignore_errors=True)
        subprocess.run(cmd, check=True)
        os.rename(str(deps) + ".tmp", deps)
    pkg = work / "package"
    shutil.rmtree(pkg, ignore_errors=True)
    shutil.copytree(deps, pkg, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "bin"))
    shutil.copy2(HERE / "main.py", pkg / "main.py")
    shutil.copy2(ROOT / "aws_carbon_model.py", pkg / "aws_carbon_model.py")
    (pkg / "grid").mkdir()
    shutil.copy2(ROOT / "grid" / "grid_intensity.csv", pkg / "grid" / "grid_intensity.csv")
    rt = write_runtime_model(model_path, pkg / "runtime_model.json")
    out = work / "package.zip"
    unzipped = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in sorted(pkg.rglob("*")):
            rel = p.relative_to(pkg).as_posix()
            if p.is_dir():
                continue
            info = zipfile.ZipInfo(rel, date_time=(2020, 1, 1, 0, 0, 0))  # fixed dates: same content, same zip
            executable = p.stat().st_mode & stat.S_IXUSR
            info.external_attr = ((0o100755 if executable else 0o100644) & 0xFFFF) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            data = p.read_bytes()
            unzipped += len(data)
            z.writestr(info, data)
    size = out.stat().st_size
    say(f"Package: {size / 1e6:.0f} MB zipped, {unzipped / 1e6:.0f} MB unzipped; carbon model "
        f"{rt.get('carbon_model_version')}, script {rt.get('script_version')}, runtime model without spend")
    if size > ZIPPED_LIMIT or unzipped > UNZIPPED_LIMIT:
        raise SystemExit("The package is over AgentCore's direct code deployment limits (250 MB zipped, 750 MB "
                         "unzipped)")
    return out


# ---------------------------------------------------------------------------
# AWS
# ---------------------------------------------------------------------------

class Aws:
    def __init__(self, region: str):
        import boto3
        self.session = boto3.session.Session(region_name=region)
        if "bedrock-agentcore-control" not in self.session.get_available_services():
            raise SystemExit("This boto3 predates AgentCore: pip install --user -U boto3")
        self.region = region
        self.account = self.session.client("sts").get_caller_identity()["Account"]
        self.iam = self.session.client("iam")
        self.s3 = self.session.client("s3")
        self.ac = self.session.client("bedrock-agentcore-control")
        try:
            self.ac.list_gateways(maxResults=1)
        except Exception as e:
            if "EndpointConnectionError" in type(e).__name__ or "Could not connect" in str(e):
                raise SystemExit(f"AgentCore is not available in {region}: pass --region with one where it is, "
                                 "such as eu-central-1, eu-west-1 or us-east-1") from None
            raise


def check_account(aws: Aws, allow_management: bool):
    try:
        org = aws.session.client("organizations").describe_organization()["Organization"]
    except Exception:  # not in an organization, or no permission to look: nothing to check
        return
    if org.get("MasterAccountId") == aws.account and not allow_management:
        raise SystemExit("This is the organization's management account: deploy the proof of concept in a sandbox or "
                         "member account (or pass --allow-management-account)")


def ensure_bucket(aws: Aws, name: str | None) -> tuple[str, bool]:
    bucket = name or f"{PREFIX}-poc-{aws.account}-{aws.region}"
    try:
        aws.s3.head_bucket(Bucket=bucket)
        return bucket, False
    except aws.s3.exceptions.ClientError as e:
        if e.response["Error"]["Code"] not in ("404", "NoSuchBucket"):
            raise
    say(f"Creating bucket {bucket}")
    kw = {} if aws.region == "us-east-1" else {"CreateBucketConfiguration": {"LocationConstraint": aws.region}}
    aws.s3.create_bucket(Bucket=bucket, **kw)
    aws.s3.put_public_access_block(Bucket=bucket, PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    return bucket, True


def upload(aws: Aws, bucket: str, path: Path) -> str:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    key = f"{PREFIX}/package-{digest}.zip"  # a new key for new content: the Runtime update picks it up
    try:
        aws.s3.head_object(Bucket=bucket, Key=key)
        say(f"Package already in s3://{bucket}/{key}")
    except aws.s3.exceptions.ClientError:
        say(f"Uploading s3://{bucket}/{key}")
        aws.s3.upload_file(str(path), bucket, key, ExtraArgs={"ServerSideEncryption": "AES256"})
    return key


def trust(principal: str, account: str, source_arn: str) -> dict:
    return {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Principal": {"Service": principal}, "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": account}, "ArnLike": {"aws:SourceArn": source_arn}}}]}


def ensure_role(aws: Aws, name: str, trust_policy: dict, policy: dict, description: str) -> tuple[str, bool]:
    created = False
    try:
        arn = aws.iam.get_role(RoleName=name)["Role"]["Arn"]
        aws.iam.update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(trust_policy))
    except aws.iam.exceptions.NoSuchEntityException:
        say(f"Creating role {name}")
        arn = aws.iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(trust_policy),
                                  Description=description, MaxSessionDuration=3600,
                                  Tags=[{"Key": "project", "Value": PREFIX}])["Role"]["Arn"]
        created = True
    aws.iam.put_role_policy(RoleName=name, PolicyName="access", PolicyDocument=json.dumps(policy))
    return arn, created


def runtime_role_policy(aws: Aws) -> dict:
    a, r = aws.account, aws.region
    return {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
                                       "logs:DescribeLogStreams"],
         "Resource": [f"arn:aws:logs:{r}:{a}:log-group:/aws/bedrock-agentcore/runtimes/*",
                      f"arn:aws:logs:{r}:{a}:log-group:/aws/bedrock-agentcore/runtimes/*:log-stream:*"]},
        {"Effect": "Allow", "Action": "logs:DescribeLogGroups", "Resource": f"arn:aws:logs:{r}:{a}:log-group:*"},
        {"Effect": "Allow", "Action": ["xray:PutTraceSegments", "xray:PutTelemetryRecords",
                                       "xray:GetSamplingRules", "xray:GetSamplingTargets"], "Resource": "*"},
        {"Effect": "Allow", "Action": "cloudwatch:PutMetricData", "Resource": "*",
         "Condition": {"StringEquals": {"cloudwatch:namespace": "bedrock-agentcore"}}},
        {"Effect": "Allow", "Action": ["bedrock-agentcore:GetWorkloadAccessToken",
                                       "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                                       "bedrock-agentcore:GetWorkloadAccessTokenForUserId"],
         "Resource": [f"arn:aws:bedrock-agentcore:{r}:{a}:workload-identity-directory/default",
                      f"arn:aws:bedrock-agentcore:{r}:{a}:workload-identity-directory/default/workload-identity/"
                      f"{RUNTIME_NAME}-*"]}]}


def paginate(call, key: str, **kw):
    token = None
    while True:
        page = call(**kw, **({"nextToken": token} if token else {}))
        yield from page.get(key, [])
        token = page.get("nextToken")
        if not token:
            return


def wait(get, ready=("READY",), failed=(), what="", timeout=900):
    started, last = time.time(), None
    while True:
        r = get()
        status = r["status"]
        if status != last:
            say(f"  {what}: {status}")
            last = status
        if status in ready:
            return r
        if status in failed or status.endswith("FAILED") or status.endswith("UNSUCCESSFUL"):
            reasons = r.get("failureReason") or r.get("statusReasons")
            raise SystemExit(f"{what} {status}: {reasons}")
        if time.time() - started > timeout:
            raise SystemExit(f"{what} still {status} after {timeout} s")
        time.sleep(8)


def retry_iam(fn, what: str, tries: int = 8):
    """A role created a few seconds ago is not yet visible everywhere: AgentCore refuses it for a short while."""
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # botocore ClientError: ValidationException / AccessDeniedException
            text = str(e)
            if i == tries - 1 or not any(s in text for s in ("role", "Role", "assume", "AccessDenied", "not authorized")):
                raise
            say(f"  {what}: waiting for the new role to propagate ({e.__class__.__name__})")
            time.sleep(10)


def runtime_url(region: str, arn: str, qualifier: bool = False) -> str:
    enc = arn.replace(":", "%3A").replace("/", "%2F")
    return f"https://bedrock-agentcore.{region}.amazonaws.com/runtimes/{enc}/invocations" + \
        ("?qualifier=DEFAULT" if qualifier else "")


def ensure_runtime(aws: Aws, role_arn: str, bucket: str, key: str) -> dict:
    artifact = {"codeConfiguration": {"code": {"s3": {"bucket": bucket, "prefix": key}},
                                      "runtime": "PYTHON_3_13", "entryPoint": ["main.py"]}}
    common = dict(agentRuntimeArtifact=artifact, roleArn=role_arn, networkConfiguration={"networkMode": "PUBLIC"},
                  protocolConfiguration={"serverProtocol": "MCP"},
                  description="Carbon estimate MCP server: what AWS Sustainability will report (proof of concept)")
    existing = next((r for r in paginate(aws.ac.list_agent_runtimes, "agentRuntimes")
                     if r["agentRuntimeName"] == RUNTIME_NAME), None)
    if existing:
        rid = existing["agentRuntimeId"]
        current = aws.ac.get_agent_runtime(agentRuntimeId=rid)
        s3 = current.get("agentRuntimeArtifact", {}).get("codeConfiguration", {}).get("code", {}).get("s3", {})
        if s3.get("prefix") == key and current["status"] == "READY":
            say(f"Runtime {RUNTIME_NAME} already runs this package")
            return current
        say(f"Updating runtime {RUNTIME_NAME}")
        retry_iam(lambda: aws.ac.update_agent_runtime(agentRuntimeId=rid, **common), "runtime")
    else:
        say(f"Creating runtime {RUNTIME_NAME}")
        rid = retry_iam(lambda: aws.ac.create_agent_runtime(agentRuntimeName=RUNTIME_NAME, **common),
                        "runtime")["agentRuntimeId"]
    return wait(lambda: aws.ac.get_agent_runtime(agentRuntimeId=rid), what="runtime")


def ensure_gateway(aws: Aws, role_arn: str) -> dict:
    existing = next((g for g in paginate(aws.ac.list_gateways, "items") if g["name"] == GATEWAY_NAME), None)
    if existing:
        gid = existing["gatewayId"]
    else:
        say(f"Creating gateway {GATEWAY_NAME}")
        gid = retry_iam(lambda: aws.ac.create_gateway(
            name=GATEWAY_NAME, roleArn=role_arn, protocolType="MCP", authorizerType="AWS_IAM",
            protocolConfiguration={"mcp": {"instructions": guidance()}},
            exceptionLevel="DEBUG",  # detailed errors back to the caller: for the proof of concept only
            description="Carbon estimate tools for agents (proof of concept)"), "gateway")["gatewayId"]
    return wait(lambda: aws.ac.get_gateway(gatewayIdentifier=gid), what="gateway")


def ensure_target(aws: Aws, gateway_id: str, runtime: dict, resync: bool) -> dict:
    config = {"mcp": {"mcpServer": {"endpoint": runtime_url(aws.region, runtime["agentRuntimeArn"])}}}
    creds = [{"credentialProviderType": "GATEWAY_IAM_ROLE",
              "credentialProvider": {"iamCredentialProvider": {"service": "bedrock-agentcore", "region": aws.region}}}]
    existing = next((t for t in paginate(aws.ac.list_gateway_targets, "items", gatewayIdentifier=gateway_id)
                     if t["name"] == TARGET_NAME), None)
    get = lambda tid: aws.ac.get_gateway_target(gatewayIdentifier=gateway_id, targetId=tid)  # noqa: E731

    def synchronize(tid):
        aws.ac.synchronize_gateway_targets(gatewayIdentifier=gateway_id, targetIdList=[tid])
        for _ in range(10):  # the status leaves READY a moment after the call returns
            if get(tid)["status"] != "READY":
                return
            time.sleep(2)

    if existing:
        tid = existing["targetId"]
        if resync or get(tid)["status"] != "READY":
            say("Synchronizing the gateway's tool list with the runtime")
            synchronize(tid)
    else:
        say(f"Creating gateway target {TARGET_NAME} (the gateway lists the runtime's tools)")
        tid = retry_iam(lambda: aws.ac.create_gateway_target(
            gatewayIdentifier=gateway_id, name=TARGET_NAME, targetConfiguration=config,
            credentialProviderConfigurations=creds,
            description="The carbon-estimate server on AgentCore Runtime"), "target")["targetId"]
    for attempt in range(3):  # a new gateway role can fail the first listing: synchronize again
        try:
            return wait(lambda: get(tid), ready=("READY",), what="target")
        except SystemExit as e:
            if attempt == 2:
                raise
            say(f"  {e}; retrying in 20 s")
            time.sleep(20)
            synchronize(tid)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--model", required=True, help="model.json from fit (converted here; spend stays here)")
    p.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"),
                   help="Region for the Runtime and Gateway (default: $AWS_REGION, else us-east-1)")
    p.add_argument("--ops-agent-region", default="us-east-1", help="Region of your Ops Agent (DevOps Agent) "
                   "space, for its role's trust policy (default us-east-1)")
    p.add_argument("--bucket", help="existing bucket for the package (default: one created for the PoC)")
    p.add_argument("--state", default="~/carbon-mcp-poc.json")
    p.add_argument("--work", default=os.path.join(tempfile.gettempdir(), "carbon-mcp-build"),
                   help="build folder (default under /tmp: CloudShell's home holds 1 GB)")
    p.add_argument("--build-only", action="store_true", help="build the arm64 package and stop")
    p.add_argument("--allow-management-account", action="store_true")
    args = p.parse_args(argv)
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    package = build_package(Path(args.model), work)
    if args.build_only:
        say(f"Built {package}")
        return 0

    aws = Aws(args.region)
    check_account(aws, args.allow_management_account)
    state_path = Path(args.state).expanduser()
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    state.update(region=aws.region, account=aws.account)

    bucket, created_bucket = ensure_bucket(aws, args.bucket)
    state["bucket"], state["created_bucket"] = bucket, state.get("created_bucket", False) or created_bucket
    key = upload(aws, bucket, package)
    state["package_key"] = key

    a, r = aws.account, aws.region
    runtime_role, new1 = ensure_role(
        aws, f"CarbonMcpRuntime-{r}",
        trust("bedrock-agentcore.amazonaws.com", a, f"arn:aws:bedrock-agentcore:{r}:{a}:*"),
        runtime_role_policy(aws), "Carbon estimate MCP server on AgentCore Runtime: logs, traces, metrics")
    gateway_role, new2 = ensure_role(
        aws, f"CarbonMcpGateway-{r}",
        trust("bedrock-agentcore.amazonaws.com", a, f"arn:aws:bedrock-agentcore:{r}:{a}:*"),
        {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "bedrock-agentcore:InvokeAgentRuntime",
                                                 "Resource": f"arn:aws:bedrock-agentcore:{r}:{a}:runtime/{RUNTIME_NAME}-*"}]},
        "AgentCore Gateway for the carbon estimate tools: invokes their Runtime only")
    state["roles"] = {"runtime": runtime_role, "gateway": gateway_role}
    state_path.write_text(json.dumps(state, indent=2))
    if new1 or new2:
        time.sleep(10)

    runtime = ensure_runtime(aws, runtime_role, bucket, key)
    updated = runtime.get("agentRuntimeVersion") != state.get("runtime_version")
    state.update(runtime_id=runtime["agentRuntimeId"], runtime_arn=runtime["agentRuntimeArn"],
                 runtime_version=runtime.get("agentRuntimeVersion"))
    state_path.write_text(json.dumps(state, indent=2))

    gateway = ensure_gateway(aws, gateway_role)
    state.update(gateway_id=gateway["gatewayId"], gateway_arn=gateway["gatewayArn"], gateway_url=gateway["gatewayUrl"])
    ops_role, _ = ensure_role(
        aws, f"CarbonMcpOpsAgent-{r}",
        trust("aidevops.amazonaws.com", a, f"arn:aws:aidevops:{args.ops_agent_region}:{a}:service/*"),
        {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "bedrock-agentcore:InvokeGateway",
                                                 "Resource": gateway["gatewayArn"]}]},
        "Ops Agent (DevOps Agent) signs its calls to the carbon estimate gateway with this role")
    state["roles"]["ops_agent"] = ops_role
    state_path.write_text(json.dumps(state, indent=2))

    target = ensure_target(aws, gateway["gatewayId"], runtime, resync=updated)
    state["target_id"] = target["targetId"]
    state_path.write_text(json.dumps(state, indent=2))

    say(f"\nDeployed. State in {state_path}\n")
    say("Check it from here:")
    say("  python mcp_server/smoke_test.py --via runtime    # the server itself")
    say("  python mcp_server/smoke_test.py --via gateway    # through the gateway, as Ops Agent calls it\n")
    say("Register it in Ops Agent (DevOps Agent console > Capability Providers > MCP Server > Register):")
    say("  Name:            carbon-estimate")
    say(f"  Endpoint URL:    {gateway['gatewayUrl']}")
    say("  Authorization:   AWS SigV4")
    say(f"  IAM role:        {ops_role}")
    say(f"  AWS Region:      {aws.region}")
    say("  Service Name:    bedrock-agentcore")
    say("Then Agent Space > Capabilities > MCP Servers > Add, select these tools (all read-only):")
    say("  " + ", ".join(f"{TARGET_NAME}___{t}" for t in TOOLS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
