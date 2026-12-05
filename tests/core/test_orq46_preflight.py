"""ORQ-46 T2: connection budget arithmetic and Cloud Run preflight containment."""
from __future__ import annotations

import importlib.util
import inspect
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from sqlalchemy.pool import QueuePool

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "chat_ops"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"orq46_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


budget = _load("connection_budget")
cloud = _load("cloud_preflight")


BASE = {
    "max_connections": 103, "reserved": 3, "other": 0, "declared": 0, "engines": 1,
    "instances": 4, "chat_ops_limit": 5, "database_limit": -1, "app_role_limit": -1,
}


def run(**changes) -> dict:
    return budget.budget(**{**BASE, **changes})


def argv(**changes) -> list[str]:
    return [part for key, value in {**BASE, **changes}.items()
            for part in (f"--{key.replace('_', '-')}", str(value))]


def test_budget_boundary_is_exactly_eighty_percent() -> None:
    # 0 other + 5 spare + 60 + 5 = 70; 80% of 88 usable is 70.4, of 87 is 69.6.
    assert run(max_connections=91)["fits"] is True
    assert run(max_connections=90)["fits"] is False
    assert run(other=6, declared=4) == {
        "usable": 100, "ceiling": 80, "total": 80, "app_role_fits": True, "fits": True,
    }
    assert run(other=7, declared=4)["fits"] is False


def test_budget_applies_database_and_application_role_limits() -> None:
    assert run(database_limit=87)["fits"] is False
    assert run(database_limit=88)["fits"] is True
    assert run(app_role_limit=60)["fits"] is True
    assert run(app_role_limit=59)["app_role_fits"] is False
    assert run(app_role_limit=60, declared=1)["fits"] is False
    assert run(app_role_limit=0)["fits"] is False


def test_budget_counts_every_non_operational_engine() -> None:
    assert run(engines=2)["total"] == 130


@pytest.mark.parametrize("changes", [
    {"max_connections": 0}, {"max_connections": 3}, {"reserved": -1}, {"other": -1},
    {"declared": -1}, {"engines": 0}, {"instances": 3}, {"chat_ops_limit": -1},
    {"chat_ops_limit": 6}, {"database_limit": -2}, {"database_limit": 0},
    {"app_role_limit": -2},
])
def test_budget_refuses_invalid_input(changes) -> None:
    with pytest.raises(ValueError):
        run(**changes)


@pytest.mark.parametrize("missing", sorted(BASE))
def test_budget_fails_closed_on_any_unknown_value(missing) -> None:
    flag = f"--{missing.replace('_', '-')}"
    arguments = argv()
    index = arguments.index(flag)
    for broken in (
        arguments[:index] + arguments[index + 2:],
        arguments[:index + 1] + ["unknown"] + arguments[index + 2:],
        arguments[:index + 1] + [""] + arguments[index + 2:],
    ):
        with pytest.raises(SystemExit) as stop:
            budget.main(broken)
        assert stop.value.code == 2


def test_pool_assumption_still_matches_the_application() -> None:
    """15 per engine per instance: default pools, one server process."""
    root = SCRIPTS.parents[1]
    pool = inspect.signature(QueuePool.__init__).parameters
    assert pool["pool_size"].default + pool["max_overflow"].default == budget.ENGINE_POOL
    session = (root / "app" / "infra" / "db" / "session.py").read_text()
    assert not re.search(r"(pool_size|max_overflow|poolclass)\s*=", session)
    command = next(line for line in (root / "Dockerfile").read_text().splitlines()
                   if line.startswith("CMD"))
    assert "--workers" not in command


def test_primary_engine_is_counted_without_a_database_url() -> None:
    revision = {"metadata": {}, "spec": {"containers": [{"env": []}]}}
    assert cloud.describe_revision(revision)["engines"]["primary"] is True


def test_budget_exit_codes() -> None:
    assert budget.main(argv()) == 0
    assert budget.main(argv(other=40)) == 1
    assert budget.main(argv(chat_ops_limit=-1)) == 2


