"""EC2 and S3 usage components, the cross-bucket copies and the diagnose command, on synthetic data where
AWS reports EBS carbon under Other and S3 carbon follows GB stored rather than dollars."""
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

ALPHA = {"eu-west-1": (1.3, 1.0), "eu-west-3": (0.2, 1.0), "us-east-1": (1.0, 1.0)}
SMALL_REGIONS = [f"ap-test-{i}" for i in range(8)]  # governance services only, in every account
BETA = {  # (service, component): (kg per $, bucket the carbon is reported in)
    ("AmazonEC2", "compute"): (0.050, "EC2"),
    ("AmazonEC2", "accelerated"): (0.080, "EC2"),
    ("AmazonEC2", "ebs"): (0.030, "Other"),
    ("AmazonEC2", "transfer"): (0.0, "EC2"),
    ("AmazonS3", "storage"): (0.030, "S3"),
    ("AmazonS3", "archive"): (0.300, "S3"),
    ("AmazonS3", "requests"): (0.0, "S3"),
    ("AmazonRDS", ""): (0.050, "Other"),
    ("AmazonCloudWatch", ""): (0.005, "Other"),
    ("AWSConfig", ""): (0.002, "Other"),
}


def make_data(n_accounts=300, n_months=6, seed=3, reported_in=None):
    rng = np.random.default_rng(seed)
    months = [str(p) for p in pd.period_range("2026-01", periods=n_months, freq="M")]
    rows = []
    for a in range(n_accounts):
        acct = f"{a:012d}"
        size = rng.lognormal(0, 1.2)
        regions = [r for r in ALPHA if rng.random() < 0.6] or ["eu-west-1"]
        ebs, transfer = rng.uniform(0.1, 0.6), rng.uniform(0.0, 0.4)
        gpu = rng.random() < 0.15
        archive, requests = rng.uniform(0, 0.7), rng.uniform(0, 0.5)
        rds = rng.random() < 0.5
        for mth in months:
            for r in regions:
                x = 1000 * size / len(regions) * rng.lognormal(0, 0.1)
                rows += [(mth, acct, r, "AmazonEC2", "compute", x), (mth, acct, r, "AmazonEC2", "ebs", x * ebs),
                         (mth, acct, r, "AmazonEC2", "transfer", x * transfer),
                         (mth, acct, r, "AmazonS3", "storage", 0.3 * x * (1 - archive)),
                         (mth, acct, r, "AmazonS3", "archive", 0.3 * x * archive * 0.1),
                         (mth, acct, r, "AmazonS3", "requests", 0.3 * x * requests),
                         (mth, acct, r, "AmazonCloudWatch", "", 0.05 * x)]
                if gpu:
                    rows.append((mth, acct, r, "AmazonEC2", "accelerated", 2 * x))
                if rds:
                    rows.append((mth, acct, r, "AmazonRDS", "", 0.6 * x))
            for r in regions + SMALL_REGIONS:
                rows.append((mth, acct, r, "AWSConfig", "", 15 * rng.lognormal(0, 0.2)))
    spend = pd.DataFrame(rows, columns=["month", "account_id", "region", "service", "component", "spend_usd"])
    spend["bucket"] = spend["service"].map(m.bucket_of)
    spend["price_basis"] = "list"
    where = {k: (b, (reported_in or {}).get(k[0], c)) for k, (b, c) in BETA.items()}
    beta = spend.apply(lambda r: where[(r["service"], r["component"])], axis=1)
    spend["kg_per_usd"], spend["carbon_bucket"] = [b for b, _ in beta], [c for _, c in beta]
    alpha2 = spend["region"].map(lambda r: ALPHA.get(r, (0.5, 1.0))[0])
    spend["s2"] = spend["spend_usd"] * spend["kg_per_usd"] * 0.6 * alpha2
    spend["s13"] = spend["spend_usd"] * spend["kg_per_usd"] * 0.4
    carbon = spend.groupby(["month", "account_id", "region", "carbon_bucket"], as_index=False)[["s2", "s13"]].sum()
    carbon = carbon.rename(columns={"carbon_bucket": "bucket"})
    noise = rng.lognormal(0, 0.03, len(carbon))
    carbon["scope2_lbm_kg"] = carbon["s2"] * noise
    carbon["scope1_kg"] = 0.03 * carbon["s13"] * noise
    carbon["scope3_lbm_kg"] = 0.97 * carbon["s13"] * noise
    carbon["total_lbm_kg"] = carbon[["scope1_kg", "scope2_lbm_kg", "scope3_lbm_kg"]].sum(axis=1)
    carbon["model_version"] = "v3.0.1"
    spend = spend[["month", "account_id", "region", "service", "component", "bucket", "spend_usd", "price_basis"]]
    return carbon[["month", "account_id", "region", "bucket", "model_version"] + m.CARBON_COLS], spend


