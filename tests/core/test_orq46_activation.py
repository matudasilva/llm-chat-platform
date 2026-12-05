"""ORQ-46 T4: activation sequence and rollback against a simulated Cloud Run."""
from __future__ import annotations

import copy
import datetime as dt
import importlib.util
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "chat_ops" / "activate.py"
_spec = importlib.util.spec_from_file_location("orq46_activate", SCRIPT)
act = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(act)

MAX = "autoscaling.knative.dev/maxScale"
TURNS = {"revoked-setup": (1, "r"), "revoked": (1, "r"), "restored": (1, "r"),
         "drill-setup": (1, "x"), "drill-rollback": (1, "x"), "drill-return": (1, "x"),
         "continuity": (2, "c1 c2 c3 c4 c5"), "isolation": (1, "i1 i2 i3 i4"),
         "degradation": (1, "d1 d2")}


def _secret(name: str, secret: str, version) -> dict:
    return {"name": name, "valueFrom": {"secretKeyRef": {"name": secret, "key": str(version)}}}


class FakeOps:
    """Keeps the rules that matter: the template accumulates, and gcloud applies
    literal env changes before secret changes."""

    def __init__(self, fail: dict | None = None) -> None:
        self.fail = fail or {}
        self.clock = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        self.spend = Path("spend.json")
        env = [_secret("DATABASE_URL", "db", "latest"), _secret("STAGING_KEY", "key", "latest")]
        self.template = self._revision_body(env, "3")
        self.revisions = {"prev": copy.deepcopy(self.template)}
        self.latest, self.traffic, self.tags = "prev", "prev", {}
        self.versions = {"key": {1: "old-key"}, "DATABASE_URL_OPS": {}}
        self.disabled: set = set()
        self.revoked = False
        self.state = {"cases": {}, "requests": 0, "charged_usd": "0"}
        self.turns: list = []
        self.events: list[str] = []
        self.idle_waits: list[str] = []
        self.numbers = {"max_connections": 901, "reserved": 4, "other": 6, "database_limit": -1,
                        "app_role_limit": -1, "chat_ops_limit": 5}

    @staticmethod
    def _revision_body(env: list, max_instances: str) -> dict:
        return {"metadata": {"annotations": {MAX: max_instances}},
                "spec": {"serviceAccountName": "runtime",
                         "containers": [{"image": f"repo/app:{act.IMAGE_TAG}", "env": env}]}}

    def say(self, text):
        self.events.append(text)

    def mask(self, text):
        return text

    def sleep(self, seconds):
        self.clock += dt.timedelta(seconds=seconds)

    def now(self):
        return self.clock

    # -- Cloud Run
    def service(self):
        traffic = [{"revisionName": self.traffic, "percent": 100}]
        traffic += [{"revisionName": rev, "tag": tag, "url": f"https://{tag}"}
                    for tag, rev in self.tags.items()]
        return {"metadata": {"generation": 7},
                "spec": {"template": copy.deepcopy(self.template)},
                "status": {"traffic": traffic, "url": "https://svc",
                           "observedGeneration": self.fail.get("observed", 7),
                           "latestCreatedRevisionName": self.latest,
                           "conditions": [{"type": "Ready", "status": self.fail.get(
                               "ready", "True")}]}}

    def revision(self, name):
        return copy.deepcopy(self.revisions[name])

    def report(self):
        return act.cloud_preflight.report(self.service(), {}, self.revision)

    def new_revision(self, what, flags):
        if self.fail.get("timeout") == what:
            raise act.ControlTimeout(f"{what}: timed out")
        self.events.append(f"deploy {what}")
        body = copy.deepcopy(self.template)
        env = {item["name"]: item for item in body["spec"]["containers"][0]["env"]}
        values = dict(flag.split("=", 1) for flag in flags if "=" in flag)
        for name in filter(None, values.get("--remove-env-vars", "").split(",")):
            env.pop(name, None)
        if "--update-env-vars" in values:
            name, value = values["--update-env-vars"].split("=", 1)
            assert "valueFrom" not in env.get(name, {}), "literal over a secret: gcloud refuses"
            env[name] = {"name": name, "value": value}
        if "--remove-secrets" in values:
            env.pop(values["--remove-secrets"])
        if "--update-secrets" in values:
            name, reference = values["--update-secrets"].split("=")
            assert "value" not in env.get(name, {}), "secret over a literal"
            secret, version = reference.split(":")
            env[name] = _secret(name, secret, version)
        body["spec"]["containers"][0]["env"] = list(env.values())
        if "--max-instances" in values:
            body["metadata"]["annotations"][MAX] = values["--max-instances"]
        self.template = body
        self.latest = f"rev-{len(self.revisions)}"
        self.revisions[self.latest] = copy.deepcopy(body)
        if "--tag" in values:
            self.tags[values["--tag"]] = self.latest
        return self.latest

    def set_traffic(self, revision):
        self.events.append(f"traffic {revision}")
        self.traffic = revision
        if self.fail.pop("traffic_times_out", None):
            raise act.ControlTimeout("traffic: timed out")

    def remove_tag(self, tag):
        self.tags.pop(tag)

    def delete_revision(self, name):
        assert name != self.traffic and name not in self.tags.values() and name != self.latest
        del self.revisions[name]

    def url(self, tag=None):
        return f"https://{tag or 'svc'}"

    # -- secrets and database
    def enabled_versions(self, secret):
        return [v for v in self.versions[secret] if (secret, v) not in self.disabled]

    def read_secret(self, secret, version):
        return self.versions[secret][version]

    def add_version(self, secret, value):
        number = len(self.versions[secret]) + 1
        self.versions[secret][number] = value
        if self.fail.get("add_version") == secret:
            raise act.Stop("add secret version: timed out")
        return number

    def disable_version(self, secret, version):
        self.disabled.add((secret, version))

    def allow_runtime(self, secret, account):
        assert account == "runtime"

    def sql_file(self, name, extra=None):
        self.events.append(f"sql {name}")
        return ""

    def sql(self, statement):
        if statement.startswith("REVOKE"):
            self.revoked = True
        if statement.startswith("GRANT"):
            self.revoked = False
        return "5" if "rolconnlimit" in statement else "1"

    def database_numbers(self):
        return dict(self.numbers)

    def check_chat_ops(self, password):
        assert len(password) == 64
        if self.fail.get("live_check"):
            raise act.Stop("chat_ops live check failed: limit not enforced")

    def ops_url(self, password):
        return f"postgresql+asyncpg://chat_ops:{password}@db/x?ssl=require"

    # -- evidence
    def probe(self, phase, *args, base_url=None, keys=None):
        options = dict(zip(args[::2], args[1::2]))
        if phase == "access":
            return 1 if self.fail.get("access") == options["--revision"] else 0
        if phase == "log":
            entry = self.state["cases"][f"a1c1/{options['--case']}"]
            entry["verdict"] = "pass" if options["--log-seen"] == "yes" else "fail"
            return 0 if entry["verdict"] == "pass" else 1
        self.events.append(f"probe {phase}")
        turns, names = TURNS[phase]
        tag = base_url.removeprefix("https://")
        revision = self.revisions[self.tags.get(tag, self.traffic)]
        env = {i["name"]: i for i in revision["spec"]["containers"][0]["env"]}
        version = env.get("DATABASE_URL_OPS", {}).get("valueFrom", {}).get(
            "secretKeyRef", {}).get("key")
        broken = self.revoked or (
            version is not None
            and self.versions["DATABASE_URL_OPS"][int(version)] == act.FAULT_URL)
        for case in names.split():
            sent = []
            for _ in range(turns):
                self.clock += dt.timedelta(minutes=1)
                sent.append({"sent_at": self.clock.isoformat(), "latency_ms": 100})
                self.turns.append((self.clock, broken))
                self.state["requests"] += 1
            verdict = "pending_log" if phase in ("revoked", "degradation") else "pass"
            self.state["cases"][f"a1c1/{phase}/{case}"] = {"verdict": verdict, "turns": sent}
        return self.fail.get(phase, 0)

    def probe_state(self):
        return copy.deepcopy(self.state)

    def log_count(self, revision, clause, start, end):
        inside = [broken for moment, broken in self.turns if start <= moment <= end]
        if "degraded" in clause:
            return sum(inside) if not self.fail.get("silent_log") else 0
        return len(inside)

    def instance_points(self, revision, minutes):
        if revision:
            self.idle_waits.append(revision)
        return [(self.clock, 1 if self.fail.get("busy") == revision and revision else 0)]


