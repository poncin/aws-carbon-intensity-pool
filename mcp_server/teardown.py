"""Removes what deploy.py created, from the state file it wrote: target, gateway, runtime, roles, package, bucket.
Part of the experimental MCP scaffolding.

    python mcp_server/teardown.py            # lists what it will delete and asks
    python mcp_server/teardown.py --yes

Deregister the server in Ops Agent first (remove it from the Agent Space, then the registration), or Ops Agent keeps
an entry that no longer answers. A bucket you passed with --bucket is kept; only the packages are removed from it.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


def gone(fn) -> bool:
    try:
        fn()
        return False
    except Exception as e:  # ResourceNotFoundException / NoSuchEntity: already deleted
        if "NotFound" in type(e).__name__ or "NoSuchEntity" in type(e).__name__ or "not found" in str(e).lower():
            return True
        raise


def wait_gone(get, what, timeout=600):
    started = time.time()
    while not gone(get):
        if time.time() - started > timeout:
            raise SystemExit(f"{what} still there after {timeout} s")
        time.sleep(5)
    print(f"  {what}: deleted", flush=True)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--state", default="~/carbon-mcp-poc.json")
    p.add_argument("--yes", action="store_true", help="delete without asking")
    args = p.parse_args(argv)
    path = Path(args.state).expanduser()
    if not path.exists():
        raise SystemExit(f"No {path}: nothing deployed from here, or deleted already")
    st = json.loads(path.read_text())
    import boto3
    s = boto3.session.Session(region_name=st["region"])
    ac, iam, s3, logs = (s.client(n) for n in ("bedrock-agentcore-control", "iam", "s3", "logs"))

    plan = [x for x in (
        st.get("target_id") and f"gateway target {st['target_id']}",
        st.get("gateway_id") and f"gateway {st['gateway_id']}",
        st.get("runtime_id") and f"runtime {st['runtime_id']} and its log groups",
        *[f"role {arn.rsplit('/', 1)[1]}" for arn in st.get("roles", {}).values()],
        st.get("bucket") and (f"bucket {st['bucket']}" if st.get("created_bucket")
                              else f"carbon-mcp/ packages in {st['bucket']}")) if x]
    print(f"In account {st['account']}, {st['region']}, this deletes:\n  " + "\n  ".join(plan))
    if not args.yes and input("Delete? [y/N] ").strip().lower() != "y":
        return 1

    if st.get("target_id"):
        gid, tid = st["gateway_id"], st["target_id"]
        if not gone(lambda: ac.delete_gateway_target(gatewayIdentifier=gid, targetId=tid)):
            wait_gone(lambda: ac.get_gateway_target(gatewayIdentifier=gid, targetId=tid), "target")
    if st.get("gateway_id"):
        gid = st["gateway_id"]
        if not gone(lambda: ac.delete_gateway(gatewayIdentifier=gid)):
            wait_gone(lambda: ac.get_gateway(gatewayIdentifier=gid), "gateway")
    if st.get("runtime_id"):
        rid = st["runtime_id"]
        if not gone(lambda: ac.delete_agent_runtime(agentRuntimeId=rid)):
            wait_gone(lambda: ac.get_agent_runtime(agentRuntimeId=rid), "runtime")
        for page in logs.get_paginator("describe_log_groups").paginate(
                logGroupNamePrefix=f"/aws/bedrock-agentcore/runtimes/{rid}"):
            for g in page["logGroups"]:
                logs.delete_log_group(logGroupName=g["logGroupName"])
                print(f"  log group {g['logGroupName']}: deleted")
    for arn in st.get("roles", {}).values():
        name = arn.rsplit("/", 1)[1]
        try:
            for pol in iam.list_role_policies(RoleName=name)["PolicyNames"]:
                iam.delete_role_policy(RoleName=name, PolicyName=pol)
            iam.delete_role(RoleName=name)
            print(f"  role {name}: deleted")
        except iam.exceptions.NoSuchEntityException:
            pass
    if st.get("bucket"):
        bucket = st["bucket"]
        try:
            keys = [o["Key"] for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="carbon-mcp/")
                    for o in pg.get("Contents", [])]
            for i in range(0, len(keys), 1000):
                s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]]})
            print(f"  {len(keys)} package(s): deleted")
            if st.get("created_bucket"):
                s3.delete_bucket(Bucket=bucket)
                print(f"  bucket {bucket}: deleted")
        except s3.exceptions.NoSuchBucket:
            pass
    path.rename(path.with_suffix(".deleted.json"))
    print(f"Done. The state file is kept as {path.with_suffix('.deleted.json')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
