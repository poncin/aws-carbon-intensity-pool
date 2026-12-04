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


def make_data(n_accounts=250, n_months=4, seed=5, kg_per_hour=None):
    """kg_per_hour: EC2 carbon per normalized hour of each family, at grid 1 (default: the same for both)."""
    rng = np.random.default_rng(seed)
    kg_h = kg_per_hour or {f: KG_PER_HOUR for f in PER_HOUR}
    months = [str(p) for p in pd.period_range("2026-01", periods=n_months, freq="M")]
    spend, carbon = [], []
    for a in range(n_accounts):
        acct = f"{a:012d}"
        size, newer = rng.lognormal(0, 1.0), rng.uniform(0, 1)  # share of hours on m7a
        volumes = rng.uniform(0.1, 0.5)  # EBS per instance dollar, so volumes and instances can be told apart
        regions = [r for r in GRID if rng.random() < 0.6] or ["eu-west-1"]
        rds = rng.random() < 0.5
        for mth in months:
            for r in regions:
                hours = 30000 * size / len(regions) * rng.lognormal(0, 0.1)
                p, g = PRICE[r], GRID[r]
                fam_hours = {"m5": hours * (1 - newer), "m7a": hours * newer}
                fam_usd = {f: h * p * PER_HOUR[f] for f, h in fam_hours.items()}
                usd_inst = sum(fam_usd.values())
                ebs, s3 = volumes * usd_inst, 0.2 * usd_inst
                rows = [("AmazonEC2", "compute", f, fam_usd[f], fam_hours[f], fam_usd[f]) for f in fam_hours]
                rows += [("AmazonEC2", "ebs", "", ebs, 0.0, 0.0), ("AmazonS3", "storage", "", s3, 0.0, 0.0)]
                ec2_kg = sum(h * kg_h[f] for f, h in fam_hours.items()) * g + ebs / p * KG_PER_USD["ebs"] * g
                kg = {"EC2": ec2_kg, "S3": s3 / p * KG_PER_USD["storage"] * g}
                if rds:
                    rows.append(("AmazonRDS", "", "", 0.5 * usd_inst, 0.0, 0.0))
                    kg["Other"] = 0.5 * usd_inst / p * KG_PER_USD["rds"] * g
                spend += [(mth, acct, r, *row) for row in rows]
                carbon += [(mth, acct, r, b, v * rng.lognormal(0, 0.02)) for b, v in kg.items()]
    spend = pd.DataFrame(spend, columns=["month", "account_id", "region", "service", "component", "family", "spend_usd",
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
    ds_h, _, _ = fit(carbon, spend, ec2_unit="hours")
    ds_u, _, _ = fit(carbon, spend)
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
    _, _, cal_h = fit(carbon, spend, ec2_unit="hours")
    _, _, cal_u = fit(carbon, spend)
    assert cal_h["EC2"] < 0.03                 # the noise
    assert cal_u["EC2"] > 3 * cal_h["EC2"]     # dearer instances read as more carbon
    assert cal_h["Other"] < 0.03 and cal_h["S3"] < 0.03  # Region multipliers still shared by every bucket


def test_without_hours_in_the_spend_file_ec2_stays_in_dollars(data):
    carbon, spend = data
    ds, _, _ = fit(carbon, spend.drop(columns=["normalized_hours", "normalized_hours_usd"]), ec2_unit="hours")
    assert ds.hour_price is None and ds.info["ec2_spend_in_hours"] == 0


def test_predict_takes_instance_types_and_hours(data, tmp_path):
    carbon, spend = data
    carbon.to_csv(tmp_path / "carbon.csv", index=False)
    spend.to_csv(tmp_path / "spend.csv", index=False)
    m.main(["fit", "--data", str(tmp_path), "--out", str(tmp_path / "model"), "--bootstrap", "20", "--folds", "3",
            "--months", "0", "--ec2-unit", "hours"])
    model = json.loads((tmp_path / "model" / "model.json").read_text())
    assert model["settings"]["ec2_unit"] == "hours" and "AmazonEC2:compute" in model["ec2_hour_price"]["features"]
    project = pd.DataFrame({"region": ["eu-west-1", "eu-west-1", "eu-west-3"],
                            "service": ["", "", ""], "instance": ["m5.xlarge", "m7a.xlarge", "m5.2xlarge"],
                            "monthly_hours": [730.0, 730.0, 730.0], "monthly_spend_usd": [np.nan] * 3})
    est = m.predict_project(model, project)
    truth = [730 * 8 * KG_PER_HOUR * 1.3, 730 * 8 * KG_PER_HOUR * 1.3, 730 * 16 * KG_PER_HOUR * 0.2]
    np.testing.assert_allclose(est["total_kg"].iloc[:3], truth, rtol=0.1)  # the family's price does not matter
    assert list(est["service"].iloc[:3]) == ["AmazonEC2:compute"] * 3
    with pytest.raises(m.EstimateError, match="numbered size"):
        m.predict_project(model, project.assign(instance=["m5.metal"] * 3))


def test_diagnose_scores_families_on_held_out_accounts():
    logging.disable(logging.WARNING)
    carbon, spend = make_data(kg_per_hour={"m5": 0.0020, "m7a": 0.0010})
    report = m.diagnose(carbon, spend, m.Settings(folds=3))
    logging.disable(logging.NOTSET)
    assert "EC2 instances in normalized hours: 100% of their spend" in report
    rows = {line[3:39].strip(): line for line in report.splitlines()
            if line.startswith(("   components, Other's own multipliers", "   same, Xen apart, by family age"))}
    ec2_out = lambda label: float(rows[label][54:63].strip().rstrip("%"))  # held-out EC2 column
    assert ec2_out("same, Xen apart, by family age") < 0.2 * ec2_out("components, Other's own multipliers")
    assert "--no-ec2-migration" not in report.split("best option: ")[1].splitlines()[0]  # a tie goes to the default
    assert "3b. EC2 by instance family or launch period" in report  # m7a apart, as a family or a launch period
    assert any(f"compute           AmazonEC2:{x}" in report for x in ("m7a", "compute-from2023", "compute-age2-5"))


def test_a_coefficient_per_family_when_carbon_per_hour_differs_between_families():
    # per hour, m7a carries half m5's carbon though it costs twice as much: neither hours nor dollars say it
    logging.disable(logging.WARNING)
    carbon, spend = make_data(kg_per_hour={"m5": 0.0020, "m7a": 0.0010})
    ds_c, _, cal_c = fit(carbon, spend)
    ds_h, _, cal_h = fit(carbon, spend, ec2_unit="hours")
    ds_f, fits, cal_f = fit(carbon, spend, ec2_split="family")
    logging.disable(logging.NOTSET)
    assert {"AmazonEC2:m5", "AmazonEC2:m7a"} <= set(ds_f.features) and "AmazonEC2:compute" not in ds_f.features
    assert cal_f["EC2"] < 0.03 and cal_c["EC2"] > 0.05 and cal_h["EC2"] > 0.05  # neither unit alone can say it
    per_hour = {f: sum(g[1][ds_f.features.index(f"AmazonEC2:{f}")] for g in fits.values())
                * ds_f.hour_price["features"][f"AmazonEC2:{f}"]["all"] for f in PER_HOUR}
    assert per_hour["m7a"] / per_hour["m5"] == pytest.approx(0.5, rel=0.1)
    assert ds_f.component_feature["AmazonEC2:m7a"] == "AmazonEC2:m7a"


def test_a_small_family_keeps_its_component(data):
    carbon, spend = data
    few = spend["account_id"].isin(spend["account_id"].unique()[:5]) | (spend["family"] != "m7a")
    ds, _, _ = fit(carbon, spend[few], ec2_split="family")  # m7a in 5 accounts: under the 10-account minimum
    assert "AmazonEC2:m5" in ds.features and "AmazonEC2:m7a" not in ds.features and "AmazonEC2:compute" in ds.features


def test_predict_by_family_and_an_unknown_family_takes_the_mix(tmp_path):
    logging.disable(logging.WARNING)
    carbon, spend = make_data(kg_per_hour={"m5": 0.0020, "m7a": 0.0010})
    carbon.to_csv(tmp_path / "carbon.csv", index=False)
    spend.to_csv(tmp_path / "spend.csv", index=False)
    m.main(["fit", "--data", str(tmp_path), "--out", str(tmp_path / "model"), "--bootstrap", "20", "--folds", "3",
            "--months", "0", "--ec2-split", "family"])
    logging.disable(logging.NOTSET)
    model = json.loads((tmp_path / "model" / "model.json").read_text())
    project = pd.DataFrame({"region": ["eu-west-1"] * 3, "instance": ["m5.xlarge", "m7a.xlarge", "c5.xlarge"],
                            "monthly_hours": [730.0] * 3})
    est = m.predict_project(model, project)
    np.testing.assert_allclose(est["total_kg"].iloc[:2], [730 * 8 * 0.0020 * 1.3, 730 * 8 * 0.0010 * 1.3], rtol=0.05)
    assert est["service"].iloc[2] == "AmazonEC2 (your instances' mix)"
    assert est["total_kg"].iloc[1] < est["total_kg"].iloc[2] < est["total_kg"].iloc[0]


def test_families_lean_on_their_component_only_as_far_as_their_data_is_thin():
    logging.disable(logging.WARNING)
    carbon, spend = make_data(kg_per_hour={"m5": 0.0020, "m7a": 0.0010})  # kg per $: 0.083 and 0.021
    per_usd = {}
    for spread in (0.0, 0.5, 0.01):
        ds, fits, _ = fit(carbon, spend, ec2_split="family", family_spread=spread)
        per_usd[spread] = {f: sum(g[1][ds.features.index(f"AmazonEC2:{f}")] for g in fits.values()) for f in PER_HOUR}
    logging.disable(logging.NOTSET)
    assert ds.feature_group == {"AmazonEC2:m5": "compute", "AmazonEC2:m7a": "compute"}
    for f in PER_HOUR:  # 250 accounts each: the default spread leaves them where their data puts them
        assert per_usd[0.5][f] == pytest.approx(per_usd[0.0][f], rel=0.02)
    tight = per_usd[0.01]  # a 1% spread forces them together
    assert tight["m7a"] / tight["m5"] > 0.9 and per_usd[0.0]["m7a"] / per_usd[0.0]["m5"] < 0.35


def test_holdout_reports_ec2_and_s3(data):
    carbon, spend = data
    cfg = m.Settings(bootstrap=0, folds=3)
    ds = m.prepare(carbon, spend, cfg)
    cv = m.cross_validate(ds, cfg, m._weights(ds, cfg))["total_lbm"]
    assert 0 < cv["ec2_wape_holdout"] < 1 and 0 < cv["s3_wape_holdout"] < 0.1


def test_check_shows_ec2_usage_types_of_chosen_accounts_offline(tmp_path, capsys):
    ck = tmp_path / "checkpoint"
    name = "Amazon Elastic Compute Cloud - Compute"
    (ck / "usage_types").mkdir(parents=True)
    (ck / "usage_types" / "eu-west-1.json").write_text(json.dumps(["EUW1-BoxUsage:u-6tb1.112xlarge", "EUW1-HostUsage:u-6tb1"]))
    (ck / "usage_types" / "eu-west-3.json").write_text(json.dumps(["EUW3-BoxUsage:m5.xlarge"]))
    (ck / "state.json").write_text(json.dumps({"params": {"start": "2026-01", "end": "2026-02"},
                                               "discovery": {"services": [name, "Amazon S3"]}}))
    pages = ck / "services" / m._slug(name) / "all"
    pages.mkdir(parents=True)
    pd.DataFrame([("2026-01-01", "000000001111", "EUW1-BoxUsage:u-6tb1.112xlarge", 744, 40000),
                  ("2026-01-01", "000000002222", "EUW1-HostUsage:u-6tb1", 744, 40000),
                  ("2026-01-01", "000000002222", "EUW3-BoxUsage:m5.xlarge", 100, 20),
                  ("2026-01-01", "000000003333", "EUW3-BoxUsage:m5.xlarge", 50, 10)],
                 columns=m.UNIT_COLS[:5]).to_csv(pages / "p00000.csv.gz", index=False)  # an older page: no public cost
    carbon = pd.DataFrame({"month": ["2026-01-01"] * 3, "account_id": ["000000001111", "000000002222", "000000003333"],
                           "region": ["eu-west-1"] * 3, "bucket": ["EC2"] * 3, "model_version": ["v3.0.1"] * 3,
                           "total_lbm_kg": [9000.0, 2000.0, 5.0], "scope2_lbm_kg": [5000.0, 1000.0, 3.0],
                           "scope1_kg": [0.0] * 3, "scope3_lbm_kg": [4000.0, 1000.0, 2.0]})
    carbon.to_csv(tmp_path / "carbon.csv", index=False)
    m.main(["check", "--data", str(tmp_path), "--offline", "--accounts", "1111", "2222", "9999"])
    out = capsys.readouterr().out
    assert "...1111  EC2 tCO2e by Region: eu-west-1 9.0 (scope 2 5.0)" in out
    assert "EUW1-BoxUsage:u-6tb1.112xlarge" in out and "667 k normalized" in out  # 744 h x 896
    assert "EUW1-HostUsage:u-6tb1" in out and "host" in out
    assert "eu-west-3      EUW3-BoxUsage:m5.xlarge" in out and "3333" not in out  # only the chosen accounts
    assert "9999: no matching account ids" in out


def xen_data(n_months=3):
    """High-memory hosts: x1 on Xen-era hardware carries a third of x2idn's carbon per dollar (in 2025: counted as
    moved to Nitro hardware from 2026, as observed)."""
    rng = np.random.default_rng(11)
    spend, carbon = [], []
    for a in range(120):
        acct, old = f"{a:012d}", rng.random() < 0.4
        fam, kg_usd = ("x1", 0.02) if old else ("x2idn", 0.06)
        for mth in [str(p) for p in pd.period_range("2025-01", periods=n_months, freq="M")]:
            x, r = 20000 * rng.lognormal(0, 0.5), 5000 * rng.lognormal(0, 0.5)
            spend += [(mth, acct, "eu-west-1", "AmazonEC2", "highmem", fam, x),
                      (mth, acct, "eu-west-1", "AmazonEC2", "compute-r", "r6i", r),
                      (mth, acct, "eu-west-1", "AmazonS3", "storage", "", 0.2 * r)]
            carbon += [(mth, acct, "eu-west-1", "EC2", (kg_usd * x + 0.065 * r) * rng.lognormal(0, 0.02)),
                       (mth, acct, "eu-west-1", "S3", 0.2 * r * 0.03)]
    spend = pd.DataFrame(spend, columns=["month", "account_id", "region", "service", "component", "family", "spend_usd"])
    spend["bucket"], spend["price_basis"] = spend["service"].map(m.bucket_of), "list"
    carbon = pd.DataFrame(carbon, columns=["month", "account_id", "region", "bucket", "kg"])
    carbon["scope2_lbm_kg"], carbon["scope1_kg"], carbon["scope3_lbm_kg"] = 0.6 * carbon["kg"], 0.0, 0.4 * carbon["kg"]
    carbon["total_lbm_kg"], carbon["model_version"] = carbon["kg"], "v3.0.1"
    carbon = carbon.drop(columns="kg")
    return carbon, spend


def test_xen_era_families_get_a_coefficient_apart():
    carbon, spend = xen_data()
    logging.disable(logging.WARNING)
    ds0, _, cal0 = fit(carbon, spend, ec2_era=False)
    ds, fits, cal = fit(carbon, spend)  # the default
    logging.disable(logging.NOTSET)
    assert "AmazonEC2:highmem-xen" in ds.features and "AmazonEC2:highmem-xen" not in ds0.features
    kg = lambda f: sum(g[1][ds.features.index(f)] for g in fits.values())
    assert kg("AmazonEC2:highmem-xen") / kg("AmazonEC2:highmem") == pytest.approx(1 / 3, rel=0.1)
    assert cal["EC2"] < 0.03 < cal0["EC2"]
    assert ds.component_feature["AmazonEC2:highmem-xen"] == "AmazonEC2:highmem-xen"


def test_a_contribution_with_xen_era_features_validates(tmp_path):
    carbon, spend = xen_data(n_months=6)
    carbon.to_csv(tmp_path / "carbon.csv", index=False)
    spend.to_csv(tmp_path / "spend.csv", index=False)
    logging.disable(logging.WARNING)
    m.main(["fit", "--data", str(tmp_path), "--out", str(tmp_path / "model"), "--bootstrap", "30", "--folds", "3"])
    out = tmp_path / "contributions" / "v3.0.1" / "acme-test.json"
    m.main(["export", "--model", str(tmp_path / "model" / "model.json"), "--contributor", "acme-test", "--out", str(out)])
    logging.disable(logging.NOTSET)
    assert m.validate_contribution(out) == []
    services = json.loads(out.read_text())["scope_groups"]["scope2_lbm"]["services"]
    assert "AmazonEC2:highmem-xen" in services and "AmazonEC2:highmem" in services


def test_launch_periods_split_components_and_bahrain_is_left_out(tmp_path):
    assert [m.launch_period(f) for f in ("m4", "x1e", "m5", "r6i", "m7i", "m12q", "u-6tb1", "u7i-12tb", "inf2", "zz")] \
        == ["to2016", "2017-19", "2017-19", "2020-22", "from2023", "", "2017-19", "from2023", "from2023", ""]
    assert [m.launch_year(f) for f in ("m8i", "c8gd", "r8in", "m9g", "c9gd", "r9g", "t9g", "x8i", "p6-b200", "trn3",
                                       "u7inh-32tb", "m9q")] == [2025, 2025, 2026, 2026, 2026, 2026, 2026, 2026, 2025,
                                                                 2026, 2024, 2026]
    logging.disable(logging.WARNING)
    carbon, spend = make_data(kg_per_hour={"m5": 0.0020, "m7a": 0.0010})
    bh = spend[spend["region"] == "eu-west-1"].assign(region="me-south-1")
    cb = carbon[carbon["region"] == "eu-west-1"].assign(region="me-south-1")
    cb[["total_lbm_kg", "scope2_lbm_kg", "scope3_lbm_kg"]] *= 19  # a Region out of service
    carbon2, spend2 = pd.concat([carbon, cb]), pd.concat([spend, bh])
    ds, fits, cal = fit(carbon2, spend2, ec2_split="launch")
    logging.disable(logging.NOTSET)
    assert "me-south-1" not in ds.regions and not any(r.startswith("me-south-1") for r in ds.regions)
    assert {"AmazonEC2:compute-2017-19", "AmazonEC2:compute-from2023"} <= set(ds.features)
    assert ds.feature_group["AmazonEC2:compute-from2023"] == "compute" and cal["EC2"] < 0.03
    carbon2.to_csv(tmp_path / "carbon.csv", index=False)
    spend2.to_csv(tmp_path / "spend.csv", index=False)
    logging.disable(logging.WARNING)
    m.main(["fit", "--data", str(tmp_path), "--out", str(tmp_path / "model"), "--bootstrap", "0", "--folds", "3",
            "--months", "0", "--ec2-split", "launch"])
    logging.disable(logging.NOTSET)
    model = json.loads((tmp_path / "model" / "model.json").read_text())
    est = m.predict_project(model, pd.DataFrame({"region": ["eu-west-1"], "instance": ["m7a.xlarge"], "monthly_hours": [730.0]}))
    assert est["service"].iloc[0] == "AmazonEC2:compute-from2023"
    assert est["total_kg"].iloc[0] == pytest.approx(730 * 8 * 0.0010 * 1.3, rel=0.05)
    with pytest.raises(m.EstimateError, match="nonfunctional"):
        m.predict_project(model, pd.DataFrame({"region": ["me-south-1"], "service": ["AmazonRDS"], "monthly_spend_usd": [1.0]}))


def test_amortization_shows_scope_1_3_falling_on_old_hardware_only(tmp_path):
    # x1 (Xen-era): its racks pass 6 years after the first year, so scope 1+3 per $ drops to 0; scope 2 stays
    rng = np.random.default_rng(4)
    months = [str(p) for p in pd.period_range("2024-01", periods=24, freq="M")]
    spend, carbon = [], []
    for a in range(150):
        acct, old = f"{a:012d}", rng.random() < 0.5
        fam = "x1" if old else "x2idn"
        for k, mth in enumerate(months):
            x, r = 20000 * rng.lognormal(0, 0.4), 5000 * rng.lognormal(0, 0.4)
            s2 = 0.012 * x if old else 0.036 * x
            s13 = (0.008 * x if k < 12 else 0.0) if old else 0.024 * x
            spend += [(mth, acct, "eu-west-1", "AmazonEC2", "highmem", fam, x),
                      (mth, acct, "eu-west-1", "AmazonEC2", "compute-r", "r6i", r),
                      (mth, acct, "eu-west-1", "AmazonS3", "storage", "", r),
                      (mth, acct, "eu-west-1", "AmazonRDS", "", "", r)]
            noise = rng.lognormal(0, 0.02)
            carbon += [(mth, acct, "eu-west-1", "EC2", (s2 + 0.04 * r) * noise, (s13 + 0.025 * r) * noise),
                       (mth, acct, "eu-west-1", "S3", 0.02 * r, 0.01 * r),
                       (mth, acct, "eu-west-1", "Other", 0.03 * r, 0.02 * r)]
    spend = pd.DataFrame(spend, columns=["month", "account_id", "region", "service", "component", "family", "spend_usd"])
    spend["bucket"], spend["price_basis"] = spend["service"].map(m.bucket_of), "list"
    carbon = pd.DataFrame(carbon, columns=["month", "account_id", "region", "bucket", "scope2_lbm_kg", "scope3_lbm_kg"])
    carbon["scope1_kg"], carbon["model_version"] = 0.0, "v3.0.1"
    carbon["total_lbm_kg"] = carbon["scope2_lbm_kg"] + carbon["scope3_lbm_kg"]
    carbon.to_csv(tmp_path / "carbon.csv", index=False)
    spend.to_csv(tmp_path / "spend.csv", index=False)
    logging.disable(logging.WARNING)
    report = m.amortization(tmp_path, m.Settings(months=None, bootstrap=10, period_months=6))
    logging.disable(logging.NOTSET)
    table = {}
    current = None
    rows = report.split("last/first\n", 1)[1].split("\nBlank:", 1)[0].splitlines()
    for line in rows:
        tokens = line.split()
        if line[3] != " ":
            current, tokens = tokens[0], tokens[1:]
        table[(current, tokens[0])] = float(tokens[-2] if tokens[-1].startswith("[") else tokens[-1])  # last/first
    assert table[("AmazonEC2:highmem-xen", "1+3")] < 0.1 and table[("AmazonEC2:highmem-xen", "2")] == pytest.approx(1, abs=0.1)
    assert table[("AmazonEC2:highmem", "1+3")] == pytest.approx(1, abs=0.1)
    assert table[("AmazonEC2:highmem", "2")] == pytest.approx(1, abs=0.1)
    assert "2024H1" in report and "2025H2" in report and "[" in report


def test_hpc_sizes_count_as_the_whole_host():
    uts = ["EUW3-BoxUsage:hpc7a.12xlarge", "EUW3-BoxUsage:hpc7a.96xlarge", "EUW3-BoxUsage:hpc8a.24xlarge",
           "EUW3-BoxUsage:hpc8a.48xlarge", "EUW3-BoxUsage:m7i.xlarge"]
    f = m.normalized_hour_factors(uts, lambda u: 8.64 if "hpc" in u else 0.2352)
    assert list(f) == [768.0, 768.0, 384.0, 384.0, 8.0]  # hpc8a: its largest size seen stands for the host
    assert m.instance_factor("hpc7g", "4xlarge") == 128.0 and m.instance_factor("m7i", "4xlarge") == 32.0
    # priced by size instead, an HPC size counts as its size
    f = m.normalized_hour_factors(uts[:2], lambda u: 1.08 if "12xlarge" in u else 8.64)
    assert list(f) == [96.0, 768.0]
