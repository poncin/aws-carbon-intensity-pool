"""The deployment package, and deploy.py and teardown.py against AWS API models: every call they make is checked
against botocore's service definitions (names and shapes of parameters), with made-up answers, no AWS account."""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "mcp_server")]
boto3 = pytest.importorskip("boto3")
from botocore.exceptions import ClientError  # noqa: E402
from botocore.validate import validate_parameters  # noqa: E402

import deploy  # noqa: E402
import teardown  # noqa: E402
import test_mcp_server  # noqa: E402

model_path = test_mcp_server.model_path  # the fitted fixture model
ACCOUNT, REGION = "111122223333", "us-east-1"


@pytest.fixture
def work(tmp_path):
    """A build folder whose dependency layer exists already (empty): the package is built without pip."""
    import hashlib
    reqs = (ROOT / "mcp_server" / "requirements.txt").read_text()
    for platform in ("manylinux2014_aarch64", "local"):
        (tmp_path / f"deps-{platform}-{hashlib.sha256(reqs.encode()).hexdigest()[:10]}").mkdir()
    return tmp_path


def test_the_package_holds_the_server_and_no_spend(model_path, work):
    zpath = deploy.build_package(model_path, work)
    with zipfile.ZipFile(zpath) as z:
        names = set(z.namelist())
        assert {"main.py", "aws_carbon_model.py", "grid/grid_intensity.csv", "runtime_model.json"} <= names
        assert not any(n.endswith((".pyc", "model.json")) and n != "runtime_model.json" for n in names)
        assert not any("coefficients" in n for n in names)
        rt = json.loads(z.read("runtime_model.json"))
        assert rt["runtime"] and all(0 <= v <= 1 for v in rt["feature_spend"].values())
        assert all((i.external_attr >> 16) & 0o777 in (0o644, 0o755) for i in z.infolist())
    assert deploy.build_package(model_path, work).read_bytes() == zpath.read_bytes()  # same content, same zip