@pytest.fixture(scope="module")
def data():
    logging.disable(logging.WARNING)
    yield make_data()
    logging.disable(logging.NOTSET)


def fit(carbon, spend, **kw):
    cfg = m.Settings(bootstrap=0, **kw)
    ds = m.prepare(carbon, spend, cfg)
    w = m._weights(ds, cfg)
    full = np.ones(len(ds.row_spend))
    fits = {g: m.fit_group(ds, y, w, full, cfg) for g, y in ds.targets.items()}
    return ds, fits, m.calibration(ds, fits, ("EC2", "S3", "Other"))


def total_beta(ds, fits, feature):
    j = ds.features.index(feature)
    return sum(f[1][j] for f in fits.values())


def test_usage_types_map_to_components():
    cases = {
        ("AmazonEC2", "EUW3-BoxUsage:m6i.xlarge"): "compute",
        ("AmazonEC2", "EU-BoxUsage:mac2.metal"): "compute",
        ("AmazonEC2", "EU-BoxUsage:m7i-flex.large"): "compute",
        ("AmazonEC2", "EU-BoxUsage:m7g.large"): "compute-graviton",
        ("AmazonEC2", "EU-SpotUsage:c6gn.xlarge"): "compute-graviton",
        ("AmazonEC2", "EU-BoxUsage:t4g.micro"): "compute-graviton",
        ("AmazonEC2", "EU-BoxUsage:is4gen.xlarge"): "compute-graviton",
        ("AmazonEC2", "EU-BoxUsage:t3.medium"): "compute-burst",
        ("AmazonEC2", "EU-CPUCredits:t3"): "compute-burst",
        ("AmazonEC2", "EU-BoxUsage:c5.2xlarge"): "compute-c",
        ("AmazonEC2", "EUW3-BoxUsage:hpc7a.96xlarge"): "compute-hpc",
        ("AmazonEC2", "EU-BoxUsage:hpc7g.4xlarge"): "compute-hpc",
        ("AmazonEC2", "USE2-BoxUsage:hpc6id.32xlarge"): "compute-hpc",
        ("AmazonEC2", "EU-UnusedBox:r5.large"): "compute-r",
        ("AmazonEC2", "EU-DedicatedUsage:z1d.large"): "compute-r",
        ("AmazonEC2", "EU-BoxUsage:i4i.xlarge"): "compute-storage",
        ("AmazonEC2", "EU-BoxUsage:d3.xlarge"): "compute-storage",
        ("AmazonEC2", "EU-SpotUsage:g5.2xlarge"): "accelerated",
        ("AmazonEC2", "EU-ReservedHostUsage:u-6tb1"): "highmem",
        ("AmazonEC2", "EU-BoxUsage:x2idn.16xlarge"): "highmem",
        ("AmazonEC2", "EU-EBS:VolumeUsage.gp3"): "ebs",
        ("AmazonEC2", "EU-EBS:SnapshotUsage"): "snapshot",
        ("AmazonEC2", "EU-NatGateway-Bytes"): "nat",
        ("AmazonEC2", "EU-DataTransfer-Regional-Bytes"): "transfer",
        ("AmazonEC2", "EUW3-EU-AWS-Out-Bytes"): "transfer",
        ("AmazonEC2", "EU-ElasticIP:IdleAddress"): "other",
        ("AmazonS3", "EU-TimedStorage-ByteHrs"): "storage",
        ("AmazonS3", "EU-TimedStorage-INT-FA-ByteHrs"): "storage",
        ("AmazonS3", "EU-TimedStorage-SIA-ByteHrs"): "infrequent",
        ("AmazonS3", "EU-TimedStorage-ZIA-ByteHrs"): "infrequent",
        ("AmazonS3", "EU-TimedStorage-INT-IA-ByteHrs"): "infrequent",
        ("AmazonS3", "EU-TimedStorage-GIR-ByteHrs"): "instant-archive",
        ("AmazonS3", "EU-TimedStorage-INT-AIA-ByteHrs"): "instant-archive",
        ("AmazonS3", "EU-TimedStorage-GDA-ByteHrs"): "deep-archive",
        ("AmazonS3", "EU-TimedStorage-INT-DAA-ByteHrs"): "deep-archive",
        ("AmazonS3", "EU-TimedStorage-INT-AA-ByteHrs"): "archive",
        ("AmazonS3", "EU-TimedStorage-GlacierByteHrs"): "archive",
        ("AmazonS3", "EUW1-TimedStorage-XZ-ByteHrs"): "express",
        ("AmazonS3", "EU-Requests-Tier1"): "requests",
        ("AmazonS3", "EU-Select-Scanned-Bytes"): "requests",
        ("AmazonS3", "EU-DataTransfer-Out-Bytes"): "transfer",
        ("AmazonS3", "EU-EarlyDelete-SIA"): "other",
        ("AmazonRDS", "EU-InstanceUsage:db.r6g.large"): "",
    }
    for (svc, ut), want in cases.items():
        assert m.component_of(svc, ut) == want, (svc, ut)
    assert m.bucket_of("AmazonEC2:ebs") == "EC2" and m.bucket_of("AmazonEC2:ebs@Other") == "Other"
    assert m.bucket_of("AmazonS3:archive") == "S3" and m.bucket_of("AmazonRDS") == "Other"