def _env(revision: dict) -> dict:
    return {item["name"]: item for item in revision["spec"]["containers"][0]["env"]}


def _history_off_and_clean(ops: FakeOps) -> None:
    assert ops.report()["template_clean"] is True
    assert act.HISTORY not in _env(ops.template)
    assert "DATABASE_URL_OPS" not in _env(ops.template)
    assert not ops.revoked
    assert set(ops.tags) <= {"rollback"}  # only on the revision that serves


def test_accepted_activation_reaches_the_planned_end_state() -> None:
    ops = FakeOps()
    assert act.activate(ops, 1) == 0, ops.events
    serving = ops.revisions[ops.traffic]
    assert _env(serving)[act.HISTORY]["value"] == "true"
    assert _env(serving)["DATABASE_URL_OPS"]["valueFrom"]["secretKeyRef"]["key"] == "1"
    assert serving["metadata"]["annotations"][MAX] == "1"
    assert ops.report()["template_clean"] is True
    assert not ops.tags  # no superseded revision keeps a tag
    assert ("key", 1) in ops.disabled and ("DATABASE_URL_OPS", 2) in ops.disabled
    assert ops.state["requests"] == 22
    deploys = [e for e in ops.events if e.startswith("deploy")]
    assert len(deploys) == 4  # rollback, candidate, fault, template restore
    # No revision of the fault configuration survives.
    for revision in ops.revisions.values():
        reference = _env(revision).get("DATABASE_URL_OPS")
        assert not reference or reference["valueFrom"]["secretKeyRef"]["key"] == "1"
    # The previous and candidate revisions were idle before later revisions.
    assert ops.idle_waits[0] == "prev" and "rev-2" in ops.idle_waits