def test_cloud_report_names_settings_without_values_or_identities() -> None:
    secret_value = "postgresql://user:pw@db-host.invalid/app"
    service = {
        "metadata": {"annotations": {"run.googleapis.com/maxScale": "3"}},
        "spec": {"traffic": [{"latestRevision": True, "percent": 100}]},
        "status": {"traffic": [
            {"revisionName": "svc-1", "percent": 100, "url": "https://host.invalid"},
            {"revisionName": "svc-2", "tag": "candidate"},
        ]},
    }
    policy = {"bindings": [
        {"role": "roles/run.invoker", "members": ["allUsers", "user:someone@example.invalid"]},
    ]}
    revision = {
        "metadata": {"annotations": {"autoscaling.knative.dev/maxScale": "3"}},
        "spec": {"containers": [{"env": [
            {"name": "DATABASE_URL", "value": secret_value},
            {"name": "STAGING_KEY",
             "valueFrom": {"secretKeyRef": {"name": "secret-id", "key": "latest"}}},
        ]}]},
    }
    result = cloud.report(service, policy, lambda name: revision)

    assert result["reachable_count"] == 2
    assert result["traffic_follows_latest"] is True
    assert result["public_invoker"] is True
    assert result["reachable_allows_new_revision"] is True
    assert result["reachable_instance_ceiling"] == 6
    assert result["invoker_iam_check_disabled"] == "unset"
    first = result["reachable_revisions"]["svc-1"]
    assert first["engines"] == {"primary": True, "retrieval": False, "operational": False}
    assert first["history_flag"] == "unset"
    assert first["secret_references"] == {"STAGING_KEY": "latest", "DATABASE_URL": "plain-value"}
    unbounded = {"metadata": {}, "spec": revision["spec"]}
    assert cloud.report(service, policy, lambda name: unbounded)[
        "reachable_instance_ceiling"] == "unknown"
    output = json.dumps(result)
    for leaked in (secret_value, "host.invalid", "example.invalid", "secret-id"):
        assert leaked not in output


def _revision(env: list[dict], max_scale: str = "1") -> dict:
    return {
        "metadata": {"annotations": {"autoscaling.knative.dev/maxScale": max_scale}},
        "spec": {"containers": [{"env": env}]},
    }


def _secret(name: str, version: str) -> dict:
    return {"name": name, "valueFrom": {"secretKeyRef": {"name": "secret-id", "key": version}}}


HISTORY = {"name": "CONVERSATION_HISTORY_ENABLED", "value": "true"}
CANDIDATE = [HISTORY, _secret("DATABASE_URL_OPS", "2")]
ROLLBACK: list[dict] = []
FAULT = [HISTORY, {"name": "DATABASE_URL_OPS", "value": "postgresql://fault@127.0.0.1:1/x"}]


def _template_report(template: list[dict], serving: list[dict], split: bool = False) -> dict:
    traffic = [{"revisionName": "svc-1", "percent": 50 if split else 100}]
    if split:
        traffic.append({"revisionName": "svc-2", "percent": 50})
    service = {"metadata": {}, "spec": {"template": _revision(template)},
               "status": {"traffic": traffic}}
    return cloud.report(service, {}, lambda name: _revision(serving))


@pytest.mark.parametrize("serving", [CANDIDATE, ROLLBACK])
def test_template_equal_to_the_serving_revision_is_clean(serving) -> None:
    assert _template_report(serving, serving)["template_clean"] is True


@pytest.mark.parametrize("template,serving,differences", [
    # Fault configuration left in the template.
    (FAULT, CANDIDATE, ["DATABASE_URL_OPS"]),
    # After a rollback the template would silently re-enable history.
    (CANDIDATE, ROLLBACK, ["CONVERSATION_HISTORY_ENABLED", "DATABASE_URL_OPS"]),
    # Same reference kind, different pinned version.
    ([HISTORY, _secret("DATABASE_URL_OPS", "3")], CANDIDATE, ["DATABASE_URL_OPS"]),
])
def test_inheritable_difference_is_not_clean(template, serving, differences) -> None:
    result = _template_report(template, serving)
    assert result["template_clean"] is False
    assert result["template_differences"] == differences
    output = json.dumps(result)
    assert "127.0.0.1" not in output and "secret-id" not in output