def test_components_and_cross_bucket_copies_fit_where_whole_services_cannot(data):
    carbon, spend = data
    ds_whole, _, whole = fit(carbon, spend, components=False, cross_bucket=False)
    assert "AmazonEC2" in ds_whole.features
    assert whole["EC2"] > 0.15 and whole["S3"] > 0.15  # the mixes differ by account, the dollars mislead
    ds, fits, split = fit(carbon, spend)
    assert split["EC2"] < 0.05 and split["S3"] < 0.05 and split["Other"] < 0.05
    assert total_beta(ds, fits, "AmazonEC2:ebs@Other") == pytest.approx(0.030, rel=0.15)  # found under Other
    assert total_beta(ds, fits, "AmazonEC2:ebs") < 0.003
    assert total_beta(ds, fits, "AmazonEC2:transfer") < 0.003
    assert total_beta(ds, fits, "AmazonS3:archive") > 5 * total_beta(ds, fits, "AmazonS3:storage")
    assert set(ds.service_mix["AmazonEC2"]) == {"AmazonEC2:compute", "AmazonEC2:accelerated", "AmazonEC2:ebs",
                                                "AmazonEC2:transfer"}
    assert sum(ds.service_mix["AmazonS3"].values()) == pytest.approx(1.0)


def test_baseline_ignores_the_cross_bucket_copies(data):
    carbon, spend = data
    ds, _, _ = fit(carbon, spend)
    other = ds.bucket == "Other"
    copies = [j for j, f in enumerate(ds.features) if "@" in f]
    assert copies and np.allclose(ds.row_total - ds.row_spend, ds.X[:, copies].sum(axis=1))
    own = [j for j, f in enumerate(ds.features) if "@" not in f and m.bucket_of(f) == "Other"]
    assert np.allclose(ds.row_spend[other], ds.X[other][:, own].sum(axis=1))


