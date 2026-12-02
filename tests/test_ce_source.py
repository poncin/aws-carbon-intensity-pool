"""Cost Explorer + Price List source, against stubbed AWS responses validated by botocore's models."""
import json
import sys
from pathlib import Path

import pandas as pd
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
        self.clients["ce"].meta.events.register("provide-client-params.ce", _reject_nested_filters)

    def client(self, name, **_):
        return self.clients[name]


def _reject_nested_filters(params, **_):
    """Cost Explorer refuses And/Or inside And/Or; botocore's model does not say so."""
    flt = params.get("Filter") or {}
    for op in ("And", "Or"):
        for sub in flt.get(op, []):
            assert not ({"And", "Or"} & set(sub)), f"nested {op} filter: {flt}"


def test_filters_are_flat():
    a, b, c = m._dim("REGION", ["x"]), m._dim("SERVICE", ["y"]), m._dim("USAGE_TYPE", ["z"])
    assert m._and(m._and(a, b), c) == {"And": [a, b, c]}
    assert m._and(None, a) == a


def dims(values):
    return {"DimensionValues": [{"Value": v, "Attributes": {}} for v in values],
            "ReturnSize": len(values), "TotalSize": len(values)}


def groups(rows):
    """Rows of (usage type, quantity, billed cost), or with AWS's public on-demand cost as a fourth value."""
    def metrics(q, c, *public):
        out = {"UsageQuantity": {"Amount": str(q), "Unit": "N/A"}, "UnblendedCost": {"Amount": str(c), "Unit": "USD"}}
        if public:
            out[m.PUBLIC_COST_METRIC] = {"Amount": str(public[0]), "Unit": "USD"}
        return out
    return {"ResultsByTime": [{"TimePeriod": TP, "Total": {}, "Estimated": False, "Groups": [
        {"Keys": [ACCOUNT, r[0]], "Metrics": metrics(*r[1:])} for r in rows]}], "DimensionValueAttributes": []}


def product(ut, *tiers):
    """A Price List item; tiers are (beginRange, price) pairs."""
    dims_ = {f"R{i}": {"unit": "Hrs", "beginRange": str(b), "endRange": "Inf", "pricePerUnit": {"USD": str(p)}}
             for i, (b, p) in enumerate(tiers)}
    return json.dumps({"product": {"attributes": {"usagetype": ut}},
                       "terms": {"OnDemand": {"T1": {"priceDimensions": dims_}}}})


def price_list(*items):
    return {"FormatVersion": "aws_v1", "PriceList": list(items)}


def stub_service_codes(pr, names):
    """DescribeServices, then GetAttributeValues(servicename) for each code, in order."""
    pr.add_response("describe_services", {"FormatVersion": "aws_v1", "Services": [
        {"ServiceCode": code, "AttributeNames": ["servicename", "usagetype"]} for code in names]})
    for name in names.values():
        pr.add_response("get_attribute_values", {"AttributeValues": [{"Value": name}]})


