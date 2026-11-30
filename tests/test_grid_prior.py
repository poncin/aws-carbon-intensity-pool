"""Region multipliers from grid intensity and price level: synthetic data where every Region's scope 2 multiplier
is its grid intensity divided by its price level, and scope 1+3 follows the price level alone. Regions with few
accounts lean on that prior; a Region with no usage gets it in predict."""
import json
import logging
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import aws_carbon_model as m  # noqa: E402

PRICE = {"us-east-1": 1.0, "us-east-2": 1.0, "us-west-2": 1.0, "eu-west-1": 1.11, "eu-west-3": 1.17,
         "eu-central-1": 1.19, "ap-southeast-1": 1.25, "ap-southeast-2": 1.25, "sa-east-1": 1.59,
         "ap-south-1": 1.05, "ap-northeast-1": 1.29}
WELL = ["us-east-1", "us-east-2", "us-west-2", "eu-west-1", "eu-west-3", "eu-central-1", "ap-southeast-1",
        "ap-southeast-2", "sa-east-1"]
THIN, MISSING = "ap-south-1", "ap-northeast-1"
BETA = {("AmazonEC2", "compute"): (0.030, 0.020), ("AmazonS3", "storage"): (0.020, 0.015),
        ("AmazonRDS", ""): (0.040, 0.025), ("AmazonCloudWatch", ""): (0.010, 0.008)}


def grid():
    ef = {r: e for r, (e, _) in m.load_grid().items()}
    return {r: (ef[r], p) for r, p in PRICE.items()}


def truth(region):
    ef, p = grid()[region]
    return ef / p / 300, 1.0 / p  # scope 2, scope 1+3 multipliers


def make_data(n_accounts=240, n_months=6, seed=8):
    rng = np.random.default_rng(seed)
    months = [str(x) for x in pd.period_range("2026-01", periods=n_months, freq="M")]
    spend, carbon = [], []
    accounts = [(f"{a:012d}", list(rng.choice(WELL, size=rng.integers(1, 3), replace=False)), 0.03)
                for a in range(n_accounts)]
    accounts += [(f"{900 + a:012d}", [THIN], 0.5) for a in range(3)]  # three accounts, a poor fit
    for acct, regions, noise in accounts:
        size = rng.lognormal(0, 0.8)
        for mth in months:
            for r in regions:
                a2, a13 = truth(r)
                x = 2000 * size * rng.lognormal(0, 0.1)
                lines = {("AmazonEC2", "compute"): x, ("AmazonS3", "storage"): 0.3 * x,
                         ("AmazonRDS", ""): 0.5 * x * rng.uniform(0.2, 1.5), ("AmazonCloudWatch", ""): 0.05 * x}
                kg = {}
                for (svc, comp), usd in lines.items():
                    b2, b13 = BETA[(svc, comp)]
                    bucket = m.bucket_of(svc)
                    s2, s13 = kg.get(bucket, (0.0, 0.0))
                    kg[bucket] = (s2 + a2 * b2 * usd, s13 + a13 * b13 * usd)
                    spend.append((mth, acct, r, svc, comp, "", usd))
                for b, (s2, s13) in kg.items():
                    e = rng.lognormal(0, noise)
                    carbon.append((mth, acct, r, b, s2 * e, s13 * e))
    spend = pd.DataFrame(spend, columns=["month", "account_id", "region", "service", "component", "family", "spend_usd"])
    spend["bucket"], spend["price_basis"] = spend["service"].map(m.bucket_of), "list"
    carbon = pd.DataFrame(carbon, columns=["month", "account_id", "region", "bucket", "scope2_lbm_kg", "scope3_lbm_kg"])
    carbon["scope1_kg"], carbon["model_version"] = 0.0, "v3.0.1"
    carbon["total_lbm_kg"] = carbon["scope2_lbm_kg"] + carbon["scope3_lbm_kg"]
    return carbon, spend


@pytest.fixture(scope="module")
def data():
    logging.disable(logging.WARNING)
    yield make_data()
    logging.disable(logging.NOTSET)


def fit(carbon, spend, **kw):
    cfg = m.Settings(bootstrap=0, **kw)
    ds = m.prepare(carbon, spend, cfg, grid=grid())
    w = m._weights(ds, cfg)
    full = np.ones(len(ds.row_spend))
    return ds, {g: m.fit_group(ds, y, w, full, cfg) for g, y in ds.targets.items()}


def relative(ds, fits, g, region, ref="eu-west-1"):
    a = fits[g][0]
    return a[ds.regions.index(region)] / a[ds.regions.index(ref)]


def test_grid_targets_line_up_with_well_measured_regions(data):
    ds, fits = fit(*data)
    c = fits["scope2_lbm"][2]["region_prior"]
    assert c["regions_used"]["main"] == len(WELL) and c["spread"]["main"] == pytest.approx(m.GRID_TAU_FLOOR)
    for r in WELL:  # the targets are the fitted multipliers, up to noise
        assert c["all"][r] == pytest.approx(fits["scope2_lbm"][0][ds.regions.index(r)], rel=0.08)
    assert MISSING in c["all"] and MISSING + m.OTHER_REGION_SUFFIX in c["all"]