def test_small_components_join_a_catch_all(data):
    carbon, spend = data
    extra = spend[spend["component"] == "compute"].head(3)
    ds = m.prepare(carbon, pd.concat([spend, extra.assign(component="highmem"), extra.assign(component="compute-c")]),
                   m.Settings(bootstrap=0))
    assert "AmazonEC2:highmem" not in ds.features and "AmazonEC2:other-instances" in ds.features  # a few rows
    assert "AmazonEC2:other" not in ds.features and "AmazonEC2:other@Other" not in ds.features  # not in Other's fit
    assert "AmazonEC2:compute-c" not in ds.features and ds.service_mix["AmazonEC2"]["AmazonEC2:compute"] > 0.5


def test_fit_predict_export_with_components(data, tmp_path):
    carbon, spend = data
    d = tmp_path / "data"
    d.mkdir()
    carbon.to_csv(d / "carbon.csv", index=False)
    spend.to_csv(d / "spend.csv", index=False)
    m.main(["fit", "--data", str(d), "--out", str(tmp_path / "model"), "--bootstrap", "30", "--folds", "3", "--months", "0"])
    model = json.loads((tmp_path / "model" / "model.json").read_text())
    assert "AmazonEC2:ebs@Other" in model["features"] and "AmazonEC2" in model["service_mix"]

    project = pd.DataFrame({"region": ["eu-west-1"] * 3, "service": ["AmazonEC2", "AmazonEC2:ebs", "AmazonRDS"],
                            "monthly_spend_usd": [1000.0, 1000.0, 1000.0]})
    est = m.predict_project(model, project).set_index("service")
    grp, feats = model["groups"]["scope2_lbm"], model["features"]
    split = "eu-west-1@Other" in model["regions"]
    alpha = lambda f: grp["alpha"][model["regions"].index(
        "eu-west-1" + ("@Other" if split and m.bucket_of(f) == "Other" else ""))]
    kg = lambda f: alpha(f) * grp["beta"][feats.index(f)]  # each copy takes its own bucket's multiplier
    assert est.loc["AmazonEC2:ebs", "scope2_lbm_kg"] == pytest.approx(
        1000 * (kg("AmazonEC2:ebs") + kg("AmazonEC2:ebs@Other")))  # both buckets counted
    assert est.loc["AmazonEC2:ebs", "source"] == "own"  # its own coefficients, one per bucket, not an average
    mix = model["service_mix"]["AmazonEC2"]
    whole = sum(sh * sum(kg(f) for f in feats if m.feature_base(f) == c) for c, sh in mix.items())
    assert est.loc["AmazonEC2", "scope2_lbm_kg"] == pytest.approx(whole * 1000)
    assert est.loc["AmazonEC2", "total_kg_p5"] < est.loc["AmazonEC2", "total_kg"] < est.loc["AmazonEC2", "total_kg_p95"]

    out = tmp_path / "contributions" / "v3.0.1" / "acme-test.json"
    m.main(["export", "--model", str(tmp_path / "model" / "model.json"), "--contributor", "acme-test", "--out", str(out)])
    assert m.validate_contribution(out) == []
    doc = json.loads(out.read_text())
    assert "AmazonEC2:ebs@Other" in doc["scope_groups"]["scope2_lbm"]["services"]


def test_diagnose_compares_the_options(data):
    carbon, spend = data
    report = m.diagnose(carbon, spend, m.Settings(folds=3))
    for label, ov in m.DIAGNOSE_SPECS:  # this spend file has no normalized hours or families
        if ov.get("ec2_unit") == "hours":
            assert f"{label:<36} skipped: spend.csv has no normalized hours" in report
        elif ov.get("ec2_split") in ("family", "launch", "age"):
            assert f"{label:<36} skipped: spend.csv has no instance families" in report
        elif label in ("same, Xen-era instances apart", "same, Xen apart, migration dated"):  # no families
            assert f"{label:<36} same as" in report
        else:
            assert report.count(label) >= 3
    assert "Accounts the EC2 bucket fits worst" in report and "EC2 in-sample WAPE by scope group: scope2_lbm" in report
    best = report.split("best option: ")[1]
    assert any(best.startswith(label) for label, ov in m.DIAGNOSE_SPECS if ov.get("components", True))
    assert "(EC2, S3 | Other)" in report or "shared" in best
    assert "AmazonEC2 spend by component" in report and "AmazonEC2:ebs@Other" in report