def test_the_package_runs_as_the_runtime_starts_it(model_path, work, tmp_path, capsys):
    """Unzipped and started with `python main.py`, no arguments, from another folder: the Runtime's contract."""
    zpath = deploy.build_package(model_path, work, platform=None)
    app = tmp_path / "app"
    with zipfile.ZipFile(zpath) as z:
        z.extractall(app)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if k != "CARBON_MODEL"}
    env["PYTHONPATH"] = ""  # the package's own aws_carbon_model.py, not the repository's
    proc = subprocess.Popen([sys.executable, str(app / "main.py"), "--port", str(port), "--host", "127.0.0.1"],
                            cwd=tmp_path, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/ping", timeout=1).close()
                break
            except OSError:
                time.sleep(0.25)
        import smoke_test
        assert smoke_test.main(["--url", f"http://127.0.0.1:{port}/mcp"]) == 0, capsys.readouterr().out
    finally:
        proc.terminate()
        proc.wait(10)


def test_the_guidance_is_read_without_the_sdk():
    import main
    assert deploy.guidance() == main.GUIDANCE


# ---------------------------------------------------------------------------
# AWS calls, checked against the service models
# ---------------------------------------------------------------------------

def check_enums(value, shape, where):
    """botocore leaves enum values to the service: check them here too."""
    if shape.type_name == "structure" and isinstance(value, dict):
        for k, v in value.items():
            check_enums(v, shape.members[k], f"{where}.{k}")
    elif shape.type_name == "list":
        for v in value:
            check_enums(v, shape.member, where)
    elif shape.type_name == "map":
        for v in value.values():
            check_enums(v, shape.value, where)
    elif getattr(shape, "enum", None):
        assert value in shape.enum, f"{where}: {value!r} is not one of {shape.enum}"


class FakeClient:
    """Validates each call against the real service model, records it, and answers from a handler."""

    def __init__(self, service, handler, calls):
        self.real = boto3.client(service, region_name=REGION, aws_access_key_id="x", aws_secret_access_key="x")
        self.exceptions, self.meta = self.real.exceptions, self.real.meta
        self.service, self.handler, self.calls = service, handler, calls

    def __getattr__(self, name):
        if name in ("upload_file",):
            return lambda *a, **k: self.calls.append((self.service, name, k))
        if name == "get_paginator":
            return lambda op: type("P", (), {"paginate": lambda _s, **kw: [getattr(self, op)(**kw)]})()
        op = self.real.meta.method_to_api_mapping.get(name)
        if op is None:
            raise AttributeError(name)

        def call(**kwargs):
            shape = self.real.meta.service_model.operation_model(op).input_shape
            validate_parameters(kwargs, shape)
            check_enums(kwargs, shape, name)
            self.calls.append((self.service, name, kwargs))
            return self.handler(self, name, kwargs)
        return call


def not_found(client, code="ResourceNotFoundException"):
    exc = getattr(client.exceptions, code, None) or ClientError
    return exc({"Error": {"Code": code, "Message": f"{code} (test)"}}, "op")


class World:
    """Just enough of an account for deploy and teardown to run against."""

    def __init__(self):
        self.calls, self.roles, self.objects, self.runtimes, self.gateways, self.targets = [], {}, set(), {}, {}, {}

    def handler(self, c, name, kw):
        arn = f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}"
        match c.service, name:
            case "sts", "get_caller_identity":
                return {"Account": ACCOUNT}
            case "organizations", "describe_organization":
                raise not_found(c, "AWSOrganizationsNotInUseException")
            case "s3", "head_bucket":
                if not self.objects:
                    raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")
                return {}
            case "s3", "head_object":
                if kw["Key"] not in self.objects:
                    raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
                return {}
            case "s3", "create_bucket":
                self.objects.add("")
                return {}
            case "s3", "list_objects_v2":
                return {"Contents": [{"Key": k} for k in self.objects if k]}
            case "iam", "get_role":
                if kw["RoleName"] not in self.roles:
                    raise not_found(c, "NoSuchEntityException")
                return {"Role": {"Arn": self.roles[kw["RoleName"]]}}
            case "iam", "create_role":
                self.roles[kw["RoleName"]] = f"arn:aws:iam::{ACCOUNT}:role/{kw['RoleName']}"
                return {"Role": {"Arn": self.roles[kw["RoleName"]]}}
            case "iam", "list_role_policies":
                return {"PolicyNames": ["access"]}
            case "iam", "delete_role":
                self.roles.pop(kw["RoleName"])
                return {}
            case "bedrock-agentcore-control", "list_agent_runtimes":
                return {"agentRuntimes": [{"agentRuntimeName": r["agentRuntimeName"], "agentRuntimeId": i}
                                          for i, r in self.runtimes.items()]}
            case "bedrock-agentcore-control", "create_agent_runtime" | "update_agent_runtime":
                rid = kw.get("agentRuntimeId") or f"{kw['agentRuntimeName']}-AbCdEf1234"
                old = self.runtimes.get(rid, {"agentRuntimeName": kw.get("agentRuntimeName"), "agentRuntimeVersion": "0"})
                self.runtimes[rid] = {**old, "agentRuntimeId": rid, "agentRuntimeArn": f"{arn}:runtime/{rid}",
                                      "agentRuntimeVersion": str(int(old["agentRuntimeVersion"]) + 1),
                                      "agentRuntimeArtifact": kw["agentRuntimeArtifact"], "status": "READY"}
                return {"agentRuntimeId": rid, "agentRuntimeArn": f"{arn}:runtime/{rid}"}
            case "bedrock-agentcore-control", "get_agent_runtime":
                if kw["agentRuntimeId"] not in self.runtimes:
                    raise not_found(c)
                return self.runtimes[kw["agentRuntimeId"]]
            case "bedrock-agentcore-control", "delete_agent_runtime":
                self.runtimes.pop(kw["agentRuntimeId"])
                return {}
            case "bedrock-agentcore-control", "list_gateways":
                return {"items": [{"gatewayId": g, "name": v["name"]} for g, v in self.gateways.items()]}
            case "bedrock-agentcore-control", "create_gateway":
                gid = "carbon-estimate-x1y2z3"
                self.gateways[gid] = {"gatewayId": gid, "name": kw["name"], "gatewayArn": f"{arn}:gateway/{gid}",
                                      "gatewayUrl": f"https://{gid}.gateway.bedrock-agentcore.{REGION}.amazonaws.com/mcp",
                                      "status": "READY", "kw": kw}
                return {"gatewayId": gid}
            case "bedrock-agentcore-control", "get_gateway":
                if kw["gatewayIdentifier"] not in self.gateways:
                    raise not_found(c)
                return self.gateways[kw["gatewayIdentifier"]]
            case "bedrock-agentcore-control", "delete_gateway":
                self.gateways.pop(kw["gatewayIdentifier"])
                return {}
            case "bedrock-agentcore-control", "list_gateway_targets":
                return {"items": [{"targetId": t, "name": v["name"]} for t, v in self.targets.items()]}
            case "bedrock-agentcore-control", "create_gateway_target":
                self.targets["TGT123"] = {"targetId": "TGT123", "name": kw["name"], "status": "READY", "kw": kw}
                return {"targetId": "TGT123"}
            case "bedrock-agentcore-control", "get_gateway_target":
                if kw["targetId"] not in self.targets:
                    raise not_found(c)
                return self.targets[kw["targetId"]]
            case "bedrock-agentcore-control", "synchronize_gateway_targets":
                return {"targets": []}
            case "bedrock-agentcore-control", "delete_gateway_target":
                self.targets.pop(kw["targetId"])
                return {}
            case "logs", "describe_log_groups":
                return {"logGroups": [{"logGroupName": f"/aws/bedrock-agentcore/runtimes/{r}-DEFAULT"}
                                      for r in ["carbon_estimate-AbCdEf1234"]]}
        return {}

    def session(self, region_name=None):
        world = self

        class Session:
            def client(self, service, **_):
                return FakeClient(service, world.handler, world.calls)

            def get_available_services(self):
                return ["bedrock-agentcore-control"]
        return Session()


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(boto3.session, "Session", lambda region_name=None: w.session(region_name))
    monkeypatch.setattr(deploy.time, "sleep", lambda s: None)
    monkeypatch.setattr(teardown.time, "sleep", lambda s: None)
    return w


