"""Cost Explorer + Price List source, against stubbed AWS responses validated by botocore's models."""
import json
import sys
from pathlib import Path

import pytest

boto3 = pytest.importorskip("boto3")
from botocore.stub import Stubber  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import aws_carbon_model as m  # noqa: E402

TP = {"Start": "2026-09-01", "End": "2026-10-01"}
ACCOUNT = "111122223333"


class FakeSession:
    def __init__(self):
        kw = dict(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y")
        self.clients = {name: boto3.Session(**kw).client(name) for name in ("ce", "pricing")}
        self.stubs = {name: Stubber(c) for name, c in self.clients.items()}

    def client(self, name, **_):
        return self.clients[name]


def dims(values):
    return {"DimensionValues": [{"Value": v, "Attributes": {}} for v in values],
            "ReturnSize": len(values), "TotalSize": len(values)}


def groups(rows):
    return {"ResultsByTime": [{"TimePeriod": TP, "Total": {}, "Estimated": False, "Groups": [
        {"Keys": [ACCOUNT, ut], "Metrics": {"UsageQuantity": {"Amount": str(q), "Unit": "N/A"},
                                            "UnblendedCost": {"Amount": str(c), "Unit": "USD"}}}
        for ut, q, c in rows]}], "DimensionValueAttributes": []}


def product(ut, *tiers):
    """A Price List item; tiers are (beginRange, price) pairs."""
    dims_ = {f"R{i}": {"unit": "Hrs", "beginRange": str(b), "endRange": "Inf", "pricePerUnit": {"USD": str(p)}}
             for i, (b, p) in enumerate(tiers)}
    return json.dumps({"product": {"attributes": {"usagetype": ut}},
                       "terms": {"OnDemand": {"T1": {"priceDimensions": dims_}}}})


def test_usage_is_valued_at_public_prices(tmp_path):
    s = FakeSession()
    ce, pr = s.stubs["ce"], s.stubs["pricing"]
    ce.add_response("get_dimension_values", dims(["Usage", "DiscountedUsage", "SavingsPlanCoveredUsage", "Tax", "Credit"]))
    ce.add_response("get_dimension_values", dims(["AmazonEC2", "AmazonRDS", "AmazonCloudFront", "AWSSupportBusiness"]))
    ce.add_response("get_dimension_values", dims(["eu-west-3", "global"]))
    ce.add_response("get_dimension_values", dims(["EUW3-BoxUsage:m5.large", "EUW3-SpotUsage:m5.large",
                                                  "EUW3-EBS:VolumeUsage.gp3", "EUW3-InstanceUsage:db.r5.large", "EUW3-Mystery"]))
    ce.add_response("get_dimension_values", dims(["EU-DataTransfer-Out-Bytes"]))
    ce.add_response("get_cost_and_usage", groups([("EU-DataTransfer-Out-Bytes", 1000, 70)]))          # AmazonCloudFront
    ce.add_response("get_cost_and_usage", groups([("EUW3-BoxUsage:m5.large", 720, 60),                # AmazonEC2
                                                  ("EUW3-SpotUsage:m5.large", 100, 3),
                                                  ("EUW3-EBS:VolumeUsage.gp3", 500, 40),
                                                  ("EUW3-Mystery", 10, 5)]))
    ce.add_response("get_cost_and_usage", groups([("EUW3-InstanceUsage:db.r5.large", 720, 0)]))       # AmazonRDS, RI-covered
    pr.add_response("get_products", {"FormatVersion": "aws_v1", "PriceList": [
        product("EU-DataTransfer-Out-Bytes", (0, 0), (1, 0.085), (10240, 0.08))]})                  # free tier, then paid
    pr.add_response("get_products", {"FormatVersion": "aws_v1", "PriceList": [
        product("EUW3-BoxUsage:m5.large", (0, 0.112)),                                               # Linux
        product("EUW3-BoxUsage:m5.large", (0, 0.204)),                                               # Windows (license)
        product("EUW3-EBS:VolumeUsage.gp3", (0, 0.0928))]})
    pr.add_response("get_products", {"FormatVersion": "aws_v1", "PriceList": [
        product("EUW3-InstanceUsage:db.r5.large", (0, 0.28)),                                        # MySQL
        product("EUW3-InstanceUsage:db.r5.large", (0, 0.53))]})                                      # Oracle, license included
    ce.activate()
    pr.activate()

    out = m.pull_spend_ce(s, "2026-09", "2026-09", tmp_path / "prices.json")
    ce.assert_no_pending_responses()
    pr.assert_no_pending_responses()

    by = out.groupby(["service", "price_basis"])["spend_usd"].sum()
    assert by[("AmazonCloudFront", "list")] == pytest.approx(1000 * 0.085)  # first paid tier
    # Linux price for on-demand and Spot (Spot priced as on-demand), plus EBS
    assert by[("AmazonEC2", "list")] == pytest.approx(720 * 0.112 + 100 * 0.112 + 500 * 0.0928)
    assert by[("AmazonEC2", "billed")] == pytest.approx(5)  # no public price: billed cost, reported
    assert by[("AmazonRDS", "list")] == pytest.approx(720 * 0.28)  # RI-covered usage at the license-free price
    assert "AWSSupportBusiness" not in set(out["service"])
    assert set(out.loc[out["service"] == "AmazonCloudFront", "region"]) == {"global"}
    assert set(out.loc[out["service"] == "AmazonEC2", "bucket"]) == {"EC2"}

    cached = json.loads((tmp_path / "prices.json").read_text())
    assert cached["AmazonEC2|EUW3-SpotUsage:m5.large"] == pytest.approx(0.112)
    assert cached["AmazonEC2|EUW3-Mystery"] is None


def test_list_share_decides_exportability(tmp_path):
    carbon, spend = m.load_csvs(*[_tiny_dataset(tmp_path)])
    ds = m.prepare(carbon, spend, m.Settings(months=None, min_spend=0))
    assert ds.price_basis == "list" and ds.info["list_price_share"] >= 0.95
    spend.loc[spend.index[:len(spend) // 5], "price_basis"] = "billed"
    ds = m.prepare(carbon, spend, m.Settings(months=None, min_spend=0))
    assert ds.price_basis == "partial-list"


def _tiny_dataset(tmp_path):
    d = tmp_path / "tiny"
    m.simulate(d, n_companies=1, n_accounts=30, n_months=6, seed=1)
    return d


def test_usage_type_in_several_regions_is_split_by_region(tmp_path):
    s = FakeSession()
    ce, pr = s.stubs["ce"], s.stubs["pricing"]
    ut = "DataTransfer-Regional-Bytes"
    ce.add_response("get_dimension_values", dims(["Usage"]))
    ce.add_response("get_dimension_values", dims(["AmazonEC2"]))
    ce.add_response("get_dimension_values", dims(["eu-west-3", "us-east-1"]))
    ce.add_response("get_dimension_values", dims([ut]))
    ce.add_response("get_dimension_values", dims([ut, "BoxUsage:m5.large"]))
    ce.add_response("get_cost_and_usage", groups([(ut, 300, 3), ("BoxUsage:m5.large", 10, 1)]))
    ce.add_response("get_cost_and_usage", groups([(ut, 100, 1)]))  # eu-west-3 follow-up
    ce.add_response("get_cost_and_usage", groups([(ut, 200, 2)]))  # us-east-1 follow-up
    pr.add_response("get_products", {"FormatVersion": "aws_v1", "PriceList": [
        product("BoxUsage:m5.large", (0, 0.096)), product(ut, (0, 0.01))]})
    ce.activate()
    pr.activate()
    out = m.pull_spend_ce(s, "2026-09", "2026-09", tmp_path / "prices.json")
    ce.assert_no_pending_responses()
    by = out.groupby("region")["spend_usd"].sum()
    assert by["eu-west-3"] == pytest.approx(100 * 0.01)
    assert by["us-east-1"] == pytest.approx(200 * 0.01 + 10 * 0.096)