def test_diagnose_without_components_still_runs(data):
    carbon, spend = data
    report = m.diagnose(carbon, spend.drop(columns="component"), m.Settings(folds=3))
    assert "skipped: spend.csv has no component column" in report


def test_csvs_with_long_empty_stretches_load_as_categories(tmp_path):
    rows = 450_000  # several read chunks, one of them with no component at all
    spend = pd.DataFrame({"month": "2026-01", "account_id": "000000000001", "region": "eu-west-1",
                          "service": ["AWSConfig"] * (rows - 10) + ["AmazonEC2"] * 10,
                          "component": [""] * (rows - 10) + ["compute"] * 10, "bucket": "Other",
                          "spend_usd": 1.0, "price_basis": "list"})
    spend.to_csv(tmp_path / "spend.csv", index=False)
    pd.DataFrame({"month": ["2026-01"], "account_id": ["000000000001"], "region": ["eu-west-1"], "bucket": ["Other"],
                  "model_version": ["v3.0.1"], "total_lbm_kg": [1.0]}).to_csv(tmp_path / "carbon.csv", index=False)
    carbon, loaded = m.load_csvs(tmp_path)
    assert isinstance(loaded["component"].dtype, pd.CategoricalDtype) and len(loaded) == rows
    assert loaded["account_id"].iat[0] == "000000000001" and set(loaded["component"].dropna()) == {"compute"}


def test_diagnose_finds_a_service_reported_under_another_bucket():
    logging.disable(logging.WARNING)
    carbon, spend = make_data(reported_in={"AmazonRDS": "EC2"})  # RDS carbon shown as EC2
    report = m.diagnose(carbon, spend, m.Settings(folds=3)).split("\n4. ")[1]
    rds = next(line.split() for line in report.splitlines() if line.strip().startswith("AmazonRDS "))
    assert float(rds[1].rstrip("%")) > 10 and float(rds[3].rstrip("%")) < 5  # its carbon found in EC2, not Other
    own, every = (next(line for line in report.splitlines() if line.strip().startswith(label))
                  for label in ("own bucket", "every service"))
    assert float(every.split()[3].rstrip("%")) < float(own.split()[4].rstrip("%"))  # EC2 holdout error drops


def test_bedrock_keeps_its_own_coefficient_however_small():
    carbon, spend = make_data(n_accounts=120)
    few = spend[spend["service"] == "AWSConfig"].drop_duplicates("account_id").head(4)
    extra = pd.concat([few.assign(service="AmazonBedrock", spend_usd=20.0),
                       few.assign(service="AmazonBedrockAgentCore", spend_usd=5.0),
                       few.assign(service="AmazonTinyService", spend_usd=5.0)])
    ds = m.prepare(carbon, pd.concat([spend, extra], ignore_index=True), m.Settings(bootstrap=0))
    bases = {f.split("/")[0] for f in ds.features}
    assert {"AmazonBedrock", "AmazonBedrockAgentCore"} <= bases  # a coefficient of their own, per Region
    assert "AmazonTinyService" not in ds.features and m.LONG_TAIL in ds.features


