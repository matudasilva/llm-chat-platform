#!/usr/bin/env python3
"""ORQ-46 T2: read-only Cloud Run preflight. Only `describe` and `get-iam-policy`.

    cloud_preflight.py --service NAME --region REGION [--require-clean-template]

For the service and every revision with traffic or a tag it reports which engine
connection settings are set (names only), the history flag, the instance limit
and how secret versions are referenced; also ingress and invoker policy.
Environment values other than the history flag are never printed, and neither
are URLs, project ids or member identities.

The next deployment copies the service template, not the serving revision.
`template_matches_serving` compares both (names of differing settings only).
With --require-clean-template the exit is 1 unless one revision serves all
traffic, the template matches it, the operational connection is not a plain
value and the server process is not overridden. Run it before any deployment.

Exit 0 reported, 1 template not clean (only with the flag), 2 a read failed.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

ENGINE_SETTINGS = {
    "primary": "DATABASE_URL", "retrieval": "DATABASE_URL_APP", "operational": "DATABASE_URL_OPS",
}
SECRET_SETTINGS = ("STAGING_KEY", "DATABASE_URL", "DATABASE_URL_APP", "DATABASE_URL_OPS")


def gcloud(*args: str) -> dict:
    done = subprocess.run(
        ["gcloud", "run", *args, "--format=json"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if done.returncode != 0:
        # stderr may carry the project id: report the command only.
        raise RuntimeError(f"gcloud run {args[0]} {args[1]} failed")
    return json.loads(done.stdout)


def signature(revision: dict) -> dict:
    """Everything a deployment would inherit. Holds values: never print it."""
    container = revision["spec"]["containers"][0]
    result = {item["name"]: json.dumps(item, sort_keys=True) for item in container.get("env", [])}
    result["(command)"] = json.dumps([container.get("command"), container.get("args")])
    result["(max-instances)"] = revision.get("metadata", {}).get("annotations", {}).get(
        "autoscaling.knative.dev/maxScale")
    return result


def describe_revision(revision: dict) -> dict:
    spec = revision["spec"]
    env = {item["name"]: item for item in spec["containers"][0].get("env", [])}
    secrets = {}
    for name in SECRET_SETTINGS:
        reference = env.get(name, {}).get("valueFrom", {}).get("secretKeyRef")
        if reference:
            secrets[name] = "latest" if reference.get("key") == "latest" else "pinned"
        elif name in env:
            secrets[name] = "plain-value"
    return {
        # The primary engine always exists: without DATABASE_URL the application
        # assembles the URL from POSTGRES_* values.
        "engines": {engine: engine == "primary" or name in env
                    for engine, name in ENGINE_SETTINGS.items()},
        "history_flag": env.get("CONVERSATION_HISTORY_ENABLED", {}).get("value", "unset"),
        # Needs an INSERT grant the chat_ops contract does not give.
        "metrics_flag": env.get("RAG_REQUEST_METRICS_ENABLED", {}).get("value", "unset"),
        "max_instances": revision["metadata"].get("annotations", {}).get(
            "autoscaling.knative.dev/maxScale", "unset"),
        "secret_references": secrets,
        # The connection budget assumes one server process per instance.
        "process_override": bool(
            spec["containers"][0].get("command") or spec["containers"][0].get("args")
            or "WEB_CONCURRENCY" in env
        ),
    }


def report(service: dict, policy: dict, revision_loader) -> dict:
    reachable: dict[str, dict] = {}
    for target in service["status"].get("traffic", []):
        entry = reachable.setdefault(target["revisionName"], {"percent": 0, "tags": []})
        entry["percent"] += target.get("percent", 0)
        if target.get("tag"):
            entry["tags"].append(target["tag"])
    revisions = {name: revision_loader(name) for name in reachable}
    for name, entry in reachable.items():
        entry.update(describe_revision(revisions[name]))
    template = service["spec"].get("template")
    serving = [name for name, entry in reachable.items() if entry["percent"] == 100]
    # Unknown (no template, or split traffic) is never reported as matching.
    differences = None
    if template and len(serving) == 1:
        left, right = signature(template), signature(revisions[serving[0]])
        differences = sorted(k for k in {*left, *right} if left.get(k) != right.get(k))
    described = describe_revision(template) if template else None
    # No template: differences is None, so the rest is not evaluated.
    clean = (
        differences == []
        and described["secret_references"].get("DATABASE_URL_OPS") != "plain-value"
        and not described["process_override"]
    )
    annotations = service["metadata"].get("annotations", {})
    traffic_spec = service["spec"].get("traffic", [])
    limits = [str(e["max_instances"]) for e in reachable.values()]
    return {
        "template": described,
        "template_matches_serving": differences == [],
        "template_differences": "unknown" if differences is None else differences,
        "template_clean": clean,
        "reachable_revisions": reachable,
        "reachable_count": len(reachable),
        # A new revision needs at most two earlier ones with traffic, a tag or
        # live instances. Live instances are not visible here: check metrics.
        "reachable_allows_new_revision": len(reachable) <= 2,
        "reachable_instance_ceiling": (
            sum(map(int, limits)) if all(v.isdigit() for v in limits) else "unknown"
        ),
        "invoker_iam_check_disabled": annotations.get(
            "run.googleapis.com/invoker-iam-disabled", "unset"),
        "traffic_follows_latest": any(t.get("latestRevision") for t in traffic_spec),
        "service_max_instances": annotations.get("run.googleapis.com/maxScale", "unset"),
        "ingress": annotations.get("run.googleapis.com/ingress", "unset"),
        "public_invoker": any(
            binding["role"] == "roles/run.invoker"
            and {"allUsers", "allAuthenticatedUsers"} & set(binding.get("members", []))
            for binding in policy.get("bindings", [])
        ),
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--service", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--require-clean-template", action="store_true")
    args = parser.parse_args(argv)
    where = ("--region", args.region)
    try:
        result = report(
            gcloud("services", "describe", args.service, *where),
            gcloud("services", "get-iam-policy", args.service, *where),
            lambda name: gcloud("revisions", "describe", name, *where),
        )
    except (RuntimeError, KeyError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"preflight failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1, sort_keys=True))
    return 1 if args.require_clean_template and not result["template_clean"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
