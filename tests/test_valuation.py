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
    assert info["from_public"] == pytest.approx(25.2) and set(rows["price_basis"]) == {"list"}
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
    rds = part([("USE2-InstanceUsage:db.m5.xl", 730, 1500.0), ("USE2-RDS:GP3-Storage", 1000, 115.0)])
    prices = {("AmazonRDS", "USE2-InstanceUsage:db.m5.xl"): 0.342, ("AmazonRDS", "USE2-RDS:GP3-Storage"): 0.1}
    rows, _ = m.value_usage(rds, "AmazonRDS", prices, np.array([730 * 2.04, 115.0]))  # SQL Server Enterprise hours
    assert rows["spend_usd"].sum() == pytest.approx(730 * 0.342 + 115.0)


def test_without_aws_public_cost_nothing_changes():
    elb = part([("EU-LoadBalancerUsage", 1000, 20.0), ("EU-Mystery", 3, 7.0)])
    rows, info = m.value_usage(elb, "AWSELB", {("AWSELB", "EU-LoadBalancerUsage"): 0.0135})
    by = rows.groupby("price_basis", observed=True)["spend_usd"].sum()
    assert by["list"] == pytest.approx(13.5) and by["billed"] == pytest.approx(7.0)
    assert info["compare"] is None