def test_region_multipliers_from_ec2_and_s3_resist_carbon_reported_elsewhere():
    """Bedrock billed in eu-west-3 while its carbon shows up in eu-west-1: only the Other rows disagree."""
    carbon, spend = make_data(n_accounts=200)
    users = sorted(spend.loc[spend["region"] == "eu-west-3", "account_id"].unique())[:40]
    months = sorted(spend["month"].unique())
    bedrock = pd.DataFrame([(mth, a, "eu-west-3", "AmazonBedrock", "", "Other", 200.0, "list")
                            for a in users for mth in months], columns=spend.columns)
    kg = 30.0 * 200.0 * pd.Series(1.0, index=pd.MultiIndex.from_product([months, users]))
    extra = pd.DataFrame({"month": [mth for mth, _ in kg.index], "account_id": [a for _, a in kg.index],
                          "region": "eu-west-1", "bucket": "Other", "model_version": "v3.0.1",
                          "scope2_lbm_kg": 0.6 * kg.to_numpy(), "scope1_kg": 0.012 * kg.to_numpy(),
                          "scope3_lbm_kg": 0.388 * kg.to_numpy()})
    extra["total_lbm_kg"] = extra[["scope1_kg", "scope2_lbm_kg", "scope3_lbm_kg"]].sum(axis=1)
    carbon2 = pd.concat([carbon, extra], ignore_index=True)
    spend2 = pd.concat([spend, bedrock], ignore_index=True)

    def ratio(alpha_buckets, split=True):
        cfg = m.Settings(bootstrap=0, weight_power=0.5, alpha_buckets=alpha_buckets, split_alpha=split)
        ds = m.prepare(carbon2, spend2, cfg)
        w = m._weights(ds, cfg)
        a = m.fit_group(ds, ds.targets["scope1_3_lbm"], w, np.ones(len(ds.row_spend)), cfg)[0]
        return a[ds.regions.index("eu-west-3")] / a[ds.regions.index("eu-west-1")]  # truth: 1.0

    assert abs(ratio("EC2,S3", split=False) - 1) < 0.1 < abs(ratio("all", split=False) - 1)
    assert abs(ratio("all") - 1) < 0.1  # split multipliers: Other's own absorb it, EC2's stay right


def test_other_by_account_meets_carbon_reported_in_another_region():
    carbon, spend = make_data(n_accounts=200)
    users = sorted(spend.loc[spend["region"] == "eu-west-3", "account_id"].unique())[:40]
    months = sorted(spend["month"].unique())
    bedrock = pd.DataFrame([(mth, a, "eu-west-3", "AmazonBedrock", "", "Other", 200.0, "list")
                            for a in users for mth in months], columns=spend.columns)
    rows = [(mth, a, "eu-west-1", "Other", "v3.0.1", 0.6 * 6000, 0.012 * 6000, 0.388 * 6000, 6000.0)
            for a in users for mth in months]  # 30 kg/$, reported in eu-west-1
    # like a landing zone: every account has some Other spend in eu-west-1, so the rows exist
    config = pd.DataFrame([(mth, a, "eu-west-1", "AWSConfig", "", "Other", 20.0, "list")
                           for a in users for mth in months], columns=spend.columns)
    bedrock = pd.concat([bedrock, config], ignore_index=True)
    extra = pd.DataFrame(rows, columns=["month", "account_id", "region", "bucket", "model_version", "scope2_lbm_kg",
                                        "scope1_kg", "scope3_lbm_kg", "total_lbm_kg"])
    carbon2, spend2 = pd.concat([carbon, extra], ignore_index=True), pd.concat([spend, bedrock], ignore_index=True)

    def fit_other(level):
        cfg = m.Settings(bootstrap=0, other_level=level)
        ds = m.prepare(carbon2, spend2, cfg)
        w = m._weights(ds, cfg)
        fits = {g: m.fit_group(ds, y, w, np.ones(len(ds.row_spend)), cfg) for g, y in ds.targets.items()}
        j = ds.features.index("AmazonBedrock/eu-west-3")
        return m.calibration(ds, fits, ("Other",))["Other"], sum(f[1][j] for f in fits.values()), ds.feature_global[j]

    wape_acc, beta_acc, regionless = fit_other("account")
    wape_row, _, _ = fit_other("row")
    assert regionless and beta_acc == pytest.approx(30.0, rel=0.05)
    assert wape_acc < 0.05 < wape_row


