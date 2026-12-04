"""The library as a server calls it: errors instead of exits, warnings returned, draws for comparisons, names
resolved, and the runtime model without spend."""
import json
import logging
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import aws_carbon_model as m  # noqa: E402
import test_instance_hours as t  # noqa: E402


@pytest.fixture(scope="module")
def model(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("lib")
    carbon, spend = t.make_data()
    carbon.to_csv(tmp / "carbon.csv", index=False)
    spend.to_csv(tmp / "spend.csv", index=False)
    logging.disable(logging.WARNING)
    m.main(["fit", "--data", str(tmp), "--out", str(tmp / "model"), "--bootstrap", "20", "--folds", "3", "--months", "0"])
    logging.disable(logging.NOTSET)
    return json.loads((tmp / "model" / "model.json").read_text())


PROJECT = pd.DataFrame({"region": ["eu-west-1", "eu-west-1", "eu-west-1"],
                        "service": ["AmazonRDS", "", "AmazonMQ"],
                        "instance": ["", "m7i.xlarge", ""],
                        "monthly_hours": [np.nan, 730.0, np.nan],
                        "monthly_spend_usd": [500.0, np.nan, 40.0]})


def test_an_unknown_service_raises_an_error_not_an_exit(model):
    with pytest.raises(m.EstimateError, match="Unknown service"):
        m.predict_project(model, pd.DataFrame({"region": ["eu-west-1"], "service": ["AmazonEC2:bogus"],
                                               "monthly_spend_usd": [10.0]}))
    assert not issubclass(m.EstimateError, SystemExit)


def test_the_cli_still_exits_with_the_message(tmp_path, model):
    path = tmp_path / "model.json"
    path.write_text(json.dumps(model))
    project = tmp_path / "p.csv"
    project.write_text("region,service,monthly_spend_usd\nme-south-1,AmazonRDS,10\n")
    with pytest.raises(SystemExit, match="nonfunctional"):
        m.main(["predict", "--model", str(path), "--project", str(project)])


def test_warnings_come_back_with_the_result(model):
    with m.collect_warnings() as warnings:
        m.predict_project(model, PROJECT)
    assert any("AmazonMQ" in w and "no coefficient of its own" in w for w in warnings)
    assert len(warnings) == len(set(warnings))
    with m.collect_warnings() as other:
        pass
    assert other == []


def test_a_line_keeps_its_band_whatever_the_other_lines(model):
    alone = m.predict_project(model, PROJECT.iloc[[2]])
    together = m.predict_project(model, PROJECT)
    assert alone["total_kg_p5"].iloc[0] == pytest.approx(together["total_kg_p5"].iloc[2])
    assert alone["total_kg_p95"].iloc[0] == pytest.approx(together["total_kg_p95"].iloc[2])


def test_draws_pair_across_projects(model):
    table, lines, total = m.predict_project(model, PROJECT, return_draws=True)
    assert len(lines) == len(PROJECT) and total is not None
    assert np.percentile(total, 5) == pytest.approx(table["total_kg_p5"].iloc[-1])
    _, _, again = m.predict_project(model, PROJECT, return_draws=True)
    np.testing.assert_allclose(total - again, 0.0)  # the same project: no difference in any draw
    bigger = PROJECT.assign(monthly_spend_usd=PROJECT["monthly_spend_usd"] * [2.0, 1.0, 1.0])
    _, _, more = m.predict_project(model, bigger, return_draws=True)
    diff = more - total
    rds = table["total_kg"].iloc[0]
    assert np.mean(diff) == pytest.approx(np.mean(lines[0]), rel=1e-9)  # the change is the RDS line, draw by draw
    assert np.percentile(diff, 95) - np.percentile(diff, 5) < np.percentile(more, 95) - np.percentile(more, 5)
    assert rds > 0


def test_names_resolve_to_product_codes(model):
    assert m.resolve_service(model, "RDS") == "AmazonRDS"
    assert m.resolve_service(model, "aws_db_instance") == "AmazonRDS"
    assert m.resolve_service(model, "amazonrds") == "AmazonRDS"
    assert m.resolve_service(model, "S3 Standard-IA") == "AmazonS3:infrequent"
    assert m.resolve_service(model, "AmazonMQ") == "AmazonMQ"  # unknown to the model, left to the long tail
    with pytest.raises(m.EstimateError, match="closest: AmazonRDS"):
        m.resolve_service(model, "Postgress")
    assert m.resolve_region("Europe (Paris)") == "eu-west-3"
    assert m.resolve_region("Frankfurt") == "eu-central-1"
    assert m.resolve_region("EU-WEST-1") == "eu-west-1"
    with pytest.raises(m.EstimateError, match="Unknown Region"):
        m.resolve_region("Atlantis")


def test_a_project_can_come_as_text(model):
    text = "region,service,monthly_spend_usd\neu-west-1,AmazonRDS,500\n"
    assert list(m.project_from_text(text, model)["service"]) == ["AmazonRDS"]
    labelled = "item,region,service,monthly_spend_usd,instance,monthly_hours\napp,eu-west-1,,,m7i.xlarge,730\n"
    project = m.project_from_text(labelled, model)  # a project file in any column order, not a calculator export
    assert list(project["instance"]) == ["m7i.xlarge"] and list(project["item"]) == ["app"]
    with pytest.raises(m.EstimateError, match="not a Pricing Calculator export"):
        m.project_from_text("hello\nworld\n", model)


def test_the_runtime_model_holds_no_spend_and_predicts_the_same(model):
    rt = m.runtime_model(model)
    assert rt["runtime"] and m.runtime_model(rt) is rt
    shares = pd.Series(rt["feature_spend"])
    assert (shares >= 0).all() and (shares <= 1).all()
    by_bucket = shares.groupby(pd.Series(rt["feature_bucket"])).sum()
    np.testing.assert_allclose(by_bucket[by_bucket > 0], 1.0)
    assert isinstance(rt["accounts"], str) and all(isinstance(v, str) for v in rt["region_accounts"].values())
    full, rt_est = m.predict_project(model, PROJECT), m.predict_project(rt, PROJECT)
    for col in ("total_kg", "total_kg_p5", "total_kg_p95", "scope2_lbm_kg", "scope1_3_lbm_kg"):
        np.testing.assert_allclose(full[col], rt_est[col], rtol=1e-9)
    with pytest.raises(SystemExit, match="runtime model"):
        m.export_contribution(rt, "acme-energy")