def names(world, service=None):
    return [n for s, n, _ in world.calls if service in (None, s)]


def test_deploy_creates_everything_with_valid_calls(model_path, work, world, tmp_path, capsys):
    state = tmp_path / "state.json"
    assert deploy.main(["--model", str(model_path), "--work", str(work), "--state", str(state), "--region", REGION]) == 0
    st = json.loads(state.read_text())
    assert st["gateway_url"].startswith("https://") and st["runtime_arn"].endswith("carbon_estimate-AbCdEf1234")
    assert set(st["roles"]) == {"runtime", "gateway", "ops_agent"}
    calls = {n: kw for s, n, kw in world.calls}
    art = calls["create_agent_runtime"]
    assert art["protocolConfiguration"] == {"serverProtocol": "MCP"} and "authorizerConfiguration" not in art
    assert art["agentRuntimeArtifact"]["codeConfiguration"]["runtime"] == "PYTHON_3_13"
    assert calls["create_gateway"]["authorizerType"] == "AWS_IAM"
    tgt = calls["create_gateway_target"]
    assert tgt["credentialProviderConfigurations"][0]["credentialProviderType"] == "GATEWAY_IAM_ROLE"
    assert "%3A" in tgt["targetConfiguration"]["mcp"]["mcpServer"]["endpoint"]
    ops = [kw for s, n, kw in world.calls if n == "create_role" and kw["RoleName"].startswith("CarbonMcpOpsAgent")][0]
    trust = json.loads(ops["AssumeRolePolicyDocument"])["Statement"][0]
    assert trust["Principal"] == {"Service": "aidevops.amazonaws.com"}
    assert trust["Condition"]["StringEquals"]["aws:SourceAccount"] == ACCOUNT
    policies = {kw["RoleName"]: json.loads(kw["PolicyDocument"]) for s, n, kw in world.calls if n == "put_role_policy"}
    assert policies[f"CarbonMcpOpsAgent-{REGION}"]["Statement"][0]["Resource"] == st["gateway_arn"]
    out = capsys.readouterr().out
    assert "bedrock-agentcore" in out and "carbon___estimate_project" in out and st["gateway_url"] in out

    world.calls.clear()  # a second run with nothing changed: no create, no update, no synchronization
    world.objects.add(st["package_key"])
    assert deploy.main(["--model", str(model_path), "--work", str(work), "--state", str(state), "--region", REGION]) == 0
    assert not {n for n in names(world) if n.startswith(("create_", "update_agent", "synchronize"))}

    st_path = state
    assert teardown.main(["--state", str(st_path), "--yes"]) == 0  # and it all goes
    assert not world.runtimes and not world.gateways and not world.targets and not world.roles
    assert "delete_bucket" in names(world, "s3") and "delete_log_group" in names(world, "logs")
    assert not st_path.exists() and st_path.with_suffix(".deleted.json").exists()
