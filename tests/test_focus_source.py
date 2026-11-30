"""FOCUS source (Databricks, Athena), EXPERIMENTAL: never run on a real export. These tests run its SQL on a synthetic
FOCUS table (in DuckDB, translated from Spark and Athena SQL by sqlglot) and check that the rows it returns are valued
exactly as the Cost Explorer source values the same usage, through the same function."""
import io
import json
import logging
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import aws_carbon_model as m  # noqa: E402

ACCT = "111122223333"
EC2_UT, S3_UT = "EUW3-BoxUsage:m5.xlarge", "EUW3-TimedStorage-ByteHrs"
COLS = ["ChargePeriodStart", "SubAccountId", "RegionId", "x_ServiceCode", "ServiceName", "x_UsageType", "PricingQuantity",
        "ListCost", "ListUnitPrice", "BilledCost", "ProviderName", "PublisherName", "InvoiceIssuerName", "ChargeCategory",
        "ChargeClass"]
AWS_INC = "Amazon Web Services, Inc."


def focus_table():
    """Linux and Windows hours of one usage type (the Windows license in ListCost), S3, a service the Price List
    does not price, usage with no list price, a Bedrock model sold through AWS Marketplace, another Marketplace
    product, a support plan, a correction, a Savings Plan purchase, another month and another cloud."""
    r = lambda day, svc, name, ut, q, lst, unit, billed, region="eu-west-3", pub=AWS_INC, cat="Usage", cls=None, \
        prov="AWS", issuer="AWS": (f"2026-09-{day} 00:00:00", ACCT, region, svc, name, ut, q, lst, unit, billed, prov, pub,
                                   issuer, cat, cls)
    rows = [r(10, "AmazonEC2", "Amazon EC2", EC2_UT, 730, 140.16, 0.192, 90.0),             # Linux
            r(10, "AmazonEC2", "Amazon EC2", EC2_UT, 730, 274.48, 0.376, 180.0),            # Windows, same usage type
            r(11, "AmazonS3", "Amazon S3", S3_UT, 1000, 23.0, 0.023, 23.0),
            r(12, "AmazonNewThing", "Amazon New Thing", "EUW3-Requests", 100, 40.0, 0.4, 40.0),
            r(12, "AmazonNewThing", "Amazon New Thing", "EUW3-Private", 1, 0.0, None, 7.0),
            r(13, "prod4x2abc", "Claude Sonnet 4 (Amazon Bedrock Edition)", "", 1, 0.0, None, 50.0, "eu-west-1", "Anthropic",
              issuer="AWS Marketplace"),
            r(13, "prod9zz", "Some SaaS Firewall", "", 1, 0.0, None, 70.0, "eu-west-1", "Some Vendor Ltd"),
            r(14, "AWSSupportBusiness", "AWS Support (Business)", "Dollar", 1, 0.0, None, 30.0, None),
            r(15, "AmazonEC2", "Amazon EC2", EC2_UT, 10, 1.92, 0.192, 1.0, cls="Correction"),
            r(15, "ComputeSavingsPlans", "Savings Plans", "", 1, 0.0, None, 500.0, cat="Purchase"),
            r(15, "VM", "Virtual Machines", "", 1, 5.0, 5.0, 5.0, "eastus", "Microsoft", prov="Microsoft", issuer="Microsoft")]
    df = pd.DataFrame(rows, columns=COLS)
    df.loc[len(df)] = df.iloc[0].tolist()
    df.loc[len(df) - 1, "ChargePeriodStart"] = "2026-10-02 00:00:00"  # outside the window
    df["ChargePeriodStart"] = pd.to_datetime(df["ChargePeriodStart"])
    return df


PRICES = {("AmazonEC2", EC2_UT): 0.192, ("AmazonS3", S3_UT): 0.023}  # the Price List's lowest prices


def run_sql(sql, dialect, table=None):
    duckdb = pytest.importorskip("duckdb")
    sqlglot = pytest.importorskip("sqlglot")
    con = duckdb.connect()
    con.register("src", focus_table() if table is None else table)
    con.execute("CREATE TABLE focus AS SELECT * FROM src")
    return con.execute(sqlglot.transpile(sql, read="spark" if dialect == "spark" else "trino", write="duckdb")[0]).df()


@pytest.mark.parametrize("dialect", ["spark", "athena"])
def test_the_query_keeps_aws_usage_of_the_window(dialect):
    out = run_sql(m.focus_sql("focus", "2026-09", "2026-09", dialect), dialect).set_index(["service", "usage_type"])
    assert set(out.index.get_level_values(0)) == {"AmazonEC2", "AmazonS3", "AmazonNewThing", "prod4x2abc", "prod9zz",
                                                  "AWSSupportBusiness"}  # no correction, purchase, October, Azure
    ec2 = out.loc[("AmazonEC2", EC2_UT)]
    assert ec2["quantity"] == 1460 and ec2["list_usd"] == pytest.approx(414.64) and ec2["billed_usd"] == 270
    assert out.loc[("prod4x2abc", ""), "marketplace"] == 1 and out.loc[("AmazonEC2", EC2_UT), "marketplace"] == 0
    assert out.loc[("prod4x2abc", ""), "service_name"].startswith("Claude")
    assert set(out.loc["AmazonNewThing", "has_list"]) == {0, 1}
    assert out.loc[("AWSSupportBusiness", "Dollar"), "region"] == "global"