@pytest.mark.parametrize("fail", [
    {"isolation": 3}, {"continuity": 1}, {"degradation": 1}, {"drill-rollback": 1},
    {"revoked": 1}, {"silent_log": True}, {"busy": "rev-2"},
])
def test_failure_after_traffic_moved_rolls_back_to_history_off(fail) -> None:
    ops = FakeOps(fail)
    assert act.activate(ops, 1) == 1, ops.events
    assert ops.traffic == "rev-1"  # the rollback revision, never the previous one
    _history_off_and_clean(ops)
    assert ("key", 1) in ops.disabled


def test_leak_stops_before_any_further_paid_probe() -> None:
    ops = FakeOps({"isolation": 3})
    act.activate(ops, 1)
    probes = [e for e in ops.events if e.startswith("probe")]
    assert probes[-1] == "probe isolation"


def test_failed_rollback_revision_leaves_traffic_and_restores_the_template() -> None:
    ops = FakeOps({"access": "rev-1"})
    assert act.activate(ops, 1) == 1, ops.events
    assert ops.traffic == "prev" and not ops.tags
    assert ops.report()["template_clean"] is True
    assert _env(ops.template)["STAGING_KEY"]["valueFrom"]["secretKeyRef"]["key"] == "latest"
    assert ("key", 1) not in ops.disabled
    assert not any(e.startswith("probe") for e in ops.events)


def test_budget_that_does_not_fit_changes_nothing() -> None:
    ops = FakeOps()
    ops.numbers["max_connections"] = 104
    assert act.activate(ops, 1) == 2
    assert not any(e.startswith(("deploy", "traffic", "sql provision")) for e in ops.events)
    assert len(ops.versions["key"]) == 1


@pytest.mark.parametrize("pending", [{"ready": "Unknown"}, {"observed": 6}])
def test_unfinished_control_operation_stops_all_changes(pending) -> None:
    ops = FakeOps({"timeout": "candidate revision", **pending})
    assert act.activate(ops, 1) == 3
    after = ops.events[next(i for i, e in enumerate(ops.events) if e.startswith("STOP")):]
    assert not any(e.startswith(("deploy", "traffic")) for e in after)


def test_database_credentials_are_passed_in_the_environment_only(monkeypatch, tmp_path) -> None:
    seen = []

    def fake(argv, **kwargs):
        seen.append((argv, kwargs["env"]))
        return subprocess.CompletedProcess(argv, 1, "", f"error near {kwargs['env']['PGPASSWORD']}"
                                           f" {kwargs['env']['CHAT_OPS_PASSWORD']}")

    monkeypatch.setattr(act.subprocess, "run", fake)
    ops = act.Ops(tmp_path, tmp_path / "spend.json", "app")
    ops.pg = {"PGHOST": "db.invalid", "PGPASSWORD": "owner-secret-value"}
    with pytest.raises(act.Stop) as stop:
        ops.sql_file("provision.sql", {"CHAT_OPS_PASSWORD": "role-secret-value"})
    argv, env = seen[0]
    assert env["CHAT_OPS_PASSWORD"] == "role-secret-value"
    for value in ("owner-secret-value", "role-secret-value", "db.invalid"):
        assert value not in " ".join(argv)
        assert value not in str(stop.value)


