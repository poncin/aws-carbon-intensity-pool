"""Previous-generation families AWS moved to Nitro hardware: synthetic 36 months where t2 and m4 carry carbon on
their own hardware until their 2024 wave and none from 2025, i2 none from 2024, while i3 and x1 (in no wave) and the
Nitro families keep theirs. Dated "-pg" parts separate the two regimes; predict warns, and --physical prices moved
hours as their successor."""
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

KG = {"m5": 0.05, "t3": 0.02, "m4": 0.03, "t2": 0.03, "i2": 0.04, "i3": 0.04, "x1": 0.01, "x2idn": 0.04}
PER_HOUR = {"m5": 0.024, "t3": 0.021, "m4": 0.025, "t2": 0.023, "i2": 0.05, "i3": 0.045, "x1": 0.07, "x2idn": 0.065}


def kg_per_usd(family, month):
    return 0.0 if m.migrated(family, int(month[:4])) else KG[family]


def make_data(n_accounts=240, seed=5):
    rng = np.random.default_rng(seed)
    months = [str(p) for p in pd.period_range("2023-11", "2026-10", freq="M")]
    spend, carbon = [], []
    for a in range(n_accounts):
        acct = f"{a:012d}"
        fams = ["m5", "t3", "m4", "t2", "i2", "i3"] + (["x1"] if a % 8 == 0 else []) + (["x2idn"] if a % 5 == 0 else [])
        mix = dict(zip(fams, rng.dirichlet(np.ones(len(fams)))))
        size, region = rng.lognormal(0, 0.7), ("eu-west-1", "eu-west-3")[a % 2]
        mult = 1.0 if region == "eu-west-1" else 0.3
        for mth in months:
            ec2_kg, s3 = 0.0, 0.0
            for f, share in mix.items():
                usd = 3000 * size * share * rng.lognormal(0, 0.1)
                comp = m.component_of("AmazonEC2", f"BoxUsage:{f}.xlarge")
                spend.append((mth, acct, region, "AmazonEC2", comp, f, usd, usd / PER_HOUR[f], usd))
                ec2_kg += usd * kg_per_usd(f, mth) * mult
                s3 += 0.1 * usd
            spend.append((mth, acct, region, "AmazonS3", "storage", "", s3, 0.0, 0.0))
            carbon += [(mth, acct, region, "EC2", ec2_kg * rng.lognormal(0, 0.02)),
                       (mth, acct, region, "S3", 0.03 * s3 * mult)]
    spend = pd.DataFrame(spend, columns=["month", "account_id", "region", "service", "component", "family", "spend_usd",
                                         "normalized_hours", "normalized_hours_usd"])
    spend["bucket"], spend["price_basis"] = spend["service"].map(m.bucket_of), "list"
    carbon = pd.DataFrame(carbon, columns=["month", "account_id", "region", "bucket", "kg"])
    carbon["scope2_lbm_kg"], carbon["scope1_kg"], carbon["scope3_lbm_kg"] = 0.6 * carbon["kg"], 0.0, 0.4 * carbon["kg"]
    carbon["total_lbm_kg"], carbon["model_version"] = carbon["kg"], "v3.0.1"
    return carbon.drop(columns="kg"), spend


@pytest.fixture(scope="module")
def data():
    logging.disable(logging.WARNING)
    yield make_data()
    logging.disable(logging.NOTSET)


def fit(carbon, spend, **kw):
    cfg = m.Settings(bootstrap=0, months=None, **kw)
    ds = m.prepare(carbon, spend, cfg)
    w = m._weights(ds, cfg)
    full = np.ones(len(ds.row_spend))
    fits = {g: m.fit_group(ds, y, w, full, cfg) for g, y in ds.targets.items()}
    raw = lambda f: sum(g[1][ds.features.index(f)] for g in fits.values())
    ref = "AmazonEC2:m5" if "AmazonEC2:m5" in ds.features else "AmazonEC2:compute"
    kg = lambda f: raw(f) / raw(ref) * KG["m5"]  # on m5's scale: Region multipliers are normalized
    return ds, kg, m.calibration(ds, fits, ("EC2", "S3"))


def test_waves():
    assert not m.migrated("t2", 2024) and m.migrated("t2", 2025) and m.migrated("m3", 2023)
    assert not m.migrated("m5", 2030) and not m.migrated("t2", None) and not m.migrated("i3", 2030)
    assert not m.migrated("x1", 2025) and m.migrated("x1", 2026)  # observed, not announced: --moved
    assert "x1" not in m.migration_years({"moved": "none"}) and m.migration_years({"moved": "none"})["t2"] == 2024
    assert m.migration_years({"moved": "r4=2026,c4=0"})["r4"] == 2026 and "c4" not in m.migration_years({"moved": "c4=0"})
    assert m.migration_years({"ec2_migration": False}) == {} and m.migration_years(m.Settings())["x1e"] == 2025
    assert set(m.MIGRATION_YEARS) <= set(m.SUCCESSORS) and set(m.SUCCESSORS) <= m.XEN_FAMILIES