def test_usage_is_valued_at_public_prices(tmp_path):
    s = FakeSession()
    ce, pr = s.stubs["ce"], s.stubs["pricing"]
    ce.add_response("get_dimension_values", dims(["Usage", "DiscountedUsage", "SavingsPlanCoveredUsage", "Tax", "Credit"]))
    ce.add_response("get_dimension_values", dims(["Amazon Elastic Compute Cloud - Compute", "EC2 - Other",
                                                  "Amazon Relational Database Service", "Amazon CloudFront",
                                                  "AWS Support (Business)", "AWS Countdown", "Brand New Service"]))
    stub_service_codes(pr, {"AmazonEC2": "Amazon Elastic Compute Cloud", "AmazonRDS": "Amazon Relational Database Service",
                            "AmazonCloudFront": "Amazon CloudFront", "AWSDataTransfer": "AWS Data Transfer"})
    ce.add_response("get_dimension_values", dims(["eu-west-3", "global"]))
    ce.add_response("get_dimension_values", dims(["EUW3-BoxUsage:m5.large", "EUW3-SpotUsage:m5.large",
                                                  "EUW3-EBS:VolumeUsage.gp3", "EUW3-DataTransfer-Regional-Bytes",
                                                  "EUW3-InstanceUsage:db.r5.large", "EUW3-Mystery", "EUW3-NewThing"]))
    ce.add_response("get_dimension_values", dims(["EU-DataTransfer-Out-Bytes"]))
    # one GetCostAndUsage per service name, in sorted order; Support is skipped
    ce.add_response("get_cost_and_usage", groups([("EU-DataTransfer-Out-Bytes", 1000, 70)]))          # Amazon CloudFront
    ce.add_response("get_cost_and_usage", groups([("EUW3-BoxUsage:m5.large", 720, 60),                # EC2 - Compute
                                                  ("EUW3-SpotUsage:m5.large", 100, 3)]))
    ce.add_response("get_cost_and_usage", groups([("EUW3-InstanceUsage:db.r5.large", 720, 0)]))       # RDS, RI-covered
    ce.add_response("get_cost_and_usage", groups([("EUW3-NewThing", 4, 12)]))                         # Brand New Service
    ce.add_response("get_cost_and_usage", groups([("EUW3-EBS:VolumeUsage.gp3", 500, 40),              # EC2 - Other
                                                  ("EUW3-DataTransfer-Regional-Bytes", 2000, 15),
                                                  ("EUW3-Mystery", 10, 5)]))
    # Price List: one request per service code, in sorted order, then the data transfer fallback
    pr.add_response("get_products", price_list(product("EU-DataTransfer-Out-Bytes", (0, 0), (1, 0.085), (10240, 0.08))))
    pr.add_response("get_products", price_list(product("EUW3-BoxUsage:m5.large", (0, 0.112)),         # Linux
                                               product("EUW3-BoxUsage:m5.large", (0, 0.204)),         # Windows
                                               product("EUW3-EBS:VolumeUsage.gp3", (0, 0.0928))))
    pr.add_response("get_products", price_list(product("EUW3-InstanceUsage:db.r5.large", (0, 0.28)),  # MySQL
                                               product("EUW3-InstanceUsage:db.r5.large", (0, 0.53)))) # Oracle
    pr.add_response("get_products", price_list(product("EUW3-DataTransfer-Regional-Bytes", (0, 0.01))))

    # Models run by Bedrock but sold through AWS Marketplace: pulled by account and Region, at billed cost
    ce.add_response("get_dimension_values", dims(["Claude Opus 5 (Amazon Bedrock Edition)", "Some SaaS Product"]))
    ce.add_response("get_cost_and_usage", groups([("eu-west-3", 0, 900)]),
                    {"TimePeriod": TP, "Granularity": "MONTHLY", "Metrics": m.CE_METRICS,
                     "Filter": m._and(m._dim("RECORD_TYPE", ["Usage", "DiscountedUsage", "SavingsPlanCoveredUsage"]),
                                      m._dim("BILLING_ENTITY", ["AWS Marketplace"]),
                                      m._dim("SERVICE", ["Claude Opus 5 (Amazon Bedrock Edition)"])),
                     "GroupBy": [{"Type": "DIMENSION", "Key": "LINKED_ACCOUNT"}, {"Type": "DIMENSION", "Key": "REGION"}]})
    ce.activate()
    pr.activate()

    out = m.pull_spend_ce(s, "2026-09", "2026-09", tmp_path / "prices.json", tmp_path / "ck", workers=1)
    ce.assert_no_pending_responses()
    pr.assert_no_pending_responses()

    mp = out[out["service"] == m.MARKETPLACE_FEATURE]
    assert mp["spend_usd"].sum() == pytest.approx(900) and set(mp["region"]) == {"eu-west-3"}
    assert set(mp["price_basis"]) == {"marketplace"} and set(mp["bucket"]) == {"Other"}
    assert not any("SaaS" in x for x in out["service"])
    by = out.groupby(["service", "price_basis"])["spend_usd"].sum()
    assert by[("AmazonCloudFront", "list")] == pytest.approx(1000 * 0.085)  # first paid tier
    # both EC2 service names map to AmazonEC2; Spot priced as on-demand Linux; data transfer via AWSDataTransfer
    assert by[("AmazonEC2", "list")] == pytest.approx(720 * 0.112 + 100 * 0.112 + 500 * 0.0928 + 2000 * 0.01)
    assert by[("AmazonEC2", "billed")] == pytest.approx(5)  # no public price: billed cost, reported
    assert by[("AmazonRDS", "list")] == pytest.approx(720 * 0.28)  # RI-covered usage at the license-free price
    assert by[("Brand New Service", "billed")] == pytest.approx(12)  # no Price List code: billed cost kept
    assert not any("Support" in x or "Countdown" in x for x in out["service"])
    assert set(out.loc[out["service"] == "AmazonCloudFront", "region"]) == {"global"}
    assert set(out.loc[out["service"] == "AmazonEC2", "bucket"]) == {"EC2"}
    comp = out[out["service"] == "AmazonEC2"].groupby("component")["spend_usd"].sum()
    assert comp["compute"] == pytest.approx(820 * 0.112) and comp["ebs"] == pytest.approx(500 * 0.0928)
    assert comp["transfer"] == pytest.approx(2000 * 0.01) and comp["other"] == pytest.approx(5)  # EUW3-Mystery
    assert set(out.loc[out["service"] == "AmazonRDS", "component"]) == {""}
    hours = out.groupby(["service", "component"])[["normalized_hours", "normalized_hours_usd"]].sum()
    assert hours.loc[("AmazonEC2", "compute"), "normalized_hours"] == pytest.approx(820 * 4)  # a large counts 4
    assert hours.loc[("AmazonEC2", "compute"), "normalized_hours_usd"] == pytest.approx(820 * 0.112)
    assert hours.drop(("AmazonEC2", "compute"))["normalized_hours"].sum() == 0  # volumes, RDS, Marketplace: none
    fam = out.groupby(["service", "family"])["spend_usd"].sum()
    assert fam[("AmazonEC2", "m5")] == pytest.approx(820 * 0.112)  # on-demand and Spot hours of the m5 family
    assert set(out.loc[out["service"] != "AmazonEC2", "family"]) == {""}

    cached = json.loads((tmp_path / "prices.json").read_text())
    assert cached["AmazonEC2|EUW3-SpotUsage:m5.large"] is None  # lookups by name: Spot has no price of its own
    assert cached["AmazonEC2|EUW3-BoxUsage:m5.large"] == pytest.approx(0.112)
    assert cached["AmazonEC2|EUW3-Mystery"] is None
    assert json.loads((tmp_path / "service_codes_v2.json").read_text())["relationaldatabaseservice"] == ["AmazonRDS"]


