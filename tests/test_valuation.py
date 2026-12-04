"""Valuation shared by the Cost Explorer and FOCUS sources: licenses priced out of EC2 and RDS instance hours, AWS's own
public on-demand cost for other usage, where the lowest Price List price over products sharing a usage type (load
balancer kinds, EFS reads and writes) would undervalue it."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import aws_carbon_model as m  # noqa: E402


def part(rows):
    """rows: (usage type, quantity, billed cost)."""
    return pd.DataFrame({"month": ["2026-10"] * len(rows), "account_id": ["111122223333"] * len(rows),
                         "region": pd.Categorical(["eu-west-1"] * len(rows)),
                         "usage_type": pd.Categorical([r[0] for r in rows]),
                         "quantity": [float(r[1]) for r in rows], "billed_usd": [float(r[2]) for r in rows]})


def test_license_free_usage_takes_aws_public_cost_and_licensed_usage_the_price_list():
    elb = part([("EU-LoadBalancerUsage", 1000, 20.0), ("EU-LCUUsage", 500, 4.0), ("EU-Free", 10, 0.0)])
    prices = {("AWSELB", "EU-LoadBalancerUsage"): 0.0135,  # Gateway Load Balancer, the lowest of the kinds
              ("AWSELB", "EU-LCUUsage"): 0.008, ("AWSELB", "EU-Free"): 0.1}
    public = np.array([1000 * 0.0252, np.nan, 0.0])  # Application Load Balancer hours at AWS's cost; none; free
    rows, info = m.value_usage(elb, "AWSELB", prices, public)
    assert rows["spend_usd"].sum() == pytest.approx(25.2 + 500 * 0.008 + 10 * 0.1)
    assert info["priced_at_public"] == pytest.approx(25.2) and set(rows["price_basis"]) == {"list"}
    cmp = info["compare"].set_index("usage_type")
    assert cmp.loc["EU-LoadBalancerUsage", "valued_at"] == "aws_public"
    assert cmp.loc["EU-LoadBalancerUsage", "price_list_usd"] == pytest.approx(13.5)
    assert "EU-LCUUsage" not in cmp.index and "EU-Free" not in cmp.index  # nothing positive to compare with

    ec2 = part([("EU-BoxUsage:m5.xlarge", 730, 300.0), ("EU-EBS:VolumeUsage.gp3", 100, 8.8)])
    prices = {("AmazonEC2", "EU-BoxUsage:m5.xlarge"): 0.214, ("AmazonEC2", "EU-EBS:VolumeUsage.gp3"): 0.088}
    rows, info = m.value_usage(ec2, "AmazonEC2", prices, np.array([730 * 0.398, 100 * 0.088]))  # Windows hours
    by = rows.set_index("component")["spend_usd"]
    assert by["compute"] == pytest.approx(730 * 0.214)  # the Windows license priced out
    assert by["ebs"] == pytest.approx(8.8)
    assert rows.set_index("component").loc["compute", "normalized_hours"] == pytest.approx(730 * 8)
    cmp = info["compare"].set_index("usage_type")
    assert cmp.loc["EU-BoxUsage:m5.xlarge", "valued_at"] == "price_list"
    assert cmp.loc["EU-EBS:VolumeUsage.gp3", "valued_at"] == "aws_public"


def test_rds_instance_hours_are_licensed_storage_is_not():
    rds = part([("USE2-InstanceUsage:db.m5.xl", 730, 1500.0), ("USE2-RDS:GP3-Storage", 1000, 115.0),
                ("EUW3-MirrorUsage:db.r6i.xl", 730, 1800.0)])  # SQL Server Multi-AZ standby, by mirroring
    prices = {("AmazonRDS", "USE2-InstanceUsage:db.m5.xl"): 0.342, ("AmazonRDS", "USE2-RDS:GP3-Storage"): 0.1,
              ("AmazonRDS", "EUW3-MirrorUsage:db.r6i.xl"): 1.07}
    rows, _ = m.value_usage(rds, "AmazonRDS", prices, np.array([730 * 2.04, 115.0, 730 * 2.43]))  # SQL Server hours
    assert rows["spend_usd"].sum() == pytest.approx(730 * 0.342 + 115.0 + 730 * 1.07)


def test_without_aws_public_cost_nothing_changes():
    elb = part([("EU-LoadBalancerUsage", 1000, 20.0), ("EU-Mystery", 3, 7.0)])
    rows, info = m.value_usage(elb, "AWSELB", {("AWSELB", "EU-LoadBalancerUsage"): 0.0135})
    by = rows.groupby("price_basis", observed=True)["spend_usd"].sum()
    assert by["list"] == pytest.approx(13.5) and by["billed"] == pytest.approx(7.0)
    assert info["compare"] is None


def test_coverage_of_aws_public_cost_is_reported_by_month_and_service(caplog):
    rows = [("EU-LoadBalancerUsage", 100, 2.0)] * 3
    elb = part(rows).assign(month=["2026-08", "2026-09", "2026-10"])
    prices = {("AWSELB", "EU-LoadBalancerUsage"): 0.0135}
    _, info = m.value_usage(elb, "AWSELB", prices, np.array([np.nan, 2.52, 2.52]))  # none in August
    cov = info["coverage"].set_index("month")
    assert cov.loc["2026-08", "covered_usd"] == 0 and cov.loc["2026-09", "covered_usd"] == pytest.approx(1.35)
    ec2 = part([("EU-BoxUsage:m5.xlarge", 730, 300.0)])
    _, info_ec2 = m.value_usage(ec2, "AmazonEC2", {("AmazonEC2", "EU-BoxUsage:m5.xlarge"): 0.214}, np.array([290.5]))
    assert info_ec2["coverage"] is None  # instance hours keep the Price List: nothing to cover
    with caplog.at_level("INFO"):
        share = m.public_coverage([info["coverage"]], "AWS")
    assert share["2026-08"] == 0 and share["2026-10"] == 1
    assert "missing for much of the usage to value at it in 2026-08 (0%)" in caplog.text
    assert m.public_coverage([info["coverage"].assign(covered_usd=0.0)], "AWS") is None  # a pull without it


def test_pricing_check_lists_kept_and_avoided_gaps_apart(caplog):
    cmp = pd.DataFrame({"usage_type": ["EU-BoxUsage:m5.xlarge", "EU-LoadBalancerUsage"], "valued_at": ["price_list", "aws_public"],
                        "price_list_usd": [156.2, 13.5], "aws_public_usd": [290.5, 25.2], "service": ["AmazonEC2", "AWSELB"]})
    with caplog.at_level("INFO"):
        m.pricing_check([cmp], None, "AWS")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Price List against")]
    assert len(lines) == 2
    assert "license" in lines[0] and "AmazonEC2/EU-BoxUsage:m5.xlarge 54%" in lines[0] and "AWSELB" not in lines[0]
    assert "AWS's cost" in lines[1] and "AWSELB/EU-LoadBalancerUsage 54%" in lines[1] and "AmazonEC2" not in lines[1]


def test_engine_premium_priced_out_of_elasticache_and_memorydb_nodes():
    cache = part([("EU-NodeUsage:cache.r7g.large", 730, 200.0), ("EU-ElastiCache:BackupUsage", 100, 8.5)])
    prices = {("AmazonElastiCache", "EU-NodeUsage:cache.r7g.large"): 0.2224,  # Valkey, the lowest of the engines
              ("AmazonElastiCache", "EU-ElastiCache:BackupUsage"): 0.085}
    rows, info = m.value_usage(cache, "AmazonElastiCache", prices, np.array([730 * 0.278, 8.5]))  # Redis OSS nodes
    assert rows["spend_usd"].sum() == pytest.approx(730 * 0.2224 + 8.5)
    assert info["compare"].set_index("usage_type").loc["EU-NodeUsage:cache.r7g.large", "valued_at"] == "price_list"
    db = part([("EU-NodeUsage:db.r7g.large", 730, 250.0)])
    rows, _ = m.value_usage(db, "AmazonMemoryDB", {("AmazonMemoryDB", "EU-NodeUsage:db.r7g.large"): 0.24},
                            np.array([730 * 0.343]))
    assert rows["spend_usd"].sum() == pytest.approx(730 * 0.24)


def test_licenses_billed_as_usage_of_their_own_are_left_out():
    fees = part([("EU-SQLServerLicenseUsage", 2920, 700.0)])
    rows, info = m.value_usage(fees, "AmazonRDSOCPULicenseFees", {("AmazonRDSOCPULicenseFees", "EU-SQLServerLicenseUsage"): 0.05},
                               np.array([700.0]))
    assert rows.empty and info["total"] == 0 and info["license_only"]["billed_usd"].sum() == pytest.approx(700)
    rds = part([("EU-InstanceUsage:db.m5.xl", 730, 250.0), ("EU-SQLServerLicenseUsage", 2920, 700.0)])
    prices = {("AmazonRDS", "EU-InstanceUsage:db.m5.xl"): 0.342, ("AmazonRDS", "EU-SQLServerLicenseUsage"): 0.05}
    rows, info = m.value_usage(rds, "AmazonRDS", prices, np.array([250.0, 700.0]))
    assert rows["spend_usd"].sum() == pytest.approx(730 * 0.342)
    assert list(info["license_only"]["usage_type"]) == ["EU-SQLServerLicenseUsage"]


def test_shield_protected_waf_keeps_the_standard_waf_price(caplog):
    waf = part([("EU-ShieldProtected-RuleV2", 7300, 0.0), ("EU-RuleV2", 730, 1.0)])
    prices = {("awswaf", "EU-ShieldProtected-RuleV2"): 0.00137, ("awswaf", "EU-RuleV2"): 0.00137}
    rows, info = m.value_usage(waf, "awswaf", prices, np.array([np.nan, 1.0]))  # within Shield: no public cost
    assert rows["spend_usd"].sum() == pytest.approx(7300 * 0.00137 + 1.0)  # the unprotected rule at AWS's cost
    assert info["coverage"]["free_usd"].sum() == pytest.approx(730 * 0.00137)  # only the unprotected rule to cover
    with caplog.at_level("INFO"):
        m.public_coverage([info["coverage"]], "AWS")
    assert "missing" not in caplog.text


WAF_ROWS = [("EU-ShieldProtected-RuleV2", 7300, 0.0), ("EU-ShieldProtected-WebACLV2", 730, 0.0),
            ("EU-ShieldProtected-RequestV2-Tier1", 2e9, 0.0), ("EU-ShieldProtected-Capped-RequestV2-Tier0", 1e9, 0.0),
            ("EU-ShieldProtected-RequestV2-Tier3-2500WCU", 5e8, 200.0), ("EU-RequestV2-Tier1", 3e8, 180.0),
            ("EU-ShieldProtected-AMR-BotControl-Request", 1e9, 1000.0), ("EU-AMR-BotControl", 730, 10.0),
            ("EU-RequestV2-32KB", 1e6, 0.3)]


def test_waf_on_requests_counts_each_request_once_and_leaves_configuration_out():
    waf = part(WAF_ROWS)
    prices = {("awswaf", "EU-ShieldProtected-RuleV2"): 0.00137, ("awswaf", "EU-ShieldProtected-WebACLV2"): 0.00685}
    rows, info = m.value_usage(waf, "awswaf", prices, waf_basis="requests")
    assert set(rows["service"]) == {"awswaf:requests"} and set(rows["bucket"]) == {"Other"}
    # each request once, in its capacity tier too, at the base rate; no body-inspection surcharge
    assert rows["spend_usd"].sum() == pytest.approx((2e9 + 1e9 + 5e8 + 3e8) * 0.60e-6 + 1e9 * 5e-6)
    assert info["waf"]["requests"] == pytest.approx(3.8e9) and info["waf"]["premium"] == pytest.approx(1e9)
    assert info["waf"]["list_left_out"] == pytest.approx(7300 * 0.00137 + 730 * 0.00685)
    rows, _ = m.value_usage(waf, "awswaf", prices)  # the default: at list price, as awswaf
    assert set(rows["service"]) == {"awswaf"}


def test_a_model_on_waf_requests_refuses_a_list_price_waf_line():
    model = {"waf_basis": "requests", "features": [], "regions": [], "groups": {}, "settings": {}}
    with pytest.raises(m.EstimateError, match="awswaf:requests"):
        m.predict_project(model, pd.DataFrame({"region": ["eu-west-1"], "service": ["awswaf"], "monthly_spend_usd": [100.0]}))
    with pytest.raises(m.EstimateError, match="list price"):
        m.predict_project({**model, "waf_basis": "list"},
                          pd.DataFrame({"region": ["eu-west-1"], "service": ["awswaf:requests"], "monthly_spend_usd": [10.0]}))