def test_moved_hours_are_fitted_apart_from_the_year_after_their_wave(data):
    ds, kg, cal = fit(*data)
    assert kg("AmazonEC2:compute-burst-pg") < 0.002 and kg("AmazonEC2:compute-pg") < 0.002  # t2, m4 from 2025
    assert kg("AmazonEC2:compute-burst-xen") == pytest.approx(KG["t2"], rel=0.05)  # t2 until 2024
    assert kg("AmazonEC2:compute-storage-xen") == pytest.approx(KG["i3"], rel=0.05)  # i3, and i2 until 2023
    assert kg("AmazonEC2:compute-storage-pg") < 0.002
    _, kg0, cal0 = fit(*data, ec2_migration=False)
    assert kg0("AmazonEC2:compute-burst-xen") < 0.8 * KG["t2"]  # undated: before and after the move averaged
    assert cal["EC2"] < 0.5 * cal0["EC2"]


def test_family_split_leaves_moved_hours_in_their_part(data):
    ds, kg, _ = fit(*data, ec2_split="family")
    assert kg("AmazonEC2:t2") == pytest.approx(KG["t2"], rel=0.05)  # t2's own coefficient: its hours until 2024
    assert kg("AmazonEC2:compute-burst-pg") < 0.002 and ds.feature_group.get("AmazonEC2:i2") == "compute-storage-xen"


def test_age_split_does_not_age_moved_hours(data):
    ds, _, _ = fit(*data, ec2_split="age")
    assert "AmazonEC2:compute-burst-pg" in ds.features
    assert not any(f.startswith("AmazonEC2:compute-burst-pg-age") for f in ds.features)


def test_thin_instance_parts_stay_out_of_the_other_bucket(data):
    carbon, spend = data
    thin = spend["family"].eq("x1") & spend["account_id"].astype(str).str[-3:].astype(int).ge(72)
    ds, _, _ = fit(carbon, spend[~thin.to_numpy()])  # x1 on 9 accounts: too few for its own coefficient
    assert "AmazonEC2:xen" in ds.features and not any(f.startswith("AmazonEC2:other") for f in ds.features)
    ds, _, _ = fit(carbon, spend[~thin.to_numpy()], ec2_split="launch")  # Xen-era not apart: x1 is thin highmem
    assert "AmazonEC2:other-instances" in ds.features and "AmazonEC2:other@Other" not in ds.features


def test_predict_warns_and_prices_moved_hours_as_their_successor(data, tmp_path, caplog):
    carbon, spend = data
    carbon.to_csv(tmp_path / "carbon.csv", index=False)
    spend.to_csv(tmp_path / "spend.csv", index=False)
    logging.disable(logging.WARNING)
    m.main(["fit", "--data", str(tmp_path), "--out", str(tmp_path / "model"), "--bootstrap", "20", "--folds", "3",
            "--months", "0"])
    logging.disable(logging.NOTSET)
    model = json.loads((tmp_path / "model" / "model.json").read_text())
    assert "AmazonEC2:compute-burst-pg" not in model["low_confidence_features"]  # confidently near zero
    line = lambda inst: pd.DataFrame({"region": ["eu-west-1"], "instance": [inst], "monthly_hours": [730.0]})
    with caplog.at_level(logging.WARNING):
        reported = m.predict_project(model, line("t2.xlarge"), 2026)
    assert "2024 migration wave" in caplog.text and "--physical prices it as t3.xlarge" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        before = m.predict_project(model, line("t2.xlarge"), 2024)  # on its own hardware: 1.5 times t3's carbon
        m.predict_project(model, line("i3.xlarge"), 2026)  # in no wave, carrying its carbon
    assert "--physical" not in caplog.text
    assert "priced_as" not in m.predict_project(model, line("t2.xlarge"), 2024, physical=True)
    with caplog.at_level(logging.WARNING):
        m.predict_project(model, line("x1.16xlarge"), 2026)  # observed move: a quarter of x2idn's carbon here
    assert "x1 counted as moved to Nitro hardware from 2026" in caplog.text
    physical = m.predict_project(model, line("t2.xlarge"), 2026, physical=True)
    t3 = m.predict_project(model, line("t3.xlarge"), 2026)
    assert reported["total_kg"].iloc[0] < 0.05 * before["total_kg"].iloc[0]
    assert physical["priced_as"].iloc[0] == "t3.xlarge" and "priced_as" not in reported
    assert physical["total_kg"].iloc[0] == pytest.approx(t3["total_kg"].iloc[0], rel=1e-6)
    assert m.predict_project(model, line("i3.xlarge"), 2026, physical=True)["total_kg"].iloc[0] > 0  # in no wave