def test_usage_type_in_several_regions_is_split_by_region(tmp_path):
    s = FakeSession()
    ce, pr = s.stubs["ce"], s.stubs["pricing"]
    ut = "DataTransfer-Regional-Bytes"
    ce.add_response("get_dimension_values", dims(["Usage"]))
    ce.add_response("get_dimension_values", dims(["EC2 - Other"]))
    stub_service_codes(pr, {"AmazonEC2": "Amazon Elastic Compute Cloud"})
    ce.add_response("get_dimension_values", dims(["eu-west-3", "us-east-1"]))
    ce.add_response("get_dimension_values", dims([ut]))
    ce.add_response("get_dimension_values", dims([ut, "EBS:VolumeUsage.gp3"]))
    ce.add_response("get_cost_and_usage", groups([(ut, 300, 3), ("EBS:VolumeUsage.gp3", 10, 1)]))
    ce.add_response("get_cost_and_usage", groups([(ut, 100, 1)]))  # eu-west-3 follow-up
    ce.add_response("get_cost_and_usage", groups([(ut, 200, 2)]))  # us-east-1 follow-up
    pr.add_response("get_products", price_list(product("EBS:VolumeUsage.gp3", (0, 0.08)), product(ut, (0, 0.01))))
    ce.activate()
    pr.activate()
    out = m.pull_spend_ce(s, "2026-09", "2026-09", tmp_path / "prices.json", tmp_path / "ck", workers=1, marketplace=False)
    ce.assert_no_pending_responses()
    pr.assert_no_pending_responses()
    by = out.groupby("region")["spend_usd"].sum()
    assert by["eu-west-3"] == pytest.approx(100 * 0.01)
    assert by["us-east-1"] == pytest.approx(200 * 0.01 + 10 * 0.08)