def test_secret_values_go_to_gcloud_on_stdin(monkeypatch, tmp_path) -> None:
    seen = []

    def fake(argv, **kwargs):
        seen.append((argv, kwargs.get("input")))
        return subprocess.CompletedProcess(argv, 0, "projects/p/secrets/s/versions/7", "")

    monkeypatch.setattr(act.subprocess, "run", fake)
    ops = act.Ops(tmp_path, tmp_path / "spend.json", "app")
    assert ops.add_version("STAGING_KEY", "new-key-value") == 7
    assert seen[-1][1] == "new-key-value"
    assert all("new-key-value" not in " ".join(argv) for argv, _ in seen)


def test_workdir_inside_the_repository_is_refused(capsys) -> None:
    code = act.main(["--spend", "x.json", "--workdir", str(SCRIPT.parent / "work"), "--plan"])
    assert code == 2 and "inside the repository" in capsys.readouterr().err


def test_terminal_operation_after_a_timeout_is_rolled_back() -> None:
    ops = FakeOps({"timeout": "candidate revision"})
    assert act.activate(ops, 1) == 1, ops.events
    assert ops.traffic == "rev-1"
    _history_off_and_clean(ops)


def test_reconciliation_requires_two_identical_reads() -> None:
    class Flapping(FakeOps):
        reads = 0

        def service(self):
            result = super().service()
            self.reads += 1
            result["status"]["latestReadyRevisionName"] = f"changing-{self.reads}"
            return result

    assert act.Activation(Flapping()).reconcile() is False
    assert act.Activation(FakeOps()).reconcile() is True


def test_step_over_thirty_minutes_rolls_back() -> None:
    class Slow(FakeOps):
        def probe(self, phase, *args, **kwargs):
            if phase == "continuity":
                self.clock += dt.timedelta(minutes=31)
            return super().probe(phase, *args, **kwargs)

    ops = Slow()
    assert act.activate(ops, 1) == 1, ops.events
    assert any("exceeded 30 minutes" in event for event in ops.events)
    _history_off_and_clean(ops)


def _no_cloud_change(ops: FakeOps) -> None:
    assert not any(e.startswith(("deploy", "traffic")) for e in ops.events)
    assert ops.traffic == "prev" and ops.report()["template_clean"] is True


@pytest.mark.parametrize("fail", [{"live_check": True}, {"add_version": "DATABASE_URL_OPS"}])
def test_partial_provisioning_leaves_cloud_run_untouched_and_reports_the_role(fail) -> None:
    ops = FakeOps(fail)
    assert act.activate(ops, 1) == 1, ops.events
    _no_cloud_change(ops)
    assert len(ops.versions["key"]) == 1
    assert any("chat_ops may remain" in event for event in ops.events)


def test_partial_rotation_is_reported() -> None:
    ops = FakeOps({"add_version": "key"})
    assert act.activate(ops, 1) == 1, ops.events
    _no_cloud_change(ops)
    assert any("may have been added" in event for event in ops.events)


def test_traffic_change_that_times_out_but_applied_ends_on_the_rollback_revision() -> None:
    ops = FakeOps({"traffic_times_out": True})
    assert act.activate(ops, 1) == 1, ops.events
    assert ops.traffic == "rev-1"
    _history_off_and_clean(ops)
    assert ("key", 1) in ops.disabled


@pytest.mark.parametrize("host,refused", [
    ("ep-a-b-c1-pooler.c-9.region.example.invalid", True),
    ("ep-a-b-c1.c-9.region.example.invalid", False),
])
def test_pooled_database_host_is_refused(monkeypatch, tmp_path, host, refused) -> None:
    for name, value in (("PGHOST", host), ("PGDATABASE", "d"), ("PGUSER", "u"),
                        ("PGPASSWORD", "p")):
        monkeypatch.setenv(name, value)
    ops = act.Ops(tmp_path, tmp_path / "spend.json", "app")
    if refused:
        with pytest.raises(act.Stop, match="pooled host"):
            ops.ask_database()
    else:
        ops.ask_database()
