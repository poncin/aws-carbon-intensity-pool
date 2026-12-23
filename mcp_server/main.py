"""MCP server for the carbon intensity model: what AWS Sustainability will report for a project, read-only.

EXPERIMENTAL, mainly scaffolding: not yet run against AWS or with Ops Agent; tool names, inputs and responses will
change. The estimates are the library's predict_project, unchanged.

Runs on Amazon Bedrock AgentCore Runtime (MCP protocol, Streamable HTTP, stateless, 0.0.0.0:8000/mcp), behind an
AgentCore Gateway, or locally for development:

    python mcp_server/main.py --model model/runtime_model.json --port 8000

It needs only the runtime model (`aws_carbon_model.py runtime-model`): coefficients, multipliers and list prices per
normalized hour, no spend. It makes no AWS call and writes nothing.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))         # in the deployment package, aws_carbon_model.py sits beside this file
sys.path.insert(1, str(HERE.parent))  # in the repository, one folder up

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

import aws_carbon_model as m  # noqa: E402
from mcp.server import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

log = logging.getLogger("carbon_mcp")
MAX_LINES = 500
MAX_CSV_BYTES = 1_000_000
FLAGGED_NETWORK_VARIANTS = {"r5dn", "r6idn", "m5zn"}  # FINDINGS.md: two workloads on these ran ~3x (m5n and c5n did not)
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)

GUIDANCE = (
    "Figures are what AWS Sustainability will report for the lines given (location-based, under the carbon model "
    "version in 'basis'), estimated from one company's fitted model: not physical emissions, not market-based. "
    "Give every figure with its range and name the low-confidence lines. Prefer instance lines (instance type and "
    "hours) for EC2; give other services at public on-demand list price without licenses; never guess a price. "
    "Never recommend moving to, or staying on, older instance families to lower reported carbon: AWS's figures can "
    "favour old hardware. Compare figures only under the same carbon model version."
)


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

def load_model(path: str | Path) -> dict:
    """The runtime model; a full model.json is converted on load, so no spend is ever held by the server."""
    model = json.loads(Path(path).read_text())
    if not {"features", "regions", "groups"} <= set(model):
        raise SystemExit(f"{path} is not a model.json written by aws_carbon_model.py fit")
    if str(model.get("script_version", "")).split(".")[:2] != m.SCRIPT_VERSION.split(".")[:2]:
        log.warning("Model written by script %s, server runs %s", model.get("script_version"), m.SCRIPT_VERSION)
    return m.runtime_model(model)


MODEL: dict = {}


def model() -> dict:
    if not MODEL:
        MODEL.update(load_model(os.environ.get("CARBON_MODEL", HERE / "runtime_model.json")))
    return MODEL


def basis(md: dict) -> dict:
    window = md.get("window") or [None, None]
    return {"what": "what AWS Sustainability will report, location-based (Scope 2 and Scope 1 + 3)",
            "carbon_model_version": md.get("carbon_model_version"),
            "fit_window": f"{window[0]} to {window[-1]}",
            "price_basis": "public on-demand list price, licenses excluded",
            "units": "kg CO2e per month", "script_version": md.get("script_version")}


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

class Line(BaseModel):
    """One project line: a service at its monthly list-price spend, or an EC2 instance type and its hours."""
    region: str = Field(description="AWS Region code or name, e.g. eu-west-3 or Europe (Paris); 'global' for CloudFront")
    service: str | None = Field(None, description="AWS product code (AmazonRDS), component (AmazonS3:infrequent) "
                                "or common name (RDS, aws_db_instance). Leave empty on an instance line.")
    monthly_spend_usd: float | None = Field(None, ge=0, description="Monthly spend at public on-demand list price, "
                                            "without licenses (RDS at an open-source engine's price)")
    instance: str | None = Field(None, description="EC2 instance type for an instance line, e.g. m7i.xlarge")
    monthly_hours: float | None = Field(None, ge=0, description="Instance hours a month on an instance line "
                                        "(730 = one instance all month; 3 instances = 2190)")
    item: str | None = Field(None, max_length=200, description="Your label for the line, returned as given")


def to_project(lines: list[Line] | None, md: dict) -> pd.DataFrame:
    if not lines:
        raise ToolError("Give at least one line")
    if len(lines) > MAX_LINES:
        raise ToolError(f"At most {MAX_LINES} lines per call")
    rows = []
    for i, ln in enumerate(lines, 1):
        try:
            region = m.resolve_region(ln.region)
            if ln.instance:
                if ln.monthly_hours is None:
                    raise m.EstimateError(f"line {i}: an instance line needs monthly_hours")
                rows.append({"region": region, "service": "", "instance": ln.instance.strip(),
                             "monthly_hours": float(ln.monthly_hours), "monthly_spend_usd": np.nan,
                             "item": ln.item or ""})
            else:
                if ln.monthly_spend_usd is None:
                    raise m.EstimateError(f"line {i}: give monthly_spend_usd, or an instance and monthly_hours")
                rows.append({"region": region, "service": m.resolve_service(md, ln.service or ""),
                             "instance": "", "monthly_hours": np.nan,
                             "monthly_spend_usd": float(ln.monthly_spend_usd), "item": ln.item or ""})
        except m.EstimateError as e:
            raise ToolError(f"line {i}: {e}" if not str(e).startswith("line ") else str(e)) from None
    return pd.DataFrame(rows)


def calculator_project(text: str, md: dict) -> pd.DataFrame:
    if len(text.encode()) > MAX_CSV_BYTES:
        raise ToolError("The Pricing Calculator export is over 1 MB")
    try:
        project = m.project_from_text(text, md, name="Pricing Calculator export")
    except m.EstimateError as e:
        raise ToolError(str(e)) from None
    if len(project) > MAX_LINES:
        raise ToolError(f"At most {MAX_LINES} lines per call")
    return checked(project)


def checked(project: pd.DataFrame) -> pd.DataFrame:
    """Every line needs a usable quantity: a finite spend, or an instance with finite hours. A blank cell reaches
    pandas as NaN, which would otherwise pass through the fit as a null total and break the response instead."""
    def num(name):  # a column the project file need not carry at all
        if name not in project.columns:
            return pd.Series(np.nan, index=project.index, dtype="float64")
        return pd.to_numeric(project[name], errors="coerce")
    inst = (project["instance"].fillna("") if "instance" in project.columns
            else pd.Series("", index=project.index, dtype=object)).astype(str).str.strip()
    hours, spend = num("monthly_hours"), num("monthly_spend_usd")
    ok = np.where(inst != "", np.isfinite(hours), np.isfinite(spend))
    if not ok.all():
        flagged = np.flatnonzero(~ok)
        bad = ", ".join(str(i + 1) for i in flagged[:5]) + (", ..." if len(flagged) > 5 else "")
        raise ToolError(f"{'line' if len(flagged) == 1 else 'lines'} {bad}: give monthly_spend_usd, "
                        f"or an instance and monthly_hours")
    return project


def run(project: pd.DataFrame, md: dict, draws: bool = False):
    with m.collect_warnings() as warnings:
        try:
            result = m.predict_project(md, project, return_draws=draws)
        except m.EstimateError as e:
            raise ToolError(str(e)) from None
    return result, list(warnings)


# ---------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------

def _num(x, nd=3):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if not np.isfinite(v) else round(v, nd)


def _text(x) -> str:
    return "" if x is None or (isinstance(x, float) and np.isnan(x)) else str(x)


def line_dicts(table: pd.DataFrame) -> list[dict]:
    out = []
    for _, r in table[table["region"] != "TOTAL"].iterrows():
        d = {"item": _text(r.get("item")), "region": r["region"], "service": _text(r.get("service")),
             "monthly_list_usd": _num(r.get("monthly_spend_usd"), 2),
             "scope2_kg": _num(r.get("scope2_lbm_kg")), "scope1_3_kg": _num(r.get("scope1_3_lbm_kg")),
             "total_kg": _num(r.get("total_kg")),
             "range_kg": [_num(r.get("total_kg_p5")), _num(r.get("total_kg_p95"))],
             "source": _text(r.get("source")), "low_confidence": bool(r.get("low_confidence"))}
        if _text(r.get("instance")):
            d["instance"], d["monthly_hours"] = r["instance"], _num(r.get("monthly_hours"), 1)
        out.append(d)
    return out


def total_dict(table: pd.DataFrame) -> dict:
    t = table[table["region"] == "TOTAL"].iloc[0]
    return {"scope2_kg": _num(t.get("scope2_lbm_kg")), "scope1_3_kg": _num(t.get("scope1_3_lbm_kg")),
            "total_kg": _num(t.get("total_kg")), "range_kg": [_num(t.get("total_kg_p5")), _num(t.get("total_kg_p95"))],
            "tonnes_per_year": _num(12 * float(t.get("total_kg")) / 1000, 3)}


def flags(lines: list[dict], warnings: list[str]) -> dict:
    fam = lambda d: d.get("instance", "").partition(".")[0]
    return {"low_confidence": [d["item"] or d["service"] or d.get("instance", "") for d in lines if d["low_confidence"]],
            "previous_generation": [d["instance"] for d in lines if fam(d) in m.XEN_FAMILIES],
            "network_optimized_may_run_low": [d["instance"] for d in lines if fam(d) in FLAGGED_NETWORK_VARIANTS],
            "priced_at_zero": [d["item"] or d["service"] for d in lines if not d.get("instance")
                               and (d["monthly_list_usd"] or 0) == 0],
            "region_from_grid_prior": sorted({w.split("'")[1].removesuffix(m.OTHER_REGION_SUFFIX) for w in warnings
                                              if "grid intensity" in w and w.startswith("Region '")})}


def summary(total: dict, md: dict) -> str:
    lo, hi = total["range_kg"]
    rng = f" ({lo:,.1f} to {hi:,.1f})" if lo is not None and hi is not None else ""
    return (f"{total['total_kg']:,.1f} kg CO2e a month{rng}, about {total['tonnes_per_year']:,.2f} t a year: what AWS "
            f"Sustainability will report, location-based, carbon model {md.get('carbon_model_version')}.")


def envelope(table: pd.DataFrame, warnings: list[str], md: dict) -> dict:
    lines = line_dicts(table)
    total = total_dict(table)
    return {"summary": summary(total, md), "total": total, "lines": lines, "flags": flags(lines, warnings),
            "warnings": warnings, "basis": basis(md), "guidance": GUIDANCE}


def logged(tool: str, n: int, total: float | None, started: float):
    log.info("tool=%s lines=%d total_kg=%s model=%s ms=%d", tool, n, total, MODEL.get("carbon_model_version"),
             1000 * (time.time() - started))


# ---------------------------------------------------------------------------
# Server and tools
# ---------------------------------------------------------------------------

mcp = MCPServer(name="carbon-estimate", version=m.SCRIPT_VERSION, instructions=GUIDANCE)


@mcp.tool(annotations=READ_ONLY)
def estimate_project(lines: list[Line] | None = None, calculator_csv: str | None = None) -> dict[str, Any]:
    """Monthly carbon AWS Sustainability will report for a project: per line and in total, kg CO2e for Scope 2 and
    Scope 1 + 3, with a 5 to 95% range, where each coefficient comes from, and flags. Give lines (an EC2 instance
    type and its monthly hours, or a service and its monthly public list-price spend), or as calculator_csv the text
    of an AWS Pricing Calculator CSV export (My estimate > Export > CSV) or of a project CSV with the columns region,
    service, monthly_spend_usd, instance, monthly_hours."""
    started, md = time.time(), model()
    if calculator_csv:
        project = calculator_project(calculator_csv, md)
    else:
        project = to_project(lines, md)
    table, warnings = run(project, md)
    out = envelope(table, warnings, md)
    logged("estimate_project", len(project), out["total"]["total_kg"], started)
    return out


@mcp.tool(annotations=READ_ONLY)
def compare_projects(base: list[Line], proposed: list[Line]) -> dict[str, Any]:
    """The change in monthly carbon between two versions of a project (for example before and after an
    infrastructure change), with the change's own 5 to 95% range: both versions are computed from the same
    bootstrap draws, so the uncertainty they share cancels. Also returns each version's total and the change per
    Region and service or instance."""
    started, md = time.time(), model()
    (tb, _, db), wb = run(to_project(base, md), md, draws=True)
    (tp, _, dp), wp = run(to_project(proposed, md), md, draws=True)
    total_b, total_p = total_dict(tb), total_dict(tp)
    change = {"total_kg": _num(total_p["total_kg"] - total_b["total_kg"]),
              "tonnes_per_year": _num(12 * (total_p["total_kg"] - total_b["total_kg"]) / 1000, 3)}
    if db is not None and dp is not None:
        change["range_kg"] = [_num(np.percentile(dp - db, 5)), _num(np.percentile(dp - db, 95))]

    def by_key(t):
        t = t[t["region"] != "TOTAL"]
        # predict_project gives an "instance" column only when a line is an instance line
        inst = (t["instance"] if "instance" in t.columns else pd.Series("", index=t.index)).fillna("").astype(str)
        svc = t["service"].fillna("").astype(str)
        key = t["region"] + " " + np.where(inst != "", inst, svc)
        return t.groupby(key)["total_kg"].sum()
    kb, kp = by_key(tb), by_key(tp)
    keys = sorted(set(kb.index) | set(kp.index))
    per = [{"line": k, "base_kg": _num(kb.get(k, 0.0)), "proposed_kg": _num(kp.get(k, 0.0)),
            "change_kg": _num(kp.get(k, 0.0) - kb.get(k, 0.0))} for k in keys]
    per.sort(key=lambda d: -abs(d["change_kg"] or 0))
    lo, hi = change.get("range_kg", [None, None])
    rng = f" ({lo:+,.1f} to {hi:+,.1f})" if lo is not None else ""
    lines_p = line_dicts(tp)
    out = {"summary": f"{change['total_kg']:+,.1f} kg CO2e a month{rng}, {change['tonnes_per_year']:+,.2f} t a year: "
                      f"the change AWS Sustainability will report, location-based, carbon model "
                      f"{md.get('carbon_model_version')}.",
           "change": change, "base_total": total_b, "proposed_total": total_p, "by_line": per,
           "flags": flags(lines_p, wp), "warnings": list(dict.fromkeys(wb + wp)), "basis": basis(md),
           "guidance": GUIDANCE}
    logged("compare_projects", len(base) + len(proposed), change["total_kg"], started)
    return out


@mcp.tool(annotations=READ_ONLY)
def compare_regions(lines: list[Line], regions: list[str] | None = None) -> dict[str, Any]:
    """The same project's monthly carbon in other AWS Regions, lowest first, each with its 5 to 95% range. regions:
    Region codes or names to compare (default: every Region the model covers). Lines in 'global' (CloudFront) stay
    global. A Region whose multiplier comes from its grid's carbon intensity rather than the company's own usage is
    flagged: its figure is less certain."""
    started, md = time.time(), model()
    project = to_project(lines, md)
    excluded = m.excluded_regions(md.get("settings", {}))
    if regions:
        try:
            candidates = list(dict.fromkeys(m.resolve_region(r) for r in regions))
        except m.EstimateError as e:
            raise ToolError(str(e)) from None
    else:
        candidates = sorted({str(r) for r in md["regions"] if not str(r).endswith(m.OTHER_REGION_SUFFIX)
                             and str(r) != "global"} - set(excluded))
    own = {str(r) for r in md["regions"]}
    results, skipped = [], []
    for region in candidates:
        moved = project.assign(region=np.where(project["region"] == "global", "global", region))
        try:
            table, warnings = run(moved, md)
        except ToolError as e:
            skipped.append({"region": region, "reason": str(e)})
            continue
        t = total_dict(table)
        results.append({"region": region, "total_kg": t["total_kg"], "range_kg": t["range_kg"],
                        "tonnes_per_year": t["tonnes_per_year"],
                        "multiplier_from_grid_prior": region not in own or any("grid intensity" in w for w in warnings)})
    results.sort(key=lambda d: d["total_kg"] if d["total_kg"] is not None else float("inf"))
    best = results[0] if results else None
    out = {"summary": (f"Lowest: {best['region']} at {best['total_kg']:,.1f} kg CO2e a month, of {len(results)} Regions "
                       f"compared (what AWS Sustainability will report, location-based, carbon model "
                       f"{md.get('carbon_model_version')})." if best else "No Region could be estimated."),
           "regions": results, "skipped": skipped, "basis": basis(md), "guidance": GUIDANCE}
    logged("compare_regions", len(project), best["total_kg"] if best else None, started)
    return out


@mcp.tool(annotations=READ_ONLY)
def lookup_coefficient(region: str, service: str | None = None, instance: str | None = None) -> dict[str, Any]:
    """One intensity, as the model holds it: for a service, kg CO2e per dollar of public list-price spend in a
    Region; for an EC2 instance type, kg CO2e per instance-hour. Each by scope group, with its 5 to 95% range and
    whether it is low confidence."""
    started, md = time.time(), model()
    if bool(service) == bool(instance):
        raise ToolError("Give either service or instance")
    if instance:
        project = to_project([Line(region=region, instance=instance, monthly_hours=1000.0)], md)
        unit, per = "kg CO2e per instance-hour", 1000.0
    else:
        project = to_project([Line(region=region, service=service, monthly_spend_usd=1000.0)], md)
        unit, per = "kg CO2e per list-price dollar", 1000.0
    table, warnings = run(project, md)
    r = table.iloc[0]
    out = {"region": project["region"].iloc[0], "service": _text(project["service"].iloc[0]),
           "instance": instance or "", "unit": unit,
           "scope2": _num(r["scope2_lbm_kg"] / per, 6), "scope1_3": _num(r["scope1_3_lbm_kg"] / per, 6),
           "total": _num(r["total_kg"] / per, 6),
           "range": [_num(r["total_kg_p5"] / per, 6), _num(r["total_kg_p95"] / per, 6)],
           "source": _text(r.get("source")), "low_confidence": bool(r.get("low_confidence")),
           "warnings": warnings, "basis": basis(md)}
    if instance:
        out["list_usd_per_hour"] = _num(r["monthly_spend_usd"] / per, 5)
    logged("lookup_coefficient", 1, out["total"], started)
    return out


@mcp.tool(annotations=READ_ONLY)
def list_services(search: str | None = None) -> dict[str, Any]:
    """The services and components the model has coefficients for, the common names it accepts for them, and the
    two line types. search: part of a name to filter on (case-insensitive)."""
    md = model()
    low = set(md.get("low_confidence_features", []))
    items = {}
    for f in md["features"]:
        base = m.feature_base(f)
        d = items.setdefault(base, {"name": base, "bucket": md["feature_bucket"].get(f, "Other"),
                                    "low_confidence": False})
        d["low_confidence"] |= f in low
    for svc in md.get("service_mix", {}):
        items.setdefault(svc, {"name": svc, "bucket": m.bucket_of(svc), "low_confidence": False,
                               "split_by_mix": True})
    q = (search or "").strip().lower()
    names = sorted((d for d in items.values() if not q or q in d["name"].lower()), key=lambda d: d["name"])
    aliases = {k: v for k, v in sorted(m.SERVICE_ALIASES.items()) if not q or q in k or q in v.lower()}
    return {"services": names, "aliases": aliases,
            "line_types": {"instance": "region, instance (e.g. m7i.xlarge), monthly_hours",
                           "spend": "region, service, monthly_spend_usd at public on-demand list price, no licenses"},
            "note": "A service the model has no coefficient for is estimated from its long tail or bucket average, "
                    "and says so in 'source' and 'warnings'.",
            "basis": basis(md)}


@mcp.tool(annotations=READ_ONLY)
def model_info() -> dict[str, Any]:
    """What the figures rest on: the AWS carbon model version, the fit window, the accuracy on held-out accounts,
    low-confidence services, and known limits."""
    md = model()
    hw = md.get("holdout_wape_own") or {}
    return {"basis": basis(md), "accounts": md.get("accounts"), "months": md.get("months"),
            "accuracy": {"other_bucket_heldout_wape": _num(hw.get("model")), "flat_ratio_baseline_wape": _num(hw.get("baseline"))},
            "low_confidence": sorted({m.feature_base(f) for f in md.get("low_confidence_features", [])}),
            "regions": sorted({str(r) for r in md["regions"] if not str(r).endswith(m.OTHER_REGION_SUFFIX)}),
            "excluded_regions": sorted(m.excluded_regions(md.get("settings", {}))),
            "limits": ["EC2 is calibrated to about 15% per account (19% on held-out accounts), above the 10% target",
                       "Network-optimized variants (r5dn, r6idn, m5zn) may run up to three times above their estimate",
                       "AWS carbon model 4.0 (early 2027) changes the allocation: figures change with it",
                       "Interpretations of why figures look as they do are outside readings, not AWS statements"],
            "guidance": GUIDANCE}


def inline_refs(schema: dict) -> dict:
    """The schema with each $ref replaced by its definition: not every MCP client or gateway resolves them."""
    defs = schema.get("$defs", {})

    def walk(x):
        if isinstance(x, dict):
            if "$ref" in x and x["$ref"].startswith("#/$defs/"):
                return walk({**defs[x["$ref"].split("/")[-1]], **{k: v for k, v in x.items() if k != "$ref"}})
            return {k: walk(v) for k, v in x.items() if k != "$defs"}
        return [walk(v) for v in x] if isinstance(x, list) else x
    return walk(schema)


for _tool in mcp._tool_manager.list_tools():  # the SDK's registry: self-contained input schemas
    _tool.parameters = inline_refs(_tool.parameters)


@mcp.custom_route("/ping", methods=["GET"])
async def ping(request):
    from starlette.responses import JSONResponse
    return JSONResponse({"status": "Healthy"})


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--model", help="runtime_model.json (default: $CARBON_MODEL, else runtime_model.json beside this file)")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8000)
    args, _ = p.parse_known_args(argv)  # whatever else the host passes is not ours
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    m.log.propagate = False  # the model's warnings go back to the caller in each response, not to the server log
    if args.model:
        os.environ["CARBON_MODEL"] = args.model
    md = model()  # load at start: a bad model fails the deployment, not the first call
    log.info("carbon-estimate %s, carbon model %s, %d features", m.SCRIPT_VERSION, md.get("carbon_model_version"),
             len(md["features"]))
    mcp.run(transport="streamable-http", host=args.host, port=args.port, stateless_http=True)


if __name__ == "__main__":
    main()
