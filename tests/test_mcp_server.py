"""The MCP server as an agent sees it: the tools over the protocol, in-process and over HTTP."""
import json
import logging
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "mcp_server")]
import aws_carbon_model as m  # noqa: E402
import test_instance_hours as t  # noqa: E402

mcp_sdk = pytest.importorskip("mcp")
anyio = pytest.importorskip("anyio")  # an mcp dependency: skip with it, rather than fail collection without it
from mcp import Client  # noqa: E402

import main as server  # noqa: E402
import smoke_test  # noqa: E402

RDS = {"region": "eu-west-1", "service": "RDS", "monthly_spend_usd": 500, "item": "database"}
APP = {"region": "eu-west-3", "instance": "m7i.xlarge", "monthly_hours": 1460, "item": "app servers"}
S3 = {"region": "eu-west-3", "service": "S3 Standard", "monthly_spend_usd": 120}
CDN = {"region": "global", "service": "AmazonCloudFront", "monthly_spend_usd": 50}  # the fixture has no CloudFront


@pytest.fixture(scope="module")
def model_path(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("srv")
    carbon, spend = t.make_data()
    carbon.to_csv(tmp / "carbon.csv", index=False)
    spend.to_csv(tmp / "spend.csv", index=False)
    logging.disable(logging.WARNING)
    m.main(["fit", "--data", str(tmp), "--out", str(tmp / "model"), "--bootstrap", "20", "--folds", "3", "--months", "0"])
    logging.disable(logging.NOTSET)
    return tmp / "model" / "model.json"


@pytest.fixture(autouse=True)
def loaded(model_path):
    server.MODEL.clear()
    server.MODEL.update(server.load_model(model_path))  # the full model, converted on load
    yield
    server.MODEL.clear()


def call(name, args=None):
    async def go():
        async with Client(server.mcp) as c:
            r = await c.call_tool(name, args or {})
            text = " ".join(getattr(x, "text", "") for x in r.content)
            return r.structured_content, bool(r.is_error), text
    return anyio.run(go)


def test_the_server_holds_no_spend(model_path):
    full = json.loads(model_path.read_text())
    assert server.MODEL["runtime"] and server.MODEL["feature_spend"] != full["feature_spend"]
    assert all(0 <= v <= 1 for v in server.MODEL["feature_spend"].values())
    data, err, _ = call("model_info")
    assert not err and isinstance(data["accounts"], str)  # a band, not a count


def test_six_read_only_tools_and_the_guidance():
    async def go():
        async with Client(server.mcp) as c:
            return (await c.list_tools()).tools, c.instructions
    tools, instructions = anyio.run(go)
    assert {x.name for x in tools} == {"estimate_project", "compare_projects", "compare_regions",
                                       "lookup_coefficient", "list_services", "model_info"}
    assert all(x.annotations.read_only_hint and not x.annotations.destructive_hint for x in tools)
    assert not any("$ref" in json.dumps(x.input_schema) or "$defs" in x.input_schema for x in tools)
    line = next(x for x in tools if x.name == "estimate_project").input_schema["properties"]["lines"]
    assert "region" in json.dumps(line) and "monthly_hours" in json.dumps(line)
    assert "older instance families" in instructions and "range" in instructions


def test_an_estimate_comes_with_its_range_basis_and_sources():
    data, err, _ = call("estimate_project", {"lines": [APP, RDS, S3]})
    assert not err
    total = data["total"]
    assert total["range_kg"][0] <= total["total_kg"] <= total["range_kg"][1]
    assert total["total_kg"] == pytest.approx(sum(d["total_kg"] for d in data["lines"]), abs=0.01)
    assert [d["item"] for d in data["lines"]] == ["app servers", "database", ""]
    assert data["lines"][0]["instance"] == "m7i.xlarge" and data["lines"][1]["service"] == "AmazonRDS"
    assert all(d["source"] for d in data["lines"])
    assert data["basis"]["carbon_model_version"] == "v3.0.1" and "location-based" in data["summary"]


def test_a_project_csv_gives_the_same_estimate():
    csv = ("region,service,monthly_spend_usd,instance,monthly_hours\n"
           "eu-west-1,AmazonRDS,500,,\neu-west-3,,,m7i.xlarge,1460\n")
    from_csv, err, _ = call("estimate_project", {"calculator_csv": csv})
    from_lines, _, _ = call("estimate_project", {"lines": [RDS, APP]})
    assert not err and from_csv["total"]["total_kg"] == pytest.approx(from_lines["total"]["total_kg"])


def test_the_change_is_the_line_that_changed():
    base, _, _ = call("estimate_project", {"lines": [APP, RDS]})
    data, err, _ = call("compare_projects", {"base": [APP, RDS], "proposed": [APP, {**RDS, "monthly_spend_usd": 1000}]})
    assert not err
    rds = base["lines"][1]["total_kg"]
    assert data["change"]["total_kg"] == pytest.approx(rds, abs=0.002)
    lo, hi = data["change"]["range_kg"]
    assert lo <= data["change"]["total_kg"] <= hi
    assert hi - lo < base["total"]["range_kg"][1] - base["total"]["range_kg"][0] + rds  # shared uncertainty cancels
    assert data["by_line"][0]["line"] == "eu-west-1 AmazonRDS"


def test_a_comparison_without_an_instance_line():
    """predict_project gives an "instance" column only for an instance line, so a spend-only project has none."""
    data, err, text = call("compare_projects", {"base": [RDS, S3],
                                                "proposed": [{**RDS, "monthly_spend_usd": 250}, S3]})
    assert not err, text
    assert data["change"]["total_kg"] < 0
    assert data["by_line"][0]["line"] == "eu-west-1 AmazonRDS"
    assert [d["change_kg"] for d in data["by_line"] if d["line"].startswith("eu-west-3")] == [0.0]


def test_regions_come_lowest_first_each_the_sum_of_its_lines():
    data, err, _ = call("compare_regions", {"lines": [RDS, S3], "regions": ["eu-west-1", "eu-west-3", "Stockholm"]})
    assert not err
    totals = [r["total_kg"] for r in data["regions"]]
    assert totals == sorted(totals) and len(totals) == 3
    prior = {r["region"]: r["multiplier_from_grid_prior"] for r in data["regions"]}
    assert prior["eu-north-1"] and not prior["eu-west-1"]
    for r in data["regions"]:
        moved = call("estimate_project", {"lines": [{**RDS, "region": r["region"]}, {**S3, "region": r["region"]}]})
        assert r["total_kg"] == pytest.approx(moved[0]["total"]["total_kg"])


def test_a_coefficient_scales_to_its_line():
    per_hour, err, _ = call("lookup_coefficient", {"region": "eu-west-3", "instance": "m7i.xlarge"})
    assert not err and per_hour["unit"] == "kg CO2e per instance-hour" and per_hour["list_usd_per_hour"] > 0
    line, _, _ = call("estimate_project", {"lines": [APP]})
    assert per_hour["total"] * APP["monthly_hours"] == pytest.approx(line["total"]["total_kg"], rel=1e-3)
    per_usd, err, _ = call("lookup_coefficient", {"region": "Ireland", "service": "aws_db_instance"})
    assert not err and per_usd["service"] == "AmazonRDS" and per_usd["unit"] == "kg CO2e per list-price dollar"


def test_services_can_be_searched():
    data, err, _ = call("list_services", {"search": "rds"})
    assert not err and [s["name"] for s in data["services"]] == ["AmazonRDS"]
    assert data["aliases"]["rds"] == "AmazonRDS"


@pytest.mark.parametrize("args, message", [
    ({"lines": [{**RDS, "region": "Atlantis"}]}, "Unknown Region 'Atlantis'"),
    ({"lines": [{**RDS, "service": "Postgress"}]}, "closest: AmazonRDS"),
    ({"lines": [{"region": "eu-west-1", "instance": "m7i.xlarge"}]}, "needs monthly_hours"),
    ({"lines": [{"region": "eu-west-1", "service": "RDS"}]}, "give monthly_spend_usd"),
    ({"lines": [RDS] * 501}, "At most 500 lines"),
    ({}, "at least one line"),
    ({"calculator_csv": "hello\nworld\n"}, "not a Pricing Calculator export"),
    ({"calculator_csv": "region,service,monthly_spend_usd\neu-west-1,AmazonRDS,\n"},  # a blank cell, read as NaN
     "line 1: give monthly_spend_usd"),
    ({"lines": [CDN]}, "the model has no CloudFront coefficient"),
])
def test_bad_input_is_a_tool_error_the_agent_can_read(args, message):
    _, err, text = call("estimate_project", args)
    assert err and message in text


def test_a_coefficient_needs_one_of_service_or_instance():
    _, err, text = call("lookup_coefficient", {"region": "eu-west-1"})
    assert err and "either service or instance" in text


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_over_http_as_the_runtime_runs_it(model_path, tmp_path, capsys):
    """The server as AgentCore Runtime starts it, called by the smoke test as Ops Agent would call it."""
    port = _free_port()
    log = (tmp_path / "server.log").open("w")
    proc = subprocess.Popen([sys.executable, str(ROOT / "mcp_server" / "main.py"), "--port", str(port),
                             "--host", "127.0.0.1"], env={**os.environ, "CARBON_MODEL": str(model_path)},
                            stdout=log, stderr=subprocess.STDOUT)
    try:
        for _ in range(60):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/ping", timeout=1) as r:
                    assert json.load(r) == {"status": "Healthy"}
                    break
            except OSError:
                time.sleep(0.25)
        else:
            pytest.fail("the server did not start: " + (tmp_path / "server.log").read_text())
        assert smoke_test.main(["--url", f"http://127.0.0.1:{port}/mcp"]) == 0, capsys.readouterr().out
    finally:
        proc.terminate()
        proc.wait(10)
    logged = (tmp_path / "server.log").read_text()
    assert "tool=estimate_project" in logged and "database" not in logged and "AmazonRDS" not in logged


def test_the_ops_agent_skill_names_the_tools_as_the_gateway_lists_them():
    import re
    text = (ROOT / "mcp_server" / "skill" / "carbon-estimate" / "SKILL.md").read_text()
    front = text.split("---")[1]
    name = re.search(r"^name: (.+)$", front, re.M)[1]
    description = " ".join(front.split("description:", 1)[1].split())
    assert re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", name) and 100 <= len(description) <= 1024
    named = set(re.findall(r"carbon___(\w+)", text))
    assert named == {t.name for t in anyio.run(_tools)}


async def _tools():
    async with Client(server.mcp) as c:
        return (await c.list_tools()).tools