def test_a_thin_region_leans_on_the_grid(data):
    ds_p, fits_p = fit(*data)
    ds_n, fits_n = fit(*data, grid_prior=False)
    true = truth(THIN)[0] / truth("eu-west-1")[0]
    err_p = abs(relative(ds_p, fits_p, "scope2_lbm", THIN) / true - 1)
    err_n = abs(relative(ds_n, fits_n, "scope2_lbm", THIN) / true - 1)
    assert err_p < 0.5 * err_n and err_p < 0.15


def test_predict_uses_the_grid_for_a_region_with_no_usage(data, tmp_path):
    carbon, spend = data
    carbon.to_csv(tmp_path / "carbon.csv", index=False)
    spend.to_csv(tmp_path / "spend.csv", index=False)
    pd.DataFrame({"region": list(PRICE), "price_index": list(PRICE.values())}).to_csv(tmp_path / "region_prices.csv", index=False)
    logging.disable(logging.WARNING)
    m.main(["fit", "--data", str(tmp_path), "--out", str(tmp_path / "model"), "--bootstrap", "20", "--folds", "3",
            "--months", "0"])
    logging.disable(logging.NOTSET)
    model = json.loads((tmp_path / "model" / "model.json").read_text())
    assert MISSING not in model["regions"]
    est = m.predict_project(model, pd.DataFrame({"region": [MISSING, MISSING], "service": ["AmazonRDS", "AmazonEC2:compute"],
                                                 "monthly_spend_usd": [1000.0, 1000.0]})).set_index("service")
    a2, a13 = truth(MISSING)
    for svc, key in (("AmazonRDS", ("AmazonRDS", "")), ("AmazonEC2:compute", ("AmazonEC2", "compute"))):
        b2, b13 = BETA[key]
        assert est.loc[svc, "scope2_lbm_kg"] == pytest.approx(1000 * a2 * b2, rel=0.12)
        assert est.loc[svc, "scope1_3_lbm_kg"] == pytest.approx(1000 * a13 * b13, rel=0.12)
    assert est.loc["AmazonRDS", "total_kg_p5"] < est.loc["AmazonRDS", "total_kg"] < est.loc["AmazonRDS", "total_kg_p95"]


def test_regions_held_out_are_predicted_better_from_the_grid(data):
    logging.disable(logging.WARNING)
    report = m.region_check(*data, m.Settings(bootstrap=0, folds=3), grid=grid(), top=4)
    logging.disable(logging.NOTSET)
    mt = re.search(r"carbon-weighted: grid (\d+)%, flat (\d+)%", report)
    assert mt and int(mt.group(1)) < 10 < int(mt.group(2))
    assert "1. Region multipliers" in report and "sa-east-1" in report


class FakePricing:
    def __init__(self, pages):
        self.pages = pages

    def get_products(self, **kw):
        itype = next(f["Value"] for f in kw["Filters"] if f["Field"] == "instanceType")
        return self.pages.get(itype, {"PriceList": []})


class FakeSession:
    def __init__(self, client):
        self._client = client

    def client(self, name, **kw):
        return self._client


def product(region, usd, location_type="AWS Region"):
    return json.dumps({"product": {"attributes": {"regionCode": region, "locationType": location_type}},
                       "terms": {"OnDemand": {"t": {"priceDimensions": {"d": {"pricePerUnit": {"USD": str(usd)}}}}}}})


def test_reference_prices_are_relative_to_north_virginia(tmp_path):
    pages = {"m5.large": {"PriceList": [product("us-east-1", 0.096), product("sa-east-1", 0.153),
                                        product("us-east-1-bos-1", 0.115, "AWS Local Zone")]},
             "m6i.large": {"PriceList": [product("us-east-1", 0.096), product("sa-east-1", 0.154),
                                         product("ap-southeast-5", 0.110)]}}
    out = m.reference_prices(FakeSession(FakePricing(pages)), tmp_path / "region_prices.csv").set_index("region")
    assert out.loc["us-east-1", "price_index"] == 1.0
    assert out.loc["sa-east-1", "price_index"] == pytest.approx((0.153 / 0.096 + 0.154 / 0.096) / 2, rel=1e-3)
    assert out.loc["ap-southeast-5", "price_index"] == pytest.approx(0.110 / 0.096, rel=1e-3)  # m6i only
    assert "us-east-1-bos-1" not in out.index  # Local Zones are not Regions
    assert (tmp_path / "region_prices.csv").exists()


def test_thin_regions_are_not_exported_when_the_grid_prior_shaped_them(data, tmp_path):
    carbon, spend = data
    carbon.to_csv(tmp_path / "carbon.csv", index=False)
    spend.to_csv(tmp_path / "spend.csv", index=False)
    logging.disable(logging.WARNING)
    m.main(["fit", "--data", str(tmp_path), "--out", str(tmp_path / "model"), "--bootstrap", "30", "--folds", "3",
            "--months", "0"])
    out = tmp_path / "acme-test.json"
    m.main(["export", "--model", str(tmp_path / "model" / "model.json"), "--contributor", "acme-test", "--out", str(out)])
    logging.disable(logging.NOTSET)
    regions = json.loads(out.read_text())["scope_groups"]["scope2_lbm"]["regions"]
    assert THIN not in regions and "eu-west-1" in regions and m.validate_contribution(out) == []
