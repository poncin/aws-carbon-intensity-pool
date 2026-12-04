#!/usr/bin/env python3
"""
aws_carbon_model.py - estimate AWS carbon emissions from list-price spend per service,
and pool the coefficients across companies without sharing any spend.

The model is fitted on one company's AWS estate. It learns an emission intensity per
service (beta, kgCO2e per list-price USD) and a multiplier per Region (alpha):

    emissions[account, region, month, bucket]
        = alpha[region] * sum_{s in bucket} beta[s] * list_spend[account, region, month, s]

The target comes from the AWS Sustainability API, which reports EC2, S3 and CloudFront
separately and every other service as "Other". Spend is always at public list price: usage
quantities by usage type, priced with the AWS Price List API, from Cost Explorer (the default,
tested on a real estate) or from a FOCUS table in Databricks or Athena (experimental: never
run on a real export). Two scope groups are fitted separately: Scope 2 location-based, and
Scope 1 + Scope 3 location-based.

Companies can share their coefficients (never their spend) as a contribution file. The
files are pooled with a random-effects model on the log scale, and the pooled values are
fed back to each company as a prior that mainly helps services it has little data on.

Subcommands
  pull       download carbon (AWS Sustainability API) and list-price spend into CSVs
  fit        fit, validate on held-out accounts, write model/ files (optionally --prior)
  diagnose   compare fit options quickly on your data, to see why a fit fails
  check      compare the saved pull with Cost Explorer's totals, and inspect accounts
  predict    estimate a project's monthly emissions from forecast list-price spend
  export     write the shareable contribution file: coefficients only, no spend
  validate   check contribution files against the protocol
  combine    pool contribution files into a prior, with a report
  simulate   write synthetic data for one or several companies, to test the pipeline

Examples
  python aws_carbon_model.py pull --start 2025-11 --end 2026-10
  python aws_carbon_model.py fit --data data --out model
  python aws_carbon_model.py export --model model/model.json --contributor acme-energy
  python aws_carbon_model.py combine contributions/v3.0.1/*.json --out pooled/v3.0.1/prior.json
  python aws_carbon_model.py fit --data data --out model --prior pooled/v3.0.1/prior.json --self acme-energy
  python aws_carbon_model.py predict --model model/model.json --project examples/project.csv

Requirements: Python 3.9+, numpy, pandas, scipy. `pull` also needs a recent boto3, and
databricks-sql-connector when it queries FOCUS in Databricks from outside a notebook
(experimental).
Run `pull` from the AWS Organizations management (payer) account.
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

SCRIPT_VERSION = "0.3.22"
SCHEMA_VERSION = 1
log = logging.getLogger("aws_carbon_model")


def nnls(*args, **kwargs):
    """SciPy's non-negative least squares, imported on first use: estimating needs no SciPy, so a server that only
    predicts (the MCP server) ships without it."""
    from scipy.optimize import nnls as _nnls
    return _nnls(*args, **kwargs)


class EstimateError(ValueError):
    """A project the model cannot estimate as given (unknown service, nonfunctional Region, a line in the wrong
    form). The CLI turns it into an exit with the same message; a server returns it to its caller."""


_COLLECTED = contextvars.ContextVar("collected_warnings", default=None)


class _WarningCollector(logging.Handler):
    """Copies this module's warnings into the list collect_warnings() opened in the current context, so a caller
    gets them with its result instead of only in the log."""

    def emit(self, record):
        bucket = _COLLECTED.get()
        if bucket is not None:
            msg = record.getMessage()
            if msg not in bucket:
                bucket.append(msg)


log.addHandler(_WarningCollector(logging.WARNING))


@contextlib.contextmanager
def collect_warnings():
    """with collect_warnings() as warnings: predict_project(...) -> the warnings logged meanwhile, each once."""
    bucket: list[str] = []
    token = _COLLECTED.set(bucket)
    try:
        yield bucket
    finally:
        _COLLECTED.reset(token)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BUCKETS = ["EC2", "S3", "CloudFront", "Other"]
LONG_TAIL = "LONG_TAIL"
KEYS = ["month", "account_id", "region", "bucket"]
SCOPE_GROUP_NAMES = ("scope2_lbm", "scope1_3_lbm", "total_lbm")

# Carbon bucket of each AWS product code (FOCUS x_ServiceCode). Everything else is "Other".
CARBON_BUCKET_BY_SERVICE = {"AmazonEC2": "EC2", "AmazonS3": "S3", "AmazonCloudFront": "CloudFront"}

# AWS Sustainability API emission types -> carbon.csv columns (kgCO2e)
EMISSION_TYPES = {
    "TOTAL_LBM_CARBON_EMISSIONS": "total_lbm_kg",
    "TOTAL_SCOPE_1_CARBON_EMISSIONS": "scope1_kg",
    "TOTAL_SCOPE_2_LBM_CARBON_EMISSIONS": "scope2_lbm_kg",
    "TOTAL_SCOPE_3_LBM_CARBON_EMISSIONS": "scope3_lbm_kg",
}
CARBON_COLS = list(EMISSION_TYPES.values())

# FOCUS column names (AWS Data Exports, "FOCUS 1.0 with AWS columns" or "FOCUS 1.2 with AWS columns"). Adjust if your
# table differs. EXPERIMENTAL: the FOCUS source follows the FOCUS specification and AWS's column reference but has not
# run on a real export; compare its totals with Cost Explorer (check) before fitting on it.
FOCUS_COLUMNS = {
    "period": "ChargePeriodStart",
    "account": "SubAccountId",
    "region": "RegionId",
    "service": "x_ServiceCode",  # AWS product code, e.g. AmazonEC2: the Price List service code
    "service_name": "ServiceName",
    "usage_type": "x_UsageType",  # in FOCUS 1.0 with AWS columns; AWS's FOCUS 1.2 export documents no such column
    "quantity": "PricingQuantity",  # in the Price List's unit, as Cost Explorer's UsageQuantity
    "list_cost": "ListCost",  # public on-demand price times PricingQuantity
    "list_unit_price": "ListUnitPrice",  # null where AWS publishes no list price
    "billed_cost": "BilledCost",
    "provider": "ProviderName",
    "publisher": "PublisherName",  # the seller of an AWS Marketplace product
    "invoice_issuer": "InvoiceIssuerName",
    "category": "ChargeCategory",
    "charge_class": "ChargeClass",
}
FOCUS_PROVIDERS = ("AWS", "AMAZON WEB SERVICES")  # compared upper-case
FOCUS_AWS_PREFIXES = ("AWS", "AMAZON")  # publisher or invoice issuer names of AWS itself, compared upper-case
FOCUS_TOTALS_FILE = "focus_totals.csv"  # billed and list cost by month and service, for check
LIST_SHARE_MIN = 0.95  # share of spend at public list price needed to export a model

# Usage components of EC2 and S3, matched on the usage type in this order (the last rule catches the rest).
# AWS allocates EC2 carbon by normalized instance-hours and S3 carbon by GB-month stored, so volumes,
# transfer and requests carry very different carbon per dollar from instances and stored data.
SERVICE_COMPONENTS = {
    "AmazonEC2": [
        ("nat", r"NatGateway"),
        ("snapshot", r"EBS:(Snapshot|FastSnapshotRestore)|SnapshotArchive"),
        ("ebs", r"EBS:"),
        ("transfer", r"DataTransfer|Bytes$"),
        ("accelerated", r":(p|gr?|inf|trn|dl|f|vt)\d"),
        ("highmem", r":(u-|u\d|x\d)"),
        # instances by family: the price per normalized instance-hour differs between them
        ("compute-hpc", r":hpc\d"),  # HPC: every size of a family is the whole host, at one price
        ("compute-graviton", r":[a-z]+\d+g[a-z]*\."),
        ("compute-burst", r":t\d"),
        ("compute-c", r":c\d"),
        ("compute-r", r":(r|z)\d"),
        ("compute-storage", r":(i|d|h|im|is)\d"),
        ("compute", r"BoxUsage|SpotUsage|HostUsage|DedicatedUsage|DedicatedRes|Unused|HeavyUsage|CPUCredits|EBSOptimized"),
        ("other", r""),
    ],
    "AmazonS3": [
        # storage classes by price tier: carbon follows GB stored, so the carbon per dollar follows 1 / price
        ("deep-archive", r"TimedStorage.*(GDA|INT-DAA)"),
        ("archive", r"TimedStorage.*(Glacier|INT-AA)"),
        ("instant-archive", r"TimedStorage.*(GIR|INT-AIA)"),
        ("infrequent", r"TimedStorage.*(SIA|ZIA|INT-IA)"),
        ("express", r"TimedStorage.*XZ"),
        ("storage", r"TimedStorage"),
        ("requests", r"Requests|Retrieval|Select-|Restore|Batch"),
        ("transfer", r"DataTransfer|Bytes$"),
        ("other", r""),
    ],
}
_COMPONENT_RES = {s: [(c, re.compile(rx)) for c, rx in rules] for s, rules in SERVICE_COMPONENTS.items()}

# Normalized instance-hours: AWS allocates a rack's EC2 carbon to its instances by normalized instance-hours,
# where an hour of a large counts 4, an xlarge 8 and a 24xlarge 192, whatever the instance costs. Instance
# hours are recognized from the usage type: "EUW1-BoxUsage:m5.xlarge", "SpotUsage:c6g.2xlarge"...
INSTANCE_HOURS_RE = re.compile(r"^(?P<pre>[A-Z0-9]+-)?(?:BoxUsage|SpotUsage|DedicatedUsage|UnusedBox|UnusedDed)"
                               r":(?P<family>[a-z0-9-]+)\.(?P<size>[a-z0-9-]+)$")
SIZE_FACTORS = {"nano": 0.25, "micro": 0.5, "small": 1.0, "medium": 2.0, "large": 4.0, "xlarge": 8.0}
# HPC families' smaller sizes are the whole host with cores turned off (memory and network unchanged), sold at or
# near the host's price: in the pull each size counts by its price against the family's largest size, and without
# prices (predict) as the host's size, so an hpc7a.12xlarge hour is the 768 normalized hours of the host it occupies
HPC_HOST_SIZES = {"hpc6a": "48xlarge", "hpc6id": "32xlarge", "hpc7g": "16xlarge", "hpc7a": "96xlarge"}
HOST_USAGE_RE = re.compile(r"^(?:[A-Z0-9]+-)?HostUsage:(?P<family>[a-z0-9-]+)$")
# Instance families built for Xen-era hardware: those not on AWS's list of instances built on the Nitro System
# (docs.aws.amazon.com/ec2/latest/instancetypes/ec2-nitro-instances.html). A closed list: no new family is Xen-based.
# i3.metal is on Nitro, but its family is counted here with the virtualized sizes. Most of them have since moved
# to Nitro hardware (MIGRATION_YEARS); x1, x1e, i3, d2, h1, p2, p3, g3 and f1 were in no announced wave.
# First availability of instance families, from AWS launch announcements and the EC2 instance types guide's document
# history (to the year; checked to November 2026). Families not listed take the year of their generation number for
# m, c, r and t; others have no launch period and stay in their component.
LAUNCH_YEARS = {
    "m1": 2006, "m2": 2009, "m3": 2012, "m4": 2015, "m5": 2017, "m5a": 2018, "m5d": 2018, "m5ad": 2018, "m5n": 2019,
    "m5dn": 2019, "m5zn": 2020, "m6g": 2020, "m6gd": 2020, "m6i": 2021, "m6id": 2021, "m6a": 2021, "m6in": 2022,
    "m6idn": 2022, "m7g": 2023, "m7gd": 2023, "m7i": 2023, "m7i-flex": 2023, "m7a": 2023, "m8g": 2024,
    "m8gd": 2025, "m8i": 2025, "m8i-flex": 2025, "m8a": 2025, "m8gn": 2025, "m8gb": 2025, "m8azn": 2026, "m8id": 2026,
    "m8in": 2026, "m8ib": 2026, "m8ine": 2026, "m8idn": 2026, "m8idb": 2026, "m9g": 2026, "m9gd": 2026,
    "c1": 2008, "c3": 2013, "c4": 2015, "c5": 2017, "c5d": 2018, "c5n": 2018, "c5a": 2020, "c5ad": 2020, "c6g": 2020,
    "c6gd": 2020, "c6gn": 2021, "c6i": 2021, "c6id": 2022, "c6a": 2022, "c6in": 2022, "c7g": 2022, "c7gd": 2023,
    "c7gn": 2023, "c7i": 2023, "c7i-flex": 2024, "c7a": 2023, "c8g": 2024,
    "c8gd": 2025, "c8gn": 2025, "c8i": 2025, "c8i-flex": 2025, "c8a": 2025, "c8gb": 2025, "c8id": 2026, "c8in": 2026,
    "c8ib": 2026, "c8ine": 2026, "c9g": 2026, "c9gd": 2026,
    "r3": 2014, "r4": 2016, "r5": 2018, "r5a": 2018, "r5d": 2018, "r5ad": 2018, "r5n": 2019, "r5dn": 2019, "r5b": 2020,
    "r6g": 2020, "r6gd": 2020, "r6i": 2021, "r6id": 2021, "r6a": 2022, "r6in": 2022, "r6idn": 2022, "r7g": 2023,
    "r7gd": 2023, "r7i": 2023, "r7iz": 2023, "r7a": 2023, "r8g": 2024,
    "r8gd": 2025, "r8i": 2025, "r8i-flex": 2025, "r8gn": 2025, "r8gb": 2025, "r8a": 2025, "r8id": 2026, "r8in": 2026,
    "r8ib": 2026, "r8idn": 2026, "r8idb": 2026, "r9g": 2026, "r9gd": 2026,
    "t1": 2010, "t2": 2014, "t3": 2018, "t3a": 2019, "t4g": 2020, "t8i": 2026, "t9g": 2026,
    "x1": 2016, "x1e": 2017, "x2gd": 2021, "x2idn": 2021, "x2iedn": 2021, "x2iezn": 2021, "x8g": 2024, "x8aedz": 2025,
    "x8i": 2026, "z1d": 2018,
    "i2": 2013, "i3": 2017, "i3en": 2019, "i4i": 2022, "i4g": 2022, "im4gn": 2021, "is4gen": 2021, "i7ie": 2024,
    "i8g": 2024, "i7i": 2025, "i8ge": 2025,
    "d2": 2015, "d3": 2020, "d3en": 2020, "h1": 2017,
    "p2": 2016, "p3": 2017, "p3dn": 2018, "p4d": 2020, "p4de": 2022, "p5": 2023, "p5e": 2024, "p5en": 2024,
    "p6-b200": 2025, "p6e-gb200": 2025, "p6-b300": 2025, "p6e-gb300": 2025,
    "g2": 2013, "g3": 2017, "g3s": 2018, "g4dn": 2019, "g4ad": 2020, "g5": 2021, "g5g": 2021, "g6": 2024, "gr6": 2024,
    "g6e": 2024, "g6f": 2025, "gr6f": 2025, "g7e": 2026, "g7": 2026,
    "inf1": 2019, "inf2": 2023, "trn1": 2022, "trn1n": 2023, "trn2": 2024, "trn3": 2026, "dl1": 2021, "f1": 2016,
    "f2": 2024, "vt1": 2021,
    "mac1": 2020, "mac2": 2022, "mac2-m1ultra": 2024, "mac-m4": 2025, "mac-m4pro": 2025, "mac-m4max": 2026, "a1": 2018,
    "hpc6a": 2022, "hpc6id": 2022, "hpc7g": 2023, "hpc7a": 2023, "hpc8a": 2026,
}
GENERATION_YEARS = {1: 2008, 2: 2013, 3: 2013, 4: 2015, 5: 2018, 6: 2021, 7: 2023, 8: 2024, 9: 2026}
LAUNCH_PERIODS = ((2016, "to2016"), (2019, "2017-19"), (2022, "2020-22"), (9999, "from2023"))


AGE_BRACKETS = ((1, "age0-1"), (5, "age2-5"), (8, "age6-8"), (10 ** 6, "age9up"))  # years since the family's launch


def age_bracket(age: int) -> str:
    """A family's age when its hours run, from its launch year: 0-1 years while its fleet fills, 2-5 mid-life,
    6-8 as its first racks pass AWS's 6-year write-off, 9 and more for old fleets winding down."""
    return next(label for last, label in AGE_BRACKETS if max(age, 0) <= last)


def launch_year(family) -> int | None:
    f = str(family)
    if f in LAUNCH_YEARS:
        return LAUNCH_YEARS[f]
    if f.startswith("u7"):  # u7i-12tb and u7in from May 2024, u7i-6tb, u7i-8tb and u7inh from December 2024
        return 2024
    if f.startswith("u-"):
        return 2018
    mt = re.match(r"^([mcrt])(\d+)", f)
    return GENERATION_YEARS.get(int(mt.group(2))) if mt else None


def launch_period(family) -> str:
    """'to2016', '2017-19', '2020-22' or 'from2023'; '' when the launch year is unknown."""
    y = launch_year(family)
    return "" if y is None else next(label for last, label in LAUNCH_PERIODS if y <= last)


def migration_years(settings=None) -> dict:
    """Family -> the year AWS moved it to Nitro hardware: the announced waves, corrected or extended by the
    settings' "moved" pairs ("x1=2025,r4=2026"; a year of 0 removes a family; "none" adds nothing). Empty when
    the settings turn the migration split off. Takes Settings or a model's settings dict."""
    st = settings if isinstance(settings, dict) else (vars(settings) if settings is not None else {})
    if not st.get("ec2_migration", True):
        return {}
    years = dict(MIGRATION_YEARS)
    for pair in str(st.get("moved", OBSERVED_MOVES) or "").split(","):
        if "=" in pair:
            family, year = (x.strip() for x in pair.split("=", 1))
            if int(year) > 0:
                years[family] = int(year)
            else:
                years.pop(family, None)
    return years


def migrated(family, year, years=None) -> bool:
    """True when the family counts as running on Nitro hardware that year: from the year after its move."""
    wave = (migration_years() if years is None else years).get(family)
    return wave is not None and year is not None and int(year) > wave


XEN_FAMILIES = frozenset({"t1", "t2", "m1", "m2", "m3", "m4", "c1", "c3", "c4", "cc1", "cc2", "cg1", "cr1", "r3", "r4",
                          "x1", "x1e", "i2", "i3", "d2", "h1", "hs1", "g2", "g3", "g3s", "p2", "p3", "f1"})
# AWS moved previous-generation families onto Nitro hardware in waves, host by host during scheduled maintenance,
# keeping them transparent to customers (What's New, November 2022; re:Invent 2022 CMP404): M1, M2 and M3 in 2022;
# C1, C3, I2, R3 and T1 in 2023; C4, M4, R4 and T2 in 2024. AWS's figures carry their hours near zero in both
# scopes afterwards, which no physical cause explains (the hours still draw power): an allocation effect, likely
# from charging each instance type its original rack type, retired and written off. From the year after its
# wave, a family's usage is fitted apart ("-pg", previous generation on Nitro) from families on their own hardware.
MIGRATION_YEARS = {"m1": 2022, "m2": 2022, "m3": 2022, "c1": 2023, "c3": 2023, "i2": 2023, "r3": 2023, "t1": 2023,
                   "c4": 2024, "m4": 2024, "r4": 2024, "t2": 2024}
# Moves seen in the data but never announced, added by default (--moved): x1 and x1e, in no wave, fade to zero in
# both scopes by 2026 on the real estate, as t2 does after its wave. The waves are approximate dates anyway: t2
# falls during 2024 and reaches zero in 2025H2; m4 keeps its carbon through 2024, then reports none in Scope 1+3 and a
# quarter in Scope 2; r3 and r4 show no fall at all.
OBSERVED_MOVES = "x1=2025,x1e=2025"
# The current family of the same class a previous-generation one compares with, and is priced as by predict
# --physical where AWS's figures carry it at under half its successor's carbon for the same hours
SUCCESSORS = {"m1": "m5", "m2": "r5", "m3": "m5", "m4": "m5", "c1": "c5", "c3": "c5", "c4": "c5", "r3": "r5",
              "r4": "r5", "i2": "i3en", "t1": "t3", "t2": "t3", "x1": "x2idn", "x1e": "x2iedn", "i3": "i4i",
              "d2": "d3", "h1": "d3en"}
PHYSICAL_RATIO = 0.5  # below this share of its successor's carbon, a previous-generation line is flagged
# Components that may be reported under "Other" rather than their service's bucket: each also gets a
# coefficient in the Other bucket (feature "<service>:<component>@Other"), and the fit decides
CROSS_BUCKET = {"AmazonEC2:ebs": "Other", "AmazonEC2:snapshot": "Other", "AmazonEC2:nat": "Other",
                "AmazonEC2:transfer": "Other", "AmazonEC2:other": "Other"}

CONTRIBUTOR_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,39}$")
REGION_RE = re.compile(r"^[a-z0-9-]+(@Other)?$")
OTHER_REGION_SUFFIX = "@Other"  # the Other bucket's own Region multipliers
SERVICE_RE = re.compile(r"^[A-Za-z0-9._-]+(:[a-z0-9-]+)?(/[a-z0-9-]+)?(@[A-Za-z0-9]+)?$")
VERSION_RE = re.compile(r"^v\d+(\.\d+)*$")
ACCOUNT_BANDS = [(1000, "1000+"), (200, "200-999"), (50, "50-199"), (10, "10-49"), (0, "<10")]
MIN_EXPORT_ACCOUNTS = 3     # a service or Region seen in fewer accounts is not exported
MIN_EXPORT_DRAWS = 30       # bootstrap draws needed for a standard error
TAU_DEFAULT = 0.15          # between-company spread (log scale) assumed when it cannot be estimated
TAU_FLOOR_SERVICE = 0.05    # spreads are never assumed smaller than this: prices and mixes always differ
TAU_FLOOR_REGION = 0.02
TAU_PSEUDO_COMPANIES = 4    # a service's own spread is blended with the pooled spread, as if from 4 more companies
SE_FLOOR = 1e-3


def bucket_of(feature) -> str:
    """Carbon bucket of a service ("AmazonEC2"), a component ("AmazonEC2:ebs") or a cross-bucket copy ("...@Other")."""
    f = str(feature)
    if "@" in f:
        return f.split("@", 1)[1]
    return CARBON_BUCKET_BY_SERVICE.get(f.split(":", 1)[0], "Other")


def feature_base(feature) -> str:
    """The spend line a feature prices: "AmazonEC2:ebs@Other" -> "AmazonEC2:ebs"."""
    return str(feature).split("@", 1)[0]


def component_of(service, usage_type) -> str:
    rules = _COMPONENT_RES.get(str(service))
    if not rules:
        return ""
    ut = str(usage_type)
    return next(c for c, rx in rules if rx.search(ut))


def instance_family(usage_type) -> str:
    """The instance family of an EC2 instance or dedicated-host usage type ("m6i", "r5b", "u-6tb1"), else ""."""
    u = str(usage_type)
    mt = INSTANCE_HOURS_RE.match(u) or HOST_USAGE_RE.match(u)
    return mt["family"] if mt else ""


def size_factor(size: str) -> float | None:
    """AWS's normalization factor of an instance size: large 4, xlarge 8, 24xlarge 192, metal-24xl 192.
    None for a bare-metal size without a number ("metal"), which counts as its family's equivalent size."""
    s = str(size)
    if s in SIZE_FACTORS:
        return SIZE_FACTORS[s]
    mt = re.fullmatch(r"(?:metal-)?(\d+)xl(?:arge)?", s)
    return 8.0 * int(mt.group(1)) if mt else None


def instance_factor(family: str, size: str) -> float | None:
    """Normalized hours of one hour of an instance: its size's factor, or for an HPC family the whole host's."""
    host = HPC_HOST_SIZES.get(str(family))
    return size_factor(host) if host else size_factor(size)


def normalized_hour_factors(usage_types, price_of) -> np.ndarray:
    """Normalized instance-hours per unit (hour) of each usage type; NaN for usage that is not instance-hours.

    A bare-metal instance gets the factor of the virtualized size AWS prices alike: its list price divided
    by the family's list price per normalized hour, from the sized usage types of the same Region prefix.
    Without a priced sibling, it is left out (NaN) and stays valued in dollars.
    """
    out = np.full(len(usage_types), np.nan)
    per_hour, metal = {}, []
    # HPC: each size's factor from its price against the family's largest size seen, so a size sold at the host's
    # price counts as the host; without prices, the host's size (HPC_HOST_SIZES) or the largest size seen
    hpc_top = {}
    for u in usage_types:
        mt = INSTANCE_HOURS_RE.match(str(u))
        if mt and mt["family"].startswith("hpc") and size_factor(mt["size"]):
            k = (mt["pre"] or "", mt["family"])
            if size_factor(mt["size"]) > hpc_top.get(k, (0.0, None))[0]:
                hpc_top[k] = (size_factor(mt["size"]), price_of(u))
    for i, u in enumerate(usage_types):
        mt = INSTANCE_HOURS_RE.match(str(u))
        if not mt:
            continue
        key, f = (mt["pre"] or "", mt["family"]), instance_factor(mt["family"], mt["size"])
        if f is not None and key in hpc_top:
            top_f, top_p = hpc_top[key]
            p = price_of(u)
            f = top_f * p / top_p if p and top_p else (f if mt["family"] in HPC_HOST_SIZES else top_f)
        if f is None:
            metal.append((i, key, u))
            continue
        out[i] = f
        p = price_of(u)
        if p:
            per_hour.setdefault(key, []).append(p / f)
    for i, key, u in metal:
        p = price_of(u)
        if p and key in per_hour:
            out[i] = p / float(np.median(per_hour[key]))
    return out


def _is_global(region) -> bool:
    """The "global" pseudo-Region, for any bucket ("global", "global@Other")."""
    return str(region).split("@")[0] == "global"


def norm_region(region) -> str:
    if region is None or (isinstance(region, float) and math.isnan(region)):
        return "global"
    r = str(region).strip().lower()
    return "global" if r in ("", "global", "noregion", "no region", "nan", "none") else r


def account_band(n: int) -> str:
    return next(label for floor, label in ACCOUNT_BANDS if n >= floor)


def _month_bounds(start: str, end: str):
    """'YYYY-MM' inclusive months -> (first day, first day after the last month)."""
    s = pd.Period(start, freq="M").start_time.date()
    e = (pd.Period(end, freq="M") + 1).start_time.date()
    return s, e


def _version_key(v: str):
    return tuple(int(x) if x.isdigit() else x for x in re.findall(r"\d+|[a-zA-Z]+", str(v)))


def _num(x):
    """JSON-safe float: None for missing or non-finite values."""
    return None if x is None or not np.isfinite(x) else float(x)


# ---------------------------------------------------------------------------
# Pull: AWS Sustainability (target)
# ---------------------------------------------------------------------------

def _boto_config():
    from botocore.config import Config

    return Config(retries={"max_attempts": 10, "mode": "adaptive"})


DEFAULT_PRICE_CACHE = Path.home() / ".cache" / "aws-carbon-intensity-pool" / "prices.json"
GLOBAL_API_REGION = "us-east-1"  # Cost Explorer, the Price List, AWS Sustainability and the Pricing Calculator


def _aws_client(session, name: str):
    """A client of one of AWS's global APIs, with adaptive retries."""
    return session.client(name, region_name=GLOBAL_API_REGION, config=_boto_config())


def _session(profile: str | None):
    import boto3

    return boto3.Session(profile_name=profile) if profile else boto3.Session()


def _unit_to_kg(unit: str | None) -> float:
    key = re.sub(r"[^a-z0-9]", "", (unit or "MTCO2e").lower())
    table = {"mtco2e": 1000.0, "tco2e": 1000.0, "kgco2e": 1.0, "gco2e": 0.001}
    if key not in table:
        raise ValueError(f"Unexpected emissions unit: {unit!r}")
    return table[key]


def pull_carbon(session, start: str, end: str) -> pd.DataFrame:
    """Monthly emissions per account, Region and reported service, converted to kgCO2e."""
    client = _aws_client(session, "sustainability")
    s, e = _month_bounds(start, end)
    last_day = e - timedelta(days=1)
    req = {
        "TimePeriod": {"Start": f"{s:%Y-%m-%d}T00:00:00Z", "End": f"{last_day:%Y-%m-%d}T23:59:59.999Z"},
        "GroupBy": ["USAGE_ACCOUNT_ID", "REGION", "SERVICE"],
        "EmissionsTypes": list(EMISSION_TYPES),
        "Granularity": "MONTHLY",
        "MaxResults": 5000,
    }
    rows, pages = [], 0
    while True:
        resp = client.get_estimated_carbon_emissions(**req)
        pages += 1
        for r in resp.get("Results", []):
            dims = r.get("DimensionsValues", {})
            row = {
                "month": pd.Timestamp(r["TimePeriod"]["Start"]).strftime("%Y-%m"),
                "account_id": str(dims.get("USAGE_ACCOUNT_ID", "")).zfill(12),
                "region": norm_region(dims.get("REGION")),
                "service_reported": dims.get("SERVICE", ""),
                "model_version": r.get("ModelVersion", ""),
            }
            values = r.get("EmissionsValues", {})
            for etype, col in EMISSION_TYPES.items():
                v = values.get(etype)
                row[col] = 0.0 if v is None else float(v["Value"]) * _unit_to_kg(v.get("Unit"))
            rows.append(row)
        token = resp.get("NextToken")
        if not token:
            break
        req["NextToken"] = token
    log.info("Carbon: %d rows in %d pages", len(rows), pages)
    df = pd.DataFrame(rows, columns=["month", "account_id", "region", "service_reported", "model_version"] + CARBON_COLS)
    df["bucket"] = df["service_reported"].map(bucket_of)
    log.info("Services reported by AWS Sustainability: %s", ", ".join(map(str, sorted(df["service_reported"].unique()))))
    extra = sorted(set(df["service_reported"].astype(str)) - set(CARBON_BUCKET_BY_SERVICE) - {"Other", ""})
    if extra:  # carbon model 4.0 reports RDS, SageMaker and Bedrock on their own
        log.warning("AWS Sustainability reports %s on their own: this script counts them in the Other bucket "
                    "until its buckets follow them (see SPEC.md, Roadmap)", ", ".join(extra))
    return df.groupby(["month", "account_id", "region", "bucket", "model_version"], as_index=False)[CARBON_COLS].sum()


# ---------------------------------------------------------------------------
# Pull: Cost Explorer usage, priced at public list prices (Price List API)
# ---------------------------------------------------------------------------

CE_RECORD_TYPES = {"usage", "savingsplancoveredusage", "discountedusage"}  # all usage, whatever covers it
# Support and advisory plans: people, not infrastructure, so no carbon of their own
NO_CARBON_SERVICE_RE = re.compile(r"support|countdown", re.IGNORECASE)
# Models sold through AWS Marketplace but run by Amazon Bedrock ("Claude ... (Amazon Bedrock Edition)"): billed
# by the AWS Marketplace entity, so outside the AWS-billed pull, yet their carbon is in the account's Other bucket
MARKETPLACE_RE = re.compile(r"Bedrock", re.IGNORECASE)
MARKETPLACE_FEATURE = "BedrockMarketplace"
# Services that keep a coefficient of their own however small their spend: AWS allocates Bedrock's GPU
# emissions by the account's AWS-billed Bedrock spend, at tens of kg per dollar, so in the long tail they
# would distort every other service
ALWAYS_OWN_RE = re.compile(r"Bedrock", re.IGNORECASE)
# Services whose carbon does not follow the Region they are billed in (Bedrock's GPU fleet, reached through
# cross-Region inference): no Region multiplier, like services billed in the "global" pseudo-Region
REGIONLESS_RE = re.compile(r"Bedrock", re.IGNORECASE)
# Services with a coefficient per Region ("AmazonBedrock/eu-west-1"): on real data Bedrock's carbon per dollar
# ran from tens of kg in Ireland and Ohio to under 2 in Frankfurt, far beyond what a Region multiplier carries
REGIONAL_RE = re.compile(r"Bedrock", re.IGNORECASE)
REGIONAL_OTHER = "other-regions"  # the Regions with too little of the service's spend for their own
LIST_BASES = ("list", "marketplace")  # marketplace: billed at the model's published per-token price
PRICE_VALUE_MAX = 1000  # characters per Price List filter value; the API allows 1,024
PRICE_CACHE_VERSION = 2

# Cost Explorer service names whose Price List code must not be guessed.
# Add an entry here when `pull` reports a service without a Price List code.
CE_SERVICE_CODES = {
    "Amazon Elastic Compute Cloud - Compute": "AmazonEC2",
    "EC2 - Other": "AmazonEC2",  # EBS, NAT Gateway, Elastic IPs, EC2 data transfer
    "Amazon Simple Storage Service": "AmazonS3",
    "Amazon CloudFront": "AmazonCloudFront",
}

# Price List names to try, in order, when a billed usage type has no price under its own name
PRICE_NAME_ALIASES = [
    ("SpotUsage-Fargate-", "Fargate-"),  # Fargate Spot: the same capacity as on-demand Fargate
    ("SpotUsage", "BoxUsage"),           # Spot has no list price: the matching on-demand instance
    ("ReservedHostUsage", "HostUsage"),  # Dedicated Host covered by a host reservation
    ("ShieldProtected-", ""),            # AWS WAF on resources protected by Shield Advanced
]
# Price List codes to try for usage billed under one service but priced under another
PRICE_FALLBACK_CODES = [
    (re.compile(r"DataTransfer|Bytes$"), "AWSDataTransfer"),
    (re.compile(r"Fargate"), "AmazonECS"),  # EKS on Fargate is priced with ECS
    (re.compile(r"-GDA-"), "AmazonS3GlacierDeepArchive"),  # S3 Glacier Deep Archive has its own code
]


def _norm_label(value: str) -> str:
    return re.sub(r"[^a-z]", "", str(value).lower())


def _norm_service_name(name: str) -> str:
    n = re.sub(r"^(amazon|aws)\s*", "", str(name).strip().lower())
    return re.sub(r"[^a-z0-9]", "", n)


def _and(*exprs):
    """One flat And: Cost Explorer refuses an And nested inside another."""
    flat = []
    for e in exprs:
        if e:
            flat.extend(e["And"] if "And" in e else [e])
    return flat[0] if len(flat) == 1 else {"And": flat}


def _dim(key, values):
    return {"Dimensions": {"Key": key, "Values": list(values)}}


def _ce_dimension_values(ce, key: str, tp: dict, flt=None) -> list[str]:
    values, token = [], None
    while True:
        kw = {"TimePeriod": tp, "Dimension": key, "Context": "COST_AND_USAGE"}
        if flt:
            kw["Filter"] = flt
        if token:
            kw["NextPageToken"] = token
        resp = ce.get_dimension_values(**kw)
        values += [d["Value"] for d in resp.get("DimensionValues", [])]
        token = resp.get("NextPageToken")
        if not token:
            return values


def price_list_service_codes(session, cache_path: Path | None = None) -> dict:
    """{normalized service name: [Price List service codes]}, from the Price List's own service names."""
    from botocore.exceptions import ClientError

    if cache_path and cache_path.exists():
        return json.loads(cache_path.read_text())
    log.info("Reading the Price List's service names (once; cached for later runs)")
    pricing = _aws_client(session, "pricing")
    services, token = [], None
    while True:
        kw = {"FormatVersion": "aws_v1", "MaxResults": 100}
        if token:
            kw["NextToken"] = token
        resp = pricing.describe_services(**kw)
        services += [(s["ServiceCode"], "servicename" in s.get("AttributeNames", [])) for s in resp.get("Services", [])]
        token = resp.get("NextToken")
        if not token:
            break
    out = {}
    for code, has_name in services:
        out.setdefault(_norm_service_name(code), set()).add(code)
        if not has_name:
            continue
        token = None
        while True:
            kw = {"ServiceCode": code, "AttributeName": "servicename", "MaxResults": 100}
            if token:
                kw["NextToken"] = token
            try:
                resp = pricing.get_attribute_values(**kw)
            except ClientError:
                break
            for v in resp.get("AttributeValues", []):
                out.setdefault(_norm_service_name(v["Value"]), set()).add(code)
            token = resp.get("NextToken")
            if not token:
                break
    out = {k: sorted(v) for k, v in out.items()}
    log.info("Price List: %d service codes, %d service names", len(services), len(out))
    if cache_path:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(out, sort_keys=True))
    return out


def service_candidates(name: str, names: dict):
    """(service key, Price List codes to try) for a Cost Explorer service name.

    The key is the code features are named after: fixed for EC2, S3 and CloudFront, otherwise the
    code named like the service. Later candidates cover services whose prices moved to another
    code, such as a newer version (AmazonInspectorV2).
    """
    n = _norm_service_name(name)
    direct = list(names.get(n, []))
    versioned = sorted({c for k, cs in names.items() if re.fullmatch(re.escape(n) + r"v\d+", k) for c in cs})
    key = CE_SERVICE_CODES.get(name) or next((c for c in direct if _norm_service_name(c) == n), None) \
        or (direct[0] if direct else None) or (versioned[0] if versioned else None)
    if key is None:
        return None, []
    ordered = []
    for c in [key] + direct + versioned:
        if c not in ordered:
            ordered.append(c)
    return key, ordered


def _price_names(usage_type: str) -> list:
    names = [usage_type]
    for old, new in PRICE_NAME_ALIASES:
        if old in usage_type:
            alias = usage_type.replace(old, new)
            if alias not in names:
                names.append(alias)
    return names


def _value_batches(names, limit: int = PRICE_VALUE_MAX):
    """Group names so each comma-joined filter value stays within the API's length limit."""
    batch, size = [], 0
    for n in names:
        if len(n) > limit:
            continue
        extra = len(n) + (1 if batch else 0)
        if batch and size + extra > limit:
            yield batch
            batch, size, extra = [], 0, len(n)
        batch.append(n)
        size += extra
    if batch:
        yield batch


def _on_demand_price(terms: dict) -> float | None:
    """Lowest positive on-demand unit price in USD; for tiered prices, the first paid tier."""
    best = None
    for term in terms.get("OnDemand", {}).values():
        dims = sorted(term.get("priceDimensions", {}).values(), key=lambda d: float(d.get("beginRange") or 0))
        for d in dims:
            usd = float(d.get("pricePerUnit", {}).get("USD") or 0)
            if usd > 0:
                best = usd if best is None else min(best, usd)
                break
    return best


def public_prices(session, wanted: dict, candidates: dict | None = None, cache_path: Path | None = None) -> dict:
    """{(service key, usage type): public on-demand USD per unit, or None}.

    For each usage type, tries its name and aliases (Spot as on-demand...) under the service's
    candidate codes, then under fallback codes (AWSDataTransfer, AmazonECS for Fargate). For a
    name sold under several products (operating systems, database engines, pre-installed
    software), the lowest price is kept: licenses carry no carbon.

    The cache holds Price List lookups, "code|name" -> price or null (asked, no price). Failed
    requests are not cached, so the next run retries them; lookups are saved as they go.
    """
    from botocore.exceptions import ClientError

    candidates = candidates or {}
    cache = {}
    if cache_path and cache_path.exists():
        raw = json.loads(cache_path.read_text())
        if raw.get("_version") == PRICE_CACHE_VERSION:
            cache = raw
        else:  # earlier versions could cache failed lookups as misses: keep only the prices found
            cache = {k: v for k, v in raw.items() if not k.startswith("_") and v is not None}
            log.info("Price cache from an earlier version: %d prices kept, misses looked up again", len(cache))
    cache["_version"] = PRICE_CACHE_VERSION
    pricing = _aws_client(session, "pricing")
    stats = {"calls": 0, "failed": 0}

    def save():
        if cache_path:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache, sort_keys=True))
            tmp.replace(cache_path)

    def query(code, names):
        todo = sorted(n for n in set(names) if f"{code}|{n}" not in cache)
        for batch in _value_batches(todo):
            found, token, ok = {}, None, True
            while True:
                kw = {"ServiceCode": code, "FormatVersion": "aws_v1", "MaxResults": 100,
                      "Filters": [{"Type": "ANY_OF", "Field": "usagetype", "Value": ",".join(batch)}]}
                if token:
                    kw["NextToken"] = token
                try:
                    resp = pricing.get_products(**kw)
                except ClientError as err:
                    e = err.response["Error"]
                    level = logging.INFO if e.get("Code") == "NotFoundException" else logging.WARNING
                    log.log(level, "Price List request failed for %s (%s: %s)", code, e.get("Code"), e.get("Message", ""))
                    ok = e.get("Code") == "NotFoundException"  # no such service code: a real miss
                    stats["failed"] += 0 if ok else 1
                    break
                stats["calls"] += 1
                for item in resp.get("PriceList", []):
                    doc = json.loads(item) if isinstance(item, str) else item
                    ut = doc.get("product", {}).get("attributes", {}).get("usagetype")
                    price = _on_demand_price(doc.get("terms", {}))
                    if ut and price:
                        found[ut] = min(found.get(ut, price), price)
                token = resp.get("NextToken")
                if not token:
                    break
            for n in batch:
                if n in found:
                    cache[f"{code}|{n}"] = found[n]
                elif ok:
                    cache[f"{code}|{n}"] = None
            if stats["calls"] % 50 == 0:
                save()

    items = [(key, ut) for key, uts in wanted.items() for ut in sorted(uts)]
    codes_for = {}
    for key, ut in items:
        codes = list(candidates.get(key) or [key])
        codes += [c for rx, c in PRICE_FALLBACK_CODES if rx.search(ut) and c not in codes]
        codes_for[(key, ut)] = codes

    def resolve(key, ut):
        """(price, done): done is False while some lookup is still unknown."""
        for code in codes_for[(key, ut)]:
            for n in _price_names(ut):
                v = cache.get(f"{code}|{n}", "?")
                if v == "?":
                    return None, False
                if v is not None:
                    return v, True
        return None, True

    rounds = max((len(c) for c in codes_for.values()), default=0)
    for r in range(rounds):  # the service's own code first; other codes only for what is still unpriced
        by_code = {}
        for (key, ut), codes in codes_for.items():
            if r < len(codes) and resolve(key, ut) == (None, False):
                tried_before = all(f"{c}|{n}" in cache for c in codes[:r] for n in _price_names(ut))
                if tried_before:
                    by_code.setdefault(codes[r], set()).update(_price_names(ut))
        for i, code in enumerate(sorted(by_code), 1):
            query(code, by_code[code])
            if i % 25 == 0:
                log.info("Price List: %d/%d services looked up (round %d)", i, len(by_code), r + 1)
                save()
    save()

    out, unknown = {}, 0
    for key, ut in items:
        price, done = resolve(key, ut)
        out[(key, ut)] = price
        unknown += 0 if done else 1
    log.info("Price List: %d requests, %d of %d usage types priced", stats["calls"],
             sum(v is not None for v in out.values()), len(out))
    if unknown:
        log.warning("%d usage types could not be looked up (%d failed requests); rerun pull to retry them",
                    unknown, stats["failed"])
    return out


GRID_FILE = Path(__file__).resolve().parent / "grid" / "grid_intensity.csv"
REFERENCE_INSTANCES = ("m5.large", "m6i.large", "m7i.large")


def reference_prices(session, cache_path: Path | None = None) -> pd.DataFrame:
    """Each Region's list-price level: the on-demand Linux price of a few general-purpose instances, relative to
    US East (N. Virginia), median over the instances the Region offers. A dollar buys fewer kWh where prices
    are higher, so a Region's carbon per dollar is its grid intensity divided by this index."""
    if cache_path and cache_path.exists():
        return pd.read_csv(cache_path)
    pr = _aws_client(session, "pricing")
    rows = []
    for itype in REFERENCE_INSTANCES:
        token = None
        while True:
            filters = [{"Type": "TERM_MATCH", "Field": f, "Value": v} for f, v in (
                ("instanceType", itype), ("operatingSystem", "Linux"), ("tenancy", "Shared"), ("preInstalledSw", "NA"),
                ("capacitystatus", "Used"), ("licenseModel", "No License required"))]
            kw = {"ServiceCode": "AmazonEC2", "FormatVersion": "aws_v1", "MaxResults": 100, "Filters": filters}
            if token:
                kw["NextToken"] = token
            resp = pr.get_products(**kw)
            for item in resp.get("PriceList", []):
                doc = json.loads(item) if isinstance(item, str) else item
                at = doc.get("product", {}).get("attributes", {})
                if at.get("locationType", "AWS Region") != "AWS Region" or not at.get("regionCode"):
                    continue
                usd = _on_demand_price(doc.get("terms", {}))
                if usd:
                    rows.append((at["regionCode"], itype, usd))
            token = resp.get("NextToken")
            if not token:
                break
    df = pd.DataFrame(rows, columns=["region", "instance", "usd_per_hour"]).groupby(["region", "instance"], as_index=False).min()
    base = df[df["region"] == "us-east-1"].set_index("instance")["usd_per_hour"]
    df["index"] = df["usd_per_hour"] / df["instance"].map(base)
    out = df.dropna().groupby("region")["index"].median().round(4).rename("price_index").reset_index()
    if cache_path:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        out.to_csv(cache_path, index=False)
    log.info("List-price level of %d Regions, relative to us-east-1", len(out))
    return out


def load_grid(data_dir: Path | None = None) -> dict:
    """Region -> (grid g CO2/kWh, list-price index; NaN where unknown), from grid/grid_intensity.csv and the
    pull's region_prices.csv."""
    if not GRID_FILE.exists():
        return {}
    g = pd.read_csv(GRID_FILE)
    idx = {}
    f = Path(data_dir) / "region_prices.csv" if data_dir else None
    if f is not None and f.exists():
        idx = dict(zip(pd.read_csv(f)["region"].astype(str), pd.read_csv(f)["price_index"].astype(float)))
    return {str(r): (float(e), float(idx.get(str(r), np.nan))) for r, e in zip(g["region"], g["g_co2_per_kwh"])}


# PublicOnDemandCost (Cost Explorer, since November 2026): AWS's public on-demand cost of the usage, with the same
# definition as CUR 2.0's cost analytics columns. It values usage the Price List lookup cannot price, and checks it.
PUBLIC_COST_METRIC = "PublicOnDemandCost"
CE_METRICS = ["UsageQuantity", "UnblendedCost", PUBLIC_COST_METRIC]
UNIT_COLS = ["month", "account_id", "usage_type", "quantity", "billed_usd", "public_usd"]
_CE_STATE = {"metrics": list(CE_METRICS)}  # without PUBLIC_COST_METRIC once Cost Explorer has refused it


class Checkpoint:
    """Progress of a Cost Explorer pull, saved after every request so a rerun resumes where it stopped.

    Lives in <out>/checkpoint: state.json for progress, one CSV per page of results. CloudShell keeps
    the home folder between sessions, so an interrupted pull loses at most one request.
    """

    def __init__(self, folder: Path, params: dict, fresh: bool = False):
        if fresh and folder.exists():
            shutil.rmtree(folder)
        folder.mkdir(parents=True, exist_ok=True)
        self.dir, self.path, self.lock = folder, folder / "state.json", threading.Lock()
        resumed = self.path.exists()
        self.state = json.loads(self.path.read_text()) if resumed else {"params": params}
        if self.state.get("params") != params:
            raise SystemExit(f"{folder} holds a pull for {self.state.get('params')}; add --fresh to start a new one")
        if resumed:
            done = sum(1 for k, v in self.state.items() if k.startswith("done:") and v)
            log.info("Resuming the Cost Explorer pull saved in %s (%d services already complete)", folder, done)
        else:
            self.put("params", params)  # record the window at once, so a different one is refused

    def get(self, key, default=None):
        with self.lock:
            return self.state.get(key, default)

    def put(self, key, value):
        with self.lock:
            self.state[key] = value
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state))
            tmp.replace(self.path)


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")[:60] + "-" + hashlib.sha1(name.encode()).hexdigest()[:8]


def _ce_page(ce, tp: dict, flt, token=None, second: str = "USAGE_TYPE"):
    """One page of GetCostAndUsage grouped by account and usage type (or `second`, saved in the same column).
    The public on-demand cost is NaN where Cost Explorer gives none (an older pull, a refused metric)."""
    from botocore.exceptions import ClientError

    kw = {"TimePeriod": tp, "Granularity": "MONTHLY", "Metrics": list(_CE_STATE["metrics"]), "Filter": flt,
          "GroupBy": [{"Type": "DIMENSION", "Key": "LINKED_ACCOUNT"}, {"Type": "DIMENSION", "Key": second}]}
    if token:
        kw["NextPageToken"] = token
    try:
        resp = ce.get_cost_and_usage(**kw)
    except ClientError as err:
        e = err.response["Error"]
        if e.get("Code") != "ValidationException" or PUBLIC_COST_METRIC not in kw["Metrics"] \
                or PUBLIC_COST_METRIC not in e.get("Message", ""):
            raise
        log.warning("Cost Explorer refused the %s metric (%s): usage the Price List cannot price keeps its billed "
                    "cost, and the repricing is not checked", PUBLIC_COST_METRIC, e.get("Message", ""))
        _CE_STATE["metrics"] = [x for x in _CE_STATE["metrics"] if x != PUBLIC_COST_METRIC]
        kw["Metrics"] = list(_CE_STATE["metrics"])
        resp = ce.get_cost_and_usage(**kw)

    def public(g):
        v = g["Metrics"].get(PUBLIC_COST_METRIC)
        return float(v["Amount"]) if v and v.get("Amount") not in (None, "") else float("nan")
    rows = [(str(t["TimePeriod"]["Start"])[:7], g["Keys"][0], g["Keys"][1],
             float(g["Metrics"]["UsageQuantity"]["Amount"]), float(g["Metrics"]["UnblendedCost"]["Amount"]), public(g))
            for t in resp.get("ResultsByTime", []) for g in t.get("Groups", [])]
    return rows, resp.get("NextPageToken")


def _pull_unit(ce, tp, flt, ck: Checkpoint, key: str, folder: Path, second: str = "USAGE_TYPE"):
    """All pages of one query into folder/p00000.csv, p00001.csv..., resuming from the saved page token."""
    from botocore.exceptions import ClientError

    st = ck.get(key) or {"pages": 0, "token": None, "done": False}
    if st["done"]:
        return
    if st["pages"] == 0 and folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True, exist_ok=True)
    pages, token, restarted = st["pages"], st["token"], False
    while True:
        try:
            rows, nxt = _ce_page(ce, tp, flt, token, second)
        except ClientError as err:
            if token and not restarted and err.response["Error"]["Code"] == "ValidationException":
                log.warning("The saved page token for %s is no longer valid; restarting that query", key)
                shutil.rmtree(folder)
                folder.mkdir(parents=True)
                pages, token, restarted = 0, None, True
                continue
            raise
        pd.DataFrame(rows, columns=UNIT_COLS).to_csv(folder / f"p{pages:05d}.csv.gz", index=False)
        pages, token = pages + 1, nxt
        ck.put(key, {"pages": pages, "token": token, "done": token is None})
        if token is None:
            return


TEXT_COLS = ["month", "account_id", "usage_type"]


def _page_files(folder: Path) -> list:
    """A query's saved pages in order, compressed (.csv.gz) or from an older version (.csv)."""
    pages = {}
    for f in folder.glob("p*.csv*"):
        if f.name.endswith(".csv.gz"):
            pages[f.name[:-7]] = f
        elif f.name.endswith(".csv"):
            pages.setdefault(f.name[:-4], f)
    return [pages[k] for k in sorted(pages)]


def compress_checkpoint(ck_dir: Path) -> None:
    """Gzip the pages an older version saved as plain CSV: about a tenth of the space (CloudShell has 1 GB)."""
    import gzip

    plain = sorted((ck_dir / "services").glob("*/*/p*.csv")) if (ck_dir / "services").exists() else []
    if not plain:
        return
    log.info("Compressing %d saved Cost Explorer pages to free space", len(plain))
    before = after = 0
    for i, f in enumerate(plain, 1):
        gz = f.with_name(f.name + ".gz")
        size = f.stat().st_size
        if not gz.exists():
            tmp = f.with_name(f.name + ".gz.tmp")
            with open(f, "rb") as src, gzip.open(tmp, "wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst)
            tmp.replace(gz)
        before, after = before + size, after + gz.stat().st_size
        f.unlink()
        if i % 2000 == 0:
            log.info("Compressed %d/%d pages", i, len(plain))
    log.info("Saved pages compressed: %.0f MB -> %.0f MB", before / 1e6, after / 1e6)


def _read_unit(folder: Path) -> pd.DataFrame:
    """A query's saved pages, text columns as categories: a fraction of the memory of Python strings. Pages saved
    before the public on-demand cost was pulled get it as NaN."""
    frames = [pd.read_csv(f, dtype={c: "category" for c in TEXT_COLS} | {"quantity": float, "billed_usd": float,
                                                                         "public_usd": float})
              for f in _page_files(folder)]
    frames = [f if "public_usd" in f else f.assign(public_usd=np.nan) for f in frames]
    if not frames:
        return pd.DataFrame({c: pd.Categorical([]) if c in TEXT_COLS else np.array([], float) for c in UNIT_COLS})
    return _concat_categorical(frames)


def _concat_categorical(frames: list) -> pd.DataFrame:
    """pd.concat that keeps categorical columns categorical (plain concat turns them back into objects)."""
    from pandas.api.types import union_categoricals

    cols = {}
    for c in frames[0].columns:
        if isinstance(frames[0][c].dtype, pd.CategoricalDtype):
            cols[c] = union_categoricals([f[c] for f in frames])
        else:
            cols[c] = np.concatenate([f[c].to_numpy() for f in frames])
    return pd.DataFrame(cols)


def _take(values, codes) -> pd.Categorical:
    """Per-row values from one value per category, given the rows' category codes."""
    return pd.Categorical(list(values)).take(np.asarray(codes))


def _unit_usage_types(folder: Path) -> set:
    """Usage types in a service's saved pages (the Region-split queries only repeat some of them)."""
    return {u for f in _page_files(folder / "all")
            for u in pd.read_csv(f, usecols=["usage_type"], dtype=str)["usage_type"].dropna()}


def _run_all(func, items, workers: int, label: str):
    items = list(items)
    if not items:
        return
    if workers <= 1:
        for i, x in enumerate(items, 1):
            func(x)
            if i % 10 == 0 or i == len(items):
                log.info("%s: %d/%d done", label, i, len(items))
        return
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(func, x) for x in items]
        try:
            for i, f in enumerate(as_completed(futures), 1):
                f.result()
                if i % 10 == 0 or i == len(items):
                    log.info("%s: %d/%d done", label, i, len(items))
        except BaseException:
            for f in futures:  # what has not started yet does not start: a resumed pull picks it up
                f.cancel()
            raise


# Usage valued at the Price List whatever AWS's own public cost of it, so that coefficients do not depend on a
# contributor's licenses, engines or subscriptions:
# - usage whose price can include a license (operating system, database engine, pre-installed software), at the
#   lowest price over those, since licenses carry no carbon;
# - ElastiCache and MemoryDB node hours, priced by engine on the same nodes (Valkey below Redis OSS and Memcached):
#   the engine premium is priced out the same way;
# - AWS WAF on resources protected by Shield Advanced (ShieldProtected- usage types): included in the subscription,
#   so billed $0 with no public price of its own, and valued at the standard WAF price of the same usage type
#   (PRICE_NAME_ALIASES): the inspection work is the same as on resources outside Shield.
# Other usage that shares a usage type across products priced differently (Application, Network and Gateway Load
# Balancers; EFS reads and writes; tiers) is valued at AWS's own public on-demand cost when the source gives it: the
# lowest price would undervalue it.
PRICE_LIST_USAGE = {"AmazonEC2": re.compile(r"(BoxUsage|SpotUsage|DedicatedUsage|UnusedBox|UnusedDed|HostUsage):"),
                    "AmazonRDS": re.compile(r"(InstanceUsage|Multi-AZUsage|Multi-AZClusterUsage|MirrorUsage)"),
                    "AmazonElastiCache": re.compile(r"NodeUsage:"),
                    "AmazonMemoryDB": re.compile(r"NodeUsage:"),
                    "awswaf": re.compile(r"ShieldProtected-")}
# Licenses billed as usage of their own (RDS for SQL Server's unbundled license fees, AmazonRDSOCPULicenseFees /
# SQLServerLicenseUsage): no carbon, so left out, as licenses included in instance hours are priced out.
LICENSE_ONLY_RE = re.compile(r"license_?(usage|fees?)", re.IGNORECASE)

# AWS WAF on its requests (pull --waf requests). At list price, WAF is mostly web ACL and rule fees by the hour, a
# count of configuration rather than of the inspection work, and AWS removes those fees on February 1, 2027. On
# requests, every request counts at $0.60 per million, its price before and after that date, and premium requests
# (Bot Control, Fraud Control) $5 per million more, AWS's rate from that date; web ACLs, rules, rule groups, capacity
# and body-inspection surcharges, CAPTCHA, Challenge, subscriptions and, from 2027, protected-resource hours are left
# out. Each request is metered once, under the tier of its web ACL's capacity (Tier0, Tier1, or Tier2 and up above
# 1,500 WCU), plain or, since 2026 for Shield-protected resources, Capped: every tier counts at the base rate, the
# capacity surcharge being left out. The feature is named awswaf:requests, so it pools only with files valued the
# same way.
WAF_SERVICE, WAF_REQUESTS_FEATURE, WAF_BASES = "awswaf", "awswaf:requests", ("list", "requests")
WAF_REQUEST_USD, WAF_PREMIUM_USD = 0.60e-6, 5.00e-6
WAF_BASE_REQUEST_RE = re.compile(r"(?:^|-)(?:Capped-)?Request(?:V2-Tier\d+(?:-\d+WCU)?)?$")
WAF_PREMIUM_REQUEST_RE = re.compile(r"AMR-(?:BotControl|FraudControl|ATP|ACFP)[A-Za-z-]*-Request$")


def waf_request_price(usage_type) -> float:
    """USD per request of a WAF usage type on the request basis; 0 for what that basis leaves out."""
    u = str(usage_type)
    if "AMR-" in u:
        return WAF_PREMIUM_USD if WAF_PREMIUM_REQUEST_RE.search(u) else 0.0
    return WAF_REQUEST_USD if WAF_BASE_REQUEST_RE.search(u) else 0.0


SPEND_COLUMNS = ["month", "account_id", "region", "service", "component", "family", "bucket", "spend_usd", "price_basis",
                 "billed_without_list_usd", "normalized_hours", "normalized_hours_usd"]
SPEND_SUMS = ["spend_usd", "billed_without_list_usd", "normalized_hours", "normalized_hours_usd"]


def _valuation_info(**values) -> dict:
    """value_usage's figures for the pull's log: spend at list price and in all, billed cost, how much took AWS's
    public cost (where the Price List has no price, and instead of it), and the parts ValuationReport gathers."""
    return {"total": 0.0, "listed": 0.0, "billed": 0.0, "unpriced_at_public": 0.0, "priced_at_public": 0.0,
            "gaps": None, "compare": None, "coverage": None, "license_only": None, "waf": None} | values


def _waf_on_requests(part: pd.DataFrame, prices: dict) -> tuple:
    """WAF usage rows valued on their requests (see WAF_REQUEST_USD), as the feature awswaf:requests."""
    uts, codes = part["usage_type"].cat.categories, part["usage_type"].cat.codes.to_numpy()
    rate = np.array([waf_request_price(u) for u in uts], float)
    listed = np.array([prices.get((WAF_SERVICE, u)) or np.nan for u in uts], float)[codes] * part["quantity"].to_numpy(float)
    keep = rate[codes] > 0
    premium = np.array([rate_u == WAF_PREMIUM_USD for rate_u in rate], bool)[codes]
    qty = part["quantity"].to_numpy(float)
    waf = {"months": set(part["month"].astype(str)), "requests": float(qty[keep & ~premium].sum()),
           "premium": float(qty[keep & premium].sum()), "list_total": float(np.nansum(listed)),
           "list_left_out": float(np.nansum(listed[~keep]))}
    kept = part[keep].reset_index(drop=True)
    if kept.empty:
        return pd.DataFrame(columns=SPEND_COLUMNS), _valuation_info(waf=waf)
    kept["usage_type"] = kept["usage_type"].cat.remove_unused_categories()
    agg, info = value_usage(kept, WAF_SERVICE, {(WAF_SERVICE, u): waf_request_price(u)
                                                for u in kept["usage_type"].cat.categories})
    agg["service"] = WAF_REQUESTS_FEATURE
    info["waf"] = waf
    return agg, info


def value_usage(part: pd.DataFrame, svc: str, prices: dict, list_usd=None, waf_basis: str = "list") -> tuple:
    """One service's usage rows -> its spend.csv rows, and figures for the pull's log. Shared by the Cost Explorer
    and FOCUS sources, so both value usage alike.

    part: month, account_id, region, usage_type (categorical), quantity, billed_usd. list_usd, where given and not
    NaN, is AWS's own public on-demand cost of the row (Cost Explorer's PublicOnDemandCost, FOCUS ListCost).
    - Usage that can carry a license, an engine premium or a subscription (PRICE_LIST_USAGE: EC2 and RDS instance
      hours, ElastiCache and MemoryDB node hours, Shield-protected WAF) is valued at the Price List's lowest public
      price of its usage type over operating systems and engines (prices[(svc, usage type)]);
    - other usage at AWS's public on-demand cost when it is positive, since the lowest price over products sharing a
      usage type (load balancer kinds, EFS reads and writes) would undervalue it, else at the Price List price;
    - usage the Price List cannot price at AWS's public on-demand cost, else at its billed cost;
    - licenses billed as usage of their own (LICENSE_ONLY_RE on the service or usage type) are left out, listed in
      info["license_only"];
    - with waf_basis "requests", AWS WAF is valued on its requests instead (WAF_REQUEST_USD), as awswaf:requests.
    Instance usage of EC2 is also counted in normalized instance-hours. Rows are summed by month, account, Region,
    component and family. info["compare"] holds, per usage type, the Price List valuation next to AWS's public cost
    for the same rows, and which of the two the rows were valued at.
    """
    if svc == WAF_SERVICE and waf_basis == "requests":
        return _waf_on_requests(part, prices)
    uts, codes = part["usage_type"].cat.categories, part["usage_type"].cat.codes.to_numpy()
    only = (np.ones(len(part), bool) if LICENSE_ONLY_RE.search(svc) else
            np.array([bool(LICENSE_ONLY_RE.search(str(u))) for u in uts], bool)[codes] if len(uts) else
            np.zeros(len(part), bool))
    license_only = None
    if only.any():
        license_only = part[only].groupby("usage_type", as_index=False, observed=True)["billed_usd"].sum().assign(
            service=svc)
        part = part[~only].reset_index(drop=True)
        codes = codes[~only]
        list_usd = None if list_usd is None else np.asarray(list_usd, float)[~only]
        if part.empty:
            return pd.DataFrame(columns=SPEND_COLUMNS), _valuation_info(license_only=license_only)
    unit = np.array([np.nan if prices.get((svc, u)) is None else prices[(svc, u)] for u in uts], float)[codes]
    qty, billed = part["quantity"].to_numpy(float), part["billed_usd"].to_numpy(float)
    priced = ~np.isnan(unit) & (qty > 0)
    rx = PRICE_LIST_USAGE.get(svc)
    at_price_list = (np.array([bool(rx.search(str(u))) for u in uts], bool)[codes] if rx is not None and len(uts)
                     else np.zeros(len(part), bool))  # whatever AWS's own cost of it (PRICE_LIST_USAGE)
    by_list = qty * np.nan_to_num(unit)
    spend = np.where(priced, by_list, billed)
    listed = priced.copy()
    public = np.zeros(len(part), bool)
    own_unit = {}
    if list_usd is not None:
        lst = np.asarray(list_usd, float)
        public = (~priced & ~np.isnan(lst)) | (priced & ~at_price_list & ~np.isnan(lst) & (lst > 0))
        spend, listed = np.where(public, lst, spend), priced | public
        ok = public & (qty > 0)  # the usage type's own list price per unit, for bare-metal sizes below
        if ok.any():
            per = pd.DataFrame({"c": codes[ok], "u": lst[ok], "q": qty[ok]}).groupby("c")[["u", "q"]].sum()
            own_unit = {uts[c]: r.u / r.q for c, r in per.iterrows() if r.q > 0}
    part = part.assign(spend_usd=spend, price_basis=pd.Categorical(np.where(listed, "list", "billed")),
                       billed_without_list_usd=np.where(listed, 0.0, billed))
    hours = np.zeros(len(part))
    if svc == "AmazonEC2":  # instance usage also in normalized instance-hours, and the list price of those
        fac = normalized_hour_factors(list(uts), lambda u: prices.get((svc, u)) or own_unit.get(u))[codes]
        hours = np.where(listed & (qty > 0) & ~np.isnan(fac), qty * np.nan_to_num(fac), 0.0)
    part["normalized_hours"] = hours
    part["normalized_hours_usd"] = np.where(hours > 0, part["spend_usd"].to_numpy(), 0.0)
    info = _valuation_info(total=float(np.clip(spend, 0, None).sum()), listed=float(spend[listed].sum()),
                           billed=float(np.clip(billed, 0, None).sum()),
                           unpriced_at_public=float(spend[public & ~priced].sum()),
                           priced_at_public=float(spend[public & priced].sum()), license_only=license_only)
    if list_usd is not None:
        both = priced & ~np.isnan(lst) & (lst > 0)
        if both.any():
            info["compare"] = pd.DataFrame({
                "usage_type": np.asarray(uts)[codes[both]], "price_list_usd": by_list[both], "aws_public_usd": lst[both],
                "valued_at": np.where(public[both], "aws_public", "price_list")}).groupby(
                ["usage_type", "valued_at"], as_index=False).sum().assign(service=svc)
        free = priced & ~at_price_list & (by_list > 0)  # where AWS's cost should replace the Price List price
        if free.any():
            info["coverage"] = pd.DataFrame({
                "month": part["month"].astype(str).to_numpy()[free], "free_usd": by_list[free],
                "covered_usd": np.where(public[free], by_list[free], 0.0)}).groupby(
                "month", as_index=False).sum().assign(service=svc)
    if (~listed).any():
        info["gaps"] = part[~listed].groupby("usage_type", as_index=False, observed=True)[
            ["billed_usd", "quantity"]].sum().assign(service=svc)
    part["component"] = _take([component_of(svc, u) if u else "" for u in uts], codes)
    part["family"] = _take([instance_family(u) if svc == "AmazonEC2" else "" for u in uts], codes)
    rc = part["region"].cat if isinstance(part["region"].dtype, pd.CategoricalDtype) else part["region"].astype("category").cat
    part["region"] = _take([norm_region(r) for r in rc.categories], rc.codes.to_numpy())
    agg = part.groupby(["month", "account_id", "region", "component", "family", "price_basis"], as_index=False,
                       observed=True)[SPEND_SUMS].sum()
    agg["account_id"] = agg["account_id"].astype(str).str.zfill(12)
    agg["service"], agg["bucket"] = svc, bucket_of(svc)
    return agg[SPEND_COLUMNS], info


PRICING_CHECK_FILE = "pricing_check.csv"


def pricing_check(parts: list, path: Path | None, reference: str) -> pd.DataFrame | None:
    """The Price List valuation against AWS's own public on-demand cost, usage type by usage type, logged and
    written to path. Below 100%: licenses priced out, Spot at on-demand Linux; above: a tier or a match to check."""
    if not parts:
        log.info("No %s to check the Price List valuation against (a pull from before AWS added it)", reference)
        return None
    cmp = pd.concat(parts, ignore_index=True).groupby(["service", "usage_type", "valued_at"], as_index=False)[
        ["price_list_usd", "aws_public_usd"]].sum()
    cmp["ratio"] = (cmp["price_list_usd"] / cmp["aws_public_usd"].where(cmp["aws_public_usd"] > 0)).round(4)
    cmp["gap_usd"] = cmp["price_list_usd"] - cmp["aws_public_usd"]
    cmp = cmp.sort_values("gap_usd", key=abs, ascending=False)
    for kind, what in (("price_list", "usage valued at the Price List on purpose (the gap: licenses, engine "
                                      "premiums and Spot priced out, Shield-protected WAF priced in)"),
                       ("aws_public", "other usage, valued at AWS's cost (the gap: what the Price List would have "
                                      "missed)")):
        sel = cmp[cmp["valued_at"] == kind]
        ours, theirs = sel["price_list_usd"].sum(), sel["aws_public_usd"].sum()
        if theirs > 0:
            top = sel.head(6)
            log.info("Price List against %s, %s: %.1f%%; largest gaps: %s", reference, what, 100 * ours / theirs,
                     ", ".join(f"{a}/{b} {r:.0%}" for a, b, r in zip(top["service"], top["usage_type"],
                                                                     top["ratio"].fillna(0))))
    if path:
        cmp.to_csv(path, index=False)
        log.info("Price List valuation and %s, usage type by usage type: %s", reference, path)
    return cmp


def marketplace_rows(month, account_id, region, spend_usd) -> pd.DataFrame:
    """Bedrock models billed through AWS Marketplace, as spend.csv rows of BedrockMarketplace at their billed price."""
    agg = pd.DataFrame({"month": month, "account_id": account_id, "region": pd.Series(region, dtype=object).map(norm_region),
                        "spend_usd": spend_usd})
    agg = agg.groupby(["month", "account_id", "region"], as_index=False, observed=True)["spend_usd"].sum()
    agg["account_id"] = agg["account_id"].astype(str).str.zfill(12)
    agg["service"], agg["component"], agg["family"], agg["bucket"] = MARKETPLACE_FEATURE, "", "", "Other"
    agg["price_basis"], agg["billed_without_list_usd"] = "marketplace", 0.0
    agg["normalized_hours"], agg["normalized_hours_usd"] = 0.0, 0.0
    return agg[SPEND_COLUMNS]


class ValuationReport:
    """value_usage's figures, service by service, summed for the pull's log, so that the Cost Explorer and FOCUS
    sources report alike. `public` names the source of AWS's public cost ("Cost Explorer's public on-demand cost",
    "FOCUS ListCost")."""

    def __init__(self, public: str):
        self.public = public
        self.total = self.listed = self.billed = self.unpriced_at_public = 0.0
        self.parts = {k: [] for k in ("gaps", "compare", "coverage", "license_only", "waf")}
        self.mixes, self.hours, self.other_spend = {}, {}, {}

    def add(self, info: dict, agg: pd.DataFrame | None = None) -> None:
        for k in ("total", "listed", "billed", "unpriced_at_public"):
            setattr(self, k, getattr(self, k) + info[k])
        for k, found in self.parts.items():
            if info.get(k) is not None:
                found.append(info[k])
        if agg is not None and len(agg):
            self.add_spend(agg)

    def add_spend(self, agg: pd.DataFrame, billed: bool = False) -> None:
        """spend.csv rows: the component mix of EC2 and S3, EC2's hours, the Other services' spend; billed, for rows
        valued outside value_usage (Marketplace), which count as listed and billed too."""
        if billed:
            usd = float(agg["spend_usd"].clip(lower=0).sum())
            self.total, self.listed, self.billed = self.total + usd, self.listed + usd, self.billed + usd
        for svc, g in agg.groupby("service", observed=True):
            svc = str(svc)
            if svc in SERVICE_COMPONENTS:
                for c, v in g.groupby("component", observed=True)["spend_usd"].sum().items():
                    self.mixes.setdefault(svc, {})[str(c)] = self.mixes.get(svc, {}).get(str(c), 0.0) + float(v)
                sums = g.groupby("component", observed=True)[["normalized_hours", "normalized_hours_usd"]].sum()
                for c, (h, v) in sums.iterrows():
                    if h > 0:
                        acc = self.hours.setdefault(str(c), [0.0, 0.0])
                        acc[0], acc[1] = acc[0] + float(h), acc[1] + float(v)
            elif bucket_of(svc) == "Other":
                self.other_spend[svc] = self.other_spend.get(svc, 0.0) + float(g["spend_usd"].sum())

    def log(self, unpriced_path: Path | None = None, check_public: bool = True) -> None:
        share = self.listed / self.total if self.total > 0 else 0.0
        log.info("Spend at public list price: %.1f%%", 100 * share)
        if share < LIST_SHARE_MIN:
            log.warning("Under %.0f%% of spend has a public price; the model will not be exportable", 100 * LIST_SHARE_MIN)
        if self.unpriced_at_public > 0:
            log.info("Usage the Price List cannot price, at %s instead of billed: $%s", self.public,
                     f"{self.unpriced_at_public:,.0f}")
        license_only_log(self.parts["license_only"])
        waf_log(self.parts["waf"])
        if check_public:
            public_coverage(self.parts["coverage"], self.public)
            pricing_check(self.parts["compare"], unpriced_path.with_name(PRICING_CHECK_FILE) if unpriced_path else None,
                          self.public)
        if self.parts["gaps"]:
            gaps = pd.concat([g.astype({"usage_type": str}) for g in self.parts["gaps"]], ignore_index=True).groupby(
                ["service", "usage_type"], as_index=False)[["billed_usd", "quantity"]].sum().sort_values(
                "billed_usd", ascending=False)
            top = gaps.head(10)
            log.info("Largest usage without a public price: %s", ", ".join(
                f"{a}/{b or '?'} ${v:,.0f}" for a, b, v in zip(top["service"], top["usage_type"], top["billed_usd"])))
            if unpriced_path:
                gaps["share_of_billed"] = (gaps["billed_usd"] / self.billed).round(6) if self.billed > 0 else 0.0
                gaps.to_csv(unpriced_path, index=False)
                log.info("All %d usage types without a public price, %s billed: %s",
                         len(gaps), f"${gaps['billed_usd'].sum():,.0f}", unpriced_path)
        for svc, mix in self.mixes.items():
            t = sum(mix.values())
            if t > 0:
                log.info("%s by component: %s", svc, ", ".join(f"{c} {100 * v / t:.0f}%" for c, v in
                                                              sorted(mix.items(), key=lambda kv: -kv[1])))
        if self.hours:
            inst = sum(v for c, v in self.mixes.get("AmazonEC2", {}).items() if is_instance_component(c))
            log.info("EC2 instances in normalized hours: %.0f%% of their spend; list $ per normalized hour: %s",
                     100 * sum(v for _, v in self.hours.values()) / max(inst, 1e-12),
                     ", ".join(f"{c} {v / h:.4f}" for c, (h, v) in sorted(self.hours.items(), key=lambda kv: -kv[1][1])))
        log.info("Largest Other services: %s", ", ".join(sorted(self.other_spend, key=lambda k: -self.other_spend[k])[:15]))


def license_only_log(parts: list) -> None:
    if parts:
        lic = pd.concat([p.astype({"usage_type": str}) for p in parts], ignore_index=True)
        lic = lic.groupby(["service", "usage_type"], as_index=False)["billed_usd"].sum().sort_values(
            "billed_usd", ascending=False)
        log.info("Left out, licenses billed as usage of their own: %s", ", ".join(
            f"{a}/{b}" for a, b in zip(lic["service"].head(8), lic["usage_type"].head(8))))


def waf_log(parts: list) -> None:
    if parts:
        months = len(set().union(*(w["months"] for w in parts))) or 1
        req, prem = sum(w["requests"] for w in parts), sum(w["premium"] for w in parts)
        total, out = sum(w["list_total"] for w in parts), sum(w["list_left_out"] for w in parts)
        log.info("AWS WAF on its requests, as %s: %.2f billion requests and %.2f billion premium requests a month, at "
                 "$%.2f and $%.2f more per million; left out, %.1f%% of its Price List value (web ACLs, rules, "
                 "capacity surcharges, subscriptions)", WAF_REQUESTS_FEATURE, req / months / 1e9, prem / months / 1e9,
                 WAF_REQUEST_USD * 1e6, WAF_PREMIUM_USD * 1e6, 100 * out / total if total > 0 else 0.0)


PUBLIC_COVERAGE_DROP = 0.10  # a month this far below the median coverage is reported


def public_coverage(parts: list, reference: str) -> pd.Series | None:
    """How much of the usage to value at AWS's public cost (all but PRICE_LIST_USAGE) found it, rather than keeping
    the Price List's lowest price, by its Price List value, overall and month by month. A month or a service where
    AWS's cost is missing keeps the old valuation, which the fit would read as a change of intensity: both are
    reported."""
    if not parts:
        return None
    cov = pd.concat(parts, ignore_index=True)
    if cov["covered_usd"].sum() <= 0:
        return None  # a pull from before AWS added it, already reported
    by_month = cov.groupby("month")[["free_usd", "covered_usd"]].sum()
    share = (by_month["covered_usd"] / by_month["free_usd"]).sort_index()
    log.info("Usage to value at %s (all but licensed hours and Shield-protected WAF): %.1f%% of it found, at Price "
             "List value, by month from %.0f%% to %.0f%%",
             reference, 100 * cov["covered_usd"].sum() / cov["free_usd"].sum(), 100 * share.min(), 100 * share.max())
    low = share[share < share.median() - PUBLIC_COVERAGE_DROP]
    if len(low):
        log.warning("%s is missing for much of the usage to value at it in %s: those months keep the Price List's "
                    "lowest price, so their valuation differs from the others'. Leave them out of the window, or "
                    "re-pull them with --fresh", reference, ", ".join(f"{m} ({v:.0%})" for m, v in low.items()))
    by_svc = cov.groupby("service")[["free_usd", "covered_usd"]].sum()
    gaps = by_svc[(by_svc["covered_usd"] < 0.5 * by_svc["free_usd"]) & (by_svc["free_usd"] > 0.01 * by_svc["free_usd"].sum())]
    if len(gaps):
        log.warning("%s is missing for most of the usage to value at it in %s, valued at the Price List's lowest price "
                    "instead", reference, ", ".join(f"{k} ({r.covered_usd / r.free_usd:.0%})"
                                                     for k, r in gaps.sort_values("free_usd", ascending=False).iterrows()))
    return share


def pull_spend_ce(session, start: str, end: str, cache_path: Path | None = None,
                  checkpoint_dir: Path | None = None, workers: int = 4, fresh: bool = False,
                  unpriced_path: Path | None = None, spend_path: Path | None = None,
                  marketplace: bool = True, waf_basis: str = "list") -> pd.DataFrame | None:
    """Usage quantities from Cost Explorer, valued at public on-demand prices.

    Covers on-demand, Savings Plan and Reserved Instance covered usage alike, so discounts and
    commitments neither distort the coefficients nor leak through them. Services are keyed by
    their Price List service code (AmazonEC2, AmazonRDS...), the same product codes FOCUS and the
    carbon data use. Usage with no public price keeps its billed cost and is reported; a model
    is exportable when at least 95% of its spend is at list price.

    Every Cost Explorer request is checkpointed in checkpoint_dir; rerunning the same pull resumes.
    """
    from botocore.exceptions import ClientError

    ck = Checkpoint(checkpoint_dir or Path(tempfile.mkdtemp()), {"start": start, "end": end}, fresh)
    compress_checkpoint(ck.dir)
    _CE_STATE["metrics"] = list(CE_METRICS)
    ce = _aws_client(session, "ce")
    s, e = _month_bounds(start, end)
    tp = {"Start": f"{s:%Y-%m-%d}", "End": f"{e:%Y-%m-%d}"}

    disc = ck.get("discovery")
    if disc is None:
        record_types = [v for v in _ce_dimension_values(ce, "RECORD_TYPE", tp) if _norm_label(v) in CE_RECORD_TYPES]
        if not record_types:
            raise SystemExit("Cost Explorer shows no usage record type for this period.")
        billing = True
        try:
            services = _ce_dimension_values(ce, "SERVICE", tp, _and(_dim("RECORD_TYPE", record_types),
                                                                     _dim("BILLING_ENTITY", ["AWS"])))
        except ClientError as err:
            if err.response["Error"]["Code"] != "ValidationException":
                raise
            log.warning("BILLING_ENTITY filter refused (%s); check the largest Other services for Marketplace products",
                        err.response["Error"].get("Message", ""))
            billing = False
            services = _ce_dimension_values(ce, "SERVICE", tp, _dim("RECORD_TYPE", record_types))
        disc = {"record_types": record_types, "billing": billing,
                "services": sorted(services)}
        ck.put("discovery", disc)
    log.info("Usage record types: %s", ", ".join(disc["record_types"]))
    base = _and(_dim("RECORD_TYPE", disc["record_types"]), _dim("BILLING_ENTITY", ["AWS"]) if disc["billing"] else None)
    services = [x for x in disc["services"] if not NO_CARBON_SERVICE_RE.search(x)]  # also on a resumed pull
    skipped = sorted(set(disc["services"]) - set(services))
    if skipped:
        log.info("Left out, no infrastructure of their own: %s", ", ".join(skipped))

    names = price_list_service_codes(session, cache_path.with_name("service_codes_v2.json") if cache_path else None)
    code_of, candidates = {}, {}
    for x in services:
        key, cands = service_candidates(x, names)
        code_of[x] = key
        if key:
            merged = candidates.setdefault(key, [])
            merged += [c for c in cands if c not in merged]
    unmapped = [x for x in services if not code_of[x]]
    if unmapped:
        log.warning("No Price List code for %d services; their billed cost is kept: %s", len(unmapped), ", ".join(unmapped))

    # Usage types are Region-specific (EUW3-BoxUsage...); learn which Region each belongs to
    regions = ck.get("regions")
    if regions is None:
        regions = _ce_dimension_values(ce, "REGION", tp, base)
        ck.put("regions", regions)
    ut_dir = ck.dir / "usage_types"
    ut_dir.mkdir(exist_ok=True)

    def region_usage_types(r):
        f = ut_dir / f"{r or 'none'}.json"
        if not f.exists():
            uts = _ce_dimension_values(ce, "USAGE_TYPE", tp, _and(base, _dim("REGION", [r])))
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(uts))
            tmp.replace(f)

    _run_all(region_usage_types, regions, workers, "Regions scanned")
    seen = {}
    for r in regions:
        for ut in json.loads((ut_dir / f"{r or 'none'}.json").read_text()):
            seen.setdefault(ut, set()).add(r)
    ambiguous = {ut for ut, rs in seen.items() if len(rs) > 1}
    log.info("Cost Explorer: %d services, %d Regions, %d usage types (%d in several Regions)",
             len(services), len(regions), len(seen), len(ambiguous))

    def pull_service(name):
        if ck.get(f"done:{name}"):
            return
        folder = ck.dir / "services" / _slug(name)
        _pull_unit(ce, tp, _and(base, _dim("SERVICE", [name])), ck, f"svc:{name}", folder / "all")
        multi = sorted(set(_read_unit(folder / "all")["usage_type"]) & ambiguous)
        for r in sorted(set().union(*(seen[u] for u in multi))) if multi else []:
            uts = [u for u in multi if r in seen[u]]
            flt = _and(base, _dim("SERVICE", [name]), _dim("REGION", [r]), _dim("USAGE_TYPE", uts))
            _pull_unit(ce, tp, flt, ck, f"svc:{name}@{r}", folder / f"region-{r}")
        ck.put(f"done:{name}", True)

    _run_all(pull_service, services, workers, "Cost Explorer services")

    market = []
    if marketplace and disc["billing"]:
        market = ck.get("discovery_marketplace")
        if market is None:
            try:
                found = _ce_dimension_values(ce, "SERVICE", tp, _and(_dim("RECORD_TYPE", disc["record_types"]),
                                                                     _dim("BILLING_ENTITY", ["AWS Marketplace"])))
            except ClientError as err:
                if err.response["Error"]["Code"] != "ValidationException":
                    raise
                found = []
            market = sorted(x for x in found if MARKETPLACE_RE.search(x))
            ck.put("discovery_marketplace", market)
        mp_base = _and(_dim("RECORD_TYPE", disc["record_types"]), _dim("BILLING_ENTITY", ["AWS Marketplace"]))
        for name in market:  # by account and Region: billed at the published price, no usage type needed
            _pull_unit(ce, tp, _and(mp_base, _dim("SERVICE", [name])), ck, f"mp:{name}",
                       ck.dir / "marketplace" / _slug(name) / "all", second="REGION")
        if market:
            log.info("AWS Marketplace models run by Bedrock: %s", ", ".join(market))

    # The usage-type table can outgrow CloudShell's memory, so it is never held whole: one service at a time,
    # text as categories, first to list the usage types to price, then to value them and sum the usage types
    # away. With spend_path, each service's rows go straight to that file.
    def service_rows(name):
        folder = ck.dir / "services" / _slug(name)
        main = _read_unit(folder / "all")
        main = main[~main["usage_type"].isin(ambiguous)]
        cats = main["usage_type"].cat.categories
        main = main.assign(region=_take([min(seen[u]) if u in seen else "global" for u in cats],
                                        main["usage_type"].cat.codes))
        subs = [main]
        for sub in sorted(folder.glob("region-*")):
            d = _read_unit(sub)
            subs.append(d.assign(region=pd.Categorical([sub.name[len("region-"):]] * len(d))))
        return _concat_categorical(subs) if len(subs) > 1 else main.reset_index(drop=True)

    wanted = {}
    for name in services:
        if code_of[name] in candidates:
            wanted.setdefault(code_of[name], set()).update(_unit_usage_types(ck.dir / "services" / _slug(name)))
    prices = public_prices(session, wanted, candidates, cache_path)

    sums, out_cols = SPEND_SUMS, SPEND_COLUMNS
    tmp_path = spend_path.with_name(spend_path.name + ".part") if spend_path else None
    gz = "gzip" if spend_path and spend_path.name.endswith(".gz") else None
    if tmp_path:
        remove_data_file(spend_path.parent, "spend.csv")  # rebuilt below; frees its space first
        for stale in (spend_path.parent / "spend.tmp", spend_path.parent / "spend.csv.part"):  # interrupted runs
            if stale.exists():
                stale.unlink()
        pd.DataFrame(columns=out_cols).to_csv(tmp_path, index=False, compression=gz)
    outs, report = [], ValuationReport("Cost Explorer's public on-demand cost")

    def write(agg):
        if tmp_path:
            agg[out_cols].to_csv(tmp_path, mode="a", header=False, index=False, compression=gz)
        else:
            outs.append(agg[out_cols])
    for name in services:
        part = service_rows(name)
        if part.empty:
            continue
        pub = part["public_usd"].to_numpy(float)
        agg, info = value_usage(part, code_of[name] or name, prices, np.where(pub > 0, pub, np.nan), waf_basis)
        del part
        report.add(info, agg)
        if len(agg):
            write(agg)
    market_usd = 0.0
    for name in market:
        part = _read_unit(ck.dir / "marketplace" / _slug(name) / "all")
        if part.empty:
            continue
        rc = part["usage_type"].cat  # the Region, for these queries
        agg = marketplace_rows(part["month"].to_numpy(), part["account_id"].to_numpy(),
                               _take(list(rc.categories), rc.codes.to_numpy()), part["billed_usd"].to_numpy(float))
        market_usd += float(agg["spend_usd"].clip(lower=0).sum())
        report.add_spend(agg, billed=True)
        write(agg)
    if market:
        log.info("AWS Marketplace models on Bedrock: $%s at their billed per-token price, as %s",
                 f"{market_usd:,.0f}", MARKETPLACE_FEATURE)
    report.log(unpriced_path)
    if tmp_path:
        tmp_path.replace(spend_path)  # only a complete file replaces the previous one
        return None
    keys = ["month", "account_id", "region", "service", "component", "family", "bucket", "price_basis"]
    out = pd.concat(outs, ignore_index=True) if outs else pd.DataFrame(columns=out_cols)
    out = out.astype({c: str for c in keys}).groupby(keys, as_index=False)[sums].sum()
    return out[out_cols]


# ---------------------------------------------------------------------------
# Check: the saved pull against Cost Explorer's own totals
# ---------------------------------------------------------------------------

def _ce_totals(ce, tp: dict, flt, key: str) -> pd.DataFrame:
    """Monthly UnblendedCost grouped by one dimension."""
    rows, token = [], None
    while True:
        kw = {"TimePeriod": tp, "Granularity": "MONTHLY", "Metrics": ["UnblendedCost"],
              "GroupBy": [{"Type": "DIMENSION", "Key": key}]}
        if flt:
            kw["Filter"] = flt
        if token:
            kw["NextPageToken"] = token
        resp = ce.get_cost_and_usage(**kw)
        rows += [(str(t["TimePeriod"]["Start"])[:7], g["Keys"][0], float(g["Metrics"]["UnblendedCost"]["Amount"]))
                 for t in resp.get("ResultsByTime", []) for g in t.get("Groups", [])]
        token = resp.get("NextPageToken")
        if not token:
            return pd.DataFrame(rows, columns=["month", key.lower(), "usd"])


def _focus_against_ce(totals: pd.DataFrame, aws: pd.DataFrame, names: dict | None, say, k) -> None:
    """Section 1 of check for a FOCUS pull: its AWS-billed cost against Cost Explorer's, by month and service."""
    mine = totals[(totals["marketplace"] == 0) & ~totals["service"].str.contains(NO_CARBON_SERVICE_RE)]
    by_month = pd.DataFrame({"cost_explorer": aws.groupby("month")["usd"].sum(),
                             "focus": mine.groupby("month")["billed_usd"].sum()}).fillna(0.0)
    say("1. Usage billed by AWS, Cost Explorer against the FOCUS pull (BilledCost; support plans left out)")
    say(f"   {'month':<9}{'Cost Explorer':>16}{'FOCUS':>16}{'difference':>13}{'':>8}")
    for mth, r in by_month.iterrows():
        rel = (r["focus"] - r["cost_explorer"]) / r["cost_explorer"] if r["cost_explorer"] else float("nan")
        say(f"   {mth:<9}{k(r['cost_explorer']):>16}{k(r['focus']):>16}{k(r['focus'] - r['cost_explorer']):>13}{rel:>8.1%}")
    ce_total, fo_total = by_month["cost_explorer"].sum(), by_month["focus"].sum()
    say(f"   {'total':<9}{k(ce_total):>16}{k(fo_total):>16}{k(fo_total - ce_total):>13}"
        + (f"{(fo_total - ce_total) / ce_total:>8.1%}" if ce_total else ""))
    if names is None:
        return
    code = {n: (service_candidates(n, names)[0] or n) for n in aws["service"].unique()}
    ce_by = aws.assign(service=aws["service"].map(code)).groupby("service")["usd"].sum()
    fo_by = mine.groupby("service")["billed_usd"].sum()
    both = sorted(set(ce_by.index) | set(fo_by.index))
    diff = fo_by.reindex(both).fillna(0) - ce_by.reindex(both).fillna(0)
    off = diff[diff.abs() > max(1.0, 0.001 * ce_total)].sort_values(key=abs, ascending=False)
    say("   Service codes that differ by more than 0.1% of the total (FOCUS minus Cost Explorer): "
        + (", ".join(f"{n} {k(v)}" for n, v in off.head(12).items()) or "none"))


def check_pull(session, data_dir: Path, accounts=(), service_codes_cache: Path | None = None) -> str:
    """Compare the saved pull with Cost Explorer's totals (a Cost Explorer pull's pages, or a FOCUS pull's billed
    cost), list usage billed by other entities (AWS Marketplace) and, for chosen accounts, their carbon next to
    everything they are billed for."""
    ck_dir = data_dir / "checkpoint"
    focus = not (ck_dir / "state.json").exists() and (data_dir / FOCUS_TOTALS_FILE).exists()
    ce = _aws_client(session, "ce")
    lines = []
    say = lines.append
    k = lambda v: f"${v:,.0f}"
    if focus:
        totals = pd.read_csv(data_dir / FOCUS_TOTALS_FILE, dtype={"month": str, "service": str}, keep_default_na=False)
        months = sorted(totals["month"].unique())
        s, e = _month_bounds(months[0], months[-1])
        tp = {"Start": f"{s:%Y-%m-%d}", "End": f"{e:%Y-%m-%d}"}
        rt = _dim("RECORD_TYPE", [v for v in _ce_dimension_values(ce, "RECORD_TYPE", tp) if _norm_label(v) in CE_RECORD_TYPES])
        aws = _ce_totals(ce, tp, _and(rt, _dim("BILLING_ENTITY", ["AWS"])), "SERVICE")
        aws = aws[~aws["service"].str.contains(NO_CARBON_SERVICE_RE)]
        try:
            names = price_list_service_codes(session, service_codes_cache)
        except Exception as err:  # the comparison by month still stands
            log.warning("Price List service codes not fetched (%s): FOCUS compared by month only", err)
            names = None
        _focus_against_ce(totals, aws, names, say, k)
    else:
        lines += _ce_pull_against_ce(ce, ck_dir, k)
        state = json.loads((ck_dir / "state.json").read_text())
        s, e = _month_bounds(state["params"]["start"], state["params"]["end"])
        tp = {"Start": f"{s:%Y-%m-%d}", "End": f"{e:%Y-%m-%d}"}
        rt = _dim("RECORD_TYPE", state["discovery"]["record_types"])
    _check_entities_and_accounts(ce, tp, rt, data_dir, accounts, say, k)
    return "\n".join(lines)


def _ce_pull_against_ce(ce, ck_dir: Path, k) -> list:
    """Section 1 of check for a Cost Explorer pull: Cost Explorer's totals against the saved pages."""
    state = json.loads((ck_dir / "state.json").read_text())
    disc = state["discovery"]
    s, e = _month_bounds(state["params"]["start"], state["params"]["end"])
    tp = {"Start": f"{s:%Y-%m-%d}", "End": f"{e:%Y-%m-%d}"}
    rt = _dim("RECORD_TYPE", disc["record_types"])
    lines = []
    say = lines.append

    # 1. Usage billed by AWS: Cost Explorer's totals against the saved pages
    aws = _ce_totals(ce, tp, _and(rt, _dim("BILLING_ENTITY", ["AWS"]) if disc["billing"] else None), "SERVICE")
    left_out = sorted({x for x in aws["service"] if NO_CARBON_SERVICE_RE.search(x)})
    aws = aws[~aws["service"].isin(left_out)]
    saved = []
    for name in disc["services"]:
        if NO_CARBON_SERVICE_RE.search(name):
            continue
        folder = ck_dir / "services" / _slug(name)
        for sub in [folder / "all", *sorted(folder.glob("region-*"))]:
            part = _read_unit(sub)
            if len(part):
                saved.append(part.groupby("month", observed=True)["billed_usd"].sum().rename("usd").reset_index()
                             .assign(service=name, month=lambda d: d["month"].astype(str)))
    saved = pd.concat(saved, ignore_index=True) if saved else pd.DataFrame(columns=["month", "usd", "service"])
    by_month = pd.DataFrame({"cost_explorer": aws.groupby("month")["usd"].sum(),
                             "saved": saved.groupby("month")["usd"].sum()}).fillna(0.0)
    say(f"1. Usage billed by AWS, Cost Explorer against the saved pull ({', '.join(left_out) or 'nothing'} left out)")
    say(f"   {'month':<9}{'Cost Explorer':>16}{'saved':>16}{'difference':>13}")
    for mth, r in by_month.iterrows():
        say(f"   {mth:<9}{k(r['cost_explorer']):>16}{k(r['saved']):>16}{k(r['saved'] - r['cost_explorer']):>13}")
    say(f"   {'total':<9}{k(by_month['cost_explorer'].sum()):>16}{k(by_month['saved'].sum()):>16}"
        f"{k(by_month['saved'].sum() - by_month['cost_explorer'].sum()):>13}")
    diff = (saved.groupby("service")["usd"].sum().reindex(sorted(set(aws["service"]) | set(saved["service"]))).fillna(0)
            - aws.groupby("service")["usd"].sum().reindex(sorted(set(aws["service"]) | set(saved["service"]))).fillna(0))
    off = diff[diff.abs() > 1.0].sort_values(key=abs, ascending=False)
    say("   Services that differ by more than $1: " + (", ".join(f"{n} {k(v)}" for n, v in off.head(10).items()) or "none"))
    return lines


def _check_entities_and_accounts(ce, tp, rt, data_dir: Path, accounts, say, k) -> None:
    """Sections 2 and 3 of check, for either source."""
    # 2. Usage billed by other entities, such as AWS Marketplace
    entities = [x for x in _ce_dimension_values(ce, "BILLING_ENTITY", tp, rt) if x != "AWS"]
    say("\n2. Usage billed by other entities (outside the AWS-billed pull)")
    if not entities:
        say("   none")
    for ent in entities:
        other = _ce_totals(ce, tp, _and(rt, _dim("BILLING_ENTITY", [ent])), "SERVICE")
        monthly = other.groupby("month")["usd"].sum()
        say(f"   {ent}: {k(monthly.sum())} in total; by month " + ", ".join(f"{m_[2:]} {k(v)}" for m_, v in monthly.items()))
        for name, v in other.groupby("service")["usd"].sum().nlargest(12).items():
            tag = " (pulled as " + MARKETPLACE_FEATURE + ")" if ent == "AWS Marketplace" and MARKETPLACE_RE.search(name) else ""
            say(f"     {name}: {k(v)}{tag}")

    # 3. Chosen accounts: carbon by bucket next to what they are billed for
    if accounts:
        carbon = pd.read_csv(data_file(data_dir, "carbon.csv"), dtype={"account_id": str})
        spend = read_csv_categories(data_file(data_dir, "spend.csv"), SPEND_TEXT)
        ids = sorted(set(carbon["account_id"].str.zfill(12)))
        say("\n3. Accounts: carbon by bucket, spend in the pull by bucket, and billing by entity")
        for want in accounts:
            match = [i for i in ids if i.endswith(str(want))]
            if len(match) != 1:
                say(f"   {want}: {'no' if not match else len(match)} matching account ids")
                continue
            acct = match[0]
            c = carbon[carbon["account_id"].str.zfill(12) == acct].groupby("bucket")["total_lbm_kg"].sum() / 1000
            sp = spend[(spend["account_id"].astype(str) == acct).to_numpy()].groupby("bucket", observed=True)["spend_usd"].sum()
            say(f"   ...{acct[-4:]}  tCO2e " + ", ".join(f"{b} {c.get(b, 0):.1f}" for b in BUCKETS)
                + "  |  pulled $ " + ", ".join(f"{b} {k(sp.get(b, 0))}" for b in BUCKETS))
            for ent in ["AWS"] + entities:
                rows = _ce_totals(ce, tp, _and(rt, _dim("BILLING_ENTITY", [ent]), _dim("LINKED_ACCOUNT", [acct])), "SERVICE")
                top = rows.groupby("service")["usd"].sum().nlargest(6)
                if len(top):
                    say(f"     billed by {ent}: " + ", ".join(f"{n} {k(v)}" for n, v in top.items()))


def ec2_usage_detail(data_dir: Path, accounts) -> str:
    """For chosen accounts, from the saved pull only (no AWS request): EC2 carbon by Region and month next to the
    instance usage types they ran, with hours and normalized hours. Shows whether accounts with the same spend
    differ by Region, by dedicated hosts against instances, or by nothing in their bill."""
    ck_dir = data_dir / "checkpoint"
    state = json.loads((ck_dir / "state.json").read_text())
    seen = {}
    for f in (ck_dir / "usage_types").glob("*.json"):
        for ut in json.loads(f.read_text()):
            seen.setdefault(ut, set()).add("global" if f.stem == "none" else f.stem)
    carbon = pd.read_csv(data_file(data_dir, "carbon.csv"), dtype={"account_id": str, "month": str})
    carbon["account_id"] = carbon["account_id"].str.zfill(12)
    carbon = carbon[carbon["bucket"] == "EC2"]
    ids = sorted(set(carbon["account_id"]))
    chosen = {want: [i for i in ids if i.endswith(str(want))] for want in accounts}
    wanted = {m_[0] for m_ in chosen.values() if len(m_) == 1}

    def read(folder):  # the chosen accounts' rows only, before any text conversion
        d = _read_unit(folder)
        d = d[d["account_id"].astype(str).str.zfill(12).isin(wanted).to_numpy()]
        return d.astype({"usage_type": str, "account_id": str, "month": str})

    parts = []
    for name in state["discovery"]["services"]:
        if not re.search(r"Elastic Compute Cloud", name):
            continue
        folder = ck_dir / "services" / _slug(name)
        if not (folder / "all").exists():
            continue
        main = read(folder / "all")
        main = main[main["usage_type"].map(lambda u: len(seen.get(u, ())) <= 1).to_numpy(bool)]
        parts.append(main.assign(region=main["usage_type"].map(lambda u: min(seen.get(u, {"global"})))))
        for sub in sorted(folder.glob("region-*")):
            parts.append(read(sub).assign(region=sub.name[len("region-"):]))
    usage = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=UNIT_COLS + ["region"])
    usage["account_id"] = usage["account_id"].str.zfill(12)
    inst = usage["usage_type"].map(lambda u: bool(INSTANCE_HOURS_RE.match(u) or HOST_USAGE_RE.match(u)))
    usage = usage[inst.to_numpy(bool)].copy()
    sizes = usage["usage_type"].map(lambda u: instance_factor(INSTANCE_HOURS_RE.match(u)["family"],
                                                              INSTANCE_HOURS_RE.match(u)["size"])
                                    if INSTANCE_HOURS_RE.match(u) else None)
    usage["normalized"] = usage["quantity"].astype(float) * pd.to_numeric(sizes, errors="coerce").fillna(0.0)
    lines = ["\n4. EC2 of the chosen accounts, from the saved pull: carbon by Region and month, instance usage types "
             "(h = hours; normalized: an xlarge hour counts 8; host = dedicated host, billed per host-hour)"]
    say = lines.append
    for want, match in chosen.items():
        if len(match) != 1:
            say(f"   {want}: {'no' if not match else len(match)} matching account ids")
            continue
        acct = match[0]
        c, u = carbon[carbon["account_id"] == acct], usage[usage["account_id"] == acct]
        by_r = c.groupby("region").agg(t=("total_lbm_kg", "sum"), s2=("scope2_lbm_kg", "sum")) / 1000
        say(f"   ...{acct[-4:]}  EC2 tCO2e by Region: " + ", ".join(
            f"{r} {v.t:.1f} (scope 2 {v.s2:.1f})" for r, v in by_r.sort_values("t", ascending=False).iterrows()))
        months = sorted(set(c["month"].str[:7]) | set(u["month"].str[:7]))
        cm = c.assign(month=c["month"].str[:7]).groupby("month")["total_lbm_kg"].sum() / 1000
        c2 = c.assign(month=c["month"].str[:7]).groupby("month")["scope2_lbm_kg"].sum() / 1000
        um = u.assign(month=u["month"].str[:7]).groupby("month")["normalized"].sum() / 1000
        say(f"     {'by month ' + months[0] + ' on, EC2 tCO2e:':<46}" + " ".join(f"{cm.get(m_, 0):6.1f}" for m_ in months))
        say(f"     {'  of which scope 2:':<46}" + " ".join(f"{c2.get(m_, 0):6.1f}" for m_ in months))
        say(f"     {'  of which scope 1+3:':<46}" + " ".join(f"{cm.get(m_, 0) - c2.get(m_, 0):6.1f}" for m_ in months))
        say(f"     {'by month, normalized kilo-hours:':<46}" + " ".join(f"{um.get(m_, 0):6.0f}" for m_ in months))
        top = u.groupby(["region", "usage_type"]).agg(h=("quantity", "sum"), n=("normalized", "sum"),
                                                      billed=("billed_usd", "sum"))
        for (r, ut), v in top.sort_values("billed", ascending=False).head(8).iterrows():
            kind = "host" if HOST_USAGE_RE.match(ut) else f"{v.n / 1000:8.0f} k normalized"
            say(f"     {r:<15}{ut:<40}{v.h:9,.0f} h  {kind:>20}  billed ${v.billed:,.0f}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Pull: FOCUS list-price spend (Databricks or Athena)
# ---------------------------------------------------------------------------

def focus_sql(table: str, start: str, end: str, dialect: str = "spark", extra_where: str | None = None,
              usage_type: str | None = "x_UsageType", publisher: str | None = "PublisherName",
              invoice_issuer: str | None = "InvoiceIssuerName") -> str:
    """Usage per month, account, Region, service code and usage type, with its pricing quantity, list and billed
    cost, as Cost Explorer's pull gives: Usage charges only (on-demand, Savings Plan and Reserved Instance covered
    alike), no corrections. Rows from AWS Marketplace sellers are flagged for the caller. usage_type, publisher and
    invoice_issuer are column names or SQL expressions; None where the table has no such column."""
    c = FOCUS_COLUMNS
    s, e = _month_bounds(start, end)
    if dialect == "athena":
        month = f"date_format(date_trunc('month', {c['period']}), '%Y-%m')"
        lo, hi = f"TIMESTAMP '{s:%Y-%m-%d} 00:00:00'", f"TIMESTAMP '{e:%Y-%m-%d} 00:00:00'"
    else:
        month = f"date_format(date_trunc('MONTH', {c['period']}), 'yyyy-MM')"
        lo, hi = f"'{s:%Y-%m-%d}'", f"'{e:%Y-%m-%d}'"
    aws_like = lambda col: "(" + " OR ".join(f"upper({col}) LIKE '{p}%'" for p in FOCUS_AWS_PREFIXES) + ")"
    providers = ", ".join(f"'{p}'" for p in FOCUS_PROVIDERS)
    mine = f"upper({c['provider']}) IN ({providers})" + (f" OR {aws_like(invoice_issuer)}" if invoice_issuer else "")
    market = (f"CASE WHEN {publisher} IS NULL OR {aws_like(publisher)} THEN 0 ELSE 1 END" if publisher else "0")
    ut = f"coalesce({usage_type}, '')" if usage_type else "''"
    extra = f"\n  AND ({extra_where})" if extra_where else ""
    return f"""SELECT {month} AS month,
       {c['account']} AS account_id,
       coalesce({c['region']}, 'global') AS region,
       coalesce({c['service']}, {c['service_name']}) AS service,
       {ut} AS usage_type,
       {market} AS marketplace,
       CASE WHEN {market} = 1 THEN {c['service_name']} ELSE '' END AS service_name,
       CASE WHEN {c['list_unit_price']} IS NULL THEN 0 ELSE 1 END AS has_list,
       sum(coalesce({c['quantity']}, 0)) AS quantity,
       sum(coalesce({c['list_cost']}, 0)) AS list_usd,
       sum(coalesce({c['billed_cost']}, 0)) AS billed_usd
FROM {table}
WHERE ({mine})
  AND {c['category']} = 'Usage'
  AND ({c['charge_class']} IS NULL OR {c['charge_class']} <> 'Correction')
  AND {c['period']} >= {lo} AND {c['period']} < {hi}{extra}
GROUP BY 1, 2, 3, 4, 5, 6, 7, 8"""


def _run_databricks(sql: str) -> pd.DataFrame:
    try:  # inside a Databricks notebook or job
        from pyspark.sql import SparkSession

        spark = SparkSession.getActiveSession()
        if spark is not None:
            return spark.sql(sql).toPandas()
    except ImportError:
        pass
    from databricks import sql as dbsql  # from a laptop or server, through a SQL warehouse

    with dbsql.connect(
        server_hostname=os.environ["DATABRICKS_SERVER_HOSTNAME"],
        http_path=os.environ["DATABRICKS_HTTP_PATH"],
        access_token=os.environ["DATABRICKS_TOKEN"],
    ) as conn, conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall_arrow().to_pandas()


def _run_athena(sql: str, session, database=None, workgroup=None, output=None) -> pd.DataFrame:
    """Runs the query; reads its result file from S3 (a pull can return millions of rows), else pages through it."""
    ath = session.client("athena", config=_boto_config())
    kw = {"QueryString": sql, "WorkGroup": workgroup or "primary"}
    if database:
        kw["QueryExecutionContext"] = {"Database": database}
    if output:
        kw["ResultConfiguration"] = {"OutputLocation": output}
    qid = ath.start_query_execution(**kw)["QueryExecutionId"]
    while True:
        qe = ath.get_query_execution(QueryExecutionId=qid)["QueryExecution"]
        status = qe["Status"]
        if status["State"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
            break
        time.sleep(2)
    if status["State"] != "SUCCEEDED":
        raise SystemExit(f"Athena query {status['State']}: {status.get('StateChangeReason', '')}")
    loc = qe.get("ResultConfiguration", {}).get("OutputLocation", "")
    if loc.startswith("s3://") and loc.endswith(".csv"):
        try:
            bucket, key = loc[5:].split("/", 1)
            body = session.client("s3", config=_boto_config()).get_object(Bucket=bucket, Key=key)["Body"]
            return pd.read_csv(body, dtype=str, keep_default_na=False)
        except Exception as err:  # no s3:GetObject on the results bucket: page through the API instead
            log.info("Athena results not read from S3 (%s); paging through them", err)
    header, rows, token = None, [], None
    while True:
        kw = {"QueryExecutionId": qid, "MaxResults": 1000}
        if token:
            kw["NextToken"] = token
        resp = ath.get_query_results(**kw)
        for row in resp["ResultSet"]["Rows"]:
            values = [d.get("VarCharValue") for d in row["Data"]]
            if header is None:
                header = values
            else:
                rows.append(values)
        token = resp.get("NextToken")
        if not token:
            break
    return pd.DataFrame(rows, columns=header)


def _focus_schema(table, run) -> set:
    """The table's column names, lower-case, from a one-row query."""
    return {str(x).lower() for x in run(f"SELECT * FROM {table} LIMIT 1").columns}


def focus_spend(df: pd.DataFrame, prices_for=None, waf_basis: str = "list") -> tuple:
    """FOCUS query rows -> (spend.csv rows, totals for check), valued as the Cost Explorer source values them.

    AWS-billed usage goes through value_usage, service by service, with ListCost in the role of Cost Explorer's
    public on-demand cost: instance and node hours at the Price List's lowest public price of their usage type when
    prices_for gives one ({service: usage types} -> prices), other usage at its ListCost, usage without a Price List
    price at ListCost, else at billed cost.
    Models sold through AWS Marketplace but run by Bedrock become BedrockMarketplace at their billed price; other
    Marketplace products, and support plans, are left out, as in the Cost Explorer pull."""
    df = df.copy()
    df.columns = [str(c).lower() for c in df.columns]
    for col in ("quantity", "list_usd", "billed_usd", "has_list", "marketplace"):
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
    for col in ("month", "account_id", "region", "service", "usage_type", "service_name"):
        df[col] = df[col].fillna("").astype(str).str.strip()
    df["month"] = df["month"].str[:7]
    df["account_id"] = df["account_id"].str.zfill(12)
    totals = df.groupby(["month", "service", "marketplace"], as_index=False)[["billed_usd", "list_usd"]].sum()
    nocarbon = df["service"].str.contains(NO_CARBON_SERVICE_RE) | df["service_name"].str.contains(NO_CARBON_SERVICE_RE)
    if nocarbon.any():
        log.info("Left out, no infrastructure of their own: %s", ", ".join(sorted(set(df.loc[nocarbon, "service"]))))
    mkt = df["marketplace"] > 0
    bedrock = mkt & df["service_name"].str.contains(MARKETPLACE_RE)
    dropped = df[mkt & ~bedrock].groupby("service_name")["billed_usd"].sum().nlargest(10)
    if len(dropped):
        log.info("AWS Marketplace products left out: %s", ", ".join(f"{n} ${v:,.0f}" for n, v in dropped.items()))
    aws = df[~mkt & ~nocarbon]
    prices = prices_for({svc: set(g["usage_type"]) - {""} for svc, g in aws.groupby("service")}) if prices_for else {}
    outs, report = [], ValuationReport("FOCUS ListCost")
    for svc, g in aws.groupby("service", sort=True):
        part = pd.DataFrame({"month": g["month"].to_numpy(), "account_id": g["account_id"].to_numpy(),
                             "region": pd.Categorical(g["region"].to_numpy()),
                             "usage_type": pd.Categorical(g["usage_type"].to_numpy()),
                             "quantity": g["quantity"].to_numpy(float), "billed_usd": g["billed_usd"].to_numpy(float)})
        lst = np.where(g["has_list"].to_numpy() > 0, g["list_usd"].to_numpy(float), np.nan)
        agg, info = value_usage(part, svc, prices, lst, waf_basis)
        report.add(info, agg)
        if len(agg):
            outs.append(agg)
    mp = df[bedrock & ~nocarbon]
    if len(mp):
        agg = marketplace_rows(mp["month"].to_numpy(), mp["account_id"].to_numpy(), mp["region"].to_numpy(),
                               mp["billed_usd"].to_numpy(float))
        outs.append(agg)
        report.add_spend(agg, billed=True)
        log.info("AWS Marketplace models on Bedrock: $%s at their billed price, as %s",
                 f"{float(agg['spend_usd'].clip(lower=0).sum()):,.0f}", MARKETPLACE_FEATURE)
    out = pd.concat(outs, ignore_index=True) if outs else pd.DataFrame(columns=SPEND_COLUMNS)
    report.log(check_public=bool(prices))
    return out[SPEND_COLUMNS], totals


def pull_spend_focus(table, start, end, engine="databricks", extra_where=None, session=None, athena=None,
                     usage_type="auto", cache_path=None, waf_basis="list") -> tuple:
    """EXPERIMENTAL. Spend from a FOCUS table in Databricks or Athena, valued as the Cost Explorer source values it:
    (spend.csv rows, monthly billed totals by service for check). usage_type: "auto" (x_UsageType when the table
    has it), a column name or SQL expression, or "none"."""
    log.warning("--source focus is experimental: it has not run on a real FOCUS export. Run check on the pull "
                "before fitting on it, and say so in a contribution's pull request.")
    run = (lambda q: _run_athena(q, session, **(athena or {}))) if engine == "athena" else _run_databricks
    cols = _focus_schema(table, run)
    c = FOCUS_COLUMNS
    need = [c[k] for k in ("period", "account", "region", "service", "service_name", "quantity", "list_cost",
                           "list_unit_price", "billed_cost", "provider", "category", "charge_class")]
    missing = [x for x in need if x.lower() not in cols]
    if missing:
        raise SystemExit(f"The FOCUS table has no column {', '.join(missing)}: adjust FOCUS_COLUMNS")
    if usage_type == "auto":
        usage_type = c["usage_type"] if c["usage_type"].lower() in cols else None
    elif usage_type in ("none", "", None):
        usage_type = None
    if usage_type is None:
        log.warning("No usage type in the FOCUS table (AWS's FOCUS 1.2 export documents none; FOCUS 1.0 with AWS "
                    "columns has x_UsageType): EC2 and S3 cannot be split by component, family or normalized hours, "
                    "and services are valued at ListCost, licenses included. Fit with --no-components; such a model "
                    "does not pool with others. --focus-usage-type names a column that holds AWS usage types")
    publisher = c["publisher"] if c["publisher"].lower() in cols else None
    issuer = c["invoice_issuer"] if c["invoice_issuer"].lower() in cols else None
    if publisher is None:
        log.warning("No %s column: AWS Marketplace products cannot be told apart; exclude them with --focus-where",
                    c["publisher"])
    sql = focus_sql(table, start, end, "athena" if engine == "athena" else "spark", extra_where,
                    usage_type, publisher, issuer)
    log.info("FOCUS query (%s):\n%s", engine, sql)
    df = run(sql)
    if df.empty:
        raise SystemExit("The FOCUS query returned no rows: check FOCUS_COLUMNS, FOCUS_PROVIDERS and the dates.")
    prices_for = None
    if session is not None and usage_type is not None:
        prices_for = lambda wanted: public_prices(session, wanted, {k: [k] for k in wanted}, cache_path)
    elif usage_type is not None:
        log.warning("No AWS session for the Price List: usage valued at ListCost, licenses included")
    return focus_spend(df, prices_for, waf_basis)


# ---------------------------------------------------------------------------
# Dataset
# ---------------------------------------------------------------------------

@dataclass
class Settings:
    model_version: str | None = None
    months: int | None = 12
    coverage: float = 0.002
    min_accounts: int = 10
    min_spend: float = 10.0
    ridge: float = 1e-3
    alpha_shrink: float = 0.01
    weight_power: float = 0.5     # rows weighted by 1 / (spend + median)^p: 0.5 ranked first by diagnose on the real estate
    folds: int = 5
    bootstrap: int = 50
    seed: int = 42
    min_improvement: float = 0.20
    max_calibration_wape: float = 0.10
    prior_strength: float = 1.0
    alpha_buckets: str = "EC2,S3"  # buckets the Region multipliers are fitted on ("all": every bucket)
    other_level: str = "row"       # Other bucket fitted per Region row ("account": on account-month totals)
    split_alpha: bool = True       # the Other bucket has Region multipliers of its own ("eu-west-1@Other")
    regional: bool = True          # Bedrock services get a coefficient per Region
    components: bool = True      # EC2 and S3 split into usage components, when spend.csv has them
    cross_bucket: bool = True    # EC2 volumes, transfer and NAT also get a coefficient in the Other bucket
    ec2_unit: str = "usd"        # EC2 instances by list-price dollars ("hours": by normalized instance-hours)
    ec2_split: str = "component"  # EC2 instances by component; "family", "launch" (period) or "age" (at use)
    ec2_era: bool = True          # Xen-era instance families apart from Nitro ones, in each component ("-xen")
    ec2_migration: bool = True    # families AWS moved to Nitro hardware apart, from the year after their wave ("-pg")
    moved: str = OBSERVED_MOVES   # moves beyond or instead of the announced waves, "family=year" pairs
    exclude_regions: str = "me-south-1"  # nonfunctional Regions, left out of the fit (comma-separated)
    period_months: int = 0        # EC2 instance coefficients per period of this many months (amortization test)
    grid_prior: bool = True       # Region multipliers pulled towards their grid intensity / price level
    family_spread: float = 0.5    # with families: their expected spread around their component's average (0 = no pull)


@dataclass
class Dataset:
    X: np.ndarray            # rows x features, list-price USD
    targets: dict            # scope group -> kgCO2e per row
    bucket: np.ndarray       # carbon bucket per row
    ridx: np.ndarray         # Region index per row
    account: np.ndarray      # account id per row
    row_spend: np.ndarray    # spend per row on the bucket's own services (cross-bucket copies left out)
    row_total: np.ndarray    # all spend per row, copies included
    regions: list
    features: list
    feature_bucket: list
    feature_global: list     # True for services without a Region multiplier: all spend in "global", or Bedrock
    feature_stats: pd.DataFrame
    region_accounts: dict
    months: list
    model_version: str
    price_basis: str
    info: dict
    service_mix: dict | None = None  # service -> {component feature: share of its spend}
    acct_month: np.ndarray | None = None  # account x month code per row
    other_totals: dict | None = None      # scope group -> Other carbon per account x month code, all Regions
    hour_price: dict | None = None        # EC2 list $ per normalized instance-hour, by feature and Region
    component_feature: dict | None = None  # "AmazonEC2:compute-storage" -> the feature it was fitted as
    feature_group: dict | None = None      # EC2 instance family feature -> its component ("AmazonEC2:r6i" -> "compute-r")
    grid: dict | None = None               # Region -> (grid g CO2/kWh, list-price index) for the multipliers' prior


SPEND_TEXT = ["month", "account_id", "region", "service", "component", "family", "price_basis", "bucket"]
CARBON_TEXT = ["month", "account_id", "region", "bucket"]


def read_csv_categories(path: Path, text: list, extra: dict | None = None, chunksize: int = 200_000,
                        keep=None) -> pd.DataFrame:
    """A CSV with its text columns as categories, read in chunks: a fraction of the memory of Python strings.
    keep: a function of a chunk returning the rows to keep, applied before anything is held."""
    head = pd.read_csv(path, nrows=0).columns
    text = [c for c in text if c in head]
    dtype = {c: str for c in text} | (extra or {})
    chunks = []
    for chunk in pd.read_csv(path, dtype=dtype, chunksize=chunksize):
        if keep is not None:
            chunk = chunk[keep(chunk).to_numpy(bool)]
        chunks.append(chunk.astype({c: "category" for c in text}))
    if not chunks:
        return pd.read_csv(path, dtype=dtype).astype({c: "category" for c in text})
    return _concat_categorical(chunks)


def data_file(data_dir: Path, name: str) -> Path:
    """data/<name>, or its compressed version <name>.gz, which pull writes."""
    gz = data_dir / f"{name}.gz"
    return gz if gz.exists() else data_dir / name


def remove_data_file(data_dir: Path, name: str) -> None:
    """Remove both versions of a data file, before writing a new one."""
    for f in (data_dir / name, data_dir / f"{name}.gz"):
        if f.exists():
            f.unlink()


def write_data_file(df: pd.DataFrame, data_dir: Path, name: str) -> None:
    remove_data_file(data_dir, name)
    df.to_csv(data_dir / name, index=False)


def load_csvs(data_dir: Path):
    """carbon.csv and spend.csv (or .csv.gz), text columns as categories: spend can run to millions of rows."""
    return (read_csv_categories(data_file(data_dir, "carbon.csv"), CARBON_TEXT, {"model_version": str}),
            read_csv_categories(data_file(data_dir, "spend.csv"), SPEND_TEXT))


def _cat(s: pd.Series, f=None) -> pd.Series:
    """s as a categorical; with f, f is applied once per category (and to None for missing values)."""
    c = s if isinstance(s.dtype, pd.CategoricalDtype) else s.astype("category")
    if f is None:
        return c
    codes = c.cat.codes.to_numpy().astype(np.int64)
    values = [f(v) for v in c.cat.categories] + [f(None)]
    codes = np.where(codes < 0, len(values) - 1, codes)
    return pd.Series(pd.Categorical(values).take(codes), index=s.index)


def _text(v) -> str:
    return "" if v is None or (isinstance(v, float) and math.isnan(v)) else str(v)


def _age_components(spend: pd.DataFrame, cfg: Settings):
    """Instance usage split by its family's age when the hours ran, within each component ("compute-r-age6-8"):
    an m5 hour of 2024 and of 2026 fall in different brackets. Brackets with too little spend or too few
    accounts keep their component."""
    fam, comp, mon = _cat(spend["family"], _text), spend["component"], spend["month"]
    ec2 = (spend["service"] == "AmazonEC2").to_numpy()
    fc, cc, mc = (x.cat.codes.to_numpy().astype(np.int64) for x in (fam, comp, mon))
    fcats, ccats, mcats = list(fam.cat.categories), list(comp.cat.categories), [str(x) for x in mon.cat.categories]
    wf, wm = len(fcats) + 1, len(mcats) + 1
    uk, inv = np.unique(np.where(ec2, (cc * wf + fc + 1) * wm + mc + 1, cc * wf * wm), return_inverse=True)
    cand, base = [], {}
    for k in uk:
        mpart, rest = k % wm, k // wm
        c, f = ccats[rest // wf], (fcats[rest % wf - 1] if rest % wf else "")
        mth = mcats[mpart - 1] if mpart else ""
        y = launch_year(f) if f and is_instance_component(c) and c not in ("xen", "pg") and not c.endswith("-pg") else None
        label = f"{c}-{age_bracket(int(mth[:4]) - y)}" if y is not None and re.fullmatch(r"\d{4}-\d{2}", mth[:7]) else c
        cand.append(label)
        base[label] = c
    return _keep_large(spend, cfg, cand, base, inv, ec2, "EC2 components by family age")


def _keep_large(spend, cfg, cand, base, inv, ec2, what):
    """Candidate labels per unique key -> categorical per row: a candidate keeps its own label where it holds
    enough of EC2's spend and accounts, otherwise its base component's."""
    names = sorted(set(cand))
    cpos = {x: i for i, x in enumerate(names)}
    row_cand = np.array([cpos[x] for x in cand], np.int64)[inv]
    usd = spend["spend_usd"].to_numpy(float)
    c_usd = np.bincount(row_cand, weights=usd, minlength=len(names))
    ac = spend["account_id"].cat.codes.to_numpy().astype(np.int64)
    n_acc = int(ac.max()) + 1 if len(ac) else 1
    c_acc = np.bincount(np.unique(row_cand * n_acc + ac) // n_acc, minlength=len(names))
    total = float(usd[ec2].sum())
    own = {x for i, x in enumerate(names) if x != base[x] and c_usd[i] >= cfg.coverage * total
           and c_acc[i] >= cfg.min_accounts}
    labels = [x if x in own else base[x] for x in names]
    cats = sorted(set(labels))
    pos = {x: i for i, x in enumerate(cats)}
    log.info("%s: %s", what, ", ".join(sorted(own)) or "none with enough spend")
    return (pd.Categorical.from_codes(np.array([pos[x] for x in labels], np.int64)[row_cand], cats),
            {x: base[x] for x in own})


def _launch_components(spend: pd.DataFrame, cfg: Settings):
    """Instance usage split by its family's launch period within each component ("compute-r-2020-22"), where the
    component and period hold enough spend and accounts; the rest keeps its component."""
    fam = _cat(spend["family"], _text)
    comp = spend["component"]
    ec2 = (spend["service"] == "AmazonEC2").to_numpy()
    fc = fam.cat.codes.to_numpy().astype(np.int64)
    cc = comp.cat.codes.to_numpy().astype(np.int64)
    fcats, ccats = list(fam.cat.categories), list(comp.cat.categories)
    width = len(fcats) + 1
    uk, inv = np.unique(np.where(ec2, cc * width + fc + 1, cc * width), return_inverse=True)
    cand, base = [], {}
    for k in uk:
        c, f = ccats[k // width], (fcats[k % width - 1] if k % width else "")
        period = launch_period(f) if f and c in INSTANCE_COMPONENTS else ""
        cand.append(f"{c}-{period}" if period else c)
        base[cand[-1]] = c
    names = sorted(set(cand))
    cpos = {x: i for i, x in enumerate(names)}
    row_cand = np.array([cpos[x] for x in cand], np.int64)[inv]
    usd = spend["spend_usd"].to_numpy(float)
    c_usd = np.bincount(row_cand, weights=usd, minlength=len(names))
    ac = spend["account_id"].cat.codes.to_numpy().astype(np.int64)
    n_acc = int(ac.max()) + 1 if len(ac) else 1
    c_acc = np.bincount(np.unique(row_cand * n_acc + ac) // n_acc, minlength=len(names))
    total = float(usd[ec2].sum())
    own = {x for i, x in enumerate(names) if x != base[x] and c_usd[i] >= cfg.coverage * total
           and c_acc[i] >= cfg.min_accounts}
    labels = [x if x in own else base[x] for x in names]
    cats = sorted(set(labels))
    pos = {x: i for i, x in enumerate(cats)}
    log.info("EC2 components by launch period: %s", ", ".join(sorted(own)) or "none with enough spend")
    return (pd.Categorical.from_codes(np.array([pos[x] for x in labels], np.int64)[row_cand], cats),
            {x: base[x] for x in own})


def _family_components(spend: pd.DataFrame, cfg: Settings) -> pd.Categorical:
    """EC2 instance families with enough spend and accounts take the place of their component ("r6i" rather
    than "compute-r"); the others keep their component. Usage of a family moved to Nitro hardware ("-pg") stays
    in its part. Works on category codes: spend can be millions of rows."""
    fam = _cat(spend["family"], _text)
    comp = spend["component"]
    ec2 = (spend["service"] == "AmazonEC2").to_numpy()
    fc = fam.cat.codes.to_numpy().astype(np.int64)
    fcats = list(fam.cat.categories)
    usd = spend["spend_usd"].to_numpy(float)
    moved = np.array([str(x).endswith("-pg") for x in comp.cat.categories], bool)
    on = ec2 & (fc >= 0) & ~moved[comp.cat.codes.to_numpy()]
    f_usd = np.bincount(fc[on], weights=usd[on], minlength=len(fcats))
    ac = spend["account_id"].cat.codes.to_numpy().astype(np.int64)
    n_acc = int(ac.max()) + 1 if len(ac) else 1
    f_acc = np.bincount(np.unique(fc[on] * n_acc + ac[on]) // n_acc, minlength=len(fcats))
    total = float(usd[ec2].sum())
    own = {fcats[i] for i in range(len(fcats)) if fcats[i] and f_usd[i] >= cfg.coverage * total
           and f_acc[i] >= cfg.min_accounts}
    cc = comp.cat.codes.to_numpy().astype(np.int64)
    width = len(fcats) + 1
    key = np.where(ec2, cc * width + fc + 1, cc * width)  # family code + 1; 0 = none
    uk, inv = np.unique(key, return_inverse=True)
    ccats = list(comp.cat.categories)
    labels = []
    for k in uk:
        c, f = ccats[k // width], (fcats[k % width - 1] if k % width else "")
        labels.append(f if f in own and not c.endswith("-pg") else c)
    cats = sorted(set(labels))
    pos = {x: i for i, x in enumerate(cats)}
    log.info("EC2 instance families with a coefficient of their own: %d of %d", len(own), sum(1 for f in fcats if f))
    group, best = {}, {}  # each family's component: the one holding most of its spend
    pair_usd = np.bincount(inv, weights=usd, minlength=len(uk))
    for k, v in zip(uk, pair_usd):
        f = fcats[k % width - 1] if k % width else ""
        if f in own and not ccats[k // width].endswith("-pg") and v > best.get(f, -1.0):
            group[f], best[f] = ccats[k // width], v
    return pd.Categorical.from_codes(np.array([pos[x] for x in labels], np.int64)[inv], cats), group


INSTANCE_COMPONENTS = ("compute", "compute-graviton", "compute-burst", "compute-c", "compute-r", "compute-storage",
                       "compute-hpc", "accelerated", "highmem")
OTHER_INSTANCES = "other-instances"  # thin high-memory or accelerated parts, kept out of "other"


def is_instance_component(c: str) -> bool:
    """compute-r, its Xen-era part compute-r-xen, its part moved to Nitro compute-r-pg, or the catch-alls xen, pg."""
    c = str(c)
    if c in INSTANCE_COMPONENTS or c in ("xen", "pg", OTHER_INSTANCES) or (
            c.endswith(("-xen", "-pg")) and c.rsplit("-", 1)[0] in INSTANCE_COMPONENTS):
        return True
    for _, label in (*LAUNCH_PERIODS, *AGE_BRACKETS):
        if c.endswith(f"-{label}") and is_instance_component(c[: -len(label) - 1]):
            return True
    return False


def _era_components(spend: pd.DataFrame, era: bool = True, years: dict | None = None) -> pd.Categorical:
    """Instance usage of Xen-era families moves to its component's "-xen" part ("highmem" -> "highmem-xen"), and
    that of families AWS moved to Nitro hardware, from the year after their wave, to its "-pg" part (t2 hours of
    2025 -> "compute-burst-pg"; of 2024 -> "compute-burst-xen")."""
    fam, mon = _cat(spend["family"], _text), _cat(spend["month"], _text)
    comp = spend["component"]
    fc, cc, mc = (x.cat.codes.to_numpy().astype(np.int64) for x in (fam, comp, mon))
    fcats, ccats, mcats = list(fam.cat.categories), list(comp.cat.categories), [str(x) for x in mon.cat.categories]
    width, wm = len(fcats) + 1, len(mcats) + 1
    uk, inv = np.unique((cc * width + fc + 1) * wm + mc + 1, return_inverse=True)
    labels = []
    for k in uk:
        mpart, rest = k % wm, k // wm
        c, f = ccats[rest // width], (fcats[rest % width - 1] if rest % width else "")
        mth = mcats[mpart - 1] if mpart else ""
        year = int(mth[:4]) if re.match(r"\d{4}-\d{2}", mth) else None
        if c in INSTANCE_COMPONENTS and years and migrated(f, year, years):
            labels.append(f"{c}-pg")
        elif c in INSTANCE_COMPONENTS and era and f in XEN_FAMILIES:
            labels.append(f"{c}-xen")
        else:
            labels.append(c)
    cats = sorted(set(labels))
    pos = {x: i for i, x in enumerate(cats)}
    return pd.Categorical.from_codes(np.array([pos[x] for x in labels], np.int64)[inv], cats)


def _feature_groups(features, family_group: dict) -> dict | None:
    """EC2 instance features by component: each family, and the component's own feature for the rest."""
    if not family_group:
        return None
    out = {}
    for f in features:
        if "@" in f or not f.startswith("AmazonEC2:"):
            continue
        part = f.split(":", 1)[1]
        g = family_group.get(part) or (part if is_instance_component(part) else None)
        if g:
            out[f] = g
    sizes = pd.Series(out).value_counts()
    return {f: g for f, g in out.items() if sizes[g] > 1} or None


def period_label(month: str, months: int) -> str:
    """'2024-08' -> '2024H2' for half-years, '2024Q3' for quarters, '2024' for years."""
    if not re.fullmatch(r"\d{4}-\d{2}", month[:7] if month else ""):
        return ""  # a category no row uses (missing months)
    y, mo = int(month[:4]), int(month[5:7])
    if months == 12:
        return f"{y}"
    if months == 6:
        return f"{y}H{1 + (mo - 1) // 6}"
    if months == 3:
        return f"{y}Q{1 + (mo - 1) // 3}"
    k = (mo - 1) // months
    return f"{y}P{k + 1}"


def excluded_regions(cfg) -> set:
    raw = cfg.get("exclude_regions", "") if isinstance(cfg, dict) else getattr(cfg, "exclude_regions", "")
    return {norm_region(r) for r in str(raw or "").split(",") if r.strip()}


def prepare(carbon: pd.DataFrame, spend: pd.DataFrame, cfg: Settings, keep_services=(), grid=None) -> Dataset:
    """Join carbon and spend on account x Region x month x bucket. keep_services bypass the coverage threshold.

    Works on category codes rather than strings, so millions of spend rows fit in CloudShell's memory.
    """
    carbon = carbon[[c for c in carbon.columns if c in CARBON_TEXT + ["model_version"] + CARBON_COLS]].copy()
    spend = spend[[c for c in spend.columns if c in SPEND_TEXT + ["spend_usd", "normalized_hours", "normalized_hours_usd"]]].copy()
    services = set(spend["service"].astype(str).unique())
    waf_basis = "requests" if WAF_REQUESTS_FEATURE in services else "list"
    if waf_basis == "requests" and WAF_SERVICE in services:
        raise SystemExit("spend.csv values AWS WAF both at list price and on its requests: rebuild it with one --waf")
    for df in (carbon, spend):
        df["account_id"] = _cat(df["account_id"], lambda a: _text(a).strip().zfill(12))
        df["region"] = _cat(df["region"], norm_region)
        df["month"] = _cat(df["month"], lambda x: _text(x)[:7])
    excluded = excluded_regions(cfg)
    if excluded:  # nonfunctional Regions: their carbon reflects a Region out of service, not usage
        out_c, out_s = carbon["region"].isin(excluded).to_numpy(), spend["region"].isin(excluded).to_numpy()
        if out_c.any() or out_s.any():
            log.info("Left out as nonfunctional: %s (%.1f tCO2e, $%s list)", ", ".join(sorted(excluded)),
                     float(carbon.loc[out_c, "total_lbm_kg"].sum()) / 1000 if "total_lbm_kg" in carbon else 0.0,
                     f"{float(spend.loc[out_s, 'spend_usd'].sum()):,.0f}")
        carbon, spend = carbon[~out_c], spend[~out_s]
    for col in CARBON_COLS:
        if col not in carbon:
            carbon[col] = 0.0

    versions = sorted(carbon["model_version"].fillna("").astype(str).unique(), key=_version_key)
    version = cfg.model_version or versions[-1]
    if len(versions) > 1:
        log.warning("Carbon data mixes model versions %s; using %s only", versions, version)
    carbon = carbon[carbon["model_version"].fillna("").astype(str) == version]

    months = sorted(set(carbon["month"]) & set(spend["month"]))
    if not months:
        raise SystemExit("Carbon and spend data share no month.")
    if cfg.months:
        months = months[-cfg.months:]
    carbon = carbon[carbon["month"].isin(months)]
    spend = spend[spend["month"].isin(months).to_numpy() & (spend["spend_usd"] > 0).to_numpy()]
    spend = spend.assign(service=_cat(spend["service"], _text))
    spend["bucket"] = _cat(spend["service"], bucket_of)
    spend["spend_usd"] = spend["spend_usd"].astype(float)
    usd = spend["spend_usd"].to_numpy()
    if "price_basis" in spend:
        list_share = float(usd[spend["price_basis"].isin(LIST_BASES).to_numpy()].sum() / max(usd.sum(), 1e-12))
    else:
        list_share = 0.0
    price_basis = "list" if list_share >= LIST_SHARE_MIN else ("unknown" if "price_basis" not in spend else "partial-list")
    if price_basis != "list":
        log.warning("Only %.1f%% of spend is at public list price; the model cannot be exported", 100 * list_share)
    is_cf = (spend["bucket"] == "CloudFront").to_numpy()
    if is_cf.any():  # AWS reports CloudFront under Global
        region = spend["region"].astype(str).to_numpy(object)
        region[is_cf] = "global"
        spend["region"] = _cat(pd.Series(region, index=spend.index))
    if "component" not in spend or not cfg.components:
        spend["component"] = pd.Categorical([""] * len(spend))
    spend["component"] = _cat(spend["component"], _text)
    family_group = {}
    era = cfg.ec2_era and cfg.ec2_split != "launch"  # a launch-period split already sets the old families apart
    years = migration_years(cfg)
    if (era or years) and cfg.components and "family" in spend:
        spend["component"] = _era_components(spend, era, years)
    if cfg.ec2_split == "launch" and cfg.components and "family" in spend:
        spend["component"], family_group = _launch_components(spend, cfg)
    if cfg.ec2_split == "age" and cfg.components and "family" in spend:
        spend["component"], family_group = _age_components(spend, cfg)
    if cfg.ec2_split == "family" and cfg.components and "family" in spend:
        spend["component"], family_group = _family_components(spend, cfg)

    # One feature per (service, component) pair: decided on the pairs, then spread to the rows
    grouped = spend.groupby(["service", "component"], observed=True, sort=True)
    pair_of_row = grouped.ngroup().to_numpy()
    pairs = grouped.agg(usd=("spend_usd", "sum"), n=("account_id", "nunique")).reset_index()
    pairs["service"], pairs["component"] = pairs["service"].astype(str), pairs["component"].astype(str)
    pairs["bucket"] = pairs["service"].map(bucket_of)

    # Services below the coverage threshold share one LONG_TAIL coefficient, unless a prior covers them
    other = spend[(spend["bucket"] == "Other").to_numpy()]
    stats = other.groupby("service", observed=True).agg(spend=("spend_usd", "sum"), n_accounts=("account_id", "nunique"))
    stats.index = stats.index.astype(str)
    stats["share"] = stats["spend"] / max(stats["spend"].sum(), 1e-12)
    keep = set(stats.index[(stats["share"] >= cfg.coverage) & (stats["n_accounts"] >= cfg.min_accounts)])
    keep |= set(keep_services) & set(stats.index)
    keep |= {x for x in stats.index if ALWAYS_OWN_RE.search(x)}  # Bedrock and its models: never in the long tail
    del other

    # EC2 and S3 usage components; a small one joins its service's "other" component
    split = (pairs["component"] != "") & (pairs["bucket"] != "Other")
    pairs["feature"] = np.where(pairs["bucket"] != "Other", pairs["service"],
                                np.where(pairs["service"].isin(keep), pairs["service"], LONG_TAIL))
    pairs.loc[split, "feature"] = pairs.loc[split, "service"] + ":" + pairs.loc[split, "component"]
    service_mix = {}
    if split.any():
        sp = pairs[split]
        share = sp["usd"] / sp.groupby("service")["usd"].transform("sum")
        small = split & pairs.index.isin(sp.index[((share < cfg.coverage) | (sp["n"] < cfg.min_accounts))
                                                  & ~sp["feature"].str.endswith((":other", ":compute", ":xen", ":pg",
                                                                                 f":{OTHER_INSTANCES}"))])
        # Instance usage never joins "other", which also gets an Other-bucket coefficient (CROSS_BUCKET): a thin
        # high-memory or accelerated part would bring instance spend into the Other bucket's fit
        instance = pairs["component"].map(is_instance_component).to_numpy(bool)
        into = np.where(pairs["component"].str.contains(r"-xen(?:-|$)"), ":xen",  # Xen-era hardware stays apart
                        np.where(pairs["component"].str.contains(r"-pg(?:-|$)"), ":pg",  # and so do moved families
                                 np.where(pairs["component"].str.startswith("compute-")
                                          & ~pairs["component"].str.startswith("compute-hpc"), ":compute",
                                          np.where(instance, f":{OTHER_INSTANCES}", ":other"))))
        pairs.loc[small, "feature"] = pairs.loc[small, "service"] + into[small.to_numpy()]
        for svc, grp in pairs[split].groupby("service"):
            sh = grp.groupby("feature")["usd"].sum()
            service_mix[svc] = {f: round(float(v), 6) for f, v in (sh / sh.sum()).items()}

    # Row arrays: month, account, Region and bucket codes, feature index, spend
    names = sorted(set(pairs["feature"]))
    fidx = {f: i for i, f in enumerate(names)}
    f_row = pairs["feature"].map(fidx).to_numpy().astype(np.int32)[pair_of_row]
    del pair_of_row
    b_row = np.array([BUCKETS.index(b) for b in spend["bucket"].cat.categories], np.int32)[spend["bucket"].cat.codes.to_numpy()]
    m_cat, a_cat, r_cat = (spend[c].cat for c in ("month", "account_id", "region"))
    m_row, a_row, r_row = (c.codes.to_numpy().astype(np.int32) for c in (m_cat, a_cat, r_cat))
    component_feature = {f"{a}:{b}": f for a, b, f in zip(pairs["service"], pairs["component"], pairs["feature"]) if b}

    # EC2 instances by normalized instance-hours, the unit AWS allocates their carbon by. Each hour is valued at
    # the average list price per normalized hour of its Region and feature, so a Region's feature keeps its total
    # spend and its kg per $ meaning, while accounts are compared by hours rather than by what their instances cost
    hour_price, hours_share = None, 0.0
    if cfg.components and "normalized_hours" in spend:
        nh = spend["normalized_hours"].fillna(0).to_numpy(float)
        nu = spend["normalized_hours_usd"].fillna(0).to_numpy(float)
        inst = (nh > 0) & (nu > 0)
        if inst.any():
            n_r, n_f = len(r_cat.categories), len(names)
            cell = r_row[inst].astype(np.int64) * n_f + f_row[inst]
            h = np.bincount(cell, weights=nh[inst], minlength=n_r * n_f)
            u = np.bincount(cell, weights=nu[inst], minlength=n_r * n_f)
            if cfg.ec2_unit == "hours":
                price = np.divide(u, h, out=np.zeros_like(u), where=h > 0)
                usd = usd.copy()
                usd[inst] = np.maximum(usd[inst] - nu[inst], 0.0) + nh[inst] * price[cell]
                hours_share = round(float(nu[inst].sum() / max(usd[b_row == BUCKETS.index("EC2")].sum(), 1e-12)), 4)
            hf, uf = h.reshape(n_r, n_f), u.reshape(n_r, n_f)
            overall = np.divide(uf.sum(axis=0), hf.sum(axis=0), out=np.zeros(n_f), where=hf.sum(axis=0) > 0)
            at_overall = (hf * overall[None, :]).sum(axis=1)  # each Region's hours at the all-Region prices
            region_names = [str(r) for r in r_cat.categories]
            hour_price = {
                "features": {names[j]: {"all": round(float(overall[j]), 6)}
                             | {region_names[r]: round(float(uf[r, j] / hf[r, j]), 6) for r in np.flatnonzero(hf[:, j] > 0)}
                             for j in np.flatnonzero(hf.sum(axis=0) > 0)},
                "region_index": {region_names[r]: round(float(uf[r].sum() / at_overall[r]), 4)
                                 for r in np.flatnonzero(at_overall > 0)},
            }
        del nh, nu
    elif cfg.ec2_unit == "hours" and cfg.components and (spend["service"] == "AmazonEC2").any():
        log.info("spend.csv has no normalized instance-hours: EC2 is fitted on dollars. Rerun pull with the same "
                 "--start and --end (and --skip-carbon): it rebuilds the file from the saved pages")
    if split.any() and cfg.components and cfg.cross_bucket:
        # also offered to another bucket: the fit decides where their carbon is reported
        n0, take, add_f, add_b = len(f_row), [], [], []
        for f, b in CROSS_BUCKET.items():
            if f not in fidx:
                continue
            fidx[f"{f}@{b}"] = len(names)
            names.append(f"{f}@{b}")
            rows = np.flatnonzero(f_row[:n0] == fidx[f])
            take.append(rows)
            add_f.append(np.full(len(rows), fidx[f"{f}@{b}"], np.int32))
            add_b.append(np.full(len(rows), BUCKETS.index(b), np.int32))
        if take:
            ii = np.concatenate(take)
            f_row, b_row = np.concatenate([f_row, *add_f]), np.concatenate([b_row, *add_b])
            m_row, a_row, r_row = (np.concatenate([v, v[ii]]) for v in (m_row, a_row, r_row))
            usd = np.concatenate([usd, usd[ii]])
    NB, NR, NA = len(BUCKETS), len(r_cat.categories), len(a_cat.categories)

    # Regional services: one feature per Region holding at least 2% of their spend in 3 accounts or more
    if cfg.regional:
        region_names = np.asarray(r_cat.categories, object)
        for i, f in enumerate(list(names)):
            if f == LONG_TAIL or bucket_of(f) != "Other" or not REGIONAL_RE.search(f):
                continue
            rows = np.flatnonzero(f_row == i)
            if not len(rows):
                continue
            usd_r = np.bincount(r_row[rows], weights=usd[rows], minlength=NR)
            acc_r = np.bincount(np.unique(r_row[rows].astype(np.int64) * NA + a_row[rows]) // NA, minlength=NR)
            own = (usd_r >= 0.02 * usd_r.sum()) & (acc_r >= 3)
            lut = np.full(NR, -1, np.int32)
            for rc in np.flatnonzero(usd_r > 0):
                name = f"{f}/{region_names[rc] if own[rc] else REGIONAL_OTHER}"
                if name not in fidx:
                    fidx[name] = len(names)
                    names.append(name)
                lut[rc] = fidx[name]
            f_row[rows] = lut[r_row[rows]]
            sh = {}
            for rc in np.flatnonzero(usd_r > 0):
                sh[names[lut[rc]]] = sh.get(names[lut[rc]], 0.0) + float(usd_r[rc] / usd_r.sum())
            service_mix[f] = {k: round(v, 6) for k, v in sh.items()}
        used = np.unique(f_row)  # drop the features now spread over their Regions
        remap = np.full(len(names), -1, np.int32)
        remap[used] = np.arange(len(used))
        names, f_row = [names[i] for i in used], remap[f_row]
        fidx = {f: i for i, f in enumerate(names)}

    # Amortization test: EC2 instance features get one coefficient per period ("AmazonEC2:highmem-xen#2024H1")
    # A period with too few accounts or too little spend for the feature stays in its leftover coefficient
    if cfg.period_months > 0:
        plab = np.array([period_label(str(x), cfg.period_months) for x in m_cat.categories], object)
        lab_row = plab[m_row]
        on_ec2 = b_row == BUCKETS.index("EC2")
        period_usd = {lab: float(usd[on_ec2 & (lab_row == lab)].sum()) for lab in set(plab)}
        for i, f in enumerate(list(names)):
            part = f.split(":", 1)[1] if f.startswith("AmazonEC2:") and "@" not in f else ""
            if not part or not (is_instance_component(part) or part in family_group):
                continue
            rows = np.flatnonzero(f_row == i)
            labels = lab_row[rows]
            for lab in sorted(set(labels)):
                sel = rows[labels == lab]
                if np.unique(a_row[sel]).size < cfg.min_accounts or usd[sel].sum() < cfg.coverage * period_usd[lab]:
                    continue
                name = f"{f}#{lab}"
                fidx[name] = len(names)
                names.append(name)
                f_row[sel] = fidx[name]
        used = np.unique(f_row)
        remap = np.full(len(names), -1, np.int32)
        remap[used] = np.arange(len(used))
        names, f_row = [names[i] for i in used], remap[f_row]
        fidx = {f: i for i, f in enumerate(names)}

    key = ((m_row.astype(np.int64) * NA + a_row) * NR + r_row) * NB + b_row
    ukey, row_of = np.unique(key, return_inverse=True)
    del key, m_row, b_row, r_row

    # Feature table, in display order: bucket, then spend (LONG_TAIL last in its bucket)
    nf = len(names)
    f_usd = np.bincount(f_row, weights=usd, minlength=nf)
    f_acc = np.bincount(np.unique(f_row.astype(np.int64) * NA + a_row) // NA, minlength=nf)
    del a_row
    region_of_row = (ukey // NB) % NR
    global_code = list(r_cat.categories).index("global") if "global" in r_cat.categories else -1
    f_nonglobal = np.bincount(f_row, weights=(region_of_row[row_of] != global_code).astype(float), minlength=nf)
    fstats = pd.DataFrame({"bucket": [bucket_of(f) if f != LONG_TAIL else "Other" for f in names], "feature": names,
                           "spend_usd": f_usd, "n_accounts": f_acc.astype(int)})
    fstats["share_of_bucket"] = fstats["spend_usd"] / fstats.groupby("bucket")["spend_usd"].transform("sum")
    fstats["bucket_order"] = fstats["bucket"].map({b: i for i, b in enumerate(BUCKETS)})
    fstats["is_tail"] = fstats["feature"] == LONG_TAIL
    fstats = fstats.sort_values(["bucket_order", "is_tail", "spend_usd"], ascending=[True, True, False])
    position = np.empty(nf, np.int64)
    position[fstats.index.to_numpy()] = np.arange(nf)  # old feature index -> display position
    features = fstats["feature"].tolist()
    global_only = dict(zip(names, f_nonglobal == 0))
    fstats = fstats.reset_index(drop=True)

    # Rows kept: enough spend, and an account-month AWS reports carbon for; X is built for those only
    row_total = np.bincount(row_of, weights=usd, minlength=len(ukey))
    info = {"rows_with_spend": int(len(ukey)), "list_price_share": round(list_share, 4), "ec2_spend_in_hours": hours_share,
            "waf_basis": waf_basis}
    keep_rows = row_total >= cfg.min_spend
    info["rows_below_min_spend"] = int((~keep_rows).sum())
    cells = pd.DataFrame({
        "month": np.asarray(m_cat.categories, object)[ukey // (NB * NR * NA)],
        "account_id": np.asarray(a_cat.categories, object)[(ukey // (NB * NR)) % NA],
        "region": np.asarray(r_cat.categories, object)[region_of_row],
        "bucket": np.asarray(BUCKETS, object)[ukey % NB],
    })
    idx = cells[keep_rows].reset_index(drop=True)
    carbon = carbon.astype({c: str for c in CARBON_TEXT})
    present = set(zip(carbon["month"], carbon["account_id"]))  # account-months AWS reports at all
    has_carbon = np.fromiter(((m, a) in present for m, a in zip(idx["month"], idx["account_id"])), bool, len(idx))
    info["rows_without_carbon_data"] = int((~has_carbon).sum())
    idx = idx[has_carbon].reset_index(drop=True)
    final = keep_rows.copy()
    final[keep_rows] = has_carbon
    dropped = pd.MultiIndex.from_frame(cells.loc[~final & (cells["bucket"] == "Other").to_numpy(), KEYS])
    del cells
    new_row = np.cumsum(final) - 1
    sel = final[row_of]
    X = np.bincount(new_row[row_of[sel]].astype(np.int64) * nf + position[f_row[sel]], weights=usd[sel],
                    minlength=int(final.sum()) * nf).reshape(int(final.sum()), nf)
    del row_of, f_row, usd, sel, ukey

    cagg = carbon.groupby(KEYS)[CARBON_COLS].sum()
    rows = pd.MultiIndex.from_frame(idx[KEYS])
    target = cagg.reindex(rows).fillna(0.0)
    unmatched = cagg.index.difference(rows)
    info["carbon_rows_without_spend"] = int(len(unmatched))
    info["kg_without_spend"] = float(cagg.loc[unmatched, "total_lbm_kg"].sum())
    info["kg_total"] = float(cagg["total_lbm_kg"].sum())

    scope_sum = target["scope1_kg"] + target["scope2_lbm_kg"] + target["scope3_lbm_kg"]
    if scope_sum.sum() > 0:
        gap = abs(target["total_lbm_kg"].sum() - scope_sum.sum()) / max(target["total_lbm_kg"].sum(), 1e-12)
        info["scope_sum_gap"] = float(gap)
        if gap > 0.01:
            log.warning("Scope 1+2+3 differs from total LBM by %.1f%%", 100 * gap)
        targets = {
            "scope2_lbm": target["scope2_lbm_kg"].to_numpy(float),
            "scope1_3_lbm": (target["scope1_kg"] + target["scope3_lbm_kg"]).to_numpy(float),
        }
    else:
        log.warning("No scope breakdown in carbon data; fitting total LBM as one group")
        targets = {"total_lbm": target["total_lbm_kg"].to_numpy(float)}

    # Model Regions: with split multipliers, the Other bucket's rows use "<Region>@Other"
    region_label = idx["region"].astype(str)
    if cfg.split_alpha:
        region_label = region_label.where(idx["bucket"] != "Other", region_label + OTHER_REGION_SUFFIX)
    regions = sorted(region_label.unique())
    rmap = {r: i for i, r in enumerate(regions)}
    info.update(rows_used=int(len(X)), accounts=int(idx["account_id"].nunique()),
                regions=len({r.split("@")[0] for r in regions}))

    # Other carbon per account and month over every Region, rows without spend included, for the
    # account-level fit: carbon reported in a Region where the account has no Other spend still counts
    acct_codes, acct_names = pd.factorize(idx["account_id"])
    mpos = {mth: i for i, mth in enumerate(months)}
    acct_month = acct_codes.astype(np.int64) * len(months) + idx["month"].map(mpos).to_numpy(np.int64)
    oc = cagg[cagg.index.get_level_values("bucket") == "Other"]
    oc = oc[~oc.index.isin(dropped)]  # rows left out for too little spend: their carbon is left out too
    oc = oc.groupby(level=["month", "account_id"]).sum()
    apos = {a: i for i, a in enumerate(acct_names)}
    ok = [(a in apos and mth in mpos) for mth, a in oc.index]
    oc = oc[ok]
    codes = np.array([apos[a] * len(months) + mpos[mth] for mth, a in oc.index], np.int64)
    size = len(acct_names) * len(months)
    if oc.empty:  # no Other carbon at all
        other_totals = {g: np.zeros(size) for g in targets}
    else:
        col = {"scope2_lbm": oc["scope2_lbm_kg"], "scope1_3_lbm": oc["scope1_kg"] + oc["scope3_lbm_kg"],
               "total_lbm": oc["total_lbm_kg"]}
        other_totals = {g: np.bincount(codes, weights=col[g].to_numpy(float), minlength=size) for g in targets}
    own = np.array(["@" not in f for f in features])
    return Dataset(
        X=X,
        targets=targets,
        bucket=idx["bucket"].to_numpy(),
        ridx=region_label.map(rmap).to_numpy(int),
        account=idx["account_id"].to_numpy(),
        row_spend=X[:, own].sum(axis=1),
        row_total=X.sum(axis=1),
        regions=regions,
        features=features,
        feature_bucket=fstats["bucket"].tolist(),
        feature_global=[bool(global_only.get(f, False)) or (bucket_of(f) == "Other" and f != LONG_TAIL
                                                             and bool(REGIONLESS_RE.search(feature_base(f))))
                        for f in features],
        feature_stats=fstats.drop(columns=["bucket_order", "is_tail"]),
        region_accounts=idx.assign(region=region_label).groupby("region")["account_id"].nunique().to_dict(),
        months=months,
        model_version=version,
        price_basis=price_basis,
        info=info,
        service_mix=service_mix,
        acct_month=acct_month,
        other_totals=other_totals,
        hour_price=hour_price,
        component_feature=component_feature,
        feature_group=_feature_groups(features, family_group),
        grid=load_grid() if grid is None else grid,
    )


# ---------------------------------------------------------------------------
# Estimation
# ---------------------------------------------------------------------------

def _rel_change(new, old):
    return float(np.max(np.abs(new - old) / np.maximum(np.abs(old), 1e-12))) if old.size else 0.0


def _prior_offsets(alpha, beta, prior):
    """Company scale u and level o that line its coefficients up with the pooled (log) values."""
    def wmean(v, w):
        return float((v * w).sum() / w.sum()) if w.sum() > 0 else 0.0

    ok_a = prior["mA"] & np.isfinite(alpha) & (alpha > 0)
    u = wmean(np.log(alpha[ok_a]) - prior["pA"][ok_a], 1 / prior["vA"][ok_a]) if ok_a.any() else 0.0
    ok_b = prior["mB"] & ~prior["gB"] & (beta > 0)  # global-only services carry no Region scale
    o = wmean(np.log(beta[ok_b]) - prior["pB"][ok_b], 1 / prior["vB"][ok_b]) if ok_b.any() else 0.0
    return u, o


def fit_bilinear(X, y, ridx, w, region_spend, ridge, alpha_shrink, alpha0,
                 alpha_start=None, beta_init=None, prior=None, fixed=None, alpha_rows=None, groups=None,
                 unscaled=None, fused=None, region_prior=None, max_iter=100, tol=1e-6):
    """Alternating non-negative least squares for y ~ alpha[ridx] * (X @ beta).

    Without a prior, beta is shrunk lightly towards the pooled intensity and alpha towards the
    EC2-based starting value alpha0. With a prior, covered services and Regions are shrunk towards
    the pooled values instead, with a strength set by the pooled uncertainty and the data noise.
    Regions marked `fixed` (the "global" pseudo-Region) keep alpha = 1: their multiplier cannot be
    told apart from their services' intensity, so those services carry the whole intensity.
    With `alpha_rows`, each Region's multiplier is fitted on those rows only (EC2 and S3, reported
    where they run), while the services are fitted on every row. `groups` = (group per Region, group per
    service) for multipliers that only meet their own services (the Other bucket's): each group's
    multipliers are normalized on their own, since its scale and its services' cannot be told apart.
    Services marked `unscaled` take no multiplier: y ~ alpha * (X_s @ beta_s) + X_u @ beta_u.
    `fused` = ([(feature indices, their spend weights)], spread, design effect): each feature of a set is pulled
    towards the set's spend-weighted average, as by a prior of that relative spread, against the fit's own noise
    (inflated by the design effect, rows per account, since an account's errors persist across its rows). A
    well-measured feature barely moves; a sparse one leans on its siblings (EC2 families within a component).
    `region_prior` = (target per Region, relative spread per Region, accounts per Region): each multiplier is
    pulled towards its target as by a prior of that spread, against the noise of the Region's own rows and its
    number of accounts, so a Region with few accounts or a poor fit leans on its grid intensity and price level.
    """
    n_regions, p = len(region_spend), X.shape[1]
    fixed = np.zeros(n_regions, bool) if fixed is None else np.asarray(fixed, bool)
    alpha = (alpha0 if alpha_start is None else alpha_start).copy()
    alpha[fixed] = 1.0
    beta = np.zeros(p) if beta_init is None else beta_init.copy()
    free_spend = np.where(fixed, 0.0, region_spend)
    rg, fg = (np.zeros(n_regions, int), np.zeros(p, int)) if groups is None else (np.asarray(groups[0]), np.asarray(groups[1]))

    def group_scale(a):
        """Spend-weighted mean multiplier of each Region's group, per Region and per service."""
        k = np.ones(int(rg.max()) + 1)
        for gi in range(len(k)):
            tot = free_spend[rg == gi].sum()
            v = float((free_spend[rg == gi] * a[rg == gi]).sum() / tot) if tot > 0 else 1.0
            k[gi] = v if v > 0 else 1.0
        return k[rg], k[np.minimum(fg, len(k) - 1)]

    ec2_prior = np.where(fixed, 1.0, alpha0 / group_scale(alpha0)[0])
    u = o = 0.0
    # Sufficient statistics per Region, computed once: every step below needs only these
    Gr, hr = np.zeros((n_regions, p, p)), np.zeros((n_regions, p))
    Ga, ha = (Gr, hr) if alpha_rows is None else (np.zeros((n_regions, p, p)), np.zeros((n_regions, p)))
    yya, na = np.zeros(n_regions), np.zeros(n_regions)  # each multiplier's own rows: sum of w y^2, count
    for r in np.unique(ridx[w > 0]):
        m = (ridx == r) & (w > 0)
        Xm = X[m]
        Xw = Xm * w[m][:, None]
        Gr[r], hr[r] = Xw.T @ Xm, Xw.T @ y[m]
        sel = np.ones(int(m.sum()), bool)
        if alpha_rows is not None and alpha_rows[r] is not None:
            sel = alpha_rows[r][m]
            Ga[r], ha[r] = Xw[sel].T @ Xm[sel], Xw[sel].T @ y[m][sel]
        elif alpha_rows is not None:
            Ga[r], ha[r] = Gr[r], hr[r]
        yya[r], na[r] = float((w[m][sel] * y[m][sel] ** 2).sum()), float(sel.sum())
        del Xm, Xw
    unsc = np.zeros(p, bool) if unscaled is None else np.asarray(unscaled, bool)
    if fused or region_prior is not None:
        yy, n_rows = float((w * y * y).sum()), int((w > 0).sum())
    G = np.zeros((p, p))
    it = 0
    for it in range(1, max_iter + 1):
        if prior is not None:
            u, o = _prior_offsets(alpha, beta, prior)

        # beta step: weighted NNLS with a per-service penalty
        S = np.where(unsc[None, :], 1.0, alpha[:, None])  # each Region's scale for each service
        G = np.einsum("ri,rj,rij->ij", S, S, Gr) if unsc.any() else np.einsum("r,rij->ij", alpha * alpha, Gr)
        h = np.einsum("ri,ri->i", S, hr)
        denom = float(G.sum())  # sum of w * (alpha * row spend)^2
        beta0 = float(h.sum()) / denom if denom > 0 else 0.0
        diag = np.diag(G).copy()
        floor = 1e-6 * (diag.mean() if diag.mean() > 0 else 1.0)  # services absent from this sample
        lam = ridge * diag + floor  # relative ridge: proportional to each service's own information
        target = np.full(p, beta0)
        if prior is not None:
            bp = np.exp(prior["pB"] + o + np.where(prior["gB"], u, 0.0))
            lp = prior["sigma2_b"] / np.maximum(bp ** 2 * prior["vB"], 1e-300)
            lam = np.where(prior["mB"], lp + floor, lam)
            target = np.where(prior["mB"], bp, target)
        Gp = G + np.diag(lam)
        if fused and it > 1:  # from the second pass: needs a fit to measure the noise against
            sets, spread, deff = fused
            ssr = max(yy - 2 * float(beta @ h) + float(beta @ G @ beta), 0.0)
            sigma2 = deff * ssr / max(n_rows - p, 1)
            for idx, v in sets:
                mean = float(v @ beta[idx])
                if mean > 0:
                    A = np.eye(len(idx)) - np.outer(np.ones(len(idx)), v)
                    # capped at 100 times the set's information: as good as equal, still well-conditioned
                    lam_g = min(sigma2 / (spread * mean) ** 2, 100.0 * float(diag[idx].max()))
                    Gp[np.ix_(idx, idx)] += lam_g * (A.T @ A)
        hp = h + lam * target
        try:
            R = np.linalg.cholesky(Gp).T
        except np.linalg.LinAlgError:
            R = np.linalg.cholesky(Gp + 1e-9 * np.trace(Gp) / p * np.eye(p)).T
        beta_new, _ = nnls(R, np.linalg.solve(R.T, hp), maxiter=50 * p)

        # alpha step: closed form per Region, shrunk towards its prior
        bs, bu = np.where(unsc, 0.0, beta_new), np.where(unsc, beta_new, 0.0)
        num = ha @ bs - np.einsum("rij,i,j->r", Ga, bs, bu)
        den = np.einsum("rij,i,j->r", Ga, bs, bs)
        kappa = alpha_shrink * float(np.median(den[den > 0])) if (den > 0).any() else 0.0
        a_target, kap = ec2_prior.copy(), np.full(n_regions, kappa)
        if prior is not None:
            ap = np.exp(prior["pA"] + u)
            kp = prior["sigma2_a"] / np.maximum(ap ** 2 * prior["vA"], 1e-300)
            a_target = np.where(prior["mA"], ap, a_target)
            kap = np.where(prior["mA"], kp, kap)
        if region_prior is not None and (it > 1 or beta_init is not None):  # needs a fit to measure the noise against
            t_r, tau_r, acc_r = region_prior
            # each Region's residual variance on its multiplier's rows, at the current multiplier
            # sum w (y - a X bs - X bu)^2, with num = ha.bs - bs'Ga bu and den = bs'Ga bs
            ssr = yya - 2 * alpha * num + alpha ** 2 * den - 2 * np.einsum("ri,i->r", ha, bu) \
                + np.einsum("rij,i,j->r", Ga, bu, bu)
            sig_r = np.maximum(ssr, 0.0) / np.maximum(na - 1, 1)
            deff_r = na / np.maximum(acc_r, 1)  # an account's errors persist across its rows
            has = np.isfinite(t_r) & (t_r > 0) & ~fixed & (na > 0) & ((~prior["mA"]) if prior is not None else True)
            lam = sig_r * deff_r / np.maximum((tau_r * np.where(has, t_r, 1.0)) ** 2, 1e-300)
            a_target, kap = np.where(has, t_r, a_target), np.where(has, lam, kap)
        alpha_new = np.where(den + kap > 0, (num + kap * a_target) / np.maximum(den + kap, 1e-300), a_target)
        alpha_new = np.where(fixed, 1.0, np.maximum(alpha_new, 0.0))

        # normalization: spend-weighted mean of the real Regions' alpha = 1, per group
        k_r, k_f = group_scale(alpha_new)
        alpha_new, beta_new = np.where(fixed, 1.0, alpha_new / k_r), np.where(unsc, beta_new, beta_new * k_f)
        change = max(_rel_change(alpha_new, alpha), _rel_change(beta_new, beta))
        alpha, beta = alpha_new, beta_new
        if change < tol:
            break
    if prior is not None:
        u, o = _prior_offsets(alpha, beta, prior)
    return {"alpha": alpha, "beta": beta, "iters": it, "G": G, "u": u, "o": o}


def _weights(ds: Dataset, cfg: Settings):
    delta = float(np.median(ds.row_total)) if len(ds.row_total) else 1.0
    return 1.0 / np.power(ds.row_total + delta, cfg.weight_power)


def _alpha_init(ds: Dataset, y, mult):
    """Region multiplier from observed EC2 intensity, normalized to 1."""
    R = len(ds.regions)
    m = (ds.bucket == "EC2") & (mult > 0)
    num = np.bincount(ds.ridx[m], weights=y[m] * mult[m], minlength=R)
    den = np.bincount(ds.ridx[m], weights=ds.row_spend[m] * mult[m], minlength=R)
    if den.sum() <= 0 or num.sum() <= 0:
        return np.ones(R)
    a = np.where(den > 0, num / np.maximum(den, 1e-300), np.nan) / (num.sum() / den.sum())
    return np.where(np.isfinite(a) & (a > 0), a, 1.0)


ALPHA_MIN_SHARE = 0.10  # a Region's multiplier comes from its EC2 and S3 rows when they hold this share of its spend


def _alpha_rows(ds: Dataset, mult, cfg: Settings):
    """Per Region, the rows its multiplier is fitted on (None: all of them), or None throughout."""
    buckets = [b.strip() for b in str(cfg.alpha_buckets).split(",") if b.strip()]
    if not buckets or "all" in buckets:
        return None
    R = len(ds.regions)
    sel = np.isin(ds.bucket, buckets)
    spend = np.bincount(ds.ridx, weights=ds.row_spend * mult, minlength=R)
    own = np.bincount(ds.ridx[sel], weights=(ds.row_spend * mult)[sel], minlength=R)
    return [sel if spend[r] > 0 and own[r] >= ALPHA_MIN_SHARE * spend[r] else None for r in range(R)]


def fit_group(ds: Dataset, y, w, mult, cfg: Settings, prior=None, group=None):
    """Fit one scope group on the rows where mult > 0 (mult = row multiplicity)."""
    group = group or next((g for g, v in ds.targets.items() if v is y), None)
    m = mult > 0
    R = len(ds.regions)
    region_spend = np.bincount(ds.ridx[m], weights=ds.row_spend[m] * mult[m], minlength=R)
    a0 = _alpha_init(ds, y, mult)
    fixed = np.array([_is_global(r) for r in ds.regions])
    alpha_rows = _alpha_rows(ds, mult, cfg)
    groups = None
    if any(r.endswith(OTHER_REGION_SUFFIX) for r in ds.regions):
        groups = (np.array([r.endswith(OTHER_REGION_SUFFIX) for r in ds.regions], int),
                  np.array([b == "Other" for b in ds.feature_bucket], int))
    # Rows left out carry zero weight, which removes them from every sum without copying X
    args = (ds.X, y, ds.ridx, w * mult, region_spend, cfg.ridge, cfg.alpha_shrink, a0)
    unscaled = np.asarray(ds.feature_global, bool)
    fused = None
    if ds.feature_group and cfg.family_spread > 0:
        usd = ds.feature_stats["spend_usd"].to_numpy(float)
        sets = []
        for g in sorted(set(ds.feature_group.values())):
            idx = np.array([j for j, f in enumerate(ds.features) if ds.feature_group.get(f) == g])
            sets.append((idx, usd[idx] / max(usd[idx].sum(), 1e-12)))
        deff = float(m.sum()) / max(len(np.unique(ds.account[m])), 1)  # rows per account
        fused = (sets, cfg.family_spread, deff)
    res = fit_bilinear(*args, fixed=fixed, alpha_rows=alpha_rows, groups=groups, unscaled=unscaled, fused=fused)
    rp, calib = None, None
    if cfg.grid_prior and ds.grid:
        calib = calibrate_region_prior(ds, res["alpha"], region_spend, group, cfg, mult)
        if calib is not None:
            rp = (calib["target"], calib["tau"], calib["accounts"])
            res = fit_bilinear(*args, alpha_start=res["alpha"], beta_init=res["beta"], fixed=fixed, alpha_rows=alpha_rows,
                               groups=groups, unscaled=unscaled, fused=fused, region_prior=rp)
    if prior is not None:
        res = fit_bilinear(*args, alpha_start=res["alpha"], beta_init=res["beta"], prior=prior, fixed=fixed,
                           alpha_rows=alpha_rows, groups=groups, unscaled=unscaled, fused=fused, region_prior=rp)
    res["region_prior"] = calib
    alpha = np.where(region_spend > 0, res["alpha"], np.nan)  # Region absent from this sample
    beta = res["beta"]
    if cfg.other_level == "account":
        beta = _refit_other_by_account(ds, y, mult, alpha, beta, cfg, prior, res, group)
    return alpha, beta, res


GRID_TAU_FLOOR, GRID_TAU_CAP = 0.15, 1.0


def _grid_x(ds: Dataset, name: str, group: str) -> float:
    """What a Region's multiplier should scale with: scope 2 follows grid intensity / price level; scope 1 and 3,
    mostly hardware and buildings, follow 1 / price level. NaN when the Region is not in the grid table."""
    base = str(name).split("@")[0]
    if _is_global(base) or base not in (ds.grid or {}):
        return float("nan")
    ef, pidx = ds.grid[base]
    if not np.isfinite(pidx):  # no price table: your own list price per normalized hour, else none
        pidx = (ds.hour_price or {}).get("region_index", {}).get(base, 1.0)
    return (ef if group != "scope1_3_lbm" else 1.0) / max(pidx, 1e-6)


def calibrate_region_prior(ds: Dataset, alpha, region_spend, group, cfg: Settings, mult=None) -> dict | None:
    """Targets for the Region multipliers, from grid intensity and price level, scaled to the multipliers of the
    Regions you use well (spend-weighted, on the log scale), with the spread those Regions show around them.
    Separately for the Other bucket's own multipliers. None when fewer than 3 Regions are well measured."""
    m = mult > 0 if mult is not None else np.ones(len(ds.ridx), bool)
    acc = np.zeros(len(ds.regions))
    for r in np.unique(ds.ridx[m]):
        acc[r] = len(np.unique(ds.account[m & (ds.ridx == r)]))
    target, tau = np.full(len(ds.regions), np.nan), np.full(len(ds.regions), np.nan)
    out = {"k": {}, "spread": {}, "regions_used": {}, "all": {}}
    for part, suffix in (("main", ""), ("other", OTHER_REGION_SUFFIX)):
        idx = [r for r, n in enumerate(ds.regions) if n.endswith(OTHER_REGION_SUFFIX) == bool(suffix)]
        x = np.array([_grid_x(ds, ds.regions[r], group) for r in idx])
        a = np.asarray(alpha, float)[idx]
        well = np.isfinite(a) & (a > 0) & np.isfinite(x) & (x > 0) & (acc[idx] >= cfg.min_accounts)
        if well.sum() < 3:
            continue
        lr = np.log(a[well]) - np.log(x[well])
        wts = np.asarray(region_spend, float)[idx][well]
        k = float(np.average(lr, weights=wts if wts.sum() > 0 else None))
        spread = float(np.clip(np.sqrt(np.mean((lr - k) ** 2)), GRID_TAU_FLOOR, GRID_TAU_CAP))
        for j, r in enumerate(idx):
            if np.isfinite(x[j]) and x[j] > 0:
                target[r], tau[r] = np.exp(k) * x[j], spread
        for name in ds.grid:  # every Region of the table, for predict
            xv = _grid_x(ds, name + suffix, group)
            if np.isfinite(xv) and xv > 0:
                out["all"][name + suffix] = round(float(np.exp(k) * xv), 6)
        out["k"][part], out["spread"][part], out["regions_used"][part] = round(k, 6), round(spread, 4), int(well.sum())
    if not out["k"]:
        return None
    out["target"], out["tau"], out["accounts"] = target, tau, acc
    return out


def _penalized_nnls(G, h, lam, target):
    """argmin over beta >= 0 of beta'G beta - 2 h'beta + sum lam (beta - target)^2."""
    p = len(h)
    Gp, hp = G + np.diag(lam), h + lam * target
    try:
        R = np.linalg.cholesky(Gp).T
    except np.linalg.LinAlgError:
        R = np.linalg.cholesky(Gp + 1e-9 * np.trace(Gp) / max(p, 1) * np.eye(p)).T
    return nnls(R, np.linalg.solve(R.T, hp), maxiter=50 * max(p, 1))[0]


def _refit_other_by_account(ds: Dataset, y, mult, alpha, beta, cfg: Settings, prior=None, res=None, group=None):
    """The Other bucket's coefficients refitted on account-month totals, Region multipliers held fixed.

    AWS can report a service's carbon in another Region than the one it is billed in (Bedrock through
    cross-Region inference); per account and month, carbon and spend meet again wherever each landed.
    """
    rows = (ds.bucket == "Other") & (mult > 0)
    cols = np.array([j for j, b in enumerate(ds.feature_bucket) if b == "Other"], int)
    if not rows.any() or not len(cols):
        return beta
    a = np.where(np.isfinite(alpha), alpha, 1.0)[ds.ridx[rows]]
    regionless = np.asarray(ds.feature_global, bool)[cols]
    keys, k = np.unique(ds.acct_month[rows], return_inverse=True)
    K = len(keys)
    D = np.column_stack([np.bincount(k, weights=ds.X[rows, j] * (1.0 if regionless[c] else a), minlength=K)
                         for c, j in enumerate(cols)])
    totals = (ds.other_totals or {}).get(group)
    t = totals[keys] if totals is not None else np.bincount(k, weights=y[rows], minlength=K)
    m_k = np.bincount(k, weights=mult[rows], minlength=K) / np.maximum(np.bincount(k, minlength=K), 1)
    spend = np.bincount(k, weights=ds.row_total[rows], minlength=K)
    wk = m_k / np.power(spend + float(np.median(spend)), cfg.weight_power)
    Dw = D * wk[:, None]
    G, h = Dw.T @ D, Dw.T @ t
    diag = np.diag(G).copy()
    floor = 1e-6 * (diag.mean() if diag.mean() > 0 else 1.0)
    z = D.sum(axis=1)
    beta0 = float((wk * z * t).sum() / max(float((wk * z * z).sum()), 1e-300))
    lam, target = cfg.ridge * diag + floor, np.full(len(cols), beta0)
    if prior is not None and prior["mB"][cols].any():
        free = _penalized_nnls(G, h, lam, target)
        s2 = float((wk * (t - D @ free) ** 2).sum() / max(K - len(cols), 1))  # noise at this level
        u, o = (res or {}).get("u", 0.0), (res or {}).get("o", 0.0)
        bp = np.exp(prior["pB"][cols] + o + np.where(prior["gB"][cols], u, 0.0))
        lp = cfg.prior_strength * s2 / np.maximum(bp ** 2 * prior["vB"][cols], 1e-300)
        covered = prior["mB"][cols]
        lam, target = np.where(covered, lp + floor, lam), np.where(covered, bp, target)
    out = beta.copy()
    out[cols] = _penalized_nnls(G, h, lam, target)
    return out


def predict_rows(ds: Dataset, alpha, beta, rows):
    every = rows.dtype == bool and rows.all()
    a = alpha[ds.ridx] if every else alpha[ds.ridx[rows]]
    X = ds.X if every else ds.X[rows]
    g = np.asarray(ds.feature_global, bool)  # no Region multiplier
    return np.where(np.isfinite(a), a, 1.0) * (X @ np.where(g, 0.0, beta)) + X @ np.where(g, beta, 0.0)


# ---------------------------------------------------------------------------
# Prior from the pool
# ---------------------------------------------------------------------------

def load_prior_groups(prior_doc: dict, self_id: str | None) -> dict:
    """Pooled values per scope group; the leave-one-out version when self_id contributed."""
    if self_id and self_id in prior_doc.get("leave_one_out", {}):
        log.info("Using the pooled values computed without contributor '%s'", self_id)
        return prior_doc["leave_one_out"][self_id]
    if self_id:
        log.info("Contributor '%s' is not in the pool; using all pooled values", self_id)
    elif prior_doc.get("contributors"):
        log.warning("No --self given: if you contributed, your own data is counted twice")
    return prior_doc["scope_groups"]


def prior_arrays(ds: Dataset, group: dict, sigma2: tuple, strength: float = 1.0) -> dict:
    regs, svcs = group.get("regions", {}), group.get("services", {})

    def var(e):
        return max(e["se"], SE_FLOOR) ** 2 + e["tau"] ** 2

    # a pooled service is used only when it is global-only in the pool exactly when it is here
    same_kind = [f in svcs and bool(svcs[f].get("global_only", False)) == bool(gl)
                 for f, gl in zip(ds.features, ds.feature_global)]
    return {
        "pA": np.array([regs[r]["log_alpha"] if r in regs else 0.0 for r in ds.regions]),
        "vA": np.array([var(regs[r]) if r in regs else 1.0 for r in ds.regions]),
        "mA": np.array([r in regs and not _is_global(r) for r in ds.regions]),
        "pB": np.array([svcs[f]["log_beta"] if f in svcs else 0.0 for f in ds.features]),
        "vB": np.array([var(svcs[f]) if f in svcs else 1.0 for f in ds.features]),
        "mB": np.array(same_kind),
        "gB": np.array(ds.feature_global, bool),
        "sigma2_b": strength * sigma2[0],  # strength scales the prior's precision
        "sigma2_a": strength * sigma2[1],
    }


def effective_noise(ds: Dataset, G, beta, beta_draws):
    """Noise levels that make the least-squares precision match the bootstrap spread.

    Rows of one account are correlated, and differently for each service, so the raw least-squares
    precision is too high. Each service gets the noise level its own bootstrap implies; services
    the bootstrap cannot measure, and the Region multipliers, get the median level.
    Returns (per-service vector, scalar), or None.
    """
    v = np.nanvar(beta_draws, axis=0, ddof=1)
    d = np.diag(np.linalg.pinv(G))
    zero_share = np.mean(np.nan_to_num(beta_draws) <= 0, axis=0)
    ok = (np.array(ds.features) != LONG_TAIL) & (beta > 0) & (v > 0) & (d > 0) & (zero_share < 0.05)
    if not ok.any():
        return None
    s = np.where(ok, v / np.where(d > 0, d, 1.0), np.nan)
    med = float(np.nanmedian(s))
    return np.where(ok, s, med), med


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def account_wape(accounts, actual, pred) -> float:
    df = pd.DataFrame({"a": accounts, "y": actual, "p": pred}).groupby("a").sum()
    total = df["y"].sum()
    return float((df["p"] - df["y"]).abs().sum() / total) if total > 0 else float("nan")


def cross_validate(ds: Dataset, cfg: Settings, w, priors=None) -> dict:
    priors = priors or {}
    rng = np.random.default_rng(cfg.seed)
    accounts = np.unique(ds.account)
    rng.shuffle(accounts)
    folds = np.array_split(accounts, min(cfg.folds, len(accounts)))
    n, R = len(ds.row_spend), len(ds.regions)
    other = ds.bucket == "Other"
    pred_model = {g: np.zeros(n) for g in ds.targets}
    pred_base = {g: np.zeros(n) for g in ds.targets}
    for fold in folds:
        test = np.isin(ds.account, fold)
        train = ~test
        for g, y in ds.targets.items():
            alpha, beta, _ = fit_group(ds, y, w, train.astype(float), cfg, priors.get(g))
            pred_model[g][test] = predict_rows(ds, alpha, beta, test)
            # baseline: Other emissions / Other spend per Region, on the training folds
            tr = train & other
            num = np.bincount(ds.ridx[tr], weights=y[tr], minlength=R)
            den = np.bincount(ds.ridx[tr], weights=ds.row_spend[tr], minlength=R)
            pooled = num.sum() / den.sum() if den.sum() > 0 else 0.0
            ratio = np.where(den > 0, num / np.maximum(den, 1e-300), pooled)
            pred_base[g][test] = ratio[ds.ridx[test]] * ds.row_spend[test]
    out = {}
    for g, y in list(ds.targets.items()) + [("total_lbm", sum(ds.targets.values()))]:
        pm = pred_model[g] if g in pred_model else sum(pred_model.values())
        pb = pred_base[g] if g in pred_base else sum(pred_base.values())
        wm = account_wape(ds.account[other], y[other], pm[other])
        wb = account_wape(ds.account[other], y[other], pb[other])
        out[g] = {"other_wape_model": wm, "other_wape_baseline": wb,
                  "improvement": (1 - wm / wb) if wb and wb > 1e-6 else float("nan")}  # no gain over a perfect ratio
        for b in ("EC2", "S3"):  # the reported buckets on held-out accounts too
            mb = ds.bucket == b
            out[g][f"{b.lower()}_wape_holdout"] = account_wape(ds.account[mb], y[mb], pm[mb]) \
                if mb.any() and y[mb].sum() > 0 else float("nan")
    return out


def calibration(ds: Dataset, fits: dict, buckets=("EC2", "S3")) -> dict:
    """In-sample WAPE of account totals per bucket, total LBM."""
    rows = np.ones(len(ds.row_spend), bool)
    pred = sum(predict_rows(ds, a, b, rows) for a, b, _ in fits.values())
    actual = sum(ds.targets.values())
    out = {}
    for b in buckets:
        m = ds.bucket == b
        if m.any() and actual[m].sum() > 0:
            out[b] = account_wape(ds.account[m], actual[m], pred[m])
    return out


def bootstrap(ds: Dataset, cfg: Settings, w, priors=None) -> dict:
    priors = priors or {}
    rng = np.random.default_rng(cfg.seed + 1)
    accounts, acc_idx = np.unique(ds.account, return_inverse=True)
    draws = {g: {"alpha": [], "beta": []} for g in ds.targets}
    for i in range(cfg.bootstrap):
        counts = np.bincount(rng.integers(0, len(accounts), len(accounts)), minlength=len(accounts))
        mult = counts[acc_idx].astype(float)
        for g, y in ds.targets.items():
            alpha, beta, _ = fit_group(ds, y, w, mult, cfg, priors.get(g))
            draws[g]["alpha"].append(alpha)
            draws[g]["beta"].append(beta)
        if (i + 1) % 10 == 0:
            log.info("Bootstrap %d/%d", i + 1, cfg.bootstrap)
    return {g: {k: np.array(v) for k, v in d.items()} for g, d in draws.items()}


# ---------------------------------------------------------------------------
# Fit command
# ---------------------------------------------------------------------------

LOW_CONFIDENCE_FLOOR = 0.10  # an interval reaching under this share of its bucket's average intensity is "near zero"


def _low_confidence(ds: Dataset, fits: dict, draws: dict) -> np.ndarray:
    """Per feature: its 90% interval, both scope groups summed draw by draw, is wider than its estimate, and its
    upper end reaches a tenth of its bucket's spend-weighted average intensity. A coefficient confidently near
    zero (t2 after its move, S3 requests) is not low-confidence, however wide its interval relative to itself."""
    nf = len(ds.features)
    if not draws or any(g not in draws for g in fits):
        return np.zeros(nf, bool)
    point = sum(fits[g][1] for g in fits)
    tot = sum(np.asarray(draws[g]["beta"], float) for g in fits)
    lo, hi = np.nanpercentile(tot, [5, 95], axis=0)
    spend = ds.feature_stats.set_index("feature").reindex(ds.features)["spend_usd"].to_numpy(float)
    buckets = np.array(ds.feature_bucket)
    avg = {b: float(np.sum(point[buckets == b] * spend[buckets == b]) / max(np.sum(spend[buckets == b]), 1e-12))
           for b in set(buckets)}
    floor = np.array([LOW_CONFIDENCE_FLOOR * avg[b] for b in buckets])
    return np.isfinite(hi) & ((hi - lo) > np.maximum(point, 1e-12)) & (hi >= floor)


def _group_json(alpha, beta, draws):
    return {
        "alpha": [_num(a) for a in alpha],
        "beta": [float(b) for b in beta],
        "alpha_draws": [[_num(a) for a in row] for row in draws.get("alpha", [])],
        "beta_draws": [[float(b) for b in row] for row in draws.get("beta", [])],
    }


def run_fit(ds: Dataset, cfg: Settings, out_dir: Path, prior_doc: dict | None = None, self_id: str | None = None) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    w = _weights(ds, cfg)
    full = np.ones(len(ds.row_spend))

    own = {g: fit_group(ds, y, w, full, cfg) for g, y in ds.targets.items()}
    log.info("Fitted %s on own data", ", ".join(ds.targets))
    log.info("Cross-validating on %d account folds", cfg.folds)
    cv_own = cross_validate(ds, cfg, w)
    own_draws = bootstrap(ds, cfg, w) if cfg.bootstrap > 0 else {}

    fits, draws, cv, priors, prior_groups = own, own_draws, cv_own, {}, {}
    if prior_doc is not None:
        if prior_doc.get("carbon_model_version") != ds.model_version:
            raise SystemExit(f"Prior is for carbon model {prior_doc.get('carbon_model_version')}, data is {ds.model_version}")
        if cfg.prior_strength < 0:
            raise SystemExit("--prior-strength cannot be negative")
        if cfg.bootstrap < 20:
            raise SystemExit("--prior needs at least 20 bootstrap draws to weigh your data against the pool")
        prior_groups = load_prior_groups(prior_doc, self_id)
        for g in ds.targets:
            if g not in prior_groups:
                continue
            s2 = effective_noise(ds, own[g][2]["G"], own[g][1], own_draws[g]["beta"])
            if s2 is None:
                log.warning("No well-identified service in %s; prior not applied there", g)
                continue
            priors[g] = prior_arrays(ds, prior_groups[g], s2, cfg.prior_strength)
        log.info("Refitting with the pooled prior on %s", ", ".join(priors) or "nothing")
        fits = {g: fit_group(ds, y, w, full, cfg, priors.get(g)) for g, y in ds.targets.items()}
        cv = cross_validate(ds, cfg, w, priors)
        draws = bootstrap(ds, cfg, w, priors) if cfg.bootstrap > 0 else {}

    cal = calibration(ds, fits)

    coef_rows, region_rows = [], []
    fstats = ds.feature_stats.set_index("feature")
    region_spend = pd.Series(ds.row_spend).groupby(ds.ridx).sum()
    low = _low_confidence(ds, fits, draws)
    for g, (alpha, beta, _) in fits.items():
        bd = draws.get(g, {}).get("beta")
        ad = draws.get(g, {}).get("alpha")
        for j, f in enumerate(ds.features):
            lo, hi = np.nanpercentile(bd[:, j], [5, 95]) if bd is not None else (np.nan, np.nan)
            coef_rows.append({
                "scope_group": g, "feature": f, "bucket": ds.feature_bucket[j],
                "beta_kg_per_usd": beta[j], "ci5": lo, "ci95": hi,
                "low_confidence": bool(low[j]),
                "in_prior": bool(g in priors and priors[g]["mB"][j]),
                "spend_usd": fstats.loc[f, "spend_usd"], "share_of_bucket": fstats.loc[f, "share_of_bucket"],
                "n_accounts": int(fstats.loc[f, "n_accounts"]),
            })
        for r, name in enumerate(ds.regions):
            ok = ad is not None and np.isfinite(ad[:, r]).any()
            lo, hi = np.nanpercentile(ad[:, r], [5, 95]) if ok else (np.nan, np.nan)
            region_rows.append({
                "scope_group": g, "region": name, "alpha": alpha[r], "ci5": lo, "ci95": hi,
                "spend_usd": float(region_spend.get(r, 0.0)), "n_accounts": int(ds.region_accounts.get(name, 0)),
            })
    coefs = pd.DataFrame(coef_rows)
    coefs.to_csv(out_dir / "coefficients.csv", index=False)
    pd.DataFrame(region_rows).to_csv(out_dir / "regions.csv", index=False)

    inten = []  # kgCO2e per list-price USD, Region x service
    for r, name in enumerate(ds.regions):
        for j, f in enumerate(ds.features):
            row = {"region": name, "feature": f, "bucket": ds.feature_bucket[j]}
            for g, (alpha, beta, _) in fits.items():
                row[f"{g}_kg_per_usd"] = (alpha[r] if np.isfinite(alpha[r]) else 1.0) * beta[j]
            row["total_kg_per_usd"] = sum(row[f"{g}_kg_per_usd"] for g in fits)
            inten.append(row)
    pd.DataFrame(inten).to_csv(out_dir / "intensity.csv", index=False)

    low_conf = sorted(set(coefs.loc[coefs["low_confidence"], "feature"]))
    total_cv = cv.get("total_lbm", {})
    improvement = total_cv.get("improvement", np.nan)
    verdict = {
        "improvement_vs_baseline": _num(improvement),
        "passes_improvement": bool(np.isfinite(improvement) and improvement >= cfg.min_improvement),
        "calibration_wape": {k: _num(v) for k, v in cal.items()},
        "passes_calibration": all(v <= cfg.max_calibration_wape for v in cal.values()),
        "low_confidence_features": low_conf,
    }
    validation = {
        "cross_validation": {g: {k: _num(v) for k, v in d.items()} for g, d in cv_own.items()},
        "acceptance": verdict,
        "data": ds.info,
    }
    if priors:
        validation["cross_validation_with_prior"] = {g: {k: _num(v) for k, v in d.items()} for g, d in cv.items()}
        wo, wp = cv_own["total_lbm"]["other_wape_model"], cv["total_lbm"]["other_wape_model"]
        validation["prior_gain"] = _num(1 - wp / wo) if wo else None
    (out_dir / "validation.json").write_text(json.dumps(validation, indent=2))

    groups = {}
    for g, (alpha, beta, res) in fits.items():
        groups[g] = _group_json(alpha, beta, draws.get(g, {}))
        if g in priors:  # pooled values for services and Regions this company has no data on
            pg = prior_groups[g]
            groups[g]["prior_only_services"] = {
                s: {"beta": float(np.exp(e["log_beta"] + res["o"] + (res["u"] if e.get("global_only") else 0.0))),
                    "log_sd": float(math.hypot(e["se"], e["tau"])), "global_only": bool(e.get("global_only", False))}
                for s, e in pg.get("services", {}).items() if s not in ds.features
            }
            groups[g]["prior_only_regions"] = {
                r: {"alpha": float(np.exp(e["log_alpha"] + res["u"])), "log_sd": float(math.hypot(e["se"], e["tau"]))}
                for r, e in pg.get("regions", {}).items() if r not in ds.regions and not _is_global(r)
            }
    model = {
        "script_version": SCRIPT_VERSION,
        "carbon_model_version": ds.model_version,
        "price_basis": ds.price_basis,
        "waf_basis": ds.info.get("waf_basis", "list"),
        "window": [ds.months[0], ds.months[-1]],
        "months": len(ds.months),
        "accounts": ds.info["accounts"],
        "features": ds.features,
        "feature_bucket": dict(zip(ds.features, ds.feature_bucket)),
        "feature_accounts": {f: int(fstats.loc[f, "n_accounts"]) for f in ds.features},
        "feature_spend": {f: round(float(fstats.loc[f, "spend_usd"]), 2) for f in ds.features},
        "feature_global_only": dict(zip(ds.features, map(bool, ds.feature_global))),
        "service_mix": ds.service_mix or {},
        "ec2_hour_price": ds.hour_price,
        "region_prior": {g: {k: v for k, v in (f[2].get("region_prior") or {}).items() if k in ("k", "spread", "regions_used", "all")}
                         for g, f in own.items()},
        "component_feature": ds.component_feature or {},
        "feature_group": ds.feature_group or {},
        "regions": ds.regions,
        "region_accounts": {r: int(n) for r, n in ds.region_accounts.items()},
        "low_confidence_features": low_conf,
        "holdout_wape_own": {"model": _num(cv_own["total_lbm"]["other_wape_model"]),
                             "baseline": _num(cv_own["total_lbm"]["other_wape_baseline"])},
        "settings": asdict(cfg),
        "prior": None if not priors else {"contributors": len(prior_doc.get("contributors", [])), "self": self_id,
                                          "groups": sorted(priors)},
        "groups": groups,
        "groups_own": {g: _group_json(a, b, own_draws.get(g, {})) for g, (a, b, _) in own.items()} if priors else None,
    }
    (out_dir / "model.json").write_text(json.dumps(model))
    return validation


def print_summary(ds: Dataset, validation: dict, cfg: Settings):
    pct = lambda x: "n/a" if x is None else f"{100 * x:.1f}%"
    ok = lambda b: "PASS" if b else "FAIL"
    cv = validation["cross_validation"].get("total_lbm", {})
    acc = validation["acceptance"]
    print(f"\nWindow {ds.months[0]} to {ds.months[-1]}, carbon model {ds.model_version}, price basis {ds.price_basis}: "
          f"{ds.info['accounts']} accounts, {ds.info['regions']} Regions, {len(ds.features)} services, {ds.info['rows_used']} rows")
    print(f"Emissions without matching spend: {pct(ds.info['kg_without_spend'] / max(ds.info['kg_total'], 1e-12))} of the total")
    if cfg.ec2_unit == "hours":
        print(f"EC2 instances by normalized instance-hours: {pct(ds.info.get('ec2_spend_in_hours'))} of EC2 spend"
              + ("" if ds.hour_price else " (the spend file has none: rerun pull)"))
    print(f"Holdout WAPE, Other bucket, total LBM: model {pct(cv.get('other_wape_model'))} "
          f"vs baseline {pct(cv.get('other_wape_baseline'))}")
    if "cross_validation_with_prior" in validation:
        cp = validation["cross_validation_with_prior"]["total_lbm"]
        print(f"  with the pooled prior: {pct(cp.get('other_wape_model'))} ({pct(validation.get('prior_gain'))} lower)")
    print(f"Improvement on the baseline: {pct(acc['improvement_vs_baseline'])} [{ok(acc['passes_improvement'])}, "
          f"target {pct(cfg.min_improvement)}]")
    for b, v in acc["calibration_wape"].items():
        held = cv.get(f"{b.lower()}_wape_holdout")
        print(f"{b} in-sample WAPE: {pct(v)} [{ok(v is not None and v <= cfg.max_calibration_wape)}, "
              f"target under {pct(cfg.max_calibration_wape)}]" + (f"; on held-out accounts {pct(held)}" if held is not None else ""))
    if acc["low_confidence_features"]:
        print("Low-confidence services: " + ", ".join(acc["low_confidence_features"]))


# ---------------------------------------------------------------------------
# Diagnose command
# ---------------------------------------------------------------------------

DIAGNOSE_SPECS = [  # label, settings that differ from the defaults
    ("whole services", {"components": False, "cross_bucket": False}),
    ("components, one multiplier set", {"alpha_buckets": "all", "split_alpha": False, "ec2_era": False,
                                        "ec2_migration": False}),
    ("components, Other's own multipliers", {"ec2_era": False, "ec2_migration": False}),
    ("same, Xen-era instances apart", {"ec2_migration": False}),
    ("same, Xen apart, migration dated", {}),
    ("same, by launch period", {"ec2_split": "launch"}),
    ("same, Xen apart, by family age", {"ec2_split": "age"}),
]
DIAGNOSE_KEYS = ("components", "cross_bucket", "alpha_buckets", "other_level", "split_alpha", "ec2_unit", "ec2_split",
                 "ec2_era", "ec2_migration", "moved", "family_spread")
PREPARE_KEYS = ("components", "cross_bucket", "other_level", "split_alpha", "ec2_unit", "ec2_split", "ec2_era",
                "ec2_migration", "moved")
DIAGNOSE_POWERS = (0.5, 1.0, 0.0)  # the default first


def diagnose(carbon: pd.DataFrame, spend: pd.DataFrame, cfg: Settings, grid=None) -> str:
    """Compare model specifications on the same data, quickly: one fit and one cross-validation each."""
    from dataclasses import replace

    pct = lambda x: "  n/a" if x is None or not np.isfinite(x) else f"{100 * x:4.0f}%"
    lines = []
    say = lines.append

    base_cfg = replace(cfg, components=False, cross_bucket=False)
    ds0 = prepare(carbon, spend, base_cfg, grid=grid)
    say(f"Window {ds0.months[0]} to {ds0.months[-1]}, carbon model {ds0.model_version}: {ds0.info['accounts']} accounts, "
        f"{ds0.info['regions']} Regions, {ds0.info['rows_used']} rows")

    # 1. Carbon and spend by bucket, and by month
    cm = carbon.assign(month=carbon["month"].astype(str).str[:7], bucket=carbon["bucket"].astype(str))
    cm = cm[cm["month"].isin(ds0.months) & (cm["model_version"].fillna("").astype(str) == ds0.model_version)]
    sm = pd.DataFrame({"month": _cat(spend["month"], lambda x: _text(x)[:7]), "service": _cat(spend["service"], _text),
                       "bucket": _cat(spend["service"], bucket_of), "spend_usd": spend["spend_usd"].astype(float)})
    if "component" in spend:
        sm["component"] = _cat(spend["component"], _text)
    sm = sm[sm["month"].isin(ds0.months).to_numpy()]
    del ds0  # only its window was needed
    kg = cm.pivot_table(index="month", columns="bucket", values="total_lbm_kg", aggfunc="sum").reindex(columns=BUCKETS)
    usd = sm.groupby(["month", "bucket"], observed=True)["spend_usd"].sum().unstack().reindex(index=kg.index, columns=BUCKETS)
    say("\n1. Carbon (total LBM) and list-price spend by bucket")
    say(f"   {'bucket':<11}{'tCO2e':>9}{'share':>7}{'list $k':>10}{'share':>7}{'kg/$':>8}")
    for b in BUCKETS:
        t, d = kg[b].sum() / 1000, usd[b].sum() / 1000
        say(f"   {b:<11}{t:9.0f}{pct(t / max(kg.sum().sum() / 1000, 1e-12)):>7}{d:10.0f}"
            f"{pct(d / max(usd.sum().sum() / 1000, 1e-12)):>7}{(t / d if d else float('nan')):8.3f}")
    say(f"   kg/$ by month: {'month':<8}" + "".join(f"{b:>11}" for b in BUCKETS))
    for mth in kg.index:
        say(f"   {'':15}{mth:<8}" + "".join(f"{(kg.loc[mth, b] / usd.loc[mth, b]) if usd.loc[mth, b] else float('nan'):11.3f}"
                                         for b in BUCKETS))
    sm["region"] = _cat(spend["region"], norm_region)[sm.index]
    cr = cm.assign(region=cm["region"].map(norm_region)).groupby(["region", "bucket"])["total_lbm_kg"].sum().unstack()
    sr = sm.groupby(["region", "bucket"], observed=True)["spend_usd"].sum().unstack()
    bed = sm[sm["service"].astype(str).str.contains("Bedrock", case=False).to_numpy()].groupby(
        "region", observed=True)["spend_usd"].sum()
    say(f"   kg/$ by Region:  {'Region':<16}{'list $k':>9}" + "".join(f"{b:>8}" for b in ("EC2", "S3", "Other"))
        + f"{'Bedrock $k':>12}{'Other t':>9}")
    for r in sr.sum(axis=1).sort_values(ascending=False).index[:14]:
        ratio = lambda b: (cr.loc[r, b] / sr.loc[r, b]) if r in cr.index and b in cr and b in sr and sr.loc[r, b] > 0 \
            and np.isfinite(cr.loc[r, b]) else float("nan")
        say(f"   {'':17}{r!s:<16}{sr.loc[r].sum() / 1000:9.0f}" + "".join(f"{ratio(b):8.3f}" for b in ("EC2", "S3", "Other"))
            + f"{bed.get(r, 0.0) / 1000:12.1f}{(cr.loc[r, 'Other'] if r in cr.index and 'Other' in cr else 0) / 1000:9.0f}")
    for svc in SERVICE_COMPONENTS:
        if "component" in sm:
            mix = sm[(sm["service"] == svc).to_numpy()].groupby("component", observed=True)["spend_usd"].sum()
            if mix.sum() > 0 and (mix.index != "").any():
                say(f"   {svc} spend by component: " + ", ".join(
                    f"{c or '?'} {100 * v / mix.sum():.0f}%" for c, v in mix.sort_values(ascending=False).items()))
    if "normalized_hours" in spend and "component" in sm:
        hrs = pd.DataFrame({"component": sm["component"], "h": spend["normalized_hours"].fillna(0).astype(float)[sm.index],
                            "u": spend["normalized_hours_usd"].fillna(0).astype(float)[sm.index]})
        hrs = hrs[(sm["service"] == "AmazonEC2").to_numpy() & (hrs["h"] > 0).to_numpy()]
        if len(hrs):
            hc = hrs.groupby("component", observed=True)[["h", "u"]].sum().sort_values("u", ascending=False)
            inst = sm[(sm["service"] == "AmazonEC2").to_numpy() & sm["component"].astype(str).str.match(
                r"compute|accelerated|highmem").to_numpy()]["spend_usd"].sum()
            say(f"   EC2 instances in normalized hours: {pct(hc['u'].sum() / max(inst, 1e-12)).strip()} of their spend; "
                "list $ per normalized hour: " + ", ".join(f"{c} {r.u / r.h:.4f}" for c, r in hc.iterrows()))
    if "family" in spend:
        fam = pd.DataFrame({"family": _cat(spend["family"], _text)[sm.index], "usd": sm["spend_usd"]})
        fam = fam[(sm["service"] == "AmazonEC2").to_numpy()].groupby("family", observed=True)["usd"].sum()
        inst_usd = float(fam[fam.index != ""].sum())
        xen = fam[fam.index.isin(XEN_FAMILIES)].sort_values(ascending=False)
        if inst_usd > 0:
            moved = [f for f in xen.index if f in migration_years(cfg)]
            say(f"   EC2 instance spend on previous-generation families (built for Xen-era hardware): "
                f"{pct(xen.sum() / inst_usd).strip()}"
                + (": " + ", ".join(f"{f} {pct(v / inst_usd).strip()}" for f, v in xen.head(10).items()) if len(xen) else ""))
            if moved:
                say(f"   of which moved to Nitro hardware, in AWS's 2022-2024 waves or as observed ({', '.join(moved[:10])}): "
                    f"{pct(xen[moved].sum() / inst_usd).strip()}, fitted apart from the year after their wave (-pg)")

    # 2. The same data fitted several ways
    say("\n2. Fit options (in-sample WAPE of account totals; EC2 out and holdout: on held-out accounts, holdout = Other)")
    say(f"   {'features':<36}{'weights':>8}{'EC2':>7}{'EC2 out':>9}{'S3':>7}{'Other':>7}{'holdout':>9}{'baseline':>9}{'gain':>7}")
    best, best_comp, family_view = None, None, None
    has_components = "component" in sm and (sm["component"] != "").any()
    has_hours = "normalized_hours" in spend and float(spend["normalized_hours"].fillna(0).sum()) > 0
    has_family = "family" in spend and (_cat(spend["family"], _text) != "").any()
    defaults = {k: getattr(Settings(), k) for k in DIAGNOSE_KEYS}

    def better(new, old):  # best on held-out Other accounts; within half a point, best on held-out EC2;
        if old is None:      # tied on both, the default settings
            return True
        if abs(new["score"] - old["score"]) <= 0.005:
            if abs(new["ec2_out"] - old["ec2_out"]) <= 0.001 and new["default"] != old["default"]:
                return new["default"]
            return new["ec2_out"] < old["ec2_out"]
        return new["score"] > old["score"]

    prepared, done = {}, {}
    for label, overrides in DIAGNOSE_SPECS:
        spec = defaults | overrides
        if spec["components"] and not has_components:
            say(f"   {label:<36} skipped: spend.csv has no component column (rerun pull)")
            continue
        if spec["ec2_unit"] == "hours" and not has_hours:
            say(f"   {label:<36} skipped: spend.csv has no normalized hours (rerun pull with --skip-carbon)")
            continue
        if spec["ec2_split"] != "component" and not has_family:
            say(f"   {label:<36} skipped: spend.csv has no instance families (rerun pull with --skip-carbon)")
            continue
        if not (spec["components"] and has_family):
            spec["ec2_era"] = spec["ec2_migration"] = False  # nothing to split: no components, or no families
        effective = tuple(spec[k] for k in DIAGNOSE_KEYS)
        if effective in done:
            say(f"   {label:<36} same as '{done[effective]}' here: spend.csv has no instance families")
            continue
        done[effective] = label
        key = tuple(spec[k] for k in PREPARE_KEYS)
        if key not in prepared:
            prepared.clear()  # one prepared dataset at a time, besides the best ones
            prepared[key] = prepare(carbon, spend, replace(cfg, **{k: spec[k] for k in PREPARE_KEYS}), grid=grid)
        ds = prepared[key]
        for power in DIAGNOSE_POWERS:
            c = replace(cfg, **spec, weight_power=power, bootstrap=0)
            w = _weights(ds, c)
            full = np.ones(len(ds.row_spend))
            fits = {g: fit_group(ds, y, w, full, c) for g, y in ds.targets.items()}
            cal = calibration(ds, fits, ("EC2", "S3", "Other"))
            cv = cross_validate(ds, c, w)["total_lbm"]
            ec2_out = cv.get("ec2_wape_holdout", float("nan"))
            run = {"score": cv["improvement"] if np.isfinite(cv["improvement"]) else -1e9,
                   "ec2_out": ec2_out if np.isfinite(ec2_out) else 1e9, "label": label, "power": power,
                   "default": all(spec[k] == defaults[k] for k in DIAGNOSE_KEYS) and power == Settings().weight_power,
                   "ds": ds, "fits": fits, "cfg": c}
            if better(run, best):
                best = run
            if spec["components"] and better(run, best_comp):
                best_comp = run
            if spec["ec2_split"] != "component" and better(run, family_view):
                family_view = {k: v for k, v in run.items() if k not in ("ds", "fits")} | _ec2_view(ds, fits)
            say(f"   {label:<36}{power:8.1f}{pct(cal.get('EC2')):>7}{pct(ec2_out):>9}{pct(cal.get('S3')):>7}"
                f"{pct(cal.get('Other')):>7}{pct(cv['other_wape_model']):>9}{pct(cv['other_wape_baseline']):>9}"
                f"{pct(cv['improvement']):>7}")
            log.info("Diagnose: %s, weight power %.1f done", label, power)
            del fits, run

    # 3. Coefficients of the option that does best on held-out accounts (with components, when there are some)
    chosen = best_comp or best
    label, power, ds, fits, bc = (chosen[k] for k in ("label", "power", "ds", "fits", "cfg"))
    del best, best_comp, chosen
    flags = ([f"--weight-power {power:g}"] if power != Settings().weight_power else []) + _fit_flags(bc)
    say(f"\n3. Coefficients, best option: {label}, weights {power:.1f} "
        f"(kg per list-price $, at alpha = 1). To fit it: fit {' '.join(flags)}")
    by_scope = _ec2_view(ds, fits)["wape"]
    say("   EC2 in-sample WAPE by scope group: " + ", ".join(f"{g} {pct(v).strip()}" for g, v in by_scope.items()))
    say(f"   {'feature':<36}{'bucket':<11}{'share':>7}{'accts':>7}{'scope2':>9}{'s1+3':>9}{'total':>9}")
    fst = ds.feature_stats.set_index("feature")
    order = [f for f in ds.features if bucket_of(f) != "Other" or f == LONG_TAIL]
    order += sorted([f for f in ds.features if bucket_of(f) == "Other" and f != LONG_TAIL],
                    key=lambda f: -fst.loc[f, "spend_usd"])[:20]
    for f in order:
        j = ds.features.index(f)
        betas = {g: fits[g][1][j] for g in fits}
        b2, b13 = betas.get("scope2_lbm", float("nan")), betas.get("scope1_3_lbm", float("nan"))
        say(f"   {f:<36}{ds.feature_bucket[j]:<11}{pct(fst.loc[f, 'share_of_bucket']):>7}{int(fst.loc[f, 'n_accounts']):7d}"
            f"{b2:9.4f}{b13:9.4f}{sum(betas.values()):9.4f}")
    own = set(ds.features) | {f.split("/", 1)[0] for f in ds.features if "/" in f}  # per-Region ones too
    tail = sm[((sm["bucket"] == "Other") & ~sm["service"].isin(own)).to_numpy()].groupby(
        "service", observed=True)["spend_usd"].sum()
    if tail.sum() > 0:
        say("   LONG_TAIL holds: " + ", ".join(f"{s} {100 * v / tail.sum():.0f}%" for s, v in tail.nlargest(10).items()))
    rs = pd.Series(ds.row_spend).groupby(ds.ridx).sum().sort_values(ascending=False)
    if "scope2_lbm" in fits and "scope1_3_lbm" in fits:
        a2, a13 = fits["scope2_lbm"][0], fits["scope1_3_lbm"][0]
        pos = {r: i for i, r in enumerate(ds.regions)}
        names = [ds.regions[r] for r in rs.index if not ds.regions[r].endswith(OTHER_REGION_SUFFIX)][:10]
        cell = lambda n: f"{a2[pos[n]]:.2f}/{a13[pos[n]]:.2f}" if n in pos else "-"
        say("   Region multipliers, scope 2 / scope 1+3" + (" (EC2, S3 | Other)" if any(
            r.endswith(OTHER_REGION_SUFFIX) for r in ds.regions) else "") + ":")
        for n in names:
            other = n + OTHER_REGION_SUFFIX
            say(f"     {n:<16}{cell(n):>12}" + (f"   |  {cell(other):>11}" if other in pos else ""))

    if family_view:  # 3b. EC2 by instance family, whichever family option did best
        v = family_view
        say(f"\n3b. EC2 by instance family or launch period ({v['label']}, weights {v['power']:.1f}): EC2 in-sample WAPE "
            + ", ".join(f"{g} {pct(x).strip()}" for g, x in v["wape"].items())
            + f", on held-out accounts {pct(v['ec2_out']).strip()}. kg per list-price $ at alpha = 1, and per normalized hour")
        wc = max([18] + [len(r["group"] or "-") + 2 for _, r in v["rows"]])
        wf = max([28] + [len(f) + 2 for f, _ in v["rows"]])
        say(f"   {'component':<{wc}}{'feature':<{wf}}{'share':>7}{'accts':>7}{'$/hour':>9}{'scope2':>9}{'s1+3':>9}"
            f"{'total':>9}{'g/hour':>9}")
        group_share = {}
        for _, r in v["rows"]:
            group_share[r["group"]] = group_share.get(r["group"], 0.0) + r["share"]
        for f, r in sorted(v["rows"], key=lambda kv: (-group_share[kv[1]["group"]], kv[1]["group"], -kv[1]["share"])):
            per_h = f"{r['usd_per_hour']:9.4f}" if r["usd_per_hour"] else f"{'':9}"
            g_h = f"{1000 * r['total'] * r['usd_per_hour']:9.2f}" if r["usd_per_hour"] else f"{'':9}"
            say(f"   {r['group'] or '-':<{wc}}{f:<{wf}}{pct(r['share']):>7}{r['accounts']:7d}{per_h}{r['scope2']:9.4f}"
                f"{r['s13']:9.4f}{r['total']:9.4f}{g_h}")

    # 4. Which spend explains each bucket's carbon, account by account
    lines.extend(_bucket_attribution(ds, fits, cfg))
    return "\n".join(lines)


def _fit_flags(c: Settings) -> list:
    """The fit flags that reproduce a diagnose option's settings."""
    d, out = Settings(), []
    if not c.components:
        out.append("--no-components")
    elif not c.cross_bucket:
        out.append("--no-cross-bucket")
    for key, flag in (("alpha_buckets", "--alpha-buckets"), ("other_level", "--other-level"),
                      ("ec2_unit", "--ec2-unit"), ("ec2_split", "--ec2-split")):
        if getattr(c, key) != getattr(d, key):
            out.append(f"{flag} {getattr(c, key)}")
    if c.split_alpha != d.split_alpha:
        out.append("--split-alpha" if c.split_alpha else "--shared-alpha")
    if c.ec2_era != d.ec2_era:
        out.append("--ec2-era" if c.ec2_era else "--no-ec2-era")
    if getattr(c, "ec2_migration", d.ec2_migration) != d.ec2_migration:
        out.append("--ec2-migration" if c.ec2_migration else "--no-ec2-migration")
    if getattr(c, "moved", d.moved) != d.moved:
        out.append(f"--moved {c.moved or 'none'}")
    if c.ec2_split != "component" and c.family_spread != d.family_spread:
        out.append(f"--family-spread {c.family_spread:g}")
    return out


def region_check(carbon: pd.DataFrame, spend: pd.DataFrame, cfg: Settings, grid=None, top: int = 15) -> str:
    """How well grid intensity and price level stand in for a Region's own data.

    1. Each Region's fitted multipliers next to those its grid and price level give, scaled to your Regions.
    2. Each of your main Regions held out in turn: the model is refitted without it, and its carbon predicted
       with the grid-based multipliers, against the average Region's (multiplier 1), as a Region you never used.
    """
    from dataclasses import replace

    pct = lambda x: "  n/a" if x is None or not np.isfinite(x) else f"{100 * x:+5.0f}%"
    ds = prepare(carbon, spend, replace(cfg, grid_prior=True), grid=grid)
    if not ds.grid:
        return "No grid table (grid/grid_intensity.csv): nothing to compare."
    w = _weights(ds, cfg)
    full = np.ones(len(ds.row_spend))
    fits = {g: fit_group(ds, y, w, full, cfg) for g, y in ds.targets.items()}
    lines = []
    say = lines.append
    rs = np.bincount(ds.ridx, weights=ds.row_spend, minlength=len(ds.regions))
    say("1. Region multipliers, fitted on your data and from grid intensity / price level (spend-weighted fit on the "
        "log scale, Regions with 10 accounts or more)")
    for g, f in fits.items():
        c = f[2].get("region_prior")
        if c:
            say(f"   {g}: " + "; ".join(f"{part} multipliers: {c['regions_used'][part]} Regions, spread {c['spread'][part]:.0%}"
                                      for part in c["k"]))
    groups = [g for g in ("scope2_lbm", "scope1_3_lbm", "total_lbm") if g in fits]
    say(f"   {'Region':<20}{'accts':>6}{'list $k':>9}{'g/kWh':>7}{'price':>7}"
        + "".join(f"{('s2' if g == 'scope2_lbm' else 's1+3' if g == 'scope1_3_lbm' else 'total') + ' fit':>10}{'grid':>7}" for g in groups))
    for r in np.argsort(-rs):
        name = ds.regions[r]
        if _is_global(name):
            continue
        base = name.split("@")[0]
        ef, pidx = ds.grid.get(base, (np.nan, np.nan))
        if not np.isfinite(pidx):
            pidx = (ds.hour_price or {}).get("region_index", {}).get(base, np.nan)
        cells = ""
        for g in groups:
            c = fits[g][2].get("region_prior") or {}
            t = c.get("all", {}).get(name, np.nan)
            cells += f"{fits[g][0][r]:10.2f}{t:7.2f}"
        say(f"   {name:<20}{ds.region_accounts.get(name, 0):6d}{rs[r] / 1000:9.0f}{ef:7.0f}{pidx:7.2f}{cells}")

    # 2. Held out
    real = [n for n in ds.regions if not _is_global(n) and not n.endswith(OTHER_REGION_SUFFIX)]
    real = [n for n in real if ds.region_accounts.get(n, 0) >= cfg.min_accounts]
    real.sort(key=lambda n: -rs[ds.regions.index(n)])
    say("\n2. Each Region held out: the model refitted without it, its carbon predicted as a Region you never used")
    say(f"   {'Region':<20}{'actual t':>10}{'grid':>8}{'flat':>8}{'accounts, grid':>16}{'flat':>7}")
    errs = {"grid": [], "flat": [], "weight": []}
    for name in real[:top]:
        idx = [i for i, n in enumerate(ds.regions) if n.split("@")[0] == name]
        rows = np.isin(ds.ridx, idx)
        mult = (~rows).astype(float)
        actual = sum(y[rows] for y in ds.targets.values())
        pred = {"grid": np.zeros(rows.sum()), "flat": np.zeros(rows.sum())}
        for y in ds.targets.values():
            a, b, res = fit_group(ds, y, w, mult, cfg)
            c = res.get("region_prior") or {}
            for kind in pred:
                ak = a.copy()
                for i in idx:
                    ak[i] = c.get("all", {}).get(ds.regions[i], 1.0) if kind == "grid" else 1.0
                pred[kind] += predict_rows(ds, ak, b, rows)
        tot = float(actual.sum())
        if tot <= 0:
            continue
        e = {k: float(v.sum()) / tot - 1 for k, v in pred.items()}
        aw = {k: account_wape(ds.account[rows], actual, v) for k, v in pred.items()}
        say(f"   {name:<20}{tot / 1000:10.1f}{pct(e['grid']):>8}{pct(e['flat']):>8}{100 * aw['grid']:15.0f}%{100 * aw['flat']:6.0f}%")
        errs["grid"].append(abs(e["grid"]))
        errs["flat"].append(abs(e["flat"]))
        errs["weight"].append(tot)
        log.info("Regions: %s held out", name)
    if errs["weight"]:
        wt = np.array(errs["weight"])
        say(f"   Region totals off by, carbon-weighted: grid {100 * np.average(errs['grid'], weights=wt):.0f}%, "
            f"flat {100 * np.average(errs['flat'], weights=wt):.0f}%; median: grid {100 * np.median(errs['grid']):.0f}%, "
            f"flat {100 * np.median(errs['flat']):.0f}%")
    return "\n".join(lines)


def amortization(data_dir: Path, cfg: Settings) -> str:
    """EC2 instance coefficients period by period, Scope 2 apart from Scope 1+3, from the EC2 and S3 buckets only.

    AWS writes server racks off over 6 years. If that is why old hardware carries little, Scope 1+3 per dollar
    falls over time for families AWS no longer deploys, as their last racks pass 6 years, while Scope 2 (the
    electricity, which ageing does not change) stays flat; families still being deployed stay flat in both.
    """
    from dataclasses import replace

    keep = lambda d: d["bucket"].isin(["EC2", "S3"])
    carbon = read_csv_categories(data_file(data_dir, "carbon.csv"), CARBON_TEXT, {"model_version": str}, keep=keep)
    spend = read_csv_categories(data_file(data_dir, "spend.csv"), SPEND_TEXT,
                                keep=lambda d: d["service"].isin(["AmazonEC2", "AmazonS3"]))
    c = replace(cfg, cross_bucket=False, other_level="row")
    ds = prepare(carbon, spend, c)
    del carbon, spend
    w = _weights(ds, c)
    full = np.ones(len(ds.row_spend))
    fits = {g: fit_group(ds, y, w, full, c) for g, y in ds.targets.items()}
    draws = bootstrap(ds, c, w) if c.bootstrap else None
    periods = sorted({f.split("#", 1)[1] for f in ds.features if "#" in f})
    bases = []
    for f in ds.features:
        b = f.split("#", 1)[0]
        if "#" in f and b not in bases:
            bases.append(b)
    usd = dict(zip(ds.features, ds.feature_stats["spend_usd"]))
    spent = {b: sum(usd.get(f"{b}#{p}", 0.0) for p in periods) for b in bases}

    def place(b):  # a component's Nitro rows, then its Xen-era ones, then those moved to Nitro; catch-alls last
        part = (ds.feature_group or {}).get(b, b.split(":", 1)[1])
        for _, label in (*LAUNCH_PERIODS, *AGE_BRACKETS):
            if part.endswith(f"-{label}"):
                part = part[: -len(label) - 1]
        era = 1 if part == "xen" or part.endswith("-xen") else 2 if part == "pg" or part.endswith("-pg") else 0
        if part in ("xen", "pg", OTHER_INSTANCES):
            return "~", era
        return (part.rsplit("-", 1)[0] if era else part), era

    group_usd = {}
    for b in bases:
        group_usd[place(b)[0]] = group_usd.get(place(b)[0], 0.0) + spent[b]
    bases.sort(key=lambda b: (place(b)[0] == "~", -group_usd[place(b)[0]], place(b)[1], -spent[b]))
    lines = [f"Amortization test: EC2 instance coefficients per period, kg per list-price $ at alpha = 1, "
             f"{ds.months[0]} to {ds.months[-1]}, {ds.info['accounts']} accounts"
             + (f"; brackets: last period / first, 5 to 95% over {c.bootstrap} bootstrap draws" if draws else ""),
             "Amortization predicts: for families AWS no longer deploys, scope 1+3 falls while scope 2 stays flat.",
             ("Families AWS moved to Nitro hardware (its 2022-2024 waves, and --moved) have '-pg' rows from the year after "
              "their move: what they carry there reflects the move, not a write-off (--no-ec2-migration keeps them in '-xen')."
              if c.ec2_migration else
              "Families AWS moved to Nitro hardware in its 2022-2024 waves stay in their '-xen' rows: a fall in both "
              "scopes after their wave reflects the move, not a write-off.")]
    say = lines.append
    width = max([34] + [len(b) + 2 for b in bases])
    say(f"   {'feature':<{width}}{'scope':<7}" + "".join(f"{p:>9}" for p in periods) + f"{'last/first':>22}")
    groups = [g for g in ("scope2_lbm", "scope1_3_lbm") if g in fits]
    for b in bases:
        cols = [ds.features.index(f"{b}#{p}") if f"{b}#{p}" in ds.features else None for p in periods]
        present = [j for j in cols if j is not None]
        if len(present) < 2:
            continue
        for g in groups:
            beta = fits[g][1]
            vals = "".join(f"{beta[j]:9.4f}" if j is not None else f"{'':9}" for j in cols)
            first, last = present[0], present[-1]
            ratio = beta[last] / beta[first] if beta[first] > 1e-4 else float("nan")  # not from a zero
            band = ""
            if draws:
                bd = draws[g]["beta"]
                r = np.where(bd[:, first] > 1e-4, bd[:, last] / np.maximum(bd[:, first], 1e-300), np.nan)
                if np.isfinite(r).sum() >= 5:
                    lo, hi = np.nanpercentile(r, [5, 95])
                    band = f" [{lo:.2f}-{hi:.2f}]"
            label = "2" if g == "scope2_lbm" else "1+3"
            shown = f"{ratio:9.2f}" if np.isfinite(ratio) else f"{'-':>9}"
            say(f"   {b if g == groups[0] else '':<{width}}{label:<7}{vals}{shown}{band:>13}")
    say(f"Blank: periods with fewer than {c.min_accounts} accounts or under {c.coverage:.1%} of the period's EC2 spend "
        "for that feature, fitted with its other thin periods and not shown.")
    return "\n".join(lines)


def _ec2_view(ds: Dataset, fits: dict) -> dict:
    """EC2's in-sample WAPE per scope group, and its features' coefficients, kept without the dataset."""
    m = ds.bucket == "EC2"
    wape = {}
    for g, (a, b, _) in fits.items():
        if m.any() and ds.targets[g][m].sum() > 0:
            pred = predict_rows(ds, a, b, np.ones(len(ds.row_spend), bool))
            wape[g] = account_wape(ds.account[m], ds.targets[g][m], pred[m])
    fst = ds.feature_stats.set_index("feature")
    prices = (ds.hour_price or {}).get("features", {})
    rows = []
    for j, f in enumerate(ds.features):
        if bucket_of(f) != "EC2":
            continue
        betas = {g: fits[g][1][j] for g in fits}
        rows.append((f, {"group": (ds.feature_group or {}).get(f, ""),
                         "share": float(fst.loc[f, "share_of_bucket"]), "accounts": int(fst.loc[f, "n_accounts"]),
                         "usd_per_hour": prices.get(f, {}).get("all"), "scope2": betas.get("scope2_lbm", float("nan")),
                         "s13": betas.get("scope1_3_lbm", float("nan")), "total": sum(betas.values())}))
    rows.sort(key=lambda kv: -kv[1]["share"])
    return {"wape": wape, "rows": rows}


def _bucket_attribution(ds: Dataset, fits: dict, cfg: Settings, buckets=("EC2", "S3", "Other")) -> list:
    """Each bucket's carbon per account, regressed on the Region-weighted spend of the bucket's own services,
    then of every service: shows whether AWS reports a service's carbon under another bucket."""
    out = []
    say = out.append
    pct = lambda x: "  n/a" if x is None or not np.isfinite(x) else f"{100 * x:4.0f}%"
    cols = [j for j, f in enumerate(ds.features) if "@" not in f]  # copies repeat their feature's spend
    feats = [ds.features[j] for j in cols]
    accounts, acc = np.unique(ds.account, return_inverse=True)
    nA = len(accounts)
    raw = np.column_stack([np.bincount(acc, weights=ds.X[:, j], minlength=nA) for j in cols])
    A, Y = {}, {}
    for g, (alpha, _, _) in fits.items():
        a = np.where(np.isfinite(alpha), alpha, 1.0)[ds.ridx]
        A[g] = np.column_stack([np.bincount(acc, weights=ds.X[:, j] * (1.0 if ds.feature_global[j] else a), minlength=nA)
                                for j in cols])
        Y[g] = np.column_stack([np.bincount(acc[ds.bucket == b], weights=ds.targets[g][ds.bucket == b], minlength=nA)
                                for b in buckets])
    rng = np.random.default_rng(cfg.seed)
    order = rng.permutation(nA)
    folds = np.array_split(order, min(cfg.folds, nA))

    def fit(use, rows):
        return {g: [nnls(A[g][np.ix_(rows, use[k])], Y[g][rows, k], maxiter=50 * len(feats))[0]
                    for k in range(len(buckets))] for g in fits}

    def predict(coef, use, rows):
        return sum(np.column_stack([A[g][np.ix_(rows, use[k])] @ coef[g][k] for k in range(len(buckets))])
                   for g in fits)

    actual = sum(Y.values())
    variants = {
        "own bucket's services": [[i for i, f in enumerate(feats) if bucket_of(f) == b or (b == "Other" and f == LONG_TAIL)]
                                  for b in buckets],
        "every service": [list(range(len(feats)))] * len(buckets),
    }
    say("\n4. Carbon per account explained by spend (plain least squares on account totals; Region multipliers from 3.)")
    say(f"   {'spend used':<24}" + "".join(f"{b + ' in':>10}{b + ' out':>10}" for b in buckets))
    every_rows = np.arange(nA)
    kept = {}
    for label, use in variants.items():
        coef = fit(use, every_rows)
        pin = predict(coef, use, every_rows)
        pout = np.zeros_like(actual)
        for f in folds:
            train = np.setdiff1d(every_rows, f)
            pout[f] = predict(fit(use, train), use, f)
        w = lambda p, k: float(np.abs(p[:, k] - actual[:, k]).sum() / max(actual[:, k].sum(), 1e-12))
        say(f"   {label:<24}" + "".join(f"{pct(w(pin, k)):>10}{pct(w(pout, k)):>10}" for k in range(len(buckets))))
        kept[label] = (coef, use, pin)
    coef, use, pin = kept["every service"]
    say("   Share of each bucket's carbon attributed to each service's spend, every service used:")
    say(f"   {'feature':<36}" + "".join(f"{b:>9}" for b in buckets) + f"{'kg/$ total':>12}{'list $k':>10}")
    contrib = np.zeros((len(feats), len(buckets)))
    kgusd = np.zeros((len(feats), len(buckets)))
    for k in range(len(buckets)):
        for g in fits:
            contrib[use[k], k] += coef[g][k] * A[g][:, use[k]].sum(axis=0)
            kgusd[use[k], k] += coef[g][k]
    share = contrib / np.maximum(actual.sum(axis=0), 1e-12)
    for i in np.argsort(-contrib.sum(axis=1))[:25]:
        if contrib[i].sum() <= 0:
            break
        say(f"   {feats[i]:<36}" + "".join(f"{pct(share[i, k]):>9}" for k in range(len(buckets)))
            + f"{kgusd[i].sum():12.4f}{raw[:, i].sum() / 1000:10.0f}")
    for b in ("EC2", "Other"):
        if b not in buckets:
            continue
        k = buckets.index(b)
        res = actual[:, k] - pin[:, k]
        own_cols = [i for i, f in enumerate(feats) if bucket_of(f) == b or (b == "Other" and f == LONG_TAIL)]
        say(f"   Accounts the {b} bucket fits worst (every service used): account, {b} tCO2e actual / fitted, "
            f"{b} list $k, largest {'EC2 ' if b == 'EC2' else ''}spend")
        for a in np.argsort(-np.abs(res))[:12]:
            top = [i for i in np.argsort(-raw[a]) if b != "EC2" or i in own_cols][:4 if b == "EC2" else 3]
            say(f"   ...{str(accounts[a])[-4:]}  {actual[a, k] / 1000:8.1f} / {pin[a, k] / 1000:8.1f}  "
                f"{raw[a, own_cols].sum() / 1000:8.0f}  " + ", ".join(f"{feats[i]} {raw[a, i] / 1000:.0f}k" for i in top))
    return out


# ---------------------------------------------------------------------------
# Predict command
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# AWS Pricing Calculator exports as projects
# ---------------------------------------------------------------------------

# Pricing Calculator service names -> the product codes (and components) the model knows, first match wins
CALCULATOR_SERVICES = [
    (r"elastic block store|\bebs\b", "AmazonEC2:ebs"), (r"data transfer", "AmazonEC2:transfer"),
    (r"elastic kubernetes|\beks\b", "AmazonEKS"), (r"fargate|elastic container service|\becs\b", "AmazonECS"),
    (r"elastic container registry|\becr\b", "AmazonECR"), (r"\bec2\b|elastic compute cloud", "AmazonEC2"),
    (r"simple storage service|\bs3\b", "AmazonS3"), (r"cloudfront", "AmazonCloudFront"),
    (r"\brds\b|aurora|relational database", "AmazonRDS"), (r"dynamodb", "AmazonDynamoDB"), (r"lambda", "AWSLambda"),
    (r"elastic load balancing|load balancer", "AWSELB"), (r"virtual private cloud|\bvpc\b|transit gateway", "AmazonVPC"),
    (r"elasticache", "AmazonElastiCache"), (r"opensearch|elasticsearch", "AmazonES"), (r"redshift", "AmazonRedshift"),
    (r"cloudwatch", "AmazonCloudWatch"), (r"\bwaf\b", "awswaf"), (r"bedrock agentcore", "AmazonBedrockAgentCore"),
    (r"bedrock", "AmazonBedrock"), (r"sagemaker", "AmazonSageMaker"), (r"elastic file system|\befs\b", "AmazonEFS"),
    (r"\bfsx\b", "AmazonFSx"), (r"firehose", "AmazonKinesisFirehose"), (r"kinesis", "AmazonKinesis"),
    (r"managed streaming|\bmsk\b", "AmazonMSK"), (r"documentdb", "AmazonDocDB"), (r"route 53", "AmazonRoute53"),
    (r"\bglue\b", "AWSGlue"), (r"athena", "AmazonAthena"), (r"simple notification|\bsns\b", "AmazonSNS"),
    (r"simple queue|\bsqs\b", "AWSQueueService"), (r"api gateway", "AmazonApiGateway"),
    (r"secrets manager", "AWSSecretsManager"), (r"key management|\bkms\b", "awskms"), (r"guardduty", "AmazonGuardDuty"),
    (r"^aws config\b", "AWSConfig"), (r"cloudtrail", "AWSCloudTrail"), (r"amazon connect", "AmazonConnect"),
    (r"quicksight", "AmazonQuickSight"), (r"\bbackup\b", "AWSBackup"), (r"step functions", "AmazonStates"),
    (r"eventbridge", "AWSEvents"), (r"cognito", "AmazonCognito"), (r"network firewall", "AWSNetworkFirewall"),
    (r"security hub", "AWSSecurityHub"), (r"inspector", "AmazonInspectorV2"), (r"systems manager", "AWSSystemsManager"),
    (r"direct connect", "AWSDirectConnect"), (r"shield", "AWSShield"), (r"workspaces", "AmazonWorkSpaces"),
    (r"appstream", "AmazonAppStream"), (r"\bemr\b|elastic mapreduce", "ElasticMapReduce"),
]
INSTANCE_TYPE_RE = re.compile(r"\b((?:u7[a-z]*-\d+tb|u-\d+tb\d|[a-z]+\d[a-z0-9-]*)\."
                              r"(?:\d*xlarge|large|medium|small|micro|nano|metal(?:-\d+xl)?))\b")
COMMITMENT_RE = re.compile(r"savings plans?|reserved|\bri\b|\bspot\b|upfront", re.I)


def _plain(text: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", t).strip().lower()


def region_codes() -> dict:
    """Region display names, as the Pricing Calculator and the Price List show them, -> Region codes."""
    out = {"global": "global", "": "global", "-": "global", "aws govcloud (us-east)": "us-gov-east-1",
           "aws govcloud (us-west)": "us-gov-west-1"}
    if GRID_FILE.exists():
        for code, name in pd.read_csv(GRID_FILE)[["region", "location"]].itertuples(index=False):
            n = _plain(name)
            out[n] = code
            out[n.replace("europe (", "eu (")] = code
            out[_plain(code)] = code
    return out


def known_service(model: dict, service: str) -> str:
    """The feature a component is fitted as ("AmazonEC2:nat" may be part of "AmazonEC2:other"), or its whole
    service, split by your own mix, when the model has no such component."""
    feats = set(model.get("features", []))
    if service in feats or ":" not in service:
        return service
    mapped = model.get("component_feature", {}).get(service)
    if mapped in feats:
        return mapped
    return service.split(":")[0]


# Names a person, an assistant or a Terraform plan gives for a service -> the AWS product code or component the model
# uses. Keys are compared lower-case, with spaces, hyphens and underscores alike.
SERVICE_ALIASES = {
    "ec2": "AmazonEC2", "amazon ec2": "AmazonEC2", "aws instance": "AmazonEC2", "aws launch template": "AmazonEC2",
    "aws autoscaling group": "AmazonEC2",
    "ebs": "AmazonEC2:ebs", "aws ebs volume": "AmazonEC2:ebs", "gp3": "AmazonEC2:ebs", "gp2": "AmazonEC2:ebs",
    "snapshot": "AmazonEC2:snapshot", "ebs snapshot": "AmazonEC2:snapshot", "aws ebs snapshot": "AmazonEC2:snapshot",
    "nat": "AmazonEC2:nat", "nat gateway": "AmazonEC2:nat", "aws nat gateway": "AmazonEC2:nat",
    "data transfer": "AmazonEC2:transfer",
    "s3": "AmazonS3", "aws s3 bucket": "AmazonS3", "s3 standard": "AmazonS3:storage",
    "s3 infrequent access": "AmazonS3:infrequent", "standard ia": "AmazonS3:infrequent",
    "s3 standard ia": "AmazonS3:infrequent", "glacier instant retrieval": "AmazonS3:instant-archive",
    "glacier flexible retrieval": "AmazonS3:archive", "glacier": "AmazonS3:archive",
    "glacier deep archive": "AmazonS3:deep-archive", "deep archive": "AmazonS3:deep-archive",
    "rds": "AmazonRDS", "aws db instance": "AmazonRDS", "aws rds cluster": "AmazonRDS", "aurora": "AmazonRDS",
    "postgres": "AmazonRDS", "postgresql": "AmazonRDS", "mysql": "AmazonRDS", "mariadb": "AmazonRDS",
    "dynamodb": "AmazonDynamoDB", "aws dynamodb table": "AmazonDynamoDB",
    "lambda": "AWSLambda", "aws lambda function": "AWSLambda",
    "elb": "AWSELB", "alb": "AWSELB", "nlb": "AWSELB", "load balancer": "AWSELB", "aws lb": "AWSELB",
    "aws alb": "AWSELB", "aws elb": "AWSELB",
    "cloudfront": "AmazonCloudFront", "aws cloudfront distribution": "AmazonCloudFront",
    "elasticache": "AmazonElastiCache", "redis": "AmazonElastiCache", "valkey": "AmazonElastiCache",
    "aws elasticache cluster": "AmazonElastiCache", "aws elasticache replication group": "AmazonElastiCache",
    "memorydb": "AmazonMemoryDB",
    "efs": "AmazonEFS", "aws efs file system": "AmazonEFS", "fsx": "AmazonFSx",
    "eks": "AmazonEKS", "aws eks cluster": "AmazonEKS", "ecs": "AmazonECS", "fargate": "AmazonECS",
    "aws ecs service": "AmazonECS",
    "opensearch": "AmazonES", "elasticsearch": "AmazonES", "aws opensearch domain": "AmazonES",
    "redshift": "AmazonRedshift", "aws redshift cluster": "AmazonRedshift",
    "sagemaker": "AmazonSageMaker", "bedrock": "AmazonBedrock",
    "cloudwatch": "AmazonCloudWatch", "aws cloudwatch log group": "AmazonCloudWatch",
    "vpc": "AmazonVPC", "aws vpc endpoint": "AmazonVPC", "privatelink": "AmazonVPC", "transit gateway": "AmazonVPC",
    "aws ec2 transit gateway": "AmazonVPC",
    "route53": "AmazonRoute53", "route 53": "AmazonRoute53", "aws route53 zone": "AmazonRoute53",
    "kms": "awskms", "aws kms key": "awskms", "waf": "awswaf", "aws wafv2 web acl": "awswaf",
    "athena": "AmazonAthena", "glue": "AWSGlue", "kinesis": "AmazonKinesis",
    "sqs": "AWSQueueService", "aws sqs queue": "AWSQueueService", "sns": "AmazonSNS",
    "secrets manager": "AWSSecretsManager", "aws secretsmanager secret": "AWSSecretsManager",
    "guardduty": "AmazonGuardDuty", "config": "AWSConfig", "backup": "AWSBackup",
    "api gateway": "AmazonApiGateway", "aws api gateway rest api": "AmazonApiGateway",
    "aws apigatewayv2 api": "AmazonApiGateway",
}
_PRODUCT_CODE_RE = re.compile(r"^(Amazon|AWS|aws)[A-Za-z0-9]+(:[a-z0-9-]+)?(@Other)?(/[a-z0-9-]+)?$")
_REGION_CODE_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d+$")


def _alias_key(name: str) -> str:
    return re.sub(r"[\s_\-]+", " ", _plain(name)).strip()


def resolve_service(model: dict, name: str) -> str:
    """A service as a person or an assistant names it -> the product code or component the model uses: product codes
    and the model's features as they are (any case), common names and Terraform resource types through
    SERVICE_ALIASES. An unknown name raises EstimateError with the closest valid names."""
    import difflib
    text = str(name or "").strip()
    if not text:
        raise EstimateError("A line has no service: give a product code such as AmazonRDS, or a common name such as RDS")
    known = {feature_base(f) for f in model.get("features", [])} | set(model.get("service_mix", {}))
    by_lower = {k.lower(): k for k in known | set(SERVICE_ALIASES.values())}
    if text.lower() in by_lower:
        return by_lower[text.lower()]
    key = _alias_key(text)
    if key in SERVICE_ALIASES:
        return SERVICE_ALIASES[key]
    if _PRODUCT_CODE_RE.match(text):  # a product code the model has no data for: the long tail covers it
        return text
    close = difflib.get_close_matches(key, list(SERVICE_ALIASES) + sorted(k.lower() for k in known), n=4, cutoff=0.6)
    names = list(dict.fromkeys(SERVICE_ALIASES.get(c, by_lower.get(c, c)) for c in close))
    hint = f"; closest: {', '.join(names)}" if names else ""
    raise EstimateError(f"Unknown service '{text}': give an AWS product code (AmazonRDS) or a common name (RDS){hint}")


def resolve_region(name: str) -> str:
    """A Region code (eu-west-3), its name as the Price List shows it (Europe (Paris)), or its city (Paris) -> its
    code. An unknown name raises EstimateError with the closest codes."""
    import difflib
    text = str(name or "").strip()
    if text.lower() in ("global", "") or _REGION_CODE_RE.match(text.lower()):
        return text.lower() or "global"
    codes = region_codes()
    plain = _plain(text)
    if plain in codes:
        return codes[plain]
    if GRID_FILE.exists():
        grid = pd.read_csv(GRID_FILE)[["region", "location"]]
        hits = [code for code, loc in grid.itertuples(index=False) if plain and plain in _plain(loc)]
        if len(set(hits)) == 1:
            return hits[0]
    close = difflib.get_close_matches(plain, list(codes), n=3, cutoff=0.5)
    hint = f"; closest: {', '.join(sorted({codes[c] for c in close}))}" if close else ""
    raise EstimateError(f"Unknown Region '{text}': give a Region code such as eu-west-3{hint}")


def calculator_project(path: Path | str, model: dict, text: str | None = None) -> pd.DataFrame:
    """An AWS Pricing Calculator CSV export as a project: one line per estimate row, its Region and service mapped to
    the model's codes, at its monthly cost. EC2 rows that name an instance type become instance lines (type and
    hours), whatever pricing option the estimate used; what the row costs beyond the instances goes to EBS.
    text: the export's content, read instead of path (path then only names it in messages)."""
    import csv
    content = text.lstrip("\ufeff") if text is not None else Path(path).read_text(encoding="utf-8-sig")
    rows = list(csv.reader(content.splitlines()))
    head = next((i for i, r in enumerate(rows) if {"region", "service"} <= {_plain(c) for c in r}
                 and any(_plain(c).startswith("monthly") for c in r)), None)
    if head is None:
        raise EstimateError(f"{path}: no Region, Service and Monthly columns: not a Pricing Calculator export")
    cols = [_plain(c) for c in rows[head]]
    col = lambda *names: next((i for i, c in enumerate(cols) if any(c.startswith(n) for n in names)), None)
    i_reg, i_svc, i_mon = col("region"), col("service"), col("monthly")
    i_cfg, i_desc, i_up = col("configuration summary", "configuration"), col("description"), col("upfront")
    names = region_codes()
    lines, unknown, commitment = [], set(), []
    for r in rows[head + 1:]:
        if not r or not any(c.strip() for c in r) or _plain(r[0]).startswith("acknowledgement"):
            break
        get = lambda i: r[i] if i is not None and i < len(r) else ""
        try:
            monthly = float(str(get(i_mon)).replace(",", "") or 0)
        except ValueError:
            continue
        region_name, svc_name, summary = get(i_reg), get(i_svc), get(i_cfg)
        region = names.get(_plain(region_name))
        if region is None:
            raise EstimateError(f"{path}: Region '{region_name}' not recognized")
        service = next((code for rx, code in CALCULATOR_SERVICES if re.search(rx, _plain(svc_name))), svc_name.strip())
        if service == "AmazonVPC" and re.search(r"nat gateway", summary, re.I):
            service = "AmazonEC2:nat"
        service = known_service(model, service)
        upfront = float(str(get(i_up)).replace(",", "") or 0) if i_up is not None else 0.0
        committed = bool(COMMITMENT_RE.search(summary)) or upfront > 0
        note = (get(i_desc) or svc_name).strip()
        mt = INSTANCE_TYPE_RE.search(summary) if service == "AmazonEC2" else None
        if mt and model.get("ec2_hour_price"):
            qty = re.search(r"(?:quantity|number of instances|instances)\D{0,3}(\d+(?:\.\d+)?)", summary, re.I)
            util = re.search(r"(\d+(?:\.\d+)?)\s*%\s*utili[sz]ed", summary, re.I)
            per_month = re.search(r"(\d+(?:\.\d+)?)\s*(?:hours|hrs)\s*(?:per|/)\s*month", summary, re.I)
            n = float(qty.group(1)) if qty else 1.0
            hours = n * (float(per_month.group(1)) if per_month else 730.0 * (float(util.group(1)) / 100 if util else 1.0))
            lines.append({"region": region, "service": "", "instance": mt.group(1), "monthly_hours": hours,
                          "monthly_spend_usd": np.nan, "item": note})
            if not committed:  # the rest of an on-demand EC2 row: volumes, mostly
                _, inst_usd = instance_line(model, region, mt.group(1), hours)
                if monthly - inst_usd > 0.01 * monthly:
                    lines.append({"region": region, "service": known_service(model, "AmazonEC2:ebs"),
                                  "monthly_spend_usd": monthly - inst_usd,
                                  "item": f"{note} (beyond the instances)"})
            continue
        if committed:
            commitment.append(note)
        if service not in model.get("features", []) and not any(f.split("/")[0].split(":")[0] == service.split(":")[0]
                                                               for f in model.get("features", [])):
            unknown.add(service)
        lines.append({"region": region, "service": service, "monthly_spend_usd": monthly, "item": note})
    if commitment:
        log.warning("Priced under a Savings Plan, reservation or Spot, not on-demand: %s. Their carbon is underestimated "
                    "by the discount; choose On-Demand in the estimate", "; ".join(commitment))
    if unknown:
        log.warning("Services the model has no coefficient for (long tail): %s", ", ".join(sorted(unknown)))
    log.info("Pricing Calculator export: %d estimate rows as %d project lines", len(rows) - head - 1, len(lines))
    return pd.DataFrame(lines)


# ---------------------------------------------------------------------------
# Pricing Calculator workload estimates, by API (AWS Billing and Cost Management Pricing Calculator)
# ---------------------------------------------------------------------------

# Usage-type Region prefixes, for a usage line whose location is not a Region code or name (no prefix: us-east-1)
USAGE_TYPE_REGIONS = {
    "USE1": "us-east-1", "USE2": "us-east-2", "USW1": "us-west-1", "USW2": "us-west-2", "CAN1": "ca-central-1",
    "CAN2": "ca-west-1", "SAE1": "sa-east-1", "MXC1": "mx-central-1", "EU": "eu-west-1", "EUW1": "eu-west-1",
    "EUW2": "eu-west-2", "EUW3": "eu-west-3", "EUC1": "eu-central-1", "EUC2": "eu-central-2", "EUN1": "eu-north-1",
    "EUS1": "eu-south-1", "EUS2": "eu-south-2", "APN1": "ap-northeast-1", "APN2": "ap-northeast-2",
    "APN3": "ap-northeast-3", "APS1": "ap-southeast-1", "APS2": "ap-southeast-2", "APS3": "ap-south-1",
    "APS4": "ap-southeast-3", "APS5": "ap-south-2", "APS6": "ap-southeast-4", "APE1": "ap-east-1",
    "MES1": "me-south-1", "MEC1": "me-central-1", "AFS1": "af-south-1", "ILC1": "il-central-1",
    "UGW1": "us-gov-west-1", "UGE1": "us-gov-east-1", "Global": "global"}
GLOBAL_SERVICE_CODES = {"AmazonCloudFront"}  # reported by AWS Sustainability in the Global Region, as in the pull


def _estimate_region(service: str, location: str, usage_type: str, names: dict) -> str | None:
    if service in GLOBAL_SERVICE_CODES:
        return "global"
    loc = str(location or "").strip()
    if re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-\d", loc):
        return loc
    if loc and _plain(loc) in names:
        return names[_plain(loc)]
    pre = re.match(r"^([A-Za-z]{2,6}\d?)-", str(usage_type))
    if pre is None:
        return "us-east-1"  # AWS leaves the prefix out for US East (N. Virginia)
    return USAGE_TYPE_REGIONS.get(pre.group(1))


def list_workload_estimates(session) -> pd.DataFrame:
    pc = _aws_client(session, "bcm-pricing-calculator")
    rows = [it for page in pc.get_paginator("list_workload_estimates").paginate() for it in page.get("items", [])]
    cols = ["id", "name", "status", "rateType", "totalCost", "createdAt", "expiresAt"]
    return pd.DataFrame([{c: it.get(c) for c in cols} for it in rows], columns=cols)


def estimate_project(session, estimate_id: str, model: dict, cache_path: Path | None = None,
                     lines_out: list | None = None) -> pd.DataFrame:
    """A Pricing Calculator workload estimate, read by API, as a project: its usage lines (service code, usage type,
    location, monthly quantity) valued the way the pull values usage, so a project is priced as the fit's data was.

    - EC2 instance hours become instance lines (type and hours), valued in normalized hours by predict;
    - other usage goes through value_usage: the Price List's lowest price for instance hours of other services
      (licenses and engine premiums out), AWS's public cost from the estimate where it is at before-discount rates,
      licenses billed on their own left out, Shield-protected WAF at its standard price, WAF on the model's basis;
    - lines are summed by estimate group, Region and the model's feature (component for EC2 and S3).
    lines_out, when given, receives one row per usage line as read, with its Region and Price List value."""
    pc = _aws_client(session, "bcm-pricing-calculator")
    head = pc.get_workload_estimate(identifier=estimate_id)
    rate = head.get("rateType", "")
    if head.get("status") != "VALID":
        log.warning("Workload estimate '%s' is %s%s: its usage may be incomplete", head.get("name", estimate_id),
                    head.get("status"), f" ({head['failureMessage']})" if head.get("failureMessage") else "")
    items = [it for page in pc.get_paginator("list_workload_estimate_usage").paginate(workloadEstimateId=estimate_id)
             for it in page.get("items", [])]
    bad = [it for it in items if it.get("status") == "INVALID"]
    if bad:
        log.warning("Left out, %d usage lines the estimate marks invalid: %s", len(bad),
                    ", ".join(sorted({f"{it.get('serviceCode')}/{it.get('usageType')}" for it in bad})[:8]))
    names = region_codes()
    rows, unplaced = [], set()
    for it in items:
        svc, ut = str(it.get("serviceCode") or ""), str(it.get("usageType") or "")
        region = _estimate_region(svc, it.get("location"), ut, names)
        if lines_out is not None:
            q = it.get("quantity") or {}
            lines_out.append({"group": it.get("group"), "service": svc, "usage_type": ut, "operation": it.get("operation"),
                              "location": it.get("location"), "region": region, "amount": q.get("amount"),
                              "unit": q.get("unit"), "status": it.get("status"), "estimate_cost_usd": it.get("cost")})
        if it.get("status") == "INVALID":
            continue
        if region is None:
            unplaced.add(f"{svc}/{ut} ({it.get('location')})")
            continue
        rows.append({"group": str(it.get("group") or ""), "service": svc, "usage_type": ut, "region": region,
                     "quantity": float((it.get("quantity") or {}).get("amount") or 0.0),
                     "cost": float(it.get("cost") or 0.0)})
    if unplaced:
        log.warning("Left out, usage lines in a location not recognized: %s", ", ".join(sorted(unplaced)[:8]))
    df = pd.DataFrame(rows, columns=["group", "service", "usage_type", "region", "quantity", "cost"])
    hours = (df["service"].eq("AmazonEC2") & df["usage_type"].map(lambda u: bool(INSTANCE_HOURS_RE.match(u)))
             & bool(model.get("ec2_hour_price")))  # valued in normalized hours by predict, as in the fit
    lines = []
    for r in df[hours].itertuples(index=False):
        mt = INSTANCE_HOURS_RE.match(r.usage_type)
        lines.append({"region": r.region, "service": "", "instance": f"{mt['family']}.{mt['size']}",
                      "monthly_hours": r.quantity, "monthly_spend_usd": np.nan, "estimate_usd": r.cost,
                      "item": " ".join(x for x in (r.group, r.usage_type) if x)})
    rest = df[~hours]
    prices = public_prices(session, {svc: set(g["usage_type"]) for svc, g in df.groupby("service")},
                           {svc: [svc] for svc in df["service"].unique()}, cache_path) if len(df) else {}
    # The estimate's cost against the Price List value of the same usage: near 100% where the rates are before
    # discounts and the quantities monthly, as assumed; above it for licenses, engines and products the lowest
    # price undervalues (load balancers), which the valuation handles
    df["price_list_usd"] = [q * prices.get((sv, u), np.nan) if prices.get((sv, u)) else np.nan
                            for sv, u, q in zip(df["service"], df["usage_type"], df["quantity"])]
    if lines_out is not None:
        pl = {(r.service, r.usage_type): r.price_list_usd / r.quantity if r.quantity else np.nan
              for r in df.itertuples(index=False)}
        for x in lines_out:
            unit = pl.get((x["service"], x["usage_type"]), np.nan)
            x["price_list_usd"] = unit * float(x["amount"] or 0) if np.isfinite(unit) else np.nan
            x["cost_over_price_list"] = (float(x["estimate_cost_usd"] or 0) / x["price_list_usd"]
                                         if np.isfinite(x["price_list_usd"]) and x["price_list_usd"] > 0 else np.nan)
    both = df[(df["price_list_usd"] > 0) & (df["cost"] > 0)]
    if len(both):
        by = both.groupby("service")[["cost", "price_list_usd"]].sum()
        log.info("The estimate's cost against the Price List value of its usage (%s rates): %s", rate or "unknown",
                 ", ".join(f"{k} {r.cost / r.price_list_usd:.0%}" for k, r in by.iterrows()))
    month, basis = date.today().strftime("%Y-%m"), model.get("waf_basis", "list")
    listed = total = 0.0

    def feature_of(svc, ut):  # the project line a usage line's cost belongs to
        if svc == WAF_SERVICE and basis == "requests":
            return WAF_REQUESTS_FEATURE
        comp = component_of(svc, ut)
        return known_service(model, f"{svc}:{comp}" if comp else svc)
    cost_of = rest.assign(feature=[feature_of(sv, u) for sv, u in zip(rest["service"], rest["usage_type"])]).groupby(
        ["group", "region", "feature"])["cost"].sum().to_dict() if len(rest) else {}
    for (group, svc), g in rest.groupby(["group", "service"], sort=True):
        part = pd.DataFrame({"month": month, "account_id": "000000000000", "region": pd.Categorical(g["region"]),
                             "usage_type": pd.Categorical(g["usage_type"]), "quantity": g["quantity"].to_numpy(float),
                             "billed_usd": g["cost"].to_numpy(float)})
        public = g["cost"].to_numpy(float) if rate == "BEFORE_DISCOUNTS" else None
        agg, info = value_usage(part, svc, prices, None if public is None else np.where(public > 0, public, np.nan), basis)
        listed, total = listed + info["listed"], total + info["total"]
        if info.get("license_only") is not None:
            log.info("Left out of %s, licenses billed on their own: %s", svc,
                     ", ".join(map(str, info["license_only"]["usage_type"])))
        for (region, service, comp), usd in agg.groupby(["region", "service", "component"], observed=True)["spend_usd"].sum().items():
            if usd:
                feature = known_service(model, f"{service}:{comp}" if comp else str(service))
                lines.append({"region": region, "service": feature, "monthly_spend_usd": float(usd),
                              "estimate_usd": float(cost_of.get((group, region, feature), np.nan)),
                              "item": group or str(service)})
    if total and listed < 0.95 * total:
        log.warning("%.0f%% of the estimate's other usage has no public price and keeps the estimate's cost%s",
                    100 * (1 - listed / total), "" if rate == "BEFORE_DISCOUNTS" else
                    f" at {rate} rates: save the estimate with before-discount rates for the public price")
    log.info("Workload estimate '%s' (%s rates): %d usage lines as %d project lines, %d of them EC2 instance lines",
             head.get("name", estimate_id), rate or "unknown", len(items), len(lines),
             sum(1 for x in lines if x.get("instance")))
    return pd.DataFrame(lines)


# A small workload of known usage in Paris, to check on a real account how the API reads back what it is given
TEST_ESTIMATE_NAME = "carbon-intensity-pool-test"
TEST_ESTIMATE_LINES = [  # service code, usage type, operation, amount a month, what it is
    ("AmazonEC2", "EUW3-BoxUsage:m7i.xlarge", "RunInstances", 730.0, "an m7i.xlarge Linux instance, all month"),
    ("AmazonEC2", "EUW3-EBS:VolumeUsage.gp3", "CreateVolume-Gp3", 100.0, "100 GB of gp3 volumes"),
    ("AWSELB", "EUW3-LoadBalancerUsage", "LoadBalancing:Application", 730.0, "an Application Load Balancer"),
    ("AmazonS3", "EUW3-TimedStorage-ByteHrs", "StandardStorage", 1000.0, "1,000 GB in S3 Standard"),
    ("AmazonRDS", "EUW3-InstanceUsage:db.r6g.large", "CreateDBInstance:0014", 730.0, "a db.r6g.large PostgreSQL instance"),
]


def test_workload_estimate(session, model: dict, cache_path: Path | None = None, keep: bool = False,
                           wait_s: int = 300) -> pd.DataFrame:
    """Create a workload estimate of known usage, read it back as predict --estimate does, report what came back
    (Region, quantities, the estimate's cost against the Price List), and delete it unless kept."""
    pc = _aws_client(session, "bcm-pricing-calculator")
    account = _aws_client(session, "sts").get_caller_identity()["Account"]
    eid = pc.create_workload_estimate(name=TEST_ESTIMATE_NAME, rateType="BEFORE_DISCOUNTS")["id"]
    log.info("Created workload estimate %s (%s), before-discount rates", TEST_ESTIMATE_NAME, eid)
    try:
        resp = pc.batch_create_workload_estimate_usage(workloadEstimateId=eid, usage=[
            {"serviceCode": svc, "usageType": ut, "operation": op, "key": f"line{i}", "group": TEST_ESTIMATE_NAME,
             "usageAccountId": account, "amount": amount}
            for i, (svc, ut, op, amount, _) in enumerate(TEST_ESTIMATE_LINES)])
        for err in resp.get("errors", []):
            log.warning("Usage line refused: %s", err)
        status, waited = "", 0
        while waited <= wait_s:
            status = pc.get_workload_estimate(identifier=eid).get("status", "")
            if status != "UPDATING":
                break
            time.sleep(5)
            waited += 5
        log.info("Estimate %s after %d s", status or "of unknown status", waited)
        lines = []
        project = estimate_project(session, eid, model, cache_path, lines_out=lines)
    finally:
        if keep:
            log.info("Kept workload estimate %s: delete it in the console, or run predict --estimate %s to read it again",
                     eid, eid)
        else:
            pc.delete_workload_estimate(identifier=eid)
            log.info("Deleted workload estimate %s", eid)
    sent = {ut: (amount, what) for _, ut, _, amount, what in TEST_ESTIMATE_LINES}
    read = pd.DataFrame(lines)
    print("\nWhat the API gave back for the test estimate's usage lines:")
    if read.empty:
        print("  nothing: the estimate has no usage lines (see the warnings above)")
        return project
    read["sent"] = read["usage_type"].map(lambda u: sent.get(u, (np.nan, ""))[0])
    cols = ["usage_type", "location", "region", "sent", "amount", "unit", "status", "estimate_cost_usd",
            "price_list_usd", "cost_over_price_list"]
    print(read[cols].to_string(index=False, float_format=lambda v: f"{v:,.4g}"))
    checks = [
        ("every line placed in eu-west-3", bool((read["region"] == "eu-west-3").all())),
        ("quantities read back as sent, so per month", bool(np.allclose(read["amount"].astype(float), read["sent"]))),
        ("every line valid", bool((read["status"] == "VALID").all())),
        ("EC2, EBS and S3 cost at the Price List value (before-discount rates)", bool(
            read[read["usage_type"].str.contains("BoxUsage|EBS:|TimedStorage")]["cost_over_price_list"]
            .between(0.95, 1.05).all())),
    ]
    print("\nChecks:")
    for what, ok in checks:
        print(f"  {'pass' if ok else 'FAIL'}  {what}")
    print("  (the load balancer's cost sits above the Price List's lowest load balancer price: expected, and valued at "
          "the estimate's cost)")
    return project


def read_project(path: Path, model: dict) -> pd.DataFrame:
    """A project CSV (region, service, monthly_spend_usd; or region, instance, monthly_hours), or an AWS Pricing
    Calculator CSV export."""
    return project_from_text(Path(path).read_text(encoding="utf-8-sig"), model, name=str(path))


def project_from_text(text: str, model: dict, name: str = "project") -> pd.DataFrame:
    """read_project on content rather than a file: a project CSV, or a Pricing Calculator CSV export."""
    import io
    text = text.lstrip("\ufeff")
    first = text.splitlines()[:1]
    header = {_plain(c).strip().strip('"') for c in first[0].split(",")} if first else set()
    if "region" in header and header & {"monthly_spend_usd", "monthly_hours"}:  # a project file, columns in any order
        return pd.read_csv(io.StringIO(text), dtype={"item": str, "service": str, "instance": str})
    return calculator_project(name, model, text=text)


def instance_line(model: dict, region: str, instance: str, hours: float, year: int | None = None,
                  quiet: bool = False) -> tuple:
    """An EC2 line given as an instance type and hours a month: ([(feature, share)], list-price dollars).

    The hours are normalized (an xlarge hour counts 8) and valued at the model's list price per normalized
    hour of the instance's family or component, in that Region: the same valuation as in the fit. A family or
    component the model has no hours for takes your instances' mix, hour for hour. A family AWS moved to Nitro
    hardware takes its component's "-pg" part from the year after its wave, or the model's other moved parts.
    """
    mt = re.fullmatch(r"(?P<family>[a-z0-9-]+)\.(?P<size>[a-z0-9-]+)", instance)
    factor = instance_factor(mt["family"], mt["size"]) if mt else None
    if factor is None or not np.isfinite(hours):
        raise EstimateError(f"Instance '{instance}': give an instance type with a numbered size (m5.24xlarge rather "
                         "than m5.metal) and monthly_hours")
    hp = model.get("ec2_hour_price") or {}
    known = hp.get("features", {})
    if not known:
        raise EstimateError(f"Instance '{instance}': the model has no instance-hours (fitted on a pull without them); "
                         "give monthly_spend_usd for this line instead")
    index = hp.get("region_index", {}).get(region, 1.0)
    price = lambda f: known[f].get(region) or known[f]["all"] * index
    comp = component_of("AmazonEC2", f"BoxUsage:{instance}")
    cf = model.get("component_feature", {})
    moved = migrated(mt["family"], year or date.today().year, migration_years(model.get("settings", {})))
    pool = [f for f in known if f in model["features"] and re.search(r":(?:pg|[a-z-]+-pg)$", f)] if moved else []
    if moved and f"AmazonEC2:{comp}-pg" in cf:
        comp, pool = f"{comp}-pg", []
    elif mt["family"] in XEN_FAMILIES and f"AmazonEC2:{comp}-xen" in cf and not pool:
        comp = f"{comp}-xen"
    period = launch_period(mt["family"])
    if period and f"AmazonEC2:{comp}-{period}" in cf:
        comp = f"{comp}-{period}"
    y = launch_year(mt["family"])
    have = [label for _, label in AGE_BRACKETS if f"AmazonEC2:{comp}-{label}" in model["features"]]
    if y is not None and have:  # the family's age in the year asked; the nearest bracket the model has
        want = [label for _, label in AGE_BRACKETS].index(age_bracket((year or date.today().year) - y))
        comp = f"{comp}-" + min(have, key=lambda lb: (abs([x for _, x in AGE_BRACKETS].index(lb) - want),
                                                     -[x for _, x in AGE_BRACKETS].index(lb)))
    feature = (None if moved else cf.get(f"AmazonEC2:{mt['family']}")) or cf.get(f"AmazonEC2:{comp}", f"AmazonEC2:{comp}")
    nh = hours * factor
    if feature in known and feature in model["features"] and not pool:
        return [(feature, 1.0)], nh * price(feature)
    spend = model.get("feature_spend", {})
    share = {f: spend.get(f, 0.0) / known[f]["all"] for f in (pool or known)
             if f in model["features"] and known[f]["all"] > 0}
    total = sum(share.values())
    usd = {f: nh * h / total * price(f) for f, h in share.items()}
    if quiet:
        pass
    elif pool:
        log.warning("Instance '%s': no '-pg' part of its own; using your other families moved to Nitro hardware "
                    "(%s), hour for hour", instance, ", ".join(sorted(share)))
    else:
        log.warning("Instance '%s': no instance-hours of its own for %s; using your instances' mix, hour for hour",
                    instance, feature)
    return [(f, v / sum(usd.values())) for f, v in usd.items()], sum(usd.values())


def line_kg(model: dict, parts, usd: float) -> float:
    """kgCO2e of an instance line's features at multiplier 1, both scope groups: to compare two lines in one Region."""
    feats = {f: i for i, f in enumerate(model["features"])}
    return float(usd * sum(share * p["beta"][feats[f]] for p in model["groups"].values()
                           for base, share in parts for f in feats if feature_base(f) == base))


def predict_project(model: dict, project: pd.DataFrame, year: int | None = None, physical: bool = False,
                    return_draws: bool = False):
    """project columns: region, service (AWS product code), monthly_spend_usd (list price). An EC2 line can give
    instance (m7i.xlarge) and monthly_hours instead of service and spend.

    A previous-generation instance that AWS's figures, as fitted, carry at under half its current successor's
    carbon for the same hours (t2 after its move to Nitro hardware) gets a warning; with physical, it is priced as
    that successor instead (t2.micro as t3.micro), as the power its hours still draw would be.

    Every line draws its own random numbers (pooled coefficients, grid-prior multipliers), seeded from its Region and
    service, so a line's band does not depend on the other lines of the project. With return_draws, the result is
    (table, draws per line, draws of the total), each draw from the same bootstrap fit for every line and every
    project: the difference of two projects' totals, draw by draw, is the difference's own distribution."""
    feats = {f: i for i, f in enumerate(model["features"])}
    regs = {r: i for i, r in enumerate(model["regions"])}
    low_conf = set(model.get("low_confidence_features", []))
    warned, rows = set(), []

    def warn(msg):
        if msg not in warned:
            warned.add(msg)
            log.warning(msg)

    mixes = model.get("service_mix", {})
    bases = {feature_base(f) for f in feats}
    split = any(str(r).endswith(OTHER_REGION_SUFFIX) for r in model["regions"])

    nonfunctional = excluded_regions(model.get("settings", {}))
    for _, line in project.iterrows():
        region, service = norm_region(line["region"]), _text(line.get("service")).strip()
        instance_key = _text(line.get("instance")).strip()
        rng = np.random.default_rng(zlib.crc32(f"{region}|{service}|{instance_key}".encode()))
        if region in nonfunctional:
            raise EstimateError(f"Region {region} is flagged nonfunctional in this model (--exclude-regions): no estimate")
        basis = model.get("waf_basis", "list")
        if service == WAF_SERVICE and basis == "requests":
            raise EstimateError(f"This model values AWS WAF on its requests: give the line as {WAF_REQUESTS_FEATURE}, "
                             f"with requests a month x ${WAF_REQUEST_USD * 1e6:.2f} per million plus premium requests "
                             f"(Bot Control, Fraud Control) x ${WAF_PREMIUM_USD * 1e6:.2f} per million")
        if service == WAF_REQUESTS_FEATURE and basis != "requests":
            raise EstimateError(f"This model values AWS WAF at its list price: give the line as {WAF_SERVICE}")
        instance = _text(line.get("instance")).strip()
        given = None  # an instance line's features, decided by instance_line
        priced_as = ""
        if instance:
            hours = float(line.get("monthly_hours", float("nan")))
            fam, _, size = instance.partition(".")
            given, spend = instance_line(model, region, instance, hours, year)
            ratio = None
            if fam in XEN_FAMILIES and fam in SUCCESSORS and size:  # compared with its successor, same hours
                alt = f"{SUCCESSORS[fam]}.{size}"
                try:
                    alt_given, alt_spend = instance_line(model, region, alt, hours, year, quiet=True)
                except EstimateError:
                    alt_given = None
                k_alt = line_kg(model, alt_given, alt_spend) if alt_given else 0.0
                ratio = line_kg(model, given, spend) / k_alt if k_alt > 0 else None
            if ratio is not None and ratio < PHYSICAL_RATIO:
                years = migration_years(model.get("settings", {}))
                why = (f"{fam} moved to Nitro hardware in AWS's {years[fam]} migration wave"
                       if fam in MIGRATION_YEARS and years.get(fam) == MIGRATION_YEARS[fam] else
                       f"{fam} counted as moved to Nitro hardware from {years[fam] + 1}" if fam in years else
                       f"{fam} runs on old hardware")
                if physical:
                    priced_as = alt
                    given, spend = alt_given, alt_spend
                    warn(f"--physical: '{instance}' priced as {alt}: AWS's figures carry it at {ratio:.0%} of {alt}'s "
                         f"carbon for the same hours ({why})")
                else:
                    warn(f"'{instance}': AWS's figures carry it at {ratio:.0%} of {alt}'s carbon for the same hours "
                         f"({why}), an allocation effect: its hours still draw power. --physical prices it as {alt}")
            service = given[0][0] if len(given) == 1 else "AmazonEC2 (your instances' mix)"
        else:
            spend = float(line["monthly_spend_usd"])
        row = {"region": region, "service": service, "monthly_spend_usd": spend}
        if _text(line.get("item")).strip():  # the estimate row it comes from
            row["item"] = _text(line.get("item")).strip()
        if "estimate_usd" in line and pd.notna(line.get("estimate_usd")):  # what the Pricing Calculator puts on it
            row["estimate_usd"] = float(line["estimate_usd"])
        if instance:
            row["instance"], row["monthly_hours"] = instance, hours
        if priced_as:
            row["priced_as"] = priced_as
        pooled_names = sorted(set().union(*(gp.get("prior_only_services", {}) for gp in model["groups"].values())))
        regional = {f.split("/", 1)[1]: f for f in [*feats, *pooled_names] if "/" in f and f.split("/", 1)[0] == service}
        named = {r: f for r, f in regional.items() if r != REGIONAL_OTHER}
        mixture = None  # for a per-Region service in a Region without its own: a Region drawn per bootstrap draw
        if given:
            parts = given
        elif service not in bases and region in regional:  # a service with a coefficient per Region
            parts = [(regional[region], 1.0)]
        elif service not in bases and named:
            # not the pooled small Regions: they rest on very little spend. Your Regions' average, by spend, and
            # a band spanning them, since AWS's figure for an unseen Region can sit anywhere among them
            shares = mixes.get(service, {})
            w = np.array([shares.get(f, 0.0) for f in named.values()], float)
            w = w / w.sum() if w.sum() > 0 else np.full(len(named), 1.0 / len(named))
            parts = list(zip(named.values(), w))
            nd0 = len(next(iter(model["groups"].values()))["beta_draws"])
            mixture = rng.choice(len(parts), size=nd0, p=w) if nd0 else None
            def kg_per_usd(f):
                return sum(gp["beta"][feats[f]] if f in feats else gp.get("prior_only_services", {}).get(f, {}).get("beta", 0.0)
                           for gp in model["groups"].values())
            kgs = ", ".join(f"{r} {kg_per_usd(f):.2f}" for r, f in named.items())
            warn(f"'{service}' has no coefficient of its own in {region}; using your Regions' spend-weighted average "
                 f"({kgs} kg per $ at multiplier 1): AWS's figure there may be far from it")
        elif service not in bases and REGIONAL_OTHER in regional:
            parts = [(regional[REGIONAL_OTHER], 1.0)]
        elif service not in feats and ":" in service and any(
                f"{feature_base(f).split(':')[0]}:{g}" == service for f, g in model.get("feature_group", {}).items()):
            members = [f for f, g in model["feature_group"].items() if f"{feature_base(f).split(':')[0]}:{g}" == service]
            members += [service] if service in feats else []
            usd = np.array([model.get("feature_spend", {}).get(f, 0.0) for f in members])
            parts = list(zip(members, usd / usd.sum() if usd.sum() > 0 else np.full(len(members), 1 / len(members))))
            warn(f"'{service}' split by your own use of its parts ({', '.join(members)})")
        elif service in mixes and service not in bases:  # components, or Regions, by your own mix
            parts = list(mixes[service].items())
            warn(f"'{service}' split by your own mix ({', '.join(c for c, _ in parts)}); "
                 "give those lines instead for a closer estimate")
        else:
            parts = [(service, 1.0)]
        totals, sources, line_features = None, set(), set()
        for g, p in model["groups"].items():
            nd = len(p["beta_draws"])
            pooled = p.get("prior_only_services", {})
            # coefficient sums, by the multiplier they take: the Region's, the Region's Other one, none
            acc = {"main": [0.0, np.zeros(nd)], "other": [0.0, np.zeros(nd)], "none": [0.0, np.zeros(nd)]}
            regionless = model.get("feature_global_only", {})

            def add(feature, value, draws, global_only):
                kind = "none" if global_only else ("other" if split and bucket_of(feature) == "Other" else "main")
                acc[kind][0] += value
                acc[kind][1] = acc[kind][1] + draws
            for k, (base, weight) in enumerate(parts):
                dw = (mixture == k).astype(float) if mixture is not None else weight  # weight of each draw
                own = [f for f in feats if feature_base(f) == base]  # one per bucket it is reported in
                extra = [s for s in pooled if feature_base(s) == base and s not in feats]
                used = [(f, 1.0) for f in own]
                if not own and not extra:
                    bucket = bucket_of(base)
                    if bucket == "Other" and LONG_TAIL in feats:
                        used = [(LONG_TAIL, 1.0)]
                        sources.add("long tail")
                        warn(f"'{base}' has no coefficient of its own; using {LONG_TAIL}")
                    elif bucket == "Other":  # no long tail either: the Other bucket's average, by spend
                        same = [f for f in feats if model["feature_bucket"][f] == "Other" and not regionless.get(f)]
                        if not same:
                            raise EstimateError(f"Unknown service '{base}' and no Other coefficient to fall back on")
                        sp = np.array([model.get("feature_spend", {}).get(f, 1.0) for f in same], float)
                        used = list(zip(same, sp / sp.sum()))
                        sources.add("bucket average")
                        warn(f"'{base}' has no coefficient of its own; using your Other services' average, by spend")
                    else:
                        known = sorted({feature_base(f) for f in feats if model["feature_bucket"][f] == bucket}
                                       | set(s for s in mixes if bucket_of(s) == bucket))
                        if not known:
                            raise EstimateError(f"'{base}': the model has no {bucket} coefficient (the fitted "
                                                f"accounts had no {bucket} usage)")
                        raise EstimateError(f"Unknown service '{base}' for bucket {bucket}; use one of "
                                            f"{', '.join(known)}")
                for f, share in used:
                    j = feats[f]
                    add(f, weight * share * p["beta"][j], dw * share * np.array([d[j] for d in p["beta_draws"]], float),
                        regionless.get(f))
                    line_features.add(f)
                    sources.add("long tail" if f == LONG_TAIL else ("own" if own else "bucket average"))
                for s in extra:
                    q = pooled[s]
                    add(s, weight * q["beta"], dw * q["beta"] * np.exp(rng.normal(0, q["log_sd"], nd)),
                        q.get("global_only"))
                    sources.add("pooled")
                    warn(f"'{s}': no data of your own, using the pooled coefficient")
            def multiplier(name):
                r = regs.get(name)
                if r is not None and p["alpha"][r] is not None:
                    a = p["alpha"][r]
                    return a, np.array([(d[r] if d[r] is not None else a) for d in p["alpha_draws"]], float)
                if name in p.get("prior_only_regions", {}):
                    q = p["prior_only_regions"][name]
                    warn(f"Region '{name}': no data of your own, using the pooled multiplier")
                    return q["alpha"], q["alpha"] * np.exp(rng.normal(0, q["log_sd"], nd))
                gp = model.get("region_prior", {}).get(g) or {}
                if name in gp.get("all", {}):
                    t = gp["all"][name]
                    sd = gp["spread"]["other" if name.endswith(OTHER_REGION_SUFFIX) else "main"]
                    warn(f"Region '{name}': no usage of your own; multiplier from its grid intensity and price level, "
                         f"scaled to your Regions (spread {sd:.0%})")
                    return t, t * np.exp(rng.normal(0, sd, nd))
                warn(f"Region '{name}' not in the model; using the average Region (alpha = 1)")
                return 1.0, np.ones(nd)

            kg, part = acc["none"][0], acc["none"][1].copy()
            for kind, name in (("main", region), ("other", region + OTHER_REGION_SUFFIX)):
                if acc[kind][0] or np.any(acc[kind][1]):
                    a, ad = multiplier(name)
                    kg, part = kg + a * acc[kind][0], part + ad * acc[kind][1]
            row[f"{g}_kg"] = kg * spend
            if nd:
                totals = part * spend if totals is None else totals + part * spend
        row["total_kg"] = sum(row[f"{g}_kg"] for g in model["groups"])
        row["source"] = " + ".join(s for s in ("own", "pooled", "long tail", "bucket average") if s in sources)
        row["low_confidence"] = bool(line_features & low_conf)
        row["_draws"] = totals
        rows.append(row)

    out = pd.DataFrame(rows)
    bands = np.array([np.percentile(d, [5, 95]) if d is not None else (np.nan, np.nan) for d in out["_draws"]], float)
    out["total_kg_p5"], out["total_kg_p95"] = bands[:, 0], bands[:, 1]
    total = {"region": "TOTAL", "service": "", "monthly_spend_usd": out["monthly_spend_usd"].sum(), "source": ""}
    if "estimate_usd" in out:
        total["estimate_usd"] = out["estimate_usd"].sum()
    for col in [c for c in out.columns if c.endswith("_kg")]:
        total[col] = out[col].sum()
    draws = [d for d in out["_draws"] if d is not None]
    if draws and len(draws) == len(out):
        total["total_kg_p5"], total["total_kg_p95"] = np.percentile(np.sum(draws, axis=0), [5, 95])
    total["low_confidence"] = bool(out["low_confidence"].any())
    table = pd.concat([out.drop(columns="_draws"), pd.DataFrame([total])], ignore_index=True)
    if not return_draws:
        return table
    line_draws = list(out["_draws"])
    total_draws = np.sum(draws, axis=0) if draws and len(draws) == len(out) else None
    return table, line_draws, total_draws


# ---------------------------------------------------------------------------
# Export and validate (contribution files)
# ---------------------------------------------------------------------------

def runtime_model(model: dict) -> dict:
    """model.json without the estate's spend, for servers and pipelines that only predict.

    predict uses feature_spend only as weights between the features of one bucket (an EC2 instance line split by
    your own component mix, a service split by your use of its parts, the bucket average for an unknown service),
    so each amount becomes its share of its bucket's spend and every estimate stays the same. Account counts,
    which predict does not use, become the bands contribution files use. Everything else is kept: coefficients and
    their bootstrap draws, Region multipliers and the grid prior, list price per normalized hour, mixes, versions."""
    if model.get("runtime"):
        return model
    out = json.loads(json.dumps(model))
    spend = out.pop("feature_spend", {}) or {}
    buckets = out.get("feature_bucket", {})
    totals: dict = {}
    for f, v in spend.items():
        totals[buckets.get(f, "Other")] = totals.get(buckets.get(f, "Other"), 0.0) + max(float(v), 0.0)
    out["feature_spend"] = {f: (max(float(v), 0.0) / totals[buckets.get(f, "Other")]
                                if totals.get(buckets.get(f, "Other")) else 0.0) for f, v in spend.items()}
    out["accounts"] = account_band(int(model.get("accounts", 0)))
    out["feature_accounts"] = {f: account_band(int(n)) for f, n in model.get("feature_accounts", {}).items()}
    out["region_accounts"] = {r: account_band(int(n)) for r, n in model.get("region_accounts", {}).items()}
    out["runtime"] = {"from_script_version": model.get("script_version"), "script_version": SCRIPT_VERSION,
                      "feature_spend": "share of its bucket's list-price spend"}
    return out


def export_contribution(model: dict, contributor: str) -> dict:
    """Coefficients on the log scale with standard errors. No spend, no account ids."""
    if model.get("runtime"):
        raise SystemExit("This is a runtime model, without account counts: export from the full model.json")
    if model.get("price_basis") != "list":
        raise SystemExit(f"Only models with at least {100 * LIST_SHARE_MIN:.0f}% of spend at public list price can be exported.")
    if not CONTRIBUTOR_RE.match(contributor):
        raise SystemExit("Contributor id: 3-40 characters, lower-case letters, digits and hyphens.")
    groups = model.get("groups_own") or model["groups"]  # never export prior-informed values
    out = {}
    for g, p in groups.items():
        A = np.array([[np.nan if v is None else v for v in row] for row in p["alpha_draws"]], float)
        Bd = np.array(p["beta_draws"], float)
        if len(Bd) < MIN_EXPORT_DRAWS:
            raise SystemExit(f"Export needs at least {MIN_EXPORT_DRAWS} bootstrap draws; refit with --bootstrap 50")

        def entry(point, d, n_accounts, minimum=MIN_EXPORT_ACCOUNTS):
            d = d[np.isfinite(d)]
            if point is None or point <= 0 or n_accounts < minimum:
                return None
            if len(d) < 0.8 * len(Bd) or (d <= 0).mean() > 0.05:
                return None  # not identified in enough bootstrap samples
            se = float(np.std(np.log(d[d > 0]), ddof=1))
            return round(float(np.log(point)), 6), round(max(se, SE_FLOOR), 6), account_band(n_accounts)

        regions, services = {}, {}
        st = model.get("settings", {})
        # with the grid prior, thin Regions' multipliers lean on it: share only those your own data measures
        region_min = max(MIN_EXPORT_ACCOUNTS, int(st.get("min_accounts", 10))) if st.get("grid_prior") else MIN_EXPORT_ACCOUNTS
        for r, name in enumerate(model["regions"]):
            if _is_global(name):  # fixed at 1 by construction: nothing to share
                continue
            e = entry(p["alpha"][r], A[:, r], model["region_accounts"].get(name, 0), region_min)
            if e:
                regions[name] = {"log_alpha": e[0], "se": e[1], "accounts": e[2]}
        for j, f in enumerate(model["features"]):
            if f == LONG_TAIL:
                continue
            e = entry(p["beta"][j], Bd[:, j], model["feature_accounts"].get(f, 0))
            if e:
                services[f] = {"log_beta": e[0], "se": e[1], "accounts": e[2]}
                if model.get("feature_global_only", {}).get(f):
                    services[f]["global_only"] = True
        out[g] = {"regions": regions, "services": services}
    hw = model.get("holdout_wape_own", {})
    return {
        "schema_version": SCHEMA_VERSION,
        "script_version": SCRIPT_VERSION,
        "contributor": contributor,
        "carbon_model_version": model["carbon_model_version"],
        "window": {"start": model["window"][0], "end": model["window"][1], "months": model["months"]},
        "price_basis": "list",
        "accounts": account_band(model["accounts"]),
        "holdout_wape": {k: (None if hw.get(k) is None else round(hw[k], 4)) for k in ("model", "baseline")},
        "scope_groups": out,
    }


def _check_entry(errs, where, e, value_key, lo, hi, optional=()):
    if not isinstance(e, dict) or not {value_key, "se", "accounts"} <= set(e) <= {value_key, "se", "accounts", *optional}:
        errs.append(f"{where}: needs {value_key}, se, accounts" + (f" (optional: {', '.join(optional)})" if optional else ""))
        return
    for opt in optional:
        if opt in e and not isinstance(e[opt], bool):
            errs.append(f"{where}: {opt} must be true or false")
    v, se = e.get(value_key), e.get("se")
    if not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        errs.append(f"{where}: {value_key} must be a number in [{lo}, {hi}]")
    if not isinstance(se, (int, float)) or not math.isfinite(se) or not 0 < se <= 5:
        errs.append(f"{where}: se must be in (0, 5]")
    if e.get("accounts") not in {b for _, b in ACCOUNT_BANDS}:
        errs.append(f"{where}: unknown accounts band {e.get('accounts')!r}")


def validate_contribution(path: Path) -> list[str]:
    """Protocol checks; also checks the JSON schema when the jsonschema package is installed."""
    errs = []
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as err:
        return [f"cannot read JSON: {err}"]
    schema_path = Path(__file__).resolve().parent / "schema" / "contribution.schema.json"
    try:
        import jsonschema

        validator = jsonschema.Draft202012Validator(json.loads(schema_path.read_text()))
        errs += [f"schema: {e.message} at /{'/'.join(map(str, e.absolute_path))}" for e in validator.iter_errors(doc)]
    except ImportError:
        pass
    allowed = {"schema_version", "script_version", "contributor", "carbon_model_version", "window",
               "price_basis", "accounts", "holdout_wape", "scope_groups"}
    if not isinstance(doc, dict):
        return errs + ["top level must be an object"]
    extra = set(doc) - allowed
    if extra:
        errs.append(f"fields not allowed (contributions hold coefficients only): {sorted(extra)}")
    if doc.get("schema_version") != SCHEMA_VERSION:
        errs.append(f"schema_version must be {SCHEMA_VERSION}")
    if doc.get("price_basis") != "list":
        errs.append("price_basis must be 'list': only public list prices are accepted")
    sv = str(doc.get("script_version", ""))
    if sv.split(".")[:2] != SCRIPT_VERSION.split(".")[:2]:
        errs.append(f"script_version {sv} is not compatible with {SCRIPT_VERSION}")
    cid, ver = str(doc.get("contributor", "")), str(doc.get("carbon_model_version", ""))
    if not CONTRIBUTOR_RE.match(cid):
        errs.append("contributor id: 3-40 characters, lower-case letters, digits and hyphens")
    if not VERSION_RE.match(ver):
        errs.append("carbon_model_version must look like v3.0.1")
    path = Path(path)
    if path.stem != cid:
        errs.append(f"file name must be {cid}.json")
    if "contributions" in path.resolve().parts and path.parent.name != ver:
        errs.append(f"file must sit in contributions/{ver}/")
    win = doc.get("window", {})
    if not isinstance(win, dict) or not isinstance(win.get("months"), int) or not 6 <= win["months"] <= 36:
        errs.append("window.months must be an integer between 6 and 36")
    groups = doc.get("scope_groups", {})
    if not isinstance(groups, dict) or not groups:
        errs.append("scope_groups must hold at least one group")
        groups = {}
    for g, grp in groups.items():
        if g not in SCOPE_GROUP_NAMES:
            errs.append(f"unknown scope group {g}")
            continue
        if not isinstance(grp, dict) or set(grp) != {"regions", "services"}:
            errs.append(f"{g}: needs exactly regions and services")
            continue
        for r, e in grp["regions"].items():
            if not REGION_RE.match(r) or _is_global(r):
                errs.append(f"{g}: bad Region name {r!r}")
            _check_entry(errs, f"{g}/regions/{r}", e, "log_alpha", -10, 10)
        for s, e in grp["services"].items():
            if s == LONG_TAIL or not SERVICE_RE.match(s):
                errs.append(f"{g}: bad service name {s!r}")
            _check_entry(errs, f"{g}/services/{s}", e, "log_beta", -20, 5, optional=("global_only",))
    return sorted(set(errs))


# ---------------------------------------------------------------------------
# Combine (pooling)
# ---------------------------------------------------------------------------

def _mom_tau2(X, C, y, se2, is_r, key):
    """Method-of-moments between-company variances that account for the fitted company terms.

    Fit with fixed-effect weights, then match the weighted squared residuals to their expectation
    E[w_i r_i^2] = sum_j w_i M_ij^2 (se2_j + tau2_j), M = I - hat matrix. Solves first for one
    pooled spread for Regions and one for services, then per service, blended with the pooled
    service spread as if it came from TAU_PSEUDO_COMPANIES more companies, and floored.
    """
    w = 1 / se2
    Xw = X * w[:, None]
    big = 1e4 * w.max()
    N = Xw.T @ X + big * (C.T @ C)
    Ninv = np.linalg.pinv(N)
    H = X @ Ninv @ Xw.T
    M = np.eye(len(y)) - H
    r = M @ y
    q = w * r ** 2
    K = w[:, None] * M ** 2
    base = K @ se2
    ka, kb = K @ is_r.astype(float), K @ (~is_r).astype(float)
    A = np.array([[ka[is_r].sum(), kb[is_r].sum()], [ka[~is_r].sum(), kb[~is_r].sum()]])
    rhs = np.array([(q - base)[is_r].sum(), (q - base)[~is_r].sum()])
    try:
        ta2, tb2 = np.linalg.solve(A, rhs)
    except np.linalg.LinAlgError:
        ta2, tb2 = TAU_FLOOR_REGION ** 2, TAU_DEFAULT ** 2
    ta2, tb2 = max(ta2, TAU_FLOOR_REGION ** 2), max(tb2, TAU_FLOOR_SERVICE ** 2)
    per, m = {}, TAU_PSEUDO_COMPANIES
    for svc in set(key[~is_r]):
        rows = (~is_r) & (key == svc)
        n = int(rows.sum())
        if n < 2:
            continue
        ks = K @ rows.astype(float)
        kss = ks[rows].sum()
        if kss <= 0:
            continue
        rest = (q - base - ta2 * ka - tb2 * (kb - ks))[rows].sum()
        t2 = max(0.0, rest / kss)
        per[svc] = max(TAU_FLOOR_SERVICE ** 2, ((n - 1) * t2 + m * tb2) / (n - 1 + m))
    return ta2, tb2, per


def pool_group(obs_r, obs_s, companies):
    """Random-effects pooling on the log scale.

    Region rows:  log_alpha[k, r] = A[r] + u[k]
    Service rows: log_beta[k, s]  = B[s] - u[k] + g[k]   (global-only services: B[s] + g[k])
    u[k] absorbs each company's own normalization, g[k] its overall level (service mix, licenses).
    Constraints sum(u) = sum(g) = 0 make A + B the intensity of an average company.
    """
    flags = {}
    for o in obs_s:
        flags.setdefault(o[1], []).append(bool(o[4]))
    global_only = {s: sum(f) * 2 > len(f) for s, f in flags.items()}  # majority decides
    dropped = [o for o in obs_s if bool(o[4]) != global_only[o[1]]]
    if dropped:
        log.warning("Dropped %d service rows whose global/regional kind disagrees with the other contributors", len(dropped))
    obs_s = [o for o in obs_s if bool(o[4]) == global_only[o[1]]]
    obs_r = [o for o in obs_r if not _is_global(o[1])]
    regions = sorted({o[1] for o in obs_r})
    services = sorted({o[1] for o in obs_s})
    R, S, K = len(regions), len(services), len(companies)
    ri = {r: i for i, r in enumerate(regions)}
    si = {s: i for i, s in enumerate(services)}
    P = R + S + 2 * K
    rows, y, se2, kind, key = [], [], [], [], []
    for k, r, v, e in obs_r:
        x = np.zeros(P)
        x[ri[r]], x[R + S + k] = 1, 1
        rows.append(x), y.append(v), se2.append(max(e, SE_FLOOR) ** 2), kind.append("r"), key.append(r)
    for k, s, v, e, _ in obs_s:
        x = np.zeros(P)
        x[R + si[s]], x[R + S + K + k] = 1, 1
        if not global_only[s]:
            x[R + S + k] = -1
        rows.append(x), y.append(v), se2.append(max(e, SE_FLOOR) ** 2), kind.append("s"), key.append(s)
    X, y, se2 = np.array(rows), np.array(y), np.array(se2)
    is_r, key = np.array(kind) == "r", np.array(key)
    C = np.zeros((2, P))
    C[0, R + S:R + S + K] = 1
    C[1, R + S + K:] = 1

    def solve(var):
        ws = 1 / np.sqrt(var)
        A = np.vstack([X * ws[:, None], 1e4 * ws.max() * C])
        b = np.concatenate([y * ws, np.zeros(2)])
        theta = np.linalg.lstsq(A, b, rcond=None)[0]
        return theta, np.linalg.pinv(A.T @ A)

    if K < 2:
        tr2, ts2, per = TAU_FLOOR_REGION ** 2, TAU_DEFAULT ** 2, {}
    else:
        tr2, ts2, per = _mom_tau2(X, C, y, se2, is_r, key)
    tau_r = np.full(R, math.sqrt(tr2))
    tau_s = np.array([math.sqrt(per.get(s, ts2)) for s in services])
    var = se2 + np.array([tau_r[ri[k]] ** 2 if r else tau_s[si[k]] ** 2 for k, r in zip(key, is_r)])
    theta, cov = solve(var)
    sd = np.sqrt(np.maximum(np.diag(cov), 0))
    n_r = {r: int((key[is_r] == r).sum()) for r in regions}
    n_s = {s: int((key[~is_r] == s).sum()) for s in services}
    return {
        "regions": {r: {"log_alpha": round(float(theta[ri[r]]), 6), "se": round(float(sd[ri[r]]), 6),
                        "tau": round(float(tau_r[ri[r]]), 6), "n": n_r[r]} for r in regions},
        "services": {s: {"log_beta": round(float(theta[R + si[s]]), 6), "se": round(float(sd[R + si[s]]), 6),
                         "tau": round(float(tau_s[si[s]]), 6), "n": n_s[s],
                         **({"global_only": True} if global_only[s] else {})} for s in services},
        "companies": {c: {"level": round(float(np.exp(theta[R + S + K + k])), 4)} for k, c in enumerate(companies)},
    }


def combine_contributions(docs: list[dict], exclude=()) -> dict:
    docs = sorted((d for d in docs if d["contributor"] not in set(exclude)), key=lambda d: d["contributor"])
    if not docs:
        raise SystemExit("No contribution to combine.")
    versions = {d["carbon_model_version"] for d in docs}
    if len(versions) > 1:
        raise SystemExit(f"Contributions mix carbon model versions {sorted(versions)}; combine one version at a time.")
    ids = [d["contributor"] for d in docs]
    if len(set(ids)) != len(ids):
        raise SystemExit("Duplicate contributor ids.")
    groups = sorted(set.intersection(*(set(d["scope_groups"]) for d in docs)))

    def pool(keep_ids):
        out = {}
        for g in groups:
            obs_r, obs_s = [], []
            for k, cid in enumerate(keep_ids):
                grp = next(d for d in docs if d["contributor"] == cid)["scope_groups"][g]
                obs_r += [(k, r, e["log_alpha"], e["se"]) for r, e in grp["regions"].items()]
                obs_s += [(k, s, e["log_beta"], e["se"], e.get("global_only", False)) for s, e in grp["services"].items()]
            out[g] = pool_group(obs_r, obs_s, keep_ids)
        return out

    prior = {
        "schema_version": SCHEMA_VERSION,
        "script_version": SCRIPT_VERSION,
        "carbon_model_version": versions.pop(),
        "contributors": ids,
        "windows": {d["contributor"]: [d["window"]["start"], d["window"]["end"]] for d in docs},
        "scope_groups": pool(ids),
        "leave_one_out": {},
    }
    if len(ids) > 1:
        prior["leave_one_out"] = {
            cid: {g: {k: v for k, v in grp.items() if k != "companies"} for g, grp in pool([i for i in ids if i != cid]).items()}
            for cid in ids
        }
    return prior


def _intensity_table(prior):
    """Per service: kgCO2e per $1,000 of list-price spend in an average Region, summed over scope groups."""
    rows = {}
    for grp in prior["scope_groups"].values():
        for s, e in grp["services"].items():
            r = rows.setdefault(s, {"kg": 0.0, "n": 0, "tau": 0.0})
            r["kg"] += 1000 * math.exp(e["log_beta"])
            r["n"] = max(r["n"], e["n"])
            r["tau"] = max(r["tau"], e["tau"])
    return rows


def prior_report(prior: dict) -> str:
    lines = [f"# Pooled coefficients, AWS carbon model {prior['carbon_model_version']}", "",
             f"{len(prior['contributors'])} contributors: {', '.join(prior['contributors'])}.", "",
             "Intensities are for an average contributor in an average Region, location-based method, "
             "all scopes. Spread is the typical difference between companies.", "",
             "| Service | Companies | kgCO2e per $1,000 list price | Spread between companies |",
             "| --- | --- | --- | --- |"]
    for s, r in sorted(_intensity_table(prior).items(), key=lambda kv: -kv[1]["kg"]):
        lines.append(f"| {s} | {r['n']} | {r['kg']:.2f} | ±{100 * (math.exp(r['tau']) - 1):.0f}% |")
    for g, grp in prior["scope_groups"].items():
        lines += ["", f"## Region multipliers, {g}", "", "| Region | Companies | Multiplier | 90% range |", "| --- | --- | --- | --- |"]
        for r, e in sorted(grp["regions"].items(), key=lambda kv: kv[1]["log_alpha"]):
            half = 1.645 * math.hypot(e["se"], e["tau"])
            lines.append(f"| {r} | {e['n']} | {math.exp(e['log_alpha']):.2f} | "
                         f"{math.exp(e['log_alpha'] - half):.2f} to {math.exp(e['log_alpha'] + half):.2f} |")
    return "\n".join(lines) + "\n"


def compare_priors(new: dict, old: dict, flag: float = 0.20) -> str:
    """How much a change in contributions moves the pooled values, net of the common shift."""
    lines = [f"### Effect on the pooled values ({len(old['contributors'])} -> {len(new['contributors'])} contributors)", ""]
    flagged = []
    for g in sorted(set(new["scope_groups"]) & set(old["scope_groups"])):
        for part, key in (("services", "log_beta"), ("regions", "log_alpha")):
            a, b = new["scope_groups"][g][part], old["scope_groups"][g][part]
            common = sorted(set(a) & set(b))
            if not common:
                continue
            d = np.array([a[x][key] - b[x][key] for x in common])
            shift = float(np.median(d))
            for x, dx in zip(common, d):
                move = math.exp(dx - shift) - 1
                if abs(move) > flag:
                    flagged.append(f"| {g} | {part[:-1]} | {x} | {100 * move:+.0f}% |")
            lines.append(f"- {g}, {part}: common shift {100 * (math.exp(shift) - 1):+.1f}%, "
                         f"largest move {100 * (math.exp(float(np.max(np.abs(d - shift)))) - 1):.1f}%")
            new_items = sorted(set(a) - set(b))
            if new_items:
                lines.append(f"  - newly covered: {', '.join(new_items)}")
    if flagged:
        lines += ["", f"**Moves above {100 * flag:.0f}%, review before merging:**", "",
                  "| Scope group | Kind | Name | Move |", "| --- | --- | --- | --- |"] + flagged
    else:
        lines += ["", f"No pooled value moves by more than {100 * flag:.0f}%."]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Simulate
# ---------------------------------------------------------------------------

SIM_REGIONS = {  # region: (alpha scope 2, alpha scope 1+3), shared by every company (AWS-wide)
    "eu-west-1": (1.30, 1.05), "eu-west-3": (0.20, 0.95), "eu-central-1": (1.45, 1.00), "eu-north-1": (0.10, 0.95),
    "us-east-1": (1.35, 1.00), "us-west-2": (0.55, 1.00), "ap-south-1": (2.60, 1.10), "ap-southeast-2": (2.10, 1.05),
}
SIM_SERVICES = [  # product code, beta scope 2, beta scope 1+3, share of accounts, mean monthly USD, global?, rare?
    ("AmazonEC2", 0.050, 0.027, 0.95, 10500, False, False),
    ("AmazonS3", 0.015, 0.012, 0.90, 1500, False, False),
    ("AmazonCloudFront", 0.010, 0.006, 0.25, 400, True, False),
    ("AmazonRDS", 0.045, 0.025, 0.60, 4000, False, False),
    ("AWSBackup", 0.012, 0.010, 0.00, None, False, False),  # follows RDS
    ("AmazonRedshift", 0.050, 0.028, 0.12, 6000, False, True),
    ("AWSLambda", 0.020, 0.012, 0.50, 300, False, False),
    ("AmazonDynamoDB", 0.018, 0.012, 0.40, 600, False, False),
    ("AmazonSageMaker", 0.070, 0.040, 0.08, 5000, False, True),
    ("AmazonES", 0.040, 0.022, 0.15, 1500, False, False),
    ("AWSELB", 0.010, 0.008, 0.70, 400, False, False),
    ("AmazonVPC", 0.005, 0.004, 0.80, 150, False, False),
    ("AmazonCloudWatch", 0.006, 0.005, 0.90, 200, False, False),
    ("AWSGlue", 0.030, 0.018, 0.12, 400, False, True),
    ("awskms", 0.004, 0.003, 0.80, 30, False, False),
    ("AmazonRoute53", 0.003, 0.003, 0.70, 40, True, False),
    ("AWSQueueService", 0.010, 0.008, 0.30, 50, False, False),
    ("AmazonBedrock", 0.080, 0.030, 0.10, 3000, False, True),
]
SIM_GROUPS = ("scope2_lbm", "scope1_3_lbm")


def _sim_company(rng, cid, n_accounts, months, region_use, adoption, betas, noise):
    rows = []
    for a in range(n_accounts):
        account = f"{cid:03d}{a:09d}"
        size = rng.lognormal(0, 1.2)
        used = [r for r, p in region_use.items() if rng.random() < p] or [max(region_use, key=region_use.get)]
        services = [s for s in SIM_SERVICES if s[4] is not None and rng.random() < adoption[s[0]]]
        backup_ratio = rng.lognormal(np.log(0.08), 0.4)
        for m in months:
            for region in used + ["global"]:
                for code, _, _, _, mean, is_global, _ in services:
                    if is_global != (region == "global"):
                        continue
                    x = mean * size * (1.0 if is_global else 1.0 / len(used)) * rng.lognormal(0, 0.15)
                    rows.append((m, account, region, code, x))
                    if code == "AmazonRDS":
                        rows.append((m, account, region, "AWSBackup", x * backup_ratio * rng.lognormal(0, 0.1)))
    spend = pd.DataFrame(rows, columns=["month", "account_id", "region", "service", "spend_usd"])
    spend["bucket"] = spend["service"].map(bucket_of)
    spend["price_basis"] = "list"
    for i, g in enumerate(SIM_GROUPS):
        alpha = {r: v[i] for r, v in SIM_REGIONS.items()} | {"global": 1.0}
        spend[g] = spend["spend_usd"] * spend["service"].map(betas[g]) * spend["region"].map(alpha)
    carbon = spend.groupby(KEYS, as_index=False)[list(SIM_GROUPS)].sum()
    n = len(carbon)
    carbon["scope2_lbm_kg"] = (carbon["scope2_lbm"] * rng.lognormal(0, noise, n)).round(3)  # 1 g resolution
    s13 = carbon["scope1_3_lbm"] * rng.lognormal(0, noise, n)
    carbon["scope1_kg"] = (s13 * 0.03).round(3)
    carbon["scope3_lbm_kg"] = (s13 * 0.97).round(3)
    carbon["total_lbm_kg"] = carbon[["scope1_kg", "scope2_lbm_kg", "scope3_lbm_kg"]].sum(axis=1).round(3)
    carbon["model_version"] = "v3.0.1"
    return spend.drop(columns=list(SIM_GROUPS)), carbon[["month", "account_id", "region", "bucket", "model_version"] + CARBON_COLS]


def simulate(out_dir: Path, n_companies=1, n_accounts=500, n_months=12, seed=7, noise=0.10):
    """One company: data in out_dir. Several: out_dir/company-01 ... with company-specific mixes."""
    rng = np.random.default_rng(seed)
    months = [str(p) for p in pd.period_range("2025-11", periods=n_months, freq="M")]
    base_beta = {g: {s[0]: s[1 + i] for s in SIM_SERVICES} for i, g in enumerate(SIM_GROUPS)}
    truth = {"alpha": {g: {r: v[i] for r, v in SIM_REGIONS.items()} | {"global": 1.0} for i, g in enumerate(SIM_GROUPS)},
             "beta": base_beta, "companies": {}}
    sizes = [n_accounts] if n_companies == 1 else np.geomspace(n_accounts, max(30, n_accounts // 15), n_companies).round().astype(int)
    out_dir.mkdir(parents=True, exist_ok=True)
    for k, size in enumerate(sizes):
        cid = f"company-{k + 1:02d}"
        if n_companies == 1:
            level = 1.0
            betas = base_beta
            region_use = {"eu-west-1": 0.55, "eu-west-3": 0.45, "eu-central-1": 0.35, "us-east-1": 0.30, "ap-south-1": 0.12}
            adoption = {s[0]: s[3] for s in SIM_SERVICES}
        else:
            level = float(np.exp(rng.normal(0, 0.08)))  # service mix, licenses: same AWS method, different $ per hardware
            betas = {g: {s: b * level * float(np.exp(rng.normal(0, 0.10))) for s, b in base_beta[g].items()} for g in SIM_GROUPS}
            picked = rng.choice(list(SIM_REGIONS), size=int(rng.integers(2, 6)), replace=False)
            region_use = {str(r): float(rng.uniform(0.3, 0.8)) for r in picked}
            adoption = {s[0]: (0.0 if s[6] and rng.random() > 0.5 else min(0.98, s[3] * float(rng.lognormal(0, 0.4))))
                        for s in SIM_SERVICES}
        spend, carbon = _sim_company(rng, k + 1, int(size), months, region_use, adoption, betas, noise)
        d = out_dir if n_companies == 1 else out_dir / cid
        d.mkdir(parents=True, exist_ok=True)
        write_data_file(carbon, d, "carbon.csv")
        write_data_file(spend, d, "spend.csv")
        truth["companies"][cid] = {"level": level, "beta": betas, "regions": sorted(region_use), "accounts": int(size)}
        log.info("Simulated %s: %d accounts, %d spend rows", cid, size, len(spend))
    (out_dir / "truth.json").write_text(json.dumps(truth, indent=2))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _fit_settings(args) -> Settings:
    d = Settings()
    cfg = Settings(**{k: getattr(args, k, getattr(d, k)) for k in Settings.__dataclass_fields__})
    cfg.months = cfg.months or None
    return cfg


def main(argv=None):
    """The command line. An EstimateError, which the library raises for a project it cannot estimate as given,
    ends the command with its message, as an exit did before 0.3.22."""
    try:
        return _main(argv)
    except EstimateError as e:
        raise SystemExit(str(e)) from None


def _main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=SCRIPT_VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    pp = sub.add_parser("pull", help="download carbon and list-price spend")
    pp.add_argument("--start", required=True, help="first month, YYYY-MM")
    pp.add_argument("--end", required=True, help="last month, YYYY-MM (inclusive)")
    pp.add_argument("--source", choices=["ce", "focus"], default="ce",
                    help="ce: Cost Explorer usage priced with the public Price List (default); focus: a FOCUS table "
                         "in Databricks or Athena, EXPERIMENTAL: never run on a real export, check it before fitting")
    pp.add_argument("--price-cache", type=Path, default=DEFAULT_PRICE_CACHE,
                    help="where public prices are cached between runs")
    pp.add_argument("--workers", type=int, default=4, help="Cost Explorer services queried in parallel")
    pp.add_argument("--fresh", action="store_true", help="discard the saved progress of an earlier pull and start over")
    pp.add_argument("--focus-table", help="FOCUS table, e.g. catalog.schema.table (with --source focus)")
    pp.add_argument("--engine", choices=["databricks", "athena"], default="databricks", help="with --source focus")
    pp.add_argument("--athena-database")
    pp.add_argument("--athena-workgroup")
    pp.add_argument("--athena-output", help="s3:// location for Athena results, if the workgroup has none")
    pp.add_argument("--focus-where", help="extra SQL condition, e.g. to exclude AWS Marketplace products")
    pp.add_argument("--focus-usage-type", default="auto",
                    help="column or SQL expression holding AWS usage types (auto: x_UsageType when the table has "
                         "it; none: no usage type, whole services only)")
    pp.add_argument("--out", default="data", type=Path)
    pp.add_argument("--checkpoint", type=Path,
                    help="saved Cost Explorer pages to build from (default: <out>/checkpoint): a variant of a pull, "
                         "such as --waf requests, in another folder without querying again")
    pp.add_argument("--waf", choices=WAF_BASES, default="list",
                    help="value AWS WAF at its list price (default) or on its requests, as awswaf:requests")
    pp.add_argument("--profile", help="AWS profile of the management (payer) account")
    pp.add_argument("--skip-carbon", action="store_true", help="refresh spend only")
    pp.add_argument("--no-marketplace", dest="marketplace", action="store_false",
                    help="leave out models run by Bedrock but billed through AWS Marketplace")

    def fit_settings_args(sp):
        d = Settings()
        sp.add_argument("--data", default="data", type=Path, help="folder holding carbon.csv and spend.csv(.gz)")
        sp.add_argument("--model-version", help="carbon model version to train on (default: latest)")
        sp.add_argument("--months", type=int, default=d.months, help="last N months used (0 = all)")
        sp.add_argument("--coverage", type=float, default=d.coverage, help="minimum share of Other spend for an own coefficient")
        sp.add_argument("--min-accounts", type=int, default=d.min_accounts)
        sp.add_argument("--min-spend", type=float, default=d.min_spend, help="drop account-Region-month-bucket rows below this USD")
        sp.add_argument("--ridge", type=float, default=d.ridge)
        sp.add_argument("--alpha-shrink", type=float, default=d.alpha_shrink)
        sp.add_argument("--weight-power", type=float, default=d.weight_power,
                        help="0 = plain least squares (large rows count most), 1 = every row counts alike "
                             "(default 0.5)")
        sp.add_argument("--alpha-buckets", default=d.alpha_buckets,
                        help="buckets the Region multipliers are fitted on: EC2,S3 (default), or all")
        sp.add_argument("--no-regional", dest="regional", action="store_false",
                        help="one Bedrock coefficient for every Region, instead of one per Region")
        sp.add_argument("--split-alpha", dest="split_alpha", action="store_true", default=d.split_alpha,
                        help="Region multipliers of its own for the Other bucket (the default)")
        sp.add_argument("--shared-alpha", dest="split_alpha", action="store_false",
                        help="one Region multiplier for every bucket")
        sp.add_argument("--other-level", choices=["account", "row"], default=d.other_level,
                        help="fit the Other bucket per Region row (default) or on account-month totals")
        sp.add_argument("--no-components", dest="components", action="store_false",
                        help="fit EC2 and S3 as whole services, not by usage component")
        sp.add_argument("--no-cross-bucket", dest="cross_bucket", action="store_false",
                        help="no Other-bucket coefficient for EC2 volumes, snapshots, NAT and transfer")
        sp.add_argument("--ec2-unit", choices=["hours", "usd"], default=d.ec2_unit,
                        help="EC2 instances by list-price dollars (default) or by normalized instance-hours")
        sp.add_argument("--ec2-split", choices=["component", "family", "launch", "age"], default=d.ec2_split,
                        help="EC2 instances by component (default), with a coefficient per instance family, per "
                             "component and family launch period (launch), or per component and the family's age "
                             "when the hours run (age: 0-1, 2-5, 6-8, 9+ years)")
        sp.add_argument("--no-grid-prior", dest="grid_prior", action="store_false",
                        help="no prior from grid intensity and price level for the Region multipliers")
        sp.add_argument("--exclude-regions", default=d.exclude_regions,
                        help="nonfunctional Regions left out of the fit, comma-separated (default me-south-1, Bahrain, "
                             "out of service since the strikes of March and April 2026); '' keeps every Region")
        sp.add_argument("--ec2-era", dest="ec2_era", action="store_true", default=d.ec2_era,
                        help="fit Xen-era instance families (x1, x1e, m4, t2, c4, r4...) apart from Nitro ones (default)")
        sp.add_argument("--no-ec2-era", dest="ec2_era", action="store_false",
                        help="Xen-era and Nitro instance families together in each component")
        sp.add_argument("--ec2-migration", dest="ec2_migration", action="store_true", default=d.ec2_migration,
                        help="fit families AWS moved to Nitro hardware (2022-2024 waves: m1-m4, c1, c3, c4, r3, r4, "
                             "i2, t1, t2) apart from the year after their wave (default)")
        sp.add_argument("--no-ec2-migration", dest="ec2_migration", action="store_false",
                        help="keep moved families with their original hardware, whatever the date")
        sp.add_argument("--moved", default=d.moved,
                        help="migration years beyond or instead of the announced waves, family=year comma-separated; "
                             "a year of 0 removes a family, 'none' adds nothing (default x1=2025,x1e=2025: in no "
                             "announced wave, but fading to zero through 2025 on the real estate)")
        sp.add_argument("--family-spread", type=float, default=d.family_spread,
                        help="with --ec2-split family: how far families may sit from their component's average, "
                             "as a share of it (default 0.5; 0 = fitted freely)")
        sp.add_argument("--folds", type=int, default=d.folds)
        sp.add_argument("--bootstrap", type=int, default=d.bootstrap)
        sp.add_argument("--seed", type=int, default=d.seed)
        sp.add_argument("--min-improvement", type=float, default=d.min_improvement)
        sp.add_argument("--max-calibration-wape", type=float, default=d.max_calibration_wape)
        sp.add_argument("--prior-strength", type=float, default=d.prior_strength,
                        help="weight of the pooled prior: 1 = as estimated, 0.5 = half, 0 = ignore")

    pf = sub.add_parser("fit", help="fit and validate the model")
    fit_settings_args(pf)
    pf.add_argument("--out", default="model", type=Path)
    pf.add_argument("--prior", type=Path, help="pooled prior.json")
    pf.add_argument("--self", dest="self_id", help="your contributor id, to leave your own data out of the prior")

    pd_ = sub.add_parser("diagnose", help="compare fit options quickly on your data (no files written)")
    fit_settings_args(pd_)

    pg = sub.add_parser("regions", help="Region multipliers against grid intensity, and each Region held out")
    fit_settings_args(pg)
    pg.add_argument("--top", type=int, default=15, help="Regions held out, by spend (default 15)")

    pa = sub.add_parser("amortization", help="EC2 instance coefficients period by period, to test hardware write-off")
    fit_settings_args(pa)
    pa.set_defaults(months=0, bootstrap=20)
    pa.add_argument("--period", dest="period_months", type=int, default=6, help="months per period (default 6)")

    pk = sub.add_parser("check", help="compare the saved pull with Cost Explorer's totals; inspect accounts")
    pk.add_argument("--data", default="data", type=Path)
    pk.add_argument("--accounts", nargs="*", default=[], help="account ids, or their last digits, to inspect")
    pk.add_argument("--profile", help="AWS profile of the management (payer) account")
    pk.add_argument("--offline", action="store_true",
                    help="skip the Cost Explorer comparisons: only the chosen accounts' EC2 usage, from the saved pull")
    pk.add_argument("--price-cache", type=Path, default=DEFAULT_PRICE_CACHE,
                    help="where the pull cached public prices (its service codes map Cost Explorer names, for a FOCUS pull)")

    pr = sub.add_parser("predict", help="estimate a project's monthly emissions")
    pr.add_argument("--model", default="model/model.json", type=Path)
    pr.add_argument("--project", type=Path, help="CSV with region, service, monthly_spend_usd; or region, instance, monthly_hours for EC2; "
                         "or an AWS Pricing Calculator CSV export")
    pr.add_argument("--estimate", help="a Pricing Calculator workload estimate's id, read by API instead of a file")
    pr.add_argument("--list-estimates", action="store_true", help="list the account's workload estimates and stop")
    pr.add_argument("--test-estimate", action="store_true",
                    help="create a small workload estimate of known usage, read it back, report what came back, "
                         "delete it, and predict it")
    pr.add_argument("--keep-test-estimate", action="store_true", help="with --test-estimate: do not delete it")
    pr.add_argument("--estimate-lines", type=Path, help="with --estimate: write its usage lines, as read, to this CSV")
    pr.add_argument("--profile", help="AWS profile of the account holding the workload estimate")
    pr.add_argument("--price-cache", type=Path, default=DEFAULT_PRICE_CACHE,
                    help="Price List cache shared with pull")
    pr.add_argument("--out", type=Path, help="write the estimate to this CSV")
    pr.add_argument("--year", type=int, help="year the project runs, for a model fitted by family age (default: this year)")
    pr.add_argument("--physical", action="store_true",
                    help="price a previous-generation instance (t2, m4, x1...) as its current successor (t3, m5, "
                         "x2idn) where the model carries it at under half its successor's carbon for the same hours, "
                         "as after AWS moved it to Nitro hardware")

    pe = sub.add_parser("export", help="write the shareable contribution file")
    pe.add_argument("--model", default="model/model.json", type=Path)
    pe.add_argument("--contributor", required=True, help="pseudonymous id, e.g. acme-energy")
    pe.add_argument("--out", type=Path, help="default: contributions/<model version>/<contributor>.json")

    prt = sub.add_parser("runtime-model", help="write model.json without spend, for servers and pipelines that predict")
    prt.add_argument("--model", default="model/model.json", type=Path)
    prt.add_argument("--out", type=Path, help="default: runtime_model.json next to the model")

    pv = sub.add_parser("validate", help="check contribution files against the protocol")
    pv.add_argument("files", nargs="+", type=Path)

    pc = sub.add_parser("combine", help="pool contribution files into a prior")
    pc.add_argument("files", nargs="+", type=Path)
    pc.add_argument("--exclude", nargs="*", default=[], help="contributor ids to leave out")
    pc.add_argument("--out", default="prior.json", type=Path)
    pc.add_argument("--report", type=Path, help="write a Markdown summary of the pooled values")
    pc.add_argument("--compare", type=Path, help="earlier prior.json to compare against")
    pc.add_argument("--summary", type=Path, help="write the comparison (or the report) as Markdown here")

    ps = sub.add_parser("simulate", help="write synthetic data with known coefficients")
    ps.add_argument("--out", default="data_sim", type=Path)
    ps.add_argument("--companies", type=int, default=1)
    ps.add_argument("--accounts", type=int, default=500, help="accounts of the largest company")
    ps.add_argument("--months", type=int, default=12)
    ps.add_argument("--seed", type=int, default=7)

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)

    if args.cmd == "pull":
        args.out.mkdir(parents=True, exist_ok=True)
        needs_aws = not args.skip_carbon or args.source == "ce" or args.engine == "athena" or bool(args.profile)
        session = _session(args.profile) if needs_aws else None
        if not args.skip_carbon:
            write_data_file(pull_carbon(session, args.start, args.end), args.out, "carbon.csv")
        if args.source == "ce":
            pull_spend_ce(session, args.start, args.end, args.price_cache, args.checkpoint or args.out / "checkpoint",
                          args.workers, args.fresh, args.out / "unpriced.csv", spend_path=args.out / "spend.csv.gz",
                          marketplace=args.marketplace, waf_basis=args.waf)
        else:
            if not args.focus_table:
                raise SystemExit("--focus-table is required with --source focus")
            athena = {"database": args.athena_database, "workgroup": args.athena_workgroup, "output": args.athena_output}
            spend, totals = pull_spend_focus(args.focus_table, args.start, args.end, args.engine, args.focus_where,
                                             session, athena, args.focus_usage_type, args.price_cache, args.waf)
            remove_data_file(args.out, "spend.csv")
            spend.to_csv(args.out / "spend.csv.gz", index=False, compression="gzip")
            totals.to_csv(args.out / FOCUS_TOTALS_FILE, index=False)
        if session is not None:
            try:  # Region price levels, for the grid prior of the Region multipliers
                reference_prices(session, args.price_cache.with_name("region_prices.csv")).to_csv(
                    args.out / "region_prices.csv", index=False)
            except Exception as err:  # never lose a pull for it
                log.warning("Region price levels not fetched (%s); the grid prior uses your own prices", err)
        log.info("Wrote %s", args.out)

    elif args.cmd == "fit":
        cfg = _fit_settings(args)
        prior_doc = json.loads(args.prior.read_text()) if args.prior else None
        keep = set()
        if prior_doc:
            for grp in load_prior_groups(prior_doc, args.self_id).values():
                keep |= set(grp.get("services", {}))
        ds = prepare(*load_csvs(args.data), cfg, keep_services=keep, grid=load_grid(args.data))
        validation = run_fit(ds, cfg, args.out, prior_doc, args.self_id)
        print_summary(ds, validation, cfg)
        print(f"Model and reports written to {args.out}/")

    elif args.cmd == "diagnose":
        print(diagnose(*load_csvs(args.data), _fit_settings(args), grid=load_grid(args.data)))

    elif args.cmd == "regions":
        print(region_check(*load_csvs(args.data), _fit_settings(args), grid=load_grid(args.data), top=args.top))

    elif args.cmd == "amortization":
        print(amortization(args.data, _fit_settings(args)))

    elif args.cmd == "check":
        if not args.offline:
            print(check_pull(_session(args.profile), args.data, args.accounts,
                             args.price_cache.with_name("service_codes_v2.json")))
        if args.accounts:
            print(ec2_usage_detail(args.data, args.accounts))

    elif args.cmd == "predict":
        if args.list_estimates:
            est = list_workload_estimates(_session(args.profile))
            print(est.to_string(index=False) if len(est) else "No workload estimates in this account")
            return
        if sum(map(bool, (args.project, args.estimate, args.test_estimate))) != 1:
            raise SystemExit("predict: give --project FILE or --estimate ID (see --list-estimates), or --test-estimate")
        model = json.loads(args.model.read_text())
        if args.test_estimate:
            project = test_workload_estimate(_session(args.profile), model, args.price_cache, args.keep_test_estimate)
        elif args.estimate:
            lines = [] if args.estimate_lines else None
            project = estimate_project(_session(args.profile), args.estimate, model, args.price_cache, lines)
            if lines is not None:
                pd.DataFrame(lines).to_csv(args.estimate_lines, index=False)
                log.info("Usage lines as read: %s", args.estimate_lines)
        else:
            project = read_project(args.project, model)
        est = predict_project(model, project, args.year, physical=args.physical)
        pd.set_option("display.width", 200)
        print(est.round(2).to_string(index=False))
        total = est.iloc[-1]
        print(f"\nEstimated {total['total_kg'] / 1000:.2f} tCO2e per month, {12 * total['total_kg'] / 1000:.1f} tCO2e per year "
              f"(location-based, carbon model {model['carbon_model_version']})")
        if total.get("low_confidence"):
            print("Warning: part of this estimate relies on low-confidence coefficients.")
        if args.out:
            est.to_csv(args.out, index=False)

    elif args.cmd == "export":
        doc = export_contribution(json.loads(args.model.read_text()), args.contributor)
        out = args.out or Path("contributions") / doc["carbon_model_version"] / f"{args.contributor}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
        n = sum(len(g["services"]) for g in doc["scope_groups"].values())
        print(f"Wrote {out}: {n} service coefficients, no spend. Check it with: validate {out}")

    elif args.cmd == "runtime-model":
        out = args.out or args.model.with_name("runtime_model.json")
        out.write_text(json.dumps(runtime_model(json.loads(args.model.read_text()))))
        print(f"Wrote {out}: the model without spend (shares within each bucket) and with account bands, "
              f"for the MCP server and pipelines")

    elif args.cmd == "validate":
        failed = 0
        for f in args.files:
            errs = validate_contribution(f)
            if errs:
                failed += 1
                print(f"FAIL {f}")
                for e in errs:
                    print(f"  - {e}")
            else:
                print(f"OK   {f}")
        sys.exit(1 if failed else 0)

    elif args.cmd == "combine":
        docs = [json.loads(f.read_text()) for f in args.files]
        prior = combine_contributions(docs, args.exclude)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(prior, indent=2, sort_keys=True) + "\n")
        report = prior_report(prior)
        if args.report:
            args.report.write_text(report)
        if args.summary:
            text = compare_priors(prior, json.loads(args.compare.read_text())) if args.compare else report
            args.summary.write_text(text)
        print(f"Pooled {len(prior['contributors'])} contributions into {args.out}")

    elif args.cmd == "simulate":
        simulate(args.out, args.companies, args.accounts, args.months, args.seed)


if __name__ == "__main__":
    main()