def bedrock_by_region(per=None):
    """make_data plus Bedrock at different kg/$ by Region, reported where billed."""
    carbon, spend = make_data(n_accounts=200)
    months = sorted(spend["month"].unique())
    per = per or {"eu-west-1": 35.0, "eu-west-3": 1.0}
    add_s, add_c = [], []
    for r, kg in per.items():
        users = sorted(spend.loc[spend["region"] == r, "account_id"].unique())[:30]
        for a in users:
            for mth in months:
                add_s.append((mth, a, r, "AmazonBedrock", "", "Other", 100.0, "list"))
                t = 100.0 * kg
                add_c.append((mth, a, r, "Other", "v3.0.1", 0.6 * t, 0.012 * t, 0.388 * t, t))
    spend2 = pd.concat([spend, pd.DataFrame(add_s, columns=spend.columns)], ignore_index=True)
    extra = pd.DataFrame(add_c, columns=["month", "account_id", "region", "bucket", "model_version", "scope2_lbm_kg",
                                         "scope1_kg", "scope3_lbm_kg", "total_lbm_kg"])
    carbon2 = pd.concat([carbon, extra]).groupby(["month", "account_id", "region", "bucket", "model_version"],
                                                as_index=False).sum()
    return carbon2, spend2


def test_bedrock_gets_a_coefficient_per_region():
    """Bedrock at 35 kg/$ in eu-west-1 and 1 kg/$ in eu-west-3, as on real data (Ireland against Frankfurt)."""
    per = {"eu-west-1": 35.0, "eu-west-3": 1.0}
    carbon2, spend2 = bedrock_by_region(per)
    cfg = m.Settings(bootstrap=0)
    ds = m.prepare(carbon2, spend2, cfg)
    assert {"AmazonBedrock/eu-west-1", "AmazonBedrock/eu-west-3"} <= set(ds.features)
    w = m._weights(ds, cfg)
    fits = {g: m.fit_group(ds, y, w, np.ones(len(ds.row_spend)), cfg) for g, y in ds.targets.items()}
    for r, kg in per.items():
        j = ds.features.index(f"AmazonBedrock/{r}")
        assert ds.feature_global[j]  # its own coefficient per Region, so no Region multiplier on top
        assert sum(f[1][j] for f in fits.values()) == pytest.approx(kg, rel=0.1)
    other = lambda r: f"{r}@Other" if f"{r}@Other" in ds.regions else r  # with or without the Other's own
    k1, k3 = ds.regions.index(other("eu-west-1")), ds.regions.index(other("eu-west-3"))
    true = ALPHA["eu-west-3"][0] / ALPHA["eu-west-1"][0]  # scope 2: the other services' Region ratio stays right
    assert fits["scope2_lbm"][0][k3] / fits["scope2_lbm"][0][k1] == pytest.approx(true, rel=0.2)


def test_bedrock_in_a_region_without_its_own_coefficient_spans_the_known_ones(tmp_path):
    carbon, spend = bedrock_by_region()
    carbon.to_csv(tmp_path / "carbon.csv", index=False)
    spend.to_csv(tmp_path / "spend.csv", index=False)
    m.main(["fit", "--data", str(tmp_path), "--out", str(tmp_path / "model"), "--bootstrap", "30", "--folds", "3",
            "--months", "0"])
    model = json.loads((tmp_path / "model" / "model.json").read_text())
    project = pd.DataFrame({"region": ["eu-west-1", "eu-west-3", "us-east-1"], "service": ["AmazonBedrock"] * 3,
                            "monthly_spend_usd": [1000.0] * 3})
    est = m.predict_project(model, project).set_index("region")
    assert est.loc["eu-west-1", "total_kg"] == pytest.approx(35000, rel=0.1)
    assert est.loc["eu-west-3", "total_kg"] == pytest.approx(1000, rel=0.2)
    unseen = est.loc["us-east-1"]  # half the spend in each: the average, with a band spanning both
    assert unseen["total_kg"] == pytest.approx(18000, rel=0.15)
    assert unseen["total_kg_p5"] < 2000 and unseen["total_kg_p95"] > 30000


def test_thin_hpc_stays_out_of_general_purpose(data):
    carbon, spend = data
    extra = spend[spend["component"] == "compute"].head(3)
    ds = m.prepare(carbon, pd.concat([spend, extra.assign(component="compute-hpc")]), m.Settings(bootstrap=0))
    assert "AmazonEC2:compute-hpc" not in ds.features  # a few rows
    assert ds.component_feature["AmazonEC2:compute-hpc"] == "AmazonEC2:other-instances"  # not AmazonEC2:compute
