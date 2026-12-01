"""Pricing Calculator workload estimates read by API: usage lines valued as the pull values usage."""
import json
import sys
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import aws_carbon_model as m  # noqa: E402

EID = "0f0e0d0c-0b0a-4908-8706-050403020100"


class Session:
    def __init__(self):
        kw = dict(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y")
        self.clients = {n: boto3.Session(**kw).client(n) for n in ("bcm-pricing-calculator", "pricing")}
        self.stubs = {n: Stubber(c) for n, c in self.clients.items()}

    def client(self, name, **_):
        return self.clients[name]


def item(svc, ut, amount, cost, location="Europe (Paris)", status="VALID", group="web"):
    return {"serviceCode": svc, "usageType": ut, "operation": "", "location": location, "group": group,
            "quantity": {"amount": amount, "unit": "Hrs"}, "cost": cost, "currency": "USD", "status": status}


MODEL = {"features": ["AmazonEC2:compute", "AmazonEC2:ebs", "AmazonRDS", "AWSELB", "AmazonCloudFront", "awswaf"],
         "component_feature": {}, "ec2_hour_price": {"features": {"AmazonEC2:compute": {"all": 0.03}}}}


def run(tmp_path, rate="BEFORE_DISCOUNTS", model=MODEL, extra=()):
    s = Session()
    pc = s.stubs["bcm-pricing-calculator"]
    pc.add_response("get_workload_estimate", {"id": EID, "name": "new-web-app", "status": "VALID", "rateType": rate,
                                              "totalCost": 1.0, "costCurrency": "USD"}, {"identifier": EID})
    pc.add_response("list_workload_estimate_usage", {"items": [
        item("AmazonEC2", "EUW3-BoxUsage:m7i.xlarge", 1460, 400.0),
        item("AmazonEC2", "EUW3-EBS:VolumeUsage.gp3", 200, 18.56),
        item("AmazonRDS", "EUW3-InstanceUsage:db.r6g.large", 730, 520.0),           # SQL Server, at AWS's cost
        item("AmazonRDSOCPULicenseFees", "EUW3-SQLServerLicenseUsage", 2920, 700.0),  # its license, on its own
        item("AWSELB", "EUW3-LoadBalancerUsage", 730, 18.40),                        # Application Load Balancer
        item("AmazonCloudFront", "EU-DataTransfer-Out-Bytes", 1000, 85.0, location="Europe"),
        item("AWSELB", "LoadBalancerUsage", 730, 16.43, location="us-east-1", group="dr"),
        item("AmazonEC2", "EUW3-Bogus", 1, 1.0, status="INVALID"), *extra]}, {"workloadEstimateId": EID})
    pc.activate()
    s.stubs["pricing"].activate()  # every price is cached below: no request
    cache = tmp_path / "prices.json"
    cache.write_text(json.dumps({"_version": m.PRICE_CACHE_VERSION,
                                 "AmazonEC2|EUW3-EBS:VolumeUsage.gp3": 0.0928,
                                 "AmazonRDS|EUW3-InstanceUsage:db.r6g.large": 0.26,
                                 "AmazonRDSOCPULicenseFees|EUW3-SQLServerLicenseUsage": 0.24,
                                 "AWSELB|EUW3-LoadBalancerUsage": 0.0135, "AWSELB|LoadBalancerUsage": 0.0125,
                                 "AmazonCloudFront|EU-DataTransfer-Out-Bytes": 0.085,
                                 "awswaf|EUW3-RequestV2-Tier1": 6e-7, "awswaf|EUW3-RuleV2": 0.00137}))
    out = m.estimate_project(s, EID, model, cache)
    pc.assert_no_pending_responses()
    return out


def test_estimate_lines_are_valued_as_the_pull_values_usage(tmp_path):
    out = run(tmp_path)
    inst = out[out["instance"].fillna("") != ""]
    assert inst[["region", "instance", "monthly_hours"]].values.tolist() == [["eu-west-3", "m7i.xlarge", 1460]]
    by = out[out["instance"].fillna("") == ""].groupby(["region", "service"])["monthly_spend_usd"].sum()
    assert by[("eu-west-3", "AmazonEC2:ebs")] == pytest.approx(200 * 0.0928)
    assert by[("eu-west-3", "AmazonRDS")] == pytest.approx(730 * 0.26)  # the SQL Server license priced out
    assert by[("eu-west-3", "AWSELB")] == pytest.approx(18.40)  # AWS's own cost, not the cheapest load balancer
    assert by[("us-east-1", "AWSELB")] == pytest.approx(16.43)
    assert by[("global", "AmazonCloudFront")] == pytest.approx(85.0)
    assert not out["service"].str.contains("License").any()  # left out with the invalid line
    assert set(out["item"]) >= {"web", "dr", "web EUW3-BoxUsage:m7i.xlarge"}


def test_discounted_rates_keep_the_price_list(tmp_path):
    by = run(tmp_path, rate="AFTER_DISCOUNTS").groupby(["region", "service"])["monthly_spend_usd"].sum()
    assert by[("eu-west-3", "AWSELB")] == pytest.approx(730 * 0.0135)  # no public cost to take from the estimate


def test_waf_follows_the_model_basis(tmp_path):
    waf = [item("awswaf", "EUW3-RequestV2-Tier1", 2e9, 1200.0), item("awswaf", "EUW3-RuleV2", 7300, 10.0)]
    out = run(tmp_path, model={**MODEL, "waf_basis": "requests", "features": MODEL["features"] + ["awswaf:requests"]},
              extra=waf)
    w = out[out["service"].str.startswith("awswaf")]
    assert set(w["service"]) == {"awswaf:requests"} and w["monthly_spend_usd"].sum() == pytest.approx(2e9 * 0.6e-6)


def test_locations_and_prefixes_resolve_to_regions():
    names = m.region_codes()
    assert m._estimate_region("AWSELB", "Europe (Paris)", "EUW3-LoadBalancerUsage", names) == "eu-west-3"
    assert m._estimate_region("AWSELB", "eu-west-3", "x", names) == "eu-west-3"
    assert m._estimate_region("AWSELB", "", "EUC1-LoadBalancerUsage", names) == "eu-central-1"
    assert m._estimate_region("AWSELB", None, "LoadBalancerUsage", names) == "us-east-1"
    assert m._estimate_region("AmazonCloudFront", "Europe", "EU-DataTransfer-Out-Bytes", names) == "global"
    assert m._estimate_region("AWSELB", "", "ZZZ9-LoadBalancerUsage", names) is None


def test_list_estimates():
    s = Session()
    s.stubs["bcm-pricing-calculator"].add_response("list_workload_estimates", {"items": [
        {"id": EID, "name": "new-web-app", "status": "VALID", "rateType": "BEFORE_DISCOUNTS", "totalCost": 1612.0}]})
    s.stubs["bcm-pricing-calculator"].activate()
    out = m.list_workload_estimates(s)
    assert out[["id", "name", "rateType"]].values.tolist() == [[EID, "new-web-app", "BEFORE_DISCOUNTS"]]


def test_predict_needs_one_source(tmp_path):
    with pytest.raises(SystemExit, match="--project FILE or --estimate ID"):
        m.main(["predict", "--model", str(tmp_path / "model.json")])
