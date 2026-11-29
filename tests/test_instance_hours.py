"""EC2 instances fitted on normalized instance-hours: synthetic data where AWS allocates EC2 carbon by
normalized hours, two instance families of the same component cost different amounts per hour, and Region
price levels differ, so a fit on dollars misreads accounts running the dearer family."""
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

GRID = {"eu-west-1": 1.3, "eu-west-3": 0.2, "us-east-1": 1.0}     # carbon per unit of hardware, by Region
PRICE = {"eu-west-1": 1.0, "eu-west-3": 1.1, "us-east-1": 0.9}    # Region price level, every service
PER_HOUR = {"m5": 0.024, "m7a": 0.048}  # list $ per normalized hour at price level 1: the same component
KG_PER_HOUR = 0.0012                    # EC2 carbon per normalized hour, at grid 1, whatever the family
KG_PER_USD = {"ebs": 0.01, "storage": 0.03, "rds": 0.05}  # at price level 1 and grid 1


def make_data(n_accounts=250, n_months=4, seed=5):
    rng = np.random.default_rng(seed)
    months = [str(p) for p in pd.period_range("2026-01", periods=n_months, freq="M")]
    spend, carbon = [], []
    for a in range(n_accounts):
        acct = f"{a:012d}"
        size, newer = rng.lognormal(0, 1.0), rng.uniform(0, 1)  # share of hours on the dearer family
        regions = [r for r in GRID if rng.random() < 0.6] or ["eu-west-1"]
        rds = rng.random() < 0.5
        for mth in months:
            for r in regions:
                hours = 30000 * size / len(regions) * rng.lognormal(0, 0.1)
                p, g = PRICE[r], GRID[r]
                usd_inst = hours * p * ((1 - newer) * PER_HOUR["m5"] + newer * PER_HOUR["m7a"])
                ebs, s3 = 0.3 * usd_inst, 0.2 * usd_inst
                rows = [("AmazonEC2", "compute", usd_inst, hours, usd_inst), ("AmazonEC2", "ebs", ebs, 0.0, 0.0),
                        ("AmazonS3", "storage", s3, 0.0, 0.0)]
                ec2_kg = hours * KG_PER_HOUR * g + ebs / p * KG_PER_USD["ebs"] * g
                kg = {"EC2": ec2_kg, "S3": s3 / p * KG_PER_USD["storage"] * g}
                if rds:
                    rows.append(("AmazonRDS", "", 0.5 * usd_inst, 0.0, 0.0))
                    kg["Other"] = 0.5 * usd_inst / p * KG_PER_USD["rds"] * g
                spend += [(mth, acct, r, svc, c, x, h, hu) for svc, c, x, h, hu in rows]
                carbon += [(mth, acct, r, b, v * rng.lognormal(0, 0.02)) for b, v in kg.items()]
    spend = pd.DataFrame(spend, columns=["month", "account_id", "region", "service", "component", "spend_usd",
                                         "normalized_hours", "normalized_hours_usd"])
    spend["bucket"], spend["price_basis"] = spend["service"].map(m.bucket_of), "list"
    carbon = pd.DataFrame(carbon, columns=["month", "account_id", "region", "bucket", "kg"])
    carbon["scope2_lbm_kg"], carbon["scope1_kg"], carbon["scope3_lbm_kg"] = 0.6 * carbon["kg"], 0.0, 0.4 * carbon["kg"]
    carbon["total_lbm_kg"] = carbon["kg"]
    carbon["model_version"] = "v3.0.1"
    return carbon.drop(columns="kg"), spend


@pytest.fixture(scope="module")
def data():
    logging.disable(logging.WARNING)
    yield make_data()
    logging.disable(logging.NOTSET)


def fit(carbon, spend, **kw):
    cfg = m.Settings(bootstrap=0, cross_bucket=False, **kw)
    ds = m.prepare(carbon, spend, cfg)
    w = m._weights(ds, cfg)
    full = np.ones(len(ds.row_spend))
    fits = {g: m.fit_group(ds, y, w, full, cfg) for g, y in ds.targets.items()}
    return ds, fits, m.calibration(ds, fits, ("EC2", "S3", "Other"))