def test_unknown_or_unsafe_template_is_not_clean() -> None:
    split = _template_report(CANDIDATE, CANDIDATE, split=True)
    assert split["template_clean"] is False
    assert split["template_differences"] == "unknown"
    assert _template_report(FAULT, FAULT)["template_clean"] is False
    workers = [{"name": "WEB_CONCURRENCY", "value": "4"}]
    assert _template_report(workers, workers)["template_clean"] is False


@pytest.mark.parametrize("template,flag,code", [
    (FAULT, True, 1), (FAULT, False, 0), (CANDIDATE, True, 0),
])
def test_clean_template_gate_exit_code(monkeypatch, capsys, template, flag, code) -> None:
    def fake(*args):
        if args[1] == "get-iam-policy":
            return {}
        if args[0] == "revisions":
            return _revision(CANDIDATE)
        return {"metadata": {}, "spec": {"template": _revision(template)},
                "status": {"traffic": [{"revisionName": "svc-1", "percent": 100}]}}

    monkeypatch.setattr(cloud, "gcloud", fake)
    arguments = ["--service", "s", "--region", "r"]
    assert cloud.main(arguments + (["--require-clean-template"] if flag else [])) == code


def test_preflight_wrapper_keeps_credentials_out_of_arguments_and_output(tmp_path) -> None:
    fake = tmp_path / "bin" / "docker"
    fake.parent.mkdir()
    fake.write_text(
        '#!/usr/bin/env bash\n'
        'printf "%s\\n" "$@" > "$ARGS_FILE"\n'
        'echo "server row"\n'
        'echo "failed: $PGHOST ${PGHOST%%.*} (10.1.2.3) $PGUSER $PGDATABASE $PGPASSWORD" >&2\n'
        'exit 2\n'
    )
    fake.chmod(0o755)
    secrets = {"PGHOST": "ep-secret-1.example.invalid", "PGUSER": "owner_zz",
               "PGDATABASE": "db_zz", "PGPASSWORD": "p4ss*[word]"}
    output = tmp_path / "result.txt"
    done = subprocess.run(
        [str(SCRIPTS / "run_preflight.sh"), "app_role_zz", str(output)],
        env={**os.environ, **secrets, "ARGS_FILE": str(tmp_path / "args"),
             "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True, text=True, timeout=30, check=False, stdin=subprocess.DEVNULL,
    )
    assert done.returncode == 2
    arguments = (tmp_path / "args").read_text()
    assert "app_role=app_role_zz" in arguments
    shown = done.stdout + done.stderr + output.read_text()
    for value in (*secrets.values(), "ep-secret-1", "10.1.2.3"):
        assert value not in shown
        assert value not in arguments
    assert "server row" in output.read_text()
    assert output.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("inside", [True, False])
def test_preflight_wrapper_refuses_unsafe_output(tmp_path, inside) -> None:
    existing = tmp_path / "taken.txt"
    existing.write_text("keep")
    target = SCRIPTS / "preflight-output.txt" if inside else existing
    done = subprocess.run(
        [str(SCRIPTS / "run_preflight.sh"), "app", str(target)],
        capture_output=True, text=True, timeout=30, check=False, stdin=subprocess.DEVNULL,
    )
    assert done.returncode == 2 and "refused" in done.stderr
    assert existing.read_text() == "keep"


def test_service_without_a_template_is_not_clean() -> None:
    service = {"metadata": {}, "spec": {},
               "status": {"traffic": [{"revisionName": "svc-1", "percent": 100}]}}
    result = cloud.report(service, {}, lambda name: _revision(CANDIDATE))
    assert result["template_clean"] is False
    assert result["template"] is None
