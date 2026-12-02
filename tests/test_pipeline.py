"""End-to-end tests on simulated companies whose true coefficients are known."""
import contextlib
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

COMPANIES = ["company-01", "company-02", "company-03", "company-04"]
VERSION = "v3.0.1"


def run(*args):
    with contextlib.redirect_stdout(io.StringIO()):
        m.main([str(a) for a in args])


@pytest.fixture(scope="module")
def pool(tmp_path_factory):
    logging.disable(logging.WARNING)
    d = tmp_path_factory.mktemp("pool")
    m.simulate(d / "data", n_companies=len(COMPANIES), n_accounts=240, n_months=6, seed=5)
    files = []
    for c in COMPANIES:
        run("fit", "--data", d / "data" / c, "--out", d / "own" / c, "--bootstrap", 30, "--folds", 3, "--months", 0)
        f = d / "contributions" / VERSION / f"{c}.json"
        run("export", "--model", d / "own" / c / "model.json", "--contributor", c, "--out", f)
        files.append(f)
    run("combine", *files, "--out", d / "prior.json", "--report", d / "report.md")
    small = COMPANIES[-1]
    run("fit", "--data", d / "data" / small, "--out", d / "pooled" / small, "--bootstrap", 30, "--folds", 3,
        "--months", 0, "--prior", d / "prior.json", "--self", small)
    yield d
    logging.disable(logging.NOTSET)


def test_exports_hold_coefficients_only_and_validate(pool):
    for c in COMPANIES:
        f = pool / "contributions" / VERSION / f"{c}.json"
        assert m.validate_contribution(f) == []
        doc = json.loads(f.read_text())
        assert doc["price_basis"] == "list"
        text = f.read_text()
        assert "spend" not in text and "account_id" not in text
        for grp in doc["scope_groups"].values():
            assert "global" not in grp["regions"]
            assert m.LONG_TAIL not in grp["services"]


def test_validate_rejects_spend_net_prices_and_wrong_place(pool, tmp_path):
    doc = json.loads((pool / "contributions" / VERSION / f"{COMPANIES[0]}.json").read_text())
    bad = dict(doc, spend_usd=123.0)
    p = tmp_path / "contributions" / VERSION / f"{COMPANIES[0]}.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps(bad))
    assert any("not allowed" in e for e in m.validate_contribution(p))
    p.write_text(json.dumps(dict(doc, price_basis="net")))
    assert any("list" in e for e in m.validate_contribution(p))
    q = tmp_path / "contributions" / "v9.9.9" / f"{COMPANIES[0]}.json"
    q.parent.mkdir(parents=True)
    q.write_text(json.dumps(doc))
    assert any("must sit in" in e for e in m.validate_contribution(q))


def test_net_price_model_cannot_be_exported(pool):
    model = json.loads((pool / "own" / COMPANIES[0] / "model.json").read_text())
    model["price_basis"] = "unknown"
    with pytest.raises(SystemExit):
        m.export_contribution(model, COMPANIES[0])


def test_pool_recovers_true_intensities(pool):
    truth = json.loads((pool / "data" / "truth.json").read_text())
    prior = json.loads((pool / "prior.json").read_text())
    level = np.exp(np.mean([np.log(c["level"]) for c in truth["companies"].values()]))
    errors = []
    for g, grp in prior["scope_groups"].items():
        for s, e in grp["services"].items():
            other = m.bucket_of(s) == "Other"  # the Other bucket's services meet its own multipliers
            regions = ["global"] if e.get("global_only") else [r for r in grp["regions"] if r.endswith("@Other") == other]
            for r in regions:
                a = 0.0 if r == "global" else grp["regions"][r]["log_alpha"]
                true = truth["alpha"][g][r.split("@")[0]] * truth["beta"][g][s] * level
                errors.append(abs(e["log_beta"] + a - np.log(true)))
    assert np.exp(np.median(errors)) - 1 < 0.10


def test_leave_one_out_priors_exist(pool):
    prior = json.loads((pool / "prior.json").read_text())
    assert sorted(prior["leave_one_out"]) == COMPANIES
    for groups in prior["leave_one_out"].values():
        assert set(groups) == set(prior["scope_groups"])


def test_pool_improves_a_new_project_for_the_smallest_company(pool):
    small = COMPANIES[-1]
    truth = json.loads((pool / "data" / "truth.json").read_text())
    prior = json.loads((pool / "prior.json").read_text())
    tc = truth["companies"][small]
    spend = pd.read_csv(pool / "data" / small / "spend.csv")
    main = spend[spend.region != "global"].groupby("region").spend_usd.sum().idxmax()
    services = sorted({s for g in prior["scope_groups"].values() for s in g["services"]})
    project = pd.DataFrame([{"region": "global" if m.bucket_of(s) == "CloudFront" or s == "AmazonRoute53" else main,
                             "service": s, "monthly_spend_usd": 1000.0} for s in services])
    line_true = np.array([sum(truth["alpha"][g][r] * tc["beta"][g][s] * 1000 for g in m.SIM_GROUPS)
                          for r, s in zip(project.region, project.service)])

    def errors(model_dir):
        est = m.predict_project(json.loads((model_dir / "model.json").read_text()), project)
        lines = est.iloc[:-1]["total_kg"].to_numpy()
        return abs(lines.sum() / line_true.sum() - 1), float(np.mean(np.abs(lines / line_true - 1)))

    (_, own_line), (pooled_total, pooled_line) = errors(pool / "own" / small), errors(pool / "pooled" / small)
    assert pooled_line < own_line  # the pool fixes the services this company rarely uses
    assert pooled_total < 0.20  # a pool of three other companies; ten bring it to 4% on average (FINDINGS.md, synthetic data)


def test_pooled_fit_reports_both_holdouts_and_keeps_own_values(pool):
    small = COMPANIES[-1]
    v = json.loads((pool / "pooled" / small / "validation.json").read_text())
    assert "cross_validation_with_prior" in v and "prior_gain" in v
    model = json.loads((pool / "pooled" / small / "model.json").read_text())
    assert model["groups_own"] is not None
    doc = m.export_contribution(model, small)  # exports own values, never prior-informed ones
    for g, grp in doc["scope_groups"].items():
        own_beta = dict(zip(model["features"], model["groups_own"][g]["beta"]))
        for s, e in grp["services"].items():
            assert e["log_beta"] == pytest.approx(np.log(own_beta[s]), abs=1e-5)
    moved = [abs(a - b) for g in model["groups"]
             for a, b in zip(model["groups"][g]["beta"], model["groups_own"][g]["beta"])]
    assert max(moved) > 0


def test_global_pseudo_region_is_fixed(pool):
    model = json.loads((pool / "own" / COMPANIES[0] / "model.json").read_text())
    r = model["regions"].index("global")
    for grp in model["groups"].values():
        assert grp["alpha"][r] == pytest.approx(1.0)


def test_combine_compare_reports_moves(pool, tmp_path):
    files = sorted((pool / "contributions" / VERSION).glob("*.json"))
    docs = [json.loads(f.read_text()) for f in files]
    old = m.combine_contributions(docs[:-1])
    new = m.combine_contributions(docs)
    text = m.compare_priors(new, old)
    assert "common shift" in text