def test_the_query_runs_without_usage_type_or_publisher():
    out = run_sql(m.focus_sql("focus", "2026-09", "2026-09", "spark", usage_type=None, publisher=None,
                              invoice_issuer=None), "spark")
    assert set(out["usage_type"]) == {""} and set(out["marketplace"]) == {0}


def test_focus_rows_are_valued_as_cost_explorer_values_the_same_usage():
    rows = run_sql(m.focus_sql("focus", "2026-09", "2026-09", "spark"), "spark")
    logging.disable(logging.WARNING)
    spend, totals = m.focus_spend(rows, lambda wanted: PRICES)
    logging.disable(logging.NOTSET)
    # The Cost Explorer source, for the same usage: one row per usage type, its quantity and billed cost
    ce_part = pd.DataFrame({"month": ["2026-09"], "account_id": [ACCT], "region": pd.Categorical(["eu-west-3"]),
                            "usage_type": pd.Categorical([EC2_UT]), "quantity": [1460.0], "billed_usd": [270.0]})
    ce, _ = m.value_usage(ce_part, "AmazonEC2", PRICES)
    fo = spend[spend["service"] == "AmazonEC2"].reset_index(drop=True)
    pd.testing.assert_frame_equal(fo, ce.reset_index(drop=True), check_dtype=False, check_categorical=False)
    assert fo.loc[0, "spend_usd"] == pytest.approx(1460 * 0.192)  # the Windows license left out, as in Cost Explorer
    assert fo.loc[0, "normalized_hours"] == pytest.approx(1460 * 8) and fo.loc[0, "family"] == "m5"
    assert fo.loc[0, "component"] == "compute"
    by = spend.set_index(["service", "price_basis"])["spend_usd"]
    assert by[("AmazonS3", "list")] == pytest.approx(23.0)
    assert by[("AmazonNewThing", "list")] == pytest.approx(40.0)  # no Price List price: its ListCost
    assert by[("AmazonNewThing", "billed")] == pytest.approx(7.0)  # no list price at all: billed, as Cost Explorer
    assert by[(m.MARKETPLACE_FEATURE, "marketplace")] == pytest.approx(50.0)
    assert not spend["service"].isin(["prod9zz", "AWSSupportBusiness", "prod4x2abc"]).any()
    assert list(spend.columns) == m.SPEND_COLUMNS
    assert set(totals["service"]) >= {"AmazonEC2", "prod9zz", "AWSSupportBusiness"}


def test_without_usage_types_services_are_whole_and_at_list_cost():
    rows = run_sql(m.focus_sql("focus", "2026-09", "2026-09", "spark", usage_type=None), "spark")
    logging.disable(logging.WARNING)
    spend, _ = m.focus_spend(rows, None)
    logging.disable(logging.NOTSET)
    ec2 = spend[spend["service"] == "AmazonEC2"]
    assert ec2["spend_usd"].sum() == pytest.approx(414.64)  # licenses included: no usage type to reprice
    assert set(ec2["component"]) == {""} and ec2["normalized_hours"].sum() == 0


class FakeAthena:
    """Answers the schema query, then the pull query, from DuckDB; results through S3 or by paging."""

    def __init__(self, s3_ok=True):
        self.queries, self.s3_ok = [], s3_ok

    def start_query_execution(self, **kw):
        self.queries.append(kw["QueryString"])
        return {"QueryExecutionId": str(len(self.queries))}

    def get_query_execution(self, QueryExecutionId):
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"},
                                   "ResultConfiguration": {"OutputLocation": f"s3://results/q{QueryExecutionId}.csv"}}}

    def result(self, qid):
        sql = self.queries[int(qid) - 1]
        if sql.startswith("SELECT * FROM"):
            return focus_table().head(1)
        return run_sql(sql, "athena")

    def get_query_results(self, QueryExecutionId, MaxResults, NextToken=None):
        df = self.result(QueryExecutionId).astype(str)
        rows = [{"Data": [{"VarCharValue": c} for c in df.columns]}] + [
            {"Data": [{"VarCharValue": v} for v in r]} for r in df.itertuples(index=False)]
        return {"ResultSet": {"Rows": rows}}


class FakeS3:
    def __init__(self, athena):
        self.athena = athena

    def get_object(self, Bucket, Key):
        if not self.athena.s3_ok:
            raise RuntimeError("AccessDenied")
        return {"Body": io.BytesIO(self.athena.result(Key[1:-4]).to_csv(index=False).encode())}