def test_size_factors_follow_aws_normalization():
    assert [m.size_factor(s) for s in ("nano", "large", "xlarge", "2xlarge", "24xlarge", "metal-48xl", "metal")] \
        == [0.25, 4, 8, 16, 192, 384, None]
    prices = {"EUW3-BoxUsage:m5.large": 0.112, "EUW3-BoxUsage:m5.metal": 5.376, "EUW3-SpotUsage:c5.2xlarge": 0.40,
              "EUW3-BoxUsage:m6g.metal": 3.0, "EUW3-CPUCredits:t3": 0.05, "EUW3-EBS:VolumeUsage.gp3": 0.09,
              "EUW3-BoxUsage:m7i-flex.xlarge": 0.21, "EUW3-UnusedBox:r6i.4xlarge": 1.1}
    f = m.normalized_hour_factors(list(prices), prices.get)
    # metal: priced like m5.24xlarge, so it counts 192; m6g.metal has no sized sibling here, so it stays in dollars
    np.testing.assert_allclose(f, [4, 192, 16, np.nan, np.nan, np.nan, 8, 32])


def test_hours_value_each_region_feature_at_its_own_average_price(data):
    carbon, spend = data
    ds_h, _, _ = fit(carbon, spend)
    ds_u, _, _ = fit(carbon, spend, ec2_unit="usd")
    j = ds_h.features.index("AmazonEC2:compute")
    for r in GRID:  # each Region keeps its instance spend: hours are valued at its own average price
        rows_h, rows_u = ds_h.ridx == ds_h.regions.index(r), ds_u.ridx == ds_u.regions.index(r)
        assert ds_h.X[rows_h, j].sum() == pytest.approx(ds_u.X[rows_u, j].sum(), rel=1e-9)
    prices = ds_h.hour_price["features"]["AmazonEC2:compute"]
    assert prices["eu-west-3"] / prices["us-east-1"] == pytest.approx(1.1 / 0.9, rel=0.05)  # Region price levels
    assert ds_h.hour_price["region_index"]["eu-west-3"] > 1 > ds_h.hour_price["region_index"]["us-east-1"]
    assert 0.3 < ds_h.info["ec2_spend_in_hours"] < 1


def test_hours_explain_ec2_carbon_where_dollars_cannot(data):
    carbon, spend = data
    _, _, cal_h = fit(carbon, spend)
    _, _, cal_u = fit(carbon, spend, ec2_unit="usd")
    assert cal_h["EC2"] < 0.03                 # the noise
    assert cal_u["EC2"] > 3 * cal_h["EC2"]     # dearer instances read as more carbon
    assert cal_h["Other"] < 0.03 and cal_h["S3"] < 0.03  # Region multipliers still shared by every bucket


def test_without_hours_in_the_spend_file_ec2_stays_in_dollars(data):
    carbon, spend = data
    ds, _, _ = fit(carbon, spend.drop(columns=["normalized_hours", "normalized_hours_usd"]))
    assert ds.hour_price is None and ds.info["ec2_spend_in_hours"] == 0


def test_predict_takes_instance_types_and_hours(data, tmp_path):
    carbon, spend = data
    carbon.to_csv(tmp_path / "carbon.csv", index=False)
    spend.to_csv(tmp_path / "spend.csv", index=False)
    m.main(["fit", "--data", str(tmp_path), "--out", str(tmp_path / "model"), "--bootstrap", "20", "--folds", "3",
            "--months", "0"])
    model = json.loads((tmp_path / "model" / "model.json").read_text())
    assert model["settings"]["ec2_unit"] == "hours" and "AmazonEC2:compute" in model["ec2_hour_price"]["features"]
    project = pd.DataFrame({"region": ["eu-west-1", "eu-west-1", "eu-west-3"],
                            "service": ["", "", ""], "instance": ["m5.xlarge", "m7a.xlarge", "m5.2xlarge"],
                            "monthly_hours": [730.0, 730.0, 730.0], "monthly_spend_usd": [np.nan] * 3})
    est = m.predict_project(model, project)
    truth = [730 * 8 * KG_PER_HOUR * 1.3, 730 * 8 * KG_PER_HOUR * 1.3, 730 * 16 * KG_PER_HOUR * 0.2]
    np.testing.assert_allclose(est["total_kg"].iloc[:3], truth, rtol=0.1)  # the family's price does not matter
    assert list(est["service"].iloc[:3]) == ["AmazonEC2:compute"] * 3
    with pytest.raises(SystemExit, match="numbered size"):
        m.predict_project(model, project.assign(instance=["m5.metal"] * 3))


def test_diagnose_compares_dollars_and_hours(data):
    carbon, spend = data
    report = m.diagnose(carbon, spend, m.Settings(folds=3))
    assert report.count("same, EC2 in normalized hours") >= 3
    assert "EC2 instances in normalized hours: 100% of their spend" in report
    rows = {line[3:39].strip(): line for line in report.splitlines() if line.startswith("   same, EC2 in normalized")
            or line.startswith("   shared multipliers, EC2 in dollars")}
    ec2 = lambda label: float(rows[label][47:54].strip().rstrip("%"))
    assert ec2("same, EC2 in normalized hours") < ec2("shared multipliers, EC2 in dollars")
