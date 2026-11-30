"""EC2 by family age at the time of use: synthetic life cycle over 36 months, where carbon per dollar is twice the
mid-life value while a family's fleet fills, half from its 6th year and a tenth from its 9th, so m5, m6i, m7i and
m4 hours change bracket as the years pass."""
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

LIFE = {"age0-1": 2.0, "age2-5": 1.0, "age6-8": 0.5, "age9up": 0.1}
FAMILIES = ("m5", "m6i", "m7i", "m4")  # launched 2017, 2021, 2023, 2015 (m4 on Xen-era hardware)
KG_PER_USD = 0.05   # mid-life EC2 instance carbon per list dollar
PER_HOUR = 0.024    # list $ per normalized hour


def kg_per_usd(family, month):
    return KG_PER_USD * LIFE[m.age_bracket(int(month[:4]) - m.launch_year(family))]


def make_data(n_accounts=300, seed=3):
    rng = np.random.default_rng(seed)
    months = [str(p) for p in pd.period_range("2023-11", "2026-10", freq="M")]
    spend, carbon = [], []
    for a in range(n_accounts):
        acct = f"{a:012d}"
        mix = rng.dirichlet(np.ones(len(FAMILIES)))
        size, region = rng.lognormal(0, 0.8), ("eu-west-1", "eu-west-3")[a % 2]
        mult = 1.0 if region == "eu-west-1" else 0.3
        for mth in months:
            ec2_kg, s3 = 0.0, 0.0
            for f, share in zip(FAMILIES, mix):
                if f == "m7i" and mth < "2023-08":
                    continue
                usd = 3000 * size * share * rng.lognormal(0, 0.1)
                comp = m.component_of("AmazonEC2", f"BoxUsage:{f}.xlarge")
                spend.append((mth, acct, region, "AmazonEC2", comp, f, usd, usd / PER_HOUR, usd))
                ec2_kg += usd * kg_per_usd(f, mth) * mult
                s3 += 0.1 * usd
            spend.append((mth, acct, region, "AmazonS3", "storage", "", s3, 0.0, 0.0))
            noise = rng.lognormal(0, 0.02)
            carbon += [(mth, acct, region, "EC2", ec2_kg * noise), (mth, acct, region, "S3", 0.03 * s3 * mult)]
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
    return ds, fits, m.calibration(ds, fits, ("EC2", "S3"))


def test_brackets():
    assert [m.age_bracket(a) for a in (-1, 0, 1, 2, 5, 6, 8, 9, 30)] == \
        ["age0-1", "age0-1", "age0-1", "age2-5", "age2-5", "age6-8", "age6-8", "age9up", "age9up"]


def test_family_age_recovers_the_life_cycle(data):
    ds, fits, cal = fit(*data, ec2_split="age")
    _, _, cal_c = fit(*data)
    kg = lambda f: sum(g[1][ds.features.index(f)] for g in fits.values())
    mid = kg("AmazonEC2:compute-age2-5")
    assert kg("AmazonEC2:compute-age0-1") / mid == pytest.approx(2.0, rel=0.1)
    assert kg("AmazonEC2:compute-age6-8") / mid == pytest.approx(0.5, rel=0.1)
    assert kg("AmazonEC2:compute-age9up") / mid == pytest.approx(0.1, abs=0.03)
    assert kg("AmazonEC2:compute-xen-age9up") / mid == pytest.approx(0.1, abs=0.03)  # m4, from 2024
    assert cal["EC2"] < 0.03 < 0.1 < cal_c["EC2"]  # one coefficient per component cannot follow the years
    assert ds.feature_group["AmazonEC2:compute-age9up"] == "compute"


def test_predict_moves_a_family_to_its_bracket_of_the_year(data, tmp_path):
    carbon, spend = data
    carbon.to_csv(tmp_path / "carbon.csv", index=False)
    spend.to_csv(tmp_path / "spend.csv", index=False)
    logging.disable(logging.WARNING)
    m.main(["fit", "--data", str(tmp_path), "--out", str(tmp_path / "model"), "--bootstrap", "20", "--folds", "3",
            "--months", "0", "--ec2-split", "age"])
    logging.disable(logging.NOTSET)
    model = json.loads((tmp_path / "model" / "model.json").read_text())
    line = lambda inst: pd.DataFrame({"region": ["eu-west-1"], "instance": [inst], "monthly_hours": [730.0]})
    kg = lambda inst, year: m.predict_project(model, line(inst), year)["total_kg"].iloc[0]
    assert kg("m5.xlarge", 2026) / kg("m5.xlarge", 2024) == pytest.approx(0.1 / 0.5, rel=0.15)  # 9th year against 7th
    assert kg("m7i.xlarge", 2026) / kg("m7i.xlarge", 2024) == pytest.approx(1.0 / 2.0, rel=0.1)  # 3rd year against 1st
    assert kg("m6i.xlarge", 2027) == pytest.approx(kg("m5.xlarge", 2023), rel=0.15)  # both in their 6th year
    est = m.predict_project(model, pd.DataFrame({"region": ["eu-west-1"], "service": ["AmazonEC2:compute"],
                                                 "monthly_spend_usd": [1000.0]}))
    assert np.isfinite(est["total_kg"].iloc[0]) and est["total_kg"].iloc[0] > 0  # a component split by its parts