def test_carbon_pull_reads_the_api_response_shape(caplog):
    from datetime import datetime, timezone

    kw = dict(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y")
    client = boto3.Session(**kw).client("sustainability")
    stub = Stubber(client)

    def result(service, value):
        return {"TimePeriod": {"Start": datetime(2026, 9, 1, tzinfo=timezone.utc),
                               "End": datetime(2026, 10, 1, tzinfo=timezone.utc)},
                "DimensionsValues": {"USAGE_ACCOUNT_ID": ACCOUNT, "REGION": "eu-west-3", "SERVICE": service},
                "ModelVersion": "v3.0.1",
                "EmissionsValues": {t: {"Value": value, "Unit": "MTCO2e"} for t in m.EMISSION_TYPES}}

    stub.add_response("get_estimated_carbon_emissions", {"Results": [result("AmazonEC2", 0.002)], "NextToken": "n"})
    stub.add_response("get_estimated_carbon_emissions", {"Results": [result("AmazonRDS", 0.001), result("Other", 0.001)]})
    stub.activate()
    session = type("S", (), {"client": lambda self, name, **_: client})()
    with caplog.at_level("WARNING"):
        out = m.pull_carbon(session, "2026-09", "2026-09")
    stub.assert_no_pending_responses()
    assert set(out["month"]) == {"2026-09"}
    by = out.set_index("bucket")["total_lbm_kg"]
    assert by["EC2"] == pytest.approx(2.0) and by["Other"] == pytest.approx(2.0)  # MTCO2e -> kg, RDS in Other
    assert "reports AmazonRDS on their own" in caplog.text  # a service carbon model 4.0 breaks out is not lost silently


def test_list_share_decides_exportability(tmp_path):
    d = tmp_path / "tiny"
    m.simulate(d, n_companies=1, n_accounts=30, n_months=6, seed=1)
    carbon, spend = m.load_csvs(d)
    ds = m.prepare(carbon, spend, m.Settings(months=None, min_spend=0))
    assert ds.price_basis == "list" and ds.info["list_price_share"] >= 0.95
    spend["price_basis"] = spend["price_basis"].astype(str)  # load_csvs reads text as categories
    spend.loc[spend.index[:len(spend) // 5], "price_basis"] = "billed"
    ds = m.prepare(carbon, spend, m.Settings(months=None, min_spend=0))
    assert ds.price_basis == "partial-list"


def test_an_interrupted_pull_resumes_where_it_stopped(tmp_path):
    from botocore.exceptions import ClientError

    services = {"Amazon CloudFront": "AmazonCloudFront", "EC2 - Other": "AmazonEC2"}

    def discovery(s):
        ce, pr = s.stubs["ce"], s.stubs["pricing"]
        ce.add_response("get_dimension_values", dims(["Usage"]))
        ce.add_response("get_dimension_values", dims(list(services)))
        stub_service_codes(pr, {"AmazonCloudFront": "Amazon CloudFront", "AmazonEC2": "Amazon Elastic Compute Cloud"})
        ce.add_response("get_dimension_values", dims(["eu-west-3", "global"]))
        ce.add_response("get_dimension_values", dims(["EUW3-EBS:VolumeUsage.gp3"]))
        ce.add_response("get_dimension_values", dims(["EU-DataTransfer-Out-Bytes", "Invalidations"]))

    # First run: CloudFront's first page arrives, then the session dies on its second page
    first = FakeSession()
    discovery(first)
    page1 = groups([("EU-DataTransfer-Out-Bytes", 1000, 70)])
    page1["NextPageToken"] = "t1"
    first.stubs["ce"].add_response("get_cost_and_usage", page1)
    first.stubs["ce"].add_client_error("get_cost_and_usage", service_error_code="AccessDeniedException",
                                       service_message="session ended", http_status_code=400)
    first.stubs["ce"].activate()
    first.stubs["pricing"].activate()
    with pytest.raises(ClientError):
        m.pull_spend_ce(first, "2026-09", "2026-09", tmp_path / "prices.json", tmp_path / "ck", workers=1, marketplace=False)

    # Second run: no discovery call is repeated; CloudFront continues from its saved page token
    second = FakeSession()
    ce, pr = second.stubs["ce"], second.stubs["pricing"]
    base = m._and(m._dim("RECORD_TYPE", ["Usage"]), m._dim("BILLING_ENTITY", ["AWS"]))
    expected = {"TimePeriod": TP, "Granularity": "MONTHLY", "Metrics": m.CE_METRICS,
                "Filter": m._and(base, m._dim("SERVICE", ["Amazon CloudFront"])),
                "GroupBy": [{"Type": "DIMENSION", "Key": "LINKED_ACCOUNT"}, {"Type": "DIMENSION", "Key": "USAGE_TYPE"}],
                "NextPageToken": "t1"}
    ce.add_response("get_cost_and_usage", groups([("Invalidations", 50, 0.25)]), expected)
    ce.add_response("get_cost_and_usage", groups([("EUW3-EBS:VolumeUsage.gp3", 500, 40)]))
    pr.add_response("get_products", price_list(product("EU-DataTransfer-Out-Bytes", (0, 0.085)),
                                               product("Invalidations", (0, 0.005))))
    pr.add_response("get_products", price_list(product("EUW3-EBS:VolumeUsage.gp3", (0, 0.0928))))
    ce.activate()
    pr.activate()
    out = m.pull_spend_ce(second, "2026-09", "2026-09", tmp_path / "prices.json", tmp_path / "ck", workers=1, marketplace=False)
    ce.assert_no_pending_responses()
    pr.assert_no_pending_responses()
    by = out.groupby("service")["spend_usd"].sum()
    assert by["AmazonCloudFront"] == pytest.approx(1000 * 0.085 + 50 * 0.005)  # both pages, none twice
    assert by["AmazonEC2"] == pytest.approx(500 * 0.0928)

    # Third run, after an update to the script: a finished pull is rebuilt without any AWS request
    third = FakeSession()
    third.stubs["ce"].activate()
    third.stubs["pricing"].activate()  # no responses queued: any request would fail the test
    again = m.pull_spend_ce(third, "2026-09", "2026-09", tmp_path / "prices.json", tmp_path / "ck", workers=1, marketplace=False)
    pd.testing.assert_frame_equal(again, out)

    # Written straight to a file, service by service, the same rows come out
    fourth = FakeSession()
    fourth.stubs["ce"].activate()
    fourth.stubs["pricing"].activate()
    path = tmp_path / "spend.csv"
    path.write_text("previous version\n")
    assert m.pull_spend_ce(fourth, "2026-09", "2026-09", tmp_path / "prices.json", tmp_path / "ck", workers=1, marketplace=False,
                           spend_path=path) is None
    written = pd.read_csv(path, dtype={"account_id": str, "component": str, "family": str, "month": str}).fillna(
        {"component": "", "family": ""})
    keys = ["month", "account_id", "region", "service", "component", "family", "price_basis"]
    pd.testing.assert_frame_equal(written.sort_values(keys).reset_index(drop=True)[out.columns],
                                  out.sort_values(keys).reset_index(drop=True), check_dtype=False)
    assert not path.with_name("spend.csv.part").exists()

    # Pages saved by an older version as plain CSV are compressed, one of them half-way already
    import gzip
    pages = sorted((tmp_path / "ck" / "services").glob("*/*/p*.csv.gz"))
    assert pages
    for i, gz in enumerate(pages):
        gz.with_name(gz.name[:-3]).write_bytes(gzip.decompress(gz.read_bytes()))
        if i:
            gz.unlink()
    fifth = FakeSession()
    fifth.stubs["ce"].activate()
    fifth.stubs["pricing"].activate()
    again = m.pull_spend_ce(fifth, "2026-09", "2026-09", tmp_path / "prices.json", tmp_path / "ck", workers=1, marketplace=False)
    pd.testing.assert_frame_equal(again, out)
    assert not list((tmp_path / "ck").rglob("p*.csv")) and len(list((tmp_path / "ck").rglob("p*.csv.gz"))) == len(pages)


def test_compressed_spend_is_read_and_replaces_the_plain_file(tmp_path):
    m.simulate(tmp_path, n_accounts=20, n_months=6)
    carbon, spend = m.load_csvs(tmp_path)
    spend.to_csv(tmp_path / "spend.csv.gz", index=False)
    (tmp_path / "spend.csv").write_text("month\n")  # stale plain file: the compressed one wins
    assert len(m.load_csvs(tmp_path)[1]) == len(spend)
    m.write_data_file(spend, tmp_path, "spend.csv")
    assert not (tmp_path / "spend.csv.gz").exists() and len(m.load_csvs(tmp_path)[1]) == len(spend)


def test_a_checkpoint_for_another_window_is_refused(tmp_path):
    m.Checkpoint(tmp_path / "ck", {"start": "2026-01", "end": "2026-06"})
    with pytest.raises(SystemExit):
        m.Checkpoint(tmp_path / "ck", {"start": "2025-11", "end": "2026-10"})
    m.Checkpoint(tmp_path / "ck", {"start": "2025-11", "end": "2026-10"}, fresh=True)  # --fresh starts over


class PricingSession:
    def __init__(self):
        kw = dict(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y")
        self.pricing = boto3.Session(**kw).client("pricing")
        self.stub = Stubber(self.pricing)
        self.values = []
        self.pricing.meta.events.register("provide-client-params.pricing.GetProducts", self._check)

    def _check(self, params, **_):
        for f in params.get("Filters", []):
            assert len(f["Value"]) <= 1024, f"filter value of {len(f['Value'])} characters"
            self.values.append((params["ServiceCode"], f["Value"]))

    def client(self, name, **_):
        return self.pricing


def test_gaps_from_a_real_pull_find_their_prices(tmp_path):
    """The usage types a large organization's first pull could not price."""
    s = PricingSession()
    wanted = {"AmazonEC2": {"EU-ReservedHostUsage:u-6tb1"},
              "AmazonEKS": {"EUW3-Fargate-vCPU-Hours:perCPU", "EUC1-AmazonEKS-Hours:perCluster"},
              "AmazonInspector": {"EU-container-image-re-scan"},
              "awswaf": {"Global-ShieldProtected-AMR-BotControl-Request"}}
    candidates = {"AmazonInspector": ["AmazonInspector", "AmazonInspectorV2"]}
    # round 1, the services' own codes, sorted
    s.stub.add_response("get_products", price_list(product("EU-HostUsage:u-6tb1", (0, 54.6))))
    s.stub.add_response("get_products", price_list(product("EUC1-AmazonEKS-Hours:perCluster", (0, 0.10))))
    s.stub.add_response("get_products", price_list())
    s.stub.add_response("get_products", price_list(product("Global-AMR-BotControl-Request", (0, 0.00001))))
    # round 2, for what is still unpriced: Fargate under ECS, Inspector under its V2 code
    s.stub.add_response("get_products", price_list(product("EUW3-Fargate-vCPU-Hours:perCPU", (0, 0.04656))))
    s.stub.add_response("get_products", price_list(product("EU-container-image-re-scan", (0, 0.01))))
    s.stub.activate()
    prices = m.public_prices(s, wanted, candidates, tmp_path / "prices.json")
    s.stub.assert_no_pending_responses()
    assert [c for c, _ in s.values] == ["AmazonEC2", "AmazonEKS", "AmazonInspector", "awswaf",
                                        "AmazonECS", "AmazonInspectorV2"]
    assert prices[("AmazonEC2", "EU-ReservedHostUsage:u-6tb1")] == pytest.approx(54.6)
    assert prices[("AmazonEKS", "EUC1-AmazonEKS-Hours:perCluster")] == pytest.approx(0.10)
    assert prices[("AmazonEKS", "EUW3-Fargate-vCPU-Hours:perCPU")] == pytest.approx(0.04656)
    assert prices[("AmazonInspector", "EU-container-image-re-scan")] == pytest.approx(0.01)
    assert prices[("awswaf", "Global-ShieldProtected-AMR-BotControl-Request")] == pytest.approx(0.00001)

    again = PricingSession()  # everything is cached: no request at all
    again.stub.activate()
    assert m.public_prices(again, wanted, candidates, tmp_path / "prices.json") == prices


def test_long_batches_are_split_and_a_failed_batch_is_retried(tmp_path):
    from botocore.exceptions import ClientError  # noqa: F401

    names = {f"EUW3-SomeLongUsageTypeName-{i:03d}:perGB-Month" for i in range(60)}
    batches = list(m._value_batches(sorted(names)))
    assert len(batches) >= 3 and all(len(",".join(b)) <= 1024 for b in batches)

    first = PricingSession()
    first.stub.add_response("get_products", price_list(*[product(n, (0, 0.5)) for n in batches[0]]))
    first.stub.add_client_error("get_products", service_error_code="InvalidParameterException",
                                service_message="transient", http_status_code=400)
    for b in batches[2:]:
        first.stub.add_response("get_products", price_list(*[product(n, (0, 0.5)) for n in b]))
    first.stub.activate()
    prices = m.public_prices(first, {"AmazonEKS": names}, None, tmp_path / "prices.json")
    first.stub.assert_no_pending_responses()  # the failure did not stop the later batches
    failed = set(batches[1])
    assert all(prices[("AmazonEKS", n)] is None for n in failed)
    assert all(prices[("AmazonEKS", n)] == pytest.approx(0.5) for n in names - failed)
    cached = json.loads((tmp_path / "prices.json").read_text())
    assert not any(f"AmazonEKS|{n}" in cached for n in failed)  # not cached as misses

    second = PricingSession()  # the next run asks only for the failed batch
    second.stub.add_response("get_products", price_list(*[product(n, (0, 0.5)) for n in batches[1]]))
    second.stub.activate()
    prices = m.public_prices(second, {"AmazonEKS": names}, None, tmp_path / "prices.json")
    second.stub.assert_no_pending_responses()
    assert all(v == pytest.approx(0.5) for v in prices.values())


def test_misses_cached_by_an_earlier_version_are_looked_up_again(tmp_path):
    (tmp_path / "prices.json").write_text(json.dumps({"AmazonEKS|EUC1-AmazonEKS-Hours:perCluster": None,
                                                     "AmazonEC2|EUW3-BoxUsage:m5.large": 0.112}))
    s = PricingSession()
    s.stub.add_response("get_products", price_list(product("EUC1-AmazonEKS-Hours:perCluster", (0, 0.10))))
    s.stub.activate()
    prices = m.public_prices(s, {"AmazonEC2": {"EUW3-BoxUsage:m5.large"},
                                 "AmazonEKS": {"EUC1-AmazonEKS-Hours:perCluster"}}, None, tmp_path / "prices.json")
    s.stub.assert_no_pending_responses()  # one request: EKS only; the EC2 price was kept
    assert prices[("AmazonEKS", "EUC1-AmazonEKS-Hours:perCluster")] == pytest.approx(0.10)


def test_service_candidates():
    names = {"inspector": ["AmazonInspector"], "inspectorv2": ["AmazonInspectorV2"],
             "elasticcomputecloud": ["AmazonEC2"], "ec2": ["AmazonEC2"],
             "simplestorageservice": ["AmazonS3"], "s3": ["AmazonS3"]}
    assert m.service_candidates("Amazon Inspector", names) == ("AmazonInspector", ["AmazonInspector", "AmazonInspectorV2"])
    assert m.service_candidates("EC2 - Other", names) == ("AmazonEC2", ["AmazonEC2"])
    assert m.service_candidates("Amazon Simple Storage Service", names)[0] == "AmazonS3"
    assert m.service_candidates("Something Unknown", names) == (None, [])


def test_glacier_deep_archive_and_fargate_spot(tmp_path):
    s = PricingSession()
    wanted = {"AmazonS3": {"EU-TimedStorage-GDA-ByteHrs"}, "AmazonECS": {"EU-SpotUsage-Fargate-vCPU-Hours:perCPU"}}
    s.stub.add_response("get_products", price_list(product("EU-Fargate-vCPU-Hours:perCPU", (0, 0.04048))))  # AmazonECS
    s.stub.add_response("get_products", price_list())                                                       # AmazonS3
    s.stub.add_response("get_products", price_list(product("EU-TimedStorage-GDA-ByteHrs", (0, 0.00099))))   # GDA code
    s.stub.activate()
    prices = m.public_prices(s, wanted, None, tmp_path / "prices.json")
    s.stub.assert_no_pending_responses()
    assert [c for c, _ in s.values] == ["AmazonECS", "AmazonS3", "AmazonS3GlacierDeepArchive"]
    assert prices[("AmazonECS", "EU-SpotUsage-Fargate-vCPU-Hours:perCPU")] == pytest.approx(0.04048)
    assert prices[("AmazonS3", "EU-TimedStorage-GDA-ByteHrs")] == pytest.approx(0.00099)


def test_gap_report_log_line_formats(tmp_path, caplog):
    import logging

    caplog.set_level(logging.INFO)
    m.log.info("All %d usage types without a public price, %s billed: %s", 3, f"${124367.9:,.0f}", tmp_path)
    assert "$124,368 billed" in caplog.text


def totals(rows):
    """GetCostAndUsage grouped by one dimension: rows of (key, cost)."""
    return {"ResultsByTime": [{"TimePeriod": TP, "Total": {}, "Estimated": False, "Groups": [
        {"Keys": [key], "Metrics": {"UnblendedCost": {"Amount": str(c), "Unit": "USD"}}} for key, c in rows]}],
        "DimensionValueAttributes": []}


def test_check_compares_the_saved_pull_and_shows_marketplace_billing(tmp_path):
    data = tmp_path / "data"
    ck = data / "checkpoint"
    ec2 = ck / "services" / m._slug("EC2 - Other") / "all"
    ec2.mkdir(parents=True)
    pd.DataFrame([("2026-09", ACCOUNT, "EUW3-EBS:VolumeUsage.gp3", 500, 40.0)], columns=m.UNIT_COLS[:5]).to_csv(
        ec2 / "p00000.csv.gz", index=False)  # a page saved before the public on-demand cost was pulled
    (ck / "state.json").write_text(json.dumps({"params": {"start": "2026-09", "end": "2026-09"}, "discovery": {
        "record_types": ["Usage"], "billing": True, "services": ["AWS Countdown", "EC2 - Other"]}}))
    pd.DataFrame({"month": ["2026-09"] * 2, "account_id": [ACCOUNT] * 2, "region": ["eu-west-3"] * 2,
                  "bucket": ["EC2", "Other"], "model_version": ["v3.0.1"] * 2,
                  "total_lbm_kg": [2000.0, 50000.0]}).to_csv(data / "carbon.csv", index=False)
    pd.DataFrame({"month": ["2026-09"], "account_id": [ACCOUNT], "region": ["eu-west-3"], "service": ["AmazonEC2"],
                  "component": ["ebs"], "bucket": ["EC2"], "spend_usd": [46.4], "price_basis": ["list"],
                  "billed_without_list_usd": [0.0]}).to_csv(data / "spend.csv.gz", index=False)
    s = FakeSession()
    ce = s.stubs["ce"]
    ce.add_response("get_cost_and_usage", totals([("EC2 - Other", 52.0), ("AWS Countdown", 9.0)]))
    ce.add_response("get_dimension_values", dims(["AWS", "AWS Marketplace"]))
    ce.add_response("get_cost_and_usage", totals([("Claude Opus 5 (Amazon Bedrock Edition)", 3100.0)]))
    ce.add_response("get_cost_and_usage", totals([("EC2 - Other", 52.0)]))  # account 3333, billed by AWS
    ce.add_response("get_cost_and_usage", totals([("Claude Opus 5 (Amazon Bedrock Edition)", 3100.0)]))
    ce.activate()
    report = m.check_pull(s, data, ["3333"])
    ce.assert_no_pending_responses()
    assert "Services that differ by more than $1: EC2 - Other $-12" in report  # missing from the saved pages
    assert "AWS Countdown left out" in report
    assert "Claude Opus 5 (Amazon Bedrock Edition): $3,100 (pulled as BedrockMarketplace)" in report
    assert "...3333  tCO2e EC2 2.0, S3 0.0, CloudFront 0.0, Other 50.0" in report
    assert "billed by AWS Marketplace: Claude Opus 5 (Amazon Bedrock Edition) $3,100" in report


def public_cost_session(refuse=False):
    """EC2 hours the Price List prices (Linux 0.112, Windows 0.204: AWS's public cost includes the Windows license),
    and an EC2 usage type it does not price."""
    s = FakeSession()
    ce, pr = s.stubs["ce"], s.stubs["pricing"]
    ce.add_response("get_dimension_values", dims(["Usage"]))
    ce.add_response("get_dimension_values", dims(["Amazon Elastic Compute Cloud - Compute", "EC2 - Other"]))
    stub_service_codes(pr, {"AmazonEC2": "Amazon Elastic Compute Cloud"})
    ce.add_response("get_dimension_values", dims(["eu-west-3"]))
    ce.add_response("get_dimension_values", dims(["EUW3-BoxUsage:m5.large", "EUW3-Mystery"]))
    base = m._and(m._dim("RECORD_TYPE", ["Usage"]), m._dim("BILLING_ENTITY", ["AWS"]))
    grouped = [{"Type": "DIMENSION", "Key": "LINKED_ACCOUNT"}, {"Type": "DIMENSION", "Key": "USAGE_TYPE"}]
    request = lambda svc, metrics: {"TimePeriod": TP, "Granularity": "MONTHLY", "Metrics": metrics,
                                    "Filter": m._and(base, m._dim("SERVICE", [svc])), "GroupBy": grouped}
    plain = ["UsageQuantity", "UnblendedCost"]
    if refuse:
        ce.add_client_error("get_cost_and_usage", service_error_code="ValidationException", http_status_code=400,
                            service_message="Metrics: PublicOnDemandCost is not a valid value",
                            expected_params=request("Amazon Elastic Compute Cloud - Compute", m.CE_METRICS))
        ce.add_response("get_cost_and_usage", groups([("EUW3-BoxUsage:m5.large", 720, 60)]),
                        request("Amazon Elastic Compute Cloud - Compute", plain))
        ce.add_response("get_cost_and_usage", groups([("EUW3-Mystery", 10, 5)]), request("EC2 - Other", plain))
    else:
        ce.add_response("get_cost_and_usage", groups([("EUW3-BoxUsage:m5.large", 720, 60, 720 * 0.204)]),
                        request("Amazon Elastic Compute Cloud - Compute", m.CE_METRICS))
        ce.add_response("get_cost_and_usage", groups([("EUW3-Mystery", 10, 5, 6)]), request("EC2 - Other", m.CE_METRICS))
    pr.add_response("get_products", price_list(product("EUW3-BoxUsage:m5.large", (0, 0.112)),
                                               product("EUW3-BoxUsage:m5.large", (0, 0.204))))
    ce.activate()
    pr.activate()
    return s


def test_public_on_demand_cost_prices_what_the_price_list_cannot_and_checks_the_rest(tmp_path, monkeypatch):
    monkeypatch.setitem(m._CE_STATE, "metrics", list(m.CE_METRICS))
    s = public_cost_session()
    out = m.pull_spend_ce(s, "2026-09", "2026-09", tmp_path / "prices.json", tmp_path / "ck", workers=1,
                          marketplace=False, unpriced_path=tmp_path / "unpriced.csv")
    s.stubs["ce"].assert_no_pending_responses()
    by = out.groupby(["service", "component", "price_basis"])["spend_usd"].sum()
    assert by[("AmazonEC2", "compute", "list")] == pytest.approx(720 * 0.112)  # the license-free Price List price
    assert by[("AmazonEC2", "other", "list")] == pytest.approx(6)  # no Price List price: AWS's public cost, not billed 5
    assert "billed" not in set(out["price_basis"])
    check = pd.read_csv(tmp_path / m.PRICING_CHECK_FILE).set_index("usage_type")
    assert check.loc["EUW3-BoxUsage:m5.large", "ratio"] == pytest.approx(0.112 / 0.204, rel=1e-3)  # the license
    assert "EUW3-Mystery" not in check.index  # nothing to compare: the Price List has no price for it


def test_a_refused_public_cost_metric_falls_back_to_billed_cost(tmp_path, monkeypatch):
    monkeypatch.setitem(m._CE_STATE, "metrics", list(m.CE_METRICS))
    s = public_cost_session(refuse=True)
    out = m.pull_spend_ce(s, "2026-09", "2026-09", tmp_path / "prices.json", tmp_path / "ck", workers=1,
                          marketplace=False, unpriced_path=tmp_path / "unpriced.csv")
    s.stubs["ce"].assert_no_pending_responses()  # the metric left out of the retry and of every later request
    by = out.groupby(["service", "component", "price_basis"])["spend_usd"].sum()
    assert by[("AmazonEC2", "compute", "list")] == pytest.approx(720 * 0.112)
    assert by[("AmazonEC2", "other", "billed")] == pytest.approx(5)
    assert not (tmp_path / m.PRICING_CHECK_FILE).exists()
