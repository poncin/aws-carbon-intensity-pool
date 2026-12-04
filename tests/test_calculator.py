"""AWS Pricing Calculator CSV exports as predict input."""
import json
import logging
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import aws_carbon_model as m  # noqa: E402
import test_instance_hours as t  # noqa: E402

EXPORT = '''Estimate summary
Upfront cost,Monthly cost,Total 12 months cost,Currency
0,1263.40,15160.80,USD
* Includes upfront cost

Detailed Estimate
Group hierarchy,Region,Description,Service,Upfront,Monthly,First 12 months total,Currency,Status,Configuration summary
My Estimate,Europe (Ireland),App servers,Amazon EC2,0,600.00,7200.00,USD,,"Tenancy (Shared Instances), Operating system (Linux), Workload (Consistent, Number of instances: 2), Advance EC2 instance (m5.xlarge), Pricing strategy (On-Demand Utilization: 100 %Utilized/Month), Storage amount (100 GB)"
My Estimate,EU (Ireland),Database,Amazon RDS for PostgreSQL,0,500.00,6000.00,USD,,"Storage volume (General Purpose SSD (gp3)), Nodes (1), Instance Type (db.r6g.large), Pricing strategy (OnDemand)"
My Estimate,Europe (Paris),,Amazon Virtual Private Cloud (VPC),0,40.00,480.00,USD,,Number of NAT Gateways (1)
My Estimate,Europe (Ireland),,Amazon Simple Storage Service (S3),0,23.00,276.00,USD,,S3 Standard storage (1 TB per month)
My Estimate,Asia Pacific (Tokyo),Batch,Amazon EC2,0,200.00,2400.00,USD,,"Advance EC2 instance (c6i.2xlarge), Pricing strategy (EC2 Instance Savings Plans 1 Year No Upfront), Number of instances: 1"
My Estimate,Europe (Ireland),Cache,Amazon ElastiCache,0,150.00,1800.00,USD,,"Nodes (2), Instance type (cache.r6g.large), Pricing strategy (Reserved 1 Year No Upfront)"

Acknowledgement
"* AWS Pricing Calculator provides only an estimate of your AWS fees and doesn't include any taxes that might apply."
'''


@pytest.fixture(scope="module")
def model(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("calc")
    carbon, spend = t.make_data()
    carbon.to_csv(tmp / "carbon.csv", index=False)
    spend.to_csv(tmp / "spend.csv", index=False)
    logging.disable(logging.WARNING)
    m.main(["fit", "--data", str(tmp), "--out", str(tmp / "model"), "--bootstrap", "20", "--folds", "3", "--months", "0"])
    logging.disable(logging.NOTSET)
    return json.loads((tmp / "model" / "model.json").read_text())


def test_a_calculator_export_becomes_a_project(model, tmp_path, caplog):
    path = tmp_path / "estimate.csv"
    path.write_text(EXPORT)
    with caplog.at_level(logging.WARNING):
        project = m.read_project(path, model)
    by = project.set_index("item")
    assert by.loc["App servers", "instance"] == "m5.xlarge" and by.loc["App servers", "monthly_hours"] == 1460
    assert by.loc["App servers", "region"] == "eu-west-1"
    rest = by.loc["App servers (beyond the instances)"]  # an on-demand EC2 row's volumes
    assert rest["service"] == "AmazonEC2:ebs" and 0 < rest["monthly_spend_usd"] < 600
    assert by.loc["Database", "service"] == "AmazonRDS" and by.loc["Database", "region"] == "eu-west-1"  # "EU (Ireland)"
    vpc = by.loc["Amazon Virtual Private Cloud (VPC)"]
    # NAT gateways bill under EC2; this model has no NAT component, so the line takes EC2's own mix
    assert vpc["service"] == "AmazonEC2" and vpc["region"] == "eu-west-3"
    assert m.known_service({"features": ["AmazonEC2:other"], "component_feature": {"AmazonEC2:nat": "AmazonEC2:other"}},
                           "AmazonEC2:nat") == "AmazonEC2:other"
    assert by.loc["Amazon Simple Storage Service (S3)", "service"] == "AmazonS3"
    batch = by.loc["Batch"]  # a Savings Plan does not matter for an instance line: hours, not dollars
    assert batch["instance"] == "c6i.2xlarge" and batch["monthly_hours"] == 730 and batch["region"] == "ap-northeast-1"
    assert "Batch (beyond the instances)" not in by.index
    assert "Cache" in caplog.text and "Savings Plan, reservation or Spot" in caplog.text
    assert "AmazonElastiCache" in caplog.text  # no coefficient of its own: the long tail

    est = m.predict_project(model, project)
    assert np.isfinite(est["total_kg"]).all() and est["total_kg"].iloc[-1] > 0
    assert "item" in est.columns and "source" in est.columns


def test_a_project_file_is_still_read_as_one(model, tmp_path):
    path = tmp_path / "project.csv"
    path.write_text("region,service,monthly_spend_usd\neu-west-1,AmazonRDS,1000\n")
    assert list(m.read_project(path, model)["service"]) == ["AmazonRDS"]
    bad = tmp_path / "bad.csv"
    bad.write_text("Something else\na,b\n")
    with pytest.raises(m.EstimateError, match="not a Pricing Calculator export"):
        m.read_project(bad, model)


def test_unknown_regions_are_refused(model, tmp_path):
    path = tmp_path / "estimate.csv"
    path.write_text(EXPORT.replace("Europe (Paris)", "Moon (Base 1)"))
    with pytest.raises(m.EstimateError, match="Moon"):
        m.read_project(path, model)