class FakePricing:
    def get_products(self, **kw):
        names = next(f["Value"] for f in kw["Filters"] if f["Field"] == "usagetype").split(",")
        price = {EC2_UT: 0.192, S3_UT: 0.023}
        items = [json.dumps({"product": {"attributes": {"usagetype": n}}, "terms": {"OnDemand": {"t": {
            "priceDimensions": {"d": {"unit": "Hrs", "beginRange": "0", "endRange": "Inf",
                                      "pricePerUnit": {"USD": str(price[n])}}}}}}})
                 for n in names if kw["ServiceCode"] in ("AmazonEC2", "AmazonS3") and n in price]
        return {"PriceList": items}


class FakeSession:
    def __init__(self, s3_ok=True):
        self.athena = FakeAthena(s3_ok)
        self._clients = {"athena": self.athena, "s3": FakeS3(self.athena), "pricing": FakePricing()}

    def client(self, name, **_):
        return self._clients[name]


@pytest.mark.parametrize("s3_ok", [True, False])
def test_an_athena_pull_detects_the_columns_and_reprices(tmp_path, s3_ok):
    pytest.importorskip("duckdb")
    session = FakeSession(s3_ok)
    logging.disable(logging.WARNING)
    spend, totals = m.pull_spend_focus("focus", "2026-09", "2026-09", "athena", session=session, athena={},
                                       cache_path=tmp_path / "prices.json")
    logging.disable(logging.NOTSET)
    assert "x_UsageType" in session.athena.queries[1] and "PublisherName" in session.athena.queries[1]
    ec2 = spend[spend["service"] == "AmazonEC2"]
    assert ec2["spend_usd"].sum() == pytest.approx(1460 * 0.192) and ec2["normalized_hours"].sum() == pytest.approx(11680)
    assert spend["account_id"].eq(ACCT).all()


def test_the_pull_command_writes_what_fit_and_check_read(tmp_path, monkeypatch):
    pytest.importorskip("duckdb")
    session = FakeSession()
    monkeypatch.setattr(m, "_session", lambda profile=None: session)
    monkeypatch.setattr(m, "reference_prices", lambda *a, **k: pd.DataFrame({"region": ["us-east-1"], "price_index": [1.0]}))
    logging.disable(logging.WARNING)
    m.main(["pull", "--source", "focus", "--engine", "athena", "--focus-table", "focus", "--start", "2026-09",
            "--end", "2026-09", "--skip-carbon", "--out", str(tmp_path), "--price-cache", str(tmp_path / "p.json")])
    logging.disable(logging.NOTSET)
    spend = m.read_csv_categories(m.data_file(tmp_path, "spend.csv"), m.SPEND_TEXT)
    assert (tmp_path / "spend.csv.gz").exists() and (tmp_path / m.FOCUS_TOTALS_FILE).exists()
    assert (tmp_path / "region_prices.csv").exists()
    assert set(spend["service"].astype(str)) == {"AmazonEC2", "AmazonS3", "AmazonNewThing", m.MARKETPLACE_FEATURE}


class FakeCE:
    """Cost Explorer's usage record types and AWS-billed cost by service, a little off the FOCUS pull."""

    def get_dimension_values(self, **kw):
        values = {"RECORD_TYPE": ["Usage", "SavingsPlanCoveredUsage", "Tax"], "BILLING_ENTITY": ["AWS"]}[kw["Dimension"]]
        return {"DimensionValues": [{"Value": v} for v in values]}

    def get_cost_and_usage(self, **kw):
        usd = {"Amazon Elastic Compute Cloud - Compute": 270.0, "Amazon Simple Storage Service": 23.0,
               "Amazon New Thing": 60.0, "AWS Support (Business)": 30.0}
        return {"ResultsByTime": [{"TimePeriod": {"Start": "2026-09-01"}, "Groups": [
            {"Keys": [k], "Metrics": {"UnblendedCost": {"Amount": str(v)}}} for k, v in usd.items()]}]}


def test_check_compares_a_focus_pull_with_cost_explorer(tmp_path, monkeypatch):
    rows = run_sql(m.focus_sql("focus", "2026-09", "2026-09", "spark"), "spark")
    logging.disable(logging.WARNING)
    _, totals = m.focus_spend(rows, lambda wanted: PRICES)
    logging.disable(logging.NOTSET)
    totals.to_csv(tmp_path / m.FOCUS_TOTALS_FILE, index=False)

    class Session:
        def client(self, name, **_):
            return FakeCE()

    monkeypatch.setattr(m, "price_list_service_codes", lambda *a, **k: {
        m._norm_service_name("Amazon New Thing"): ["AmazonNewThing"]})
    report = m.check_pull(Session(), tmp_path)
    assert "Cost Explorer against the FOCUS pull" in report
    assert "$353" in report and "$340" in report  # Cost Explorer without support; FOCUS AWS-billed, support left out
    assert "AmazonNewThing $-13" in report  # 47 billed in FOCUS against 60 in Cost Explorer
    assert "2. Usage billed by other entities" in report
