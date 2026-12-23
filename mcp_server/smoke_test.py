"""Calls the carbon-estimate MCP server the way an agent does: initialize, list the tools, call each one.
Part of the experimental MCP scaffolding.

    python mcp_server/smoke_test.py --url http://localhost:8000/mcp              # local server, no signing
    python mcp_server/smoke_test.py --state ~/carbon-mcp-poc.json --via runtime   # AgentCore Runtime, SigV4
    python mcp_server/smoke_test.py --state ~/carbon-mcp-poc.json --via gateway   # AgentCore Gateway, SigV4

Against AWS it signs each request with the caller's credentials (service bedrock-agentcore), as Ops Agent does with
its role. Through the gateway, tool names carry the target's prefix (carbon___estimate_project); the test finds it.
Prints one line per check and exits 1 if any fails. Only the standard library, plus botocore when signing.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

PROTOCOL = "2025-06-18"
PROJECT = [{"region": "eu-west-3", "instance": "m7i.xlarge", "monthly_hours": 1460, "item": "app servers"},
           {"region": "Europe (Paris)", "service": "RDS", "monthly_spend_usd": 600, "item": "database"},
           {"region": "eu-west-3", "service": "AmazonS3", "monthly_spend_usd": 120, "item": "storage"}]
PROPOSED = [{"region": "eu-west-3", "instance": "m8g.xlarge", "monthly_hours": 1460, "item": "app servers"},
            PROJECT[1], {**PROJECT[2], "monthly_spend_usd": 60}]  # Graviton, and half the storage


class Client:
    def __init__(self, url: str, region: str | None = None, verbose: bool = False):
        self.url, self.region, self.verbose, self.session, self.id = url, region, verbose, None, 0
        if region:
            import botocore.session
            from botocore.auth import SigV4Auth
            self.credentials = botocore.session.get_session().get_credentials()
            if self.credentials is None:
                raise SystemExit("No AWS credentials: run this in CloudShell or set a profile")
            self.signer = SigV4Auth(self.credentials.get_frozen_credentials(), "bedrock-agentcore", region)

    def _headers(self, body: bytes) -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": PROTOCOL}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.region:
            from botocore.awsrequest import AWSRequest
            req = AWSRequest(method="POST", url=self.url, data=body, headers=headers)
            self.signer.add_auth(req)
            headers = dict(req.headers.items())
        return headers

    def send(self, method: str, params: dict | None = None, notify: bool = False):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self.id += 1
            msg["id"] = self.id
        body = json.dumps(msg).encode()
        req = urllib.request.Request(self.url, data=body, headers=self._headers(body), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                self.session = resp.headers.get("Mcp-Session-Id") or self.session
                text = resp.read().decode()
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            raise SystemExit(f"{method}: HTTP {e.code} {e.reason}\n{e.read().decode()[:2000]}") from None
        if notify:
            return None
        if self.verbose:
            print(f"--- {method}\n{text[:3000]}")
        if "text/event-stream" in ctype:  # the last JSON-RPC message carrying our id
            messages = [json.loads(ln[5:]) for ln in text.splitlines() if ln.startswith("data:") and ln[5:].strip()]
            replies = [x for x in messages if x.get("id") == msg["id"]]
            if not replies:
                raise SystemExit(f"{method}: no reply in the event stream:\n{text[:2000]}")
            reply = replies[-1]
        else:
            reply = json.loads(text)
        if "error" in reply:
            raise SystemExit(f"{method}: JSON-RPC error {reply['error']}")
        return reply["result"]

    def call(self, name: str, arguments: dict) -> tuple[dict | None, bool, str]:
        result = self.send("tools/call", {"name": name, "arguments": arguments})
        text = " ".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        data = result.get("structuredContent")
        if data is None and text and not result.get("isError"):
            try:
                data = json.loads(text)
            except ValueError:
                data = None
        return data, bool(result.get("isError")), text


def endpoint(args) -> tuple[str, str | None]:
    if args.url:
        return args.url, args.region
    state = json.loads(Path(args.state).expanduser().read_text())
    if args.via == "gateway":
        return state["gateway_url"], state["region"]
    arn = state["runtime_arn"].replace(":", "%3A").replace("/", "%2F")
    return (f"https://bedrock-agentcore.{state['region']}.amazonaws.com/runtimes/{arn}/invocations?qualifier=DEFAULT",
            state["region"])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--url", help="MCP endpoint, e.g. http://localhost:8000/mcp")
    p.add_argument("--region", help="sign requests with SigV4 for this Region (with --url)")
    p.add_argument("--state", default="~/carbon-mcp-poc.json", help="written by deploy.py")
    p.add_argument("--via", choices=["runtime", "gateway"], default="gateway")
    p.add_argument("-v", "--verbose", action="store_true", help="print every response")
    args = p.parse_args(argv)
    url, region = endpoint(args)
    c = Client(url, region, args.verbose)
    failures = []

    def check(label: str, ok: bool, detail: str = ""):
        print(f"{'PASS' if ok else 'FAIL'}  {label}{': ' + detail if detail else ''}")
        if not ok:
            failures.append(label)

    print(f"Endpoint: {url.split('?')[0]}" + (f" (SigV4, {region})" if region else ""))
    info = c.send("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                 "clientInfo": {"name": "carbon-smoke-test", "version": "1"}})
    c.send("notifications/initialized", notify=True)
    check("initialize", "serverInfo" in info, f"{info['serverInfo'].get('name')} {info['serverInfo'].get('version')}")

    tools = c.send("tools/list", {})["tools"]
    names = {t["name"].rpartition("___")[2]: t["name"] for t in tools}  # the gateway prefixes target___
    expected = {"estimate_project", "compare_projects", "compare_regions", "lookup_coefficient", "list_services",
                "model_info"}
    check("tools/list", expected <= set(names), ", ".join(sorted(t["name"] for t in tools)))
    read_only = [t["name"] for t in tools if t["name"].rpartition("___")[2] in expected
                 and (t.get("annotations") or {}).get("readOnlyHint") is True]
    check("tools are read-only", len(read_only) == len(expected) or not read_only,
          f"{len(read_only)} of {len(expected)} carry readOnlyHint" + ("" if read_only else " (annotations not passed on)"))
    if not expected <= set(names):
        return 1

    data, err, text = c.call(names["model_info"], {})
    check("model_info", not err and data and data["basis"]["carbon_model_version"] is not None,
          f"carbon model {data['basis']['carbon_model_version']}, fit {data['basis']['fit_window']}" if data else text)

    data, err, text = c.call(names["estimate_project"], {"lines": PROJECT})
    check("estimate_project", not err and data and data["total"]["total_kg"] > 0, data["summary"] if data else text)
    if data:  # a line without bootstrap draws reports a null range: report that rather than raising on it
        ranged = [d for d in data["lines"] if d["total_kg"] is not None and None not in d["range_kg"]]
        check("every line has a range",
              len(ranged) == len(data["lines"])
              and all(d["range_kg"][0] <= d["total_kg"] <= d["range_kg"][1] for d in ranged),
              f"{len(ranged)} of {len(data['lines'])} lines carry a 5 to 95% range")

    data, err, text = c.call(names["compare_projects"], {"base": PROJECT, "proposed": PROPOSED})
    change = (data or {}).get("change") or {}
    lo, hi = (change.get("range_kg") or [None, None])  # absent when either side has no draws
    check("compare_projects", not err and change.get("total_kg") is not None and change["total_kg"] < 0
          and (lo is None or lo <= change["total_kg"] <= hi),
          data["summary"] if data else text)

    data, err, text = c.call(names["compare_regions"], {"lines": PROJECT, "regions": ["eu-west-3", "eu-north-1",
                                                                                     "eu-central-1"]})
    check("compare_regions", not err and data and len(data["regions"]) >= 2, data["summary"] if data else text)

    data, err, text = c.call(names["lookup_coefficient"], {"region": "eu-west-1", "instance": "m7i.xlarge"})
    check("lookup_coefficient", not err and data and data["total"] > 0,
          f"{data['total']} {data['unit']}" if data else text)

    data, err, text = c.call(names["list_services"], {"search": "rds"})
    check("list_services", not err and data and any(s["name"] == "AmazonRDS" for s in data["services"]),
          f"{len(data['services'])} match 'rds'" if data else text)

    data, err, text = c.call(names["estimate_project"], {"lines": [{"region": "Atlantis", "service": "RDS",
                                                                    "monthly_spend_usd": 10}]})
    check("a bad Region is a tool error, not a failure", err and "Atlantis" in text, text[:120])

    print(f"\n{len(failures)} failed" if failures else "\nAll checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
