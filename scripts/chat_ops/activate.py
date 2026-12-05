#!/usr/bin/env python3
"""ORQ-46 T4: history activation, validation and rollback, run by the operator.

    activate.py --app-role ROLE --spend FILE [--workdir DIR] [--attempt 1|2]
    activate.py --plan --spend FILE        (read-only checks, no database, no change)

One actor, one terminal. It needs Docker, gcloud and the database owner login
with the direct (non-pooled) host; PGHOST, PGDATABASE, PGUSER and PGPASSWORD are
asked for when unset. Keys and passwords stay in memory: never printed, never on
a command line, never written to the workdir.

Order: read-only checks, database role and secret, rollback revision (new key),
candidate (history on), fault revision, template restore, traffic, drill. Any
failure stops, rolls back and restores a template that matches what is serving.

Exit 0 accepted, 1 stopped and rolled back, 2 refused before any change,
3 stopped and NOT confirmed safe: the operator owns recovery.

While rolling back, whatever started the rollback, every catchable signal that
would terminate or stop the process is ignored, subprocesses run in their own
session so the terminal cannot reach them, and a failed write to the terminal or
the log does not stop it. This does NOT cover SIGKILL, SIGSTOP, the
program-fault signals (SIGABRT, SIGBUS, SIGFPE, SIGILL, SIGSEGV, SIGSYS,
SIGTRAP), out-of-memory kills, a logout that kills the whole
session, suspend, power or network loss, a signal sent directly to a
subprocess, or the instant between a failure and the start of the protection.
An interrupt that cuts a change short does not wait for that change to finish.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import getpass
import importlib.util
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
RUN_PROBES = REPO / "scripts" / "history_probes" / "run_probes.py"

SERVICE, REGION = "llm-chat-platform", "us-central1"
IMAGE_TAG = "sha-1e08991"
OPS_SECRET = "DATABASE_URL_OPS"
# The rotated key goes to its own secret: the one the serving revision reads as
# `latest` gets no new version, so all its instances keep resolving the same key.
NEW_KEY_SUFFIX = "-orq46"
IAM_WAIT_S = 420  # a policy change typically takes 2 minutes, 7 or longer possible
HISTORY = "CONVERSATION_HISTORY_ENABLED"
FAULT_URL = "postgresql+asyncpg://fault:fault@127.0.0.1:1/fault"
OWNER_TENANT = "orq46-probe-owner"
DECLARED, INSTANCES, ENGINES = 44, 4, 1
PSQL_IMAGE = "pgvector/pgvector:pg16"
CONTROL_TIMEOUT_S = 600
RECONCILE_S = 900
CONFIRM_GAP_S = 300
STEP_LIMIT = dt.timedelta(minutes=30)
# Interrupts start a rollback; during one, every signal here is ignored.
INTERRUPTS = (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM)
# Not shielded: uncatchable, program faults, and signals that do not end or stop.
NOT_SHIELDED = frozenset(
    getattr(signal, name) for name in (
        "SIGKILL", "SIGSTOP",
        "SIGABRT", "SIGBUS", "SIGFPE", "SIGILL", "SIGSEGV", "SIGSYS", "SIGTRAP",
        "SIGCHLD", "SIGCONT", "SIGURG", "SIGWINCH",
    ) if hasattr(signal, name))
SHIELDED = tuple(sorted(signal.valid_signals() - NOT_SHIELDED))


class Stop(Exception):
    """A check failed: stop and roll back."""


class ControlTimeout(Stop):
    """A change did not finish in time: wait for a terminal state first."""


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"orq46_{name}", HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ignore_signals() -> dict:
    return {number: signal.signal(number, signal.SIG_IGN) for number in SHIELDED}


def restore_signals(previous: dict) -> None:
    for number, handler in previous.items():
        if handler is not None:  # None: installed outside Python, cannot be set back
            signal.signal(number, handler)


def default_signals() -> None:
    """Runs in a rollback subprocess, already in its own session: do not pass the shield on."""
    for number in SHIELDED:
        signal.signal(number, signal.SIG_DFL)


def interrupted(signum, frame):
    ignore_signals()  # a second signal must not cut the rollback short
    raise KeyboardInterrupt


@contextlib.contextmanager
def shielded(ops):
    """Let nothing from the terminal interrupt the block or its subprocesses."""
    previous = ignore_signals()
    ops.isolate_children = True
    try:
        yield
    finally:
        ops.isolate_children = False
        restore_signals(previous)


budget_gate = _load("connection_budget")
cloud_preflight = _load("cloud_preflight")


def utc(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Ops:
    """Every effect outside this process."""

    def __init__(self, workdir: Path, spend: Path, app_role: str | None) -> None:
        self.workdir, self.spend, self.app_role = workdir, spend, app_role
        self.state = workdir / "probe-state.json"
        self.pg: dict[str, str] = {}
        self._project: str | None = None
        self.sensitive: list[str] = []  # generated keys and passwords, masked in errors
        self.isolate_children = False

    # -- plumbing -----------------------------------------------------------
    def say(self, text: str) -> None:
        line = f"{dt.datetime.now(dt.timezone.utc):%H:%M:%S}Z {text}"
        try:
            print(line, flush=True)
        except OSError:  # the terminal is gone: the rollback must still run
            pass
        try:
            if self.workdir.is_dir():
                with open(self.workdir / "activation.log", "a") as log:
                    log.write(line + "\n")
        except OSError:  # a full or broken disk must not stop the rollback either
            with contextlib.suppress(OSError):
                print("activation.log could not be written", flush=True)

    def mask(self, text: str) -> str:
        for value in (*self.sensitive, self.pg.get("PGPASSWORD"), self.pg.get("PGHOST"),
                      self._project):
            if value:
                text = text.replace(value, "<masked>")
        return re.sub(r"[a-z+]+://\S+|\S+@\S+\.\S+|[\w.-]+\.(?:run\.app|neon\.tech)", "<masked>", text)

    def run(self, argv, *, what: str, stdin: str | None = None, env: dict | None = None,
            timeout: int = 300, check: bool = True):
        try:
            done = subprocess.run(
                argv, input=stdin, capture_output=True, text=True, timeout=timeout, check=False,
                env={**os.environ, "CLOUDSDK_CORE_DISABLE_PROMPTS": "1", **(env or {})},
                start_new_session=self.isolate_children,
                preexec_fn=default_signals if self.isolate_children else None,
                **({} if stdin is not None else {"stdin": subprocess.DEVNULL}),
            )
        except subprocess.TimeoutExpired:
            raise Stop(f"{what}: timed out") from None
        if check and done.returncode != 0:
            raise Stop(f"{what}: failed\n{self.mask(done.stderr[-1500:])}")
        return done

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def now(self) -> dt.datetime:
        return dt.datetime.now(dt.timezone.utc)

    @property
    def project(self) -> str:
        if self._project is None:
            self._project = self.run(
                ["gcloud", "config", "get-value", "project"], what="project").stdout.strip()
            if not self._project:
                raise Stop("no gcloud project configured")
        return self._project

    # -- Cloud Run ----------------------------------------------------------
    def _read(self, *args: str) -> dict:
        done = self.run(["gcloud", "run", *args, "--region", REGION, "--format=json"],
                        what=f"read {args[0]}")
        return json.loads(done.stdout)

    def service(self) -> dict:
        return self._read("services", "describe", SERVICE)

    def revision(self, name: str) -> dict:
        return self._read("revisions", "describe", name)

    def report(self) -> dict:
        return cloud_preflight.report(
            self.service(), self._read("services", "get-iam-policy", SERVICE), self.revision)

    def _change(self, what: str, *args: str) -> None:
        self.say(f"change: {what}")
        try:
            self.run(["gcloud", "run", *args, "--region", REGION], what=what,
                     timeout=CONTROL_TIMEOUT_S)
        except Stop as exc:
            if "timed out" in str(exc):
                raise ControlTimeout(str(exc)) from None
            raise

    def new_revision(self, what: str, flags: list[str]) -> str:
        before = self.service()["status"].get("latestCreatedRevisionName")
        self._change(what, "services", "update", SERVICE, "--no-traffic", *flags)
        name = self.service()["status"].get("latestCreatedRevisionName")
        if not name or name == before:
            raise Stop(f"{what}: no new revision was created")
        self.say(f"revision {name}")
        return name

    def set_traffic(self, revision: str) -> None:
        self._change(f"traffic 100% to {revision}", "services", "update-traffic", SERVICE,
                     f"--to-revisions={revision}=100")

    def remove_tag(self, tag: str) -> None:
        self._change(f"remove tag {tag}", "services", "update-traffic", SERVICE,
                     f"--remove-tags={tag}")

    def delete_revision(self, name: str) -> None:
        self._change(f"delete revision {name}", "revisions", "delete", name, "--quiet")

    def url(self, tag: str | None = None) -> str:
        status = self.service()["status"]
        if tag is None:
            return status["url"]
        for target in status.get("traffic", []):
            if target.get("tag") == tag:
                return target["url"]
        raise Stop(f"no URL for tag {tag}")

    # -- Secrets ------------------------------------------------------------
    def _secrets(self, what: str, *args: str, stdin: str | None = None, check: bool = True):
        return self.run(["gcloud", "secrets", *args], what=what, stdin=stdin, check=check)

    def enabled_versions(self, secret: str) -> list[int]:
        done = self._secrets("list versions", "versions", "list", secret,
                             "--filter=state=ENABLED", "--format=value(name)")
        return sorted(int(line.rsplit("/", 1)[-1]) for line in done.stdout.split())

    def read_secret(self, secret: str, version: int | str) -> str:
        value = self._secrets("read secret", "versions", "access", str(version),
                              f"--secret={secret}").stdout.rstrip("\n")
        self.sensitive.append(value)
        return value

    def add_version(self, secret: str, value: str) -> int:
        self.sensitive.append(value)
        exists = self._secrets("describe secret", "describe", secret,
                               "--format=value(name)", check=False).returncode == 0
        if not exists:
            self._secrets("create secret", "create", secret, "--replication-policy=automatic")
        done = self._secrets("add secret version", "versions", "add", secret,
                             "--data-file=-", "--format=value(name)", stdin=value)
        return int(done.stdout.strip().rsplit("/", 1)[-1])

    def disable_version(self, secret: str, version: int) -> None:
        self._secrets("disable secret version", "versions", "disable", str(version),
                      f"--secret={secret}", "--quiet")

    def secret_exists(self, secret: str) -> bool:
        """A failed listing raises: unknown is never read as absent."""
        done = self._secrets("list secrets", "list", "--format=value(name)")
        return secret in {line.rsplit("/", 1)[-1] for line in done.stdout.split()}

    def allow_runtime(self, secret: str, account: str) -> None:
        self._secrets("bind secret accessor", "add-iam-policy-binding", secret,
                      f"--member=serviceAccount:{account}",
                      "--role=roles/secretmanager.secretAccessor", "--format=none")

    # -- Database -----------------------------------------------------------
    def ask_database(self) -> None:
        for name, prompt in (("PGHOST", "Database host (direct, not pooled)"),
                             ("PGDATABASE", "Database name"), ("PGUSER", "Owner login"),
                             ("PGPASSWORD", "Owner password")):
            value = os.environ.get(name) or (
                getpass.getpass if name == "PGPASSWORD" else input)(f"{prompt}: ")
            if not value:
                raise Stop(f"{name} is empty")
            self.pg[name] = value
        # Through a transaction pooler the role's connection limit is not what
        # limits the application, and the secret would point at the pooler.
        if self.pg["PGHOST"].split(".")[0].endswith("-pooler"):
            raise Stop("this is a pooled host: use the direct one (no `-pooler` suffix)")
        self.pg["PGPORT"] = os.environ.get("PGPORT", "5432")
        self.pg["PGSSLMODE"] = os.environ.get("PGSSLMODE", "require")
        self.pg["PGCONNECT_TIMEOUT"] = "15"

    def _container(self, what: str, command: list[str], extra: dict | None = None,
                   check: bool = True):
        env = {**self.pg, **(extra or {})}
        self.sensitive += [v for k, v in (extra or {}).items() if k.endswith("PASSWORD")]
        argv = ["docker", "run", "--rm"]
        for name in env:
            argv += ["-e", name]
        argv += ["-v", f"{HERE}:/work:ro", PSQL_IMAGE, *command]
        return self.run(argv, what=what, env=env, check=check)

    def sql_file(self, name: str, extra: dict | None = None) -> str:
        variables = ["-v", f"app_role={self.app_role}"] if name == "preflight.sql" else []
        return self._container(name, ["psql", "-X", *variables, "-f", f"/work/{name}"], extra).stdout

    def sql(self, statement: str) -> str:
        return self._container(
            "database query", ["psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-c", statement]
        ).stdout.strip()

    def database_numbers(self) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", self.app_role or ""):
            raise Stop("invalid application role name")
        row = self.sql(
            "SELECT current_setting('max_connections'), "
            "current_setting('superuser_reserved_connections')::int "
            "+ coalesce(current_setting('reserved_connections', true)::int, 0), "
            "(SELECT datconnlimit FROM pg_database WHERE datname = current_database()), "
            f"(SELECT rolconnlimit FROM pg_roles WHERE rolname = '{self.app_role}'), "
            "(SELECT count(*) FROM pg_stat_activity WHERE usesysid IS NOT NULL "
            "AND datname IS NOT NULL AND pid <> pg_backend_pid() "
            f"AND usename IS DISTINCT FROM '{self.app_role}' "
            "AND usename IS DISTINCT FROM 'chat_ops'), "
            "coalesce((SELECT rolconnlimit FROM pg_roles WHERE rolname = 'chat_ops'), 5)"
        )
        keys = ("max_connections", "reserved", "database_limit", "app_role_limit", "other",
                "chat_ops_limit")
        return dict(zip(keys, (int(part) for part in row.split("|")), strict=True))

    def check_chat_ops(self, password: str) -> None:
        """Effective privileges and the connection limit, logged in as chat_ops."""
        script = r"""
set -u
q() { psql -X -q -At -v ON_ERROR_STOP=1 -c "$1" >/dev/null 2>/tmp/e; }
q 'SELECT 1 FROM conversations LIMIT 1' || { echo "read conversations failed"; exit 1; }
q 'SELECT 1 FROM messages LIMIT 1' || { echo "read messages failed"; exit 1; }
for s in 'BEGIN; DELETE FROM messages WHERE false; ROLLBACK' \
         'BEGIN; UPDATE conversations SET id = id WHERE false; ROLLBACK' \
         'SELECT 1 FROM usage_events LIMIT 1' \
         'BEGIN; CREATE TABLE public.orq46_denied (id int); ROLLBACK'; do
    if q "$s"; then echo "allowed: $s"; exit 1; fi
    grep -q 'permission denied' /tmp/e || { echo "unexpected error: $s"; exit 1; }
done
for i in 1 2 3 4 5; do psql -X -q -c 'SELECT pg_sleep(20)' >/dev/null 2>&1 & done
sleep 8
sixth=$(psql -X -At -c 'SELECT 1' 2>&1)
kill $(jobs -p) 2>/dev/null
case "$sixth" in *"too many connections"*) echo PASS ;; *) echo "limit not enforced"; exit 1 ;; esac
"""
        done = self._container("chat_ops live check", ["bash", "-c", script],
                               {"PGUSER": "chat_ops", "PGPASSWORD": password}, check=False)
        if done.returncode != 0 or "PASS" not in done.stdout:
            raise Stop(f"chat_ops live check failed: {self.mask(done.stdout[-300:])}")

    def ops_url(self, password: str) -> str:
        database = urllib.parse.quote(self.pg["PGDATABASE"], safe="")
        return (f"postgresql+asyncpg://chat_ops:{password}@{self.pg['PGHOST']}:"
                f"{self.pg['PGPORT']}/{database}?ssl=require")

    # -- Evidence -----------------------------------------------------------
    def probe(self, phase: str, *args: str, base_url: str | None = None,
              keys: tuple[str, str] | None = None) -> int:
        argv = [sys.executable, str(RUN_PROBES), phase, "--state", str(self.state), *args]
        env = {}
        if base_url:
            env = {"PROBE_BASE_URL": base_url, "PROBE_API_KEY": keys[0],
                   "PROBE_OLD_API_KEY": keys[1]}
        done = self.run(argv, what=f"probe {phase}", env=env, timeout=900, check=False)
        for line in (done.stdout + done.stderr).splitlines():
            if phase != "access" or '"passed": false' in line or '"phase"' in line:
                self.say(f"  {self.mask(line)}")
        return done.returncode

    def probe_state(self) -> dict:
        return json.loads(self.state.read_text()) if self.state.exists() else {}

    def log_count(self, revision: str, clause: str, start: dt.datetime, end: dt.datetime) -> int:
        query = (f'resource.type="cloud_run_revision" AND resource.labels.revision_name="{revision}"'
                 f' AND {clause} AND timestamp>="{utc(start)}" AND timestamp<="{utc(end)}"')
        done = self.run(["gcloud", "logging", "read", query, "--limit=50",
                         "--format=value(insertId)"], what="read logs")
        return len(done.stdout.split())

    def instance_points(self, revision: str | None, minutes: int) -> list[tuple[dt.datetime, int]]:
        """Newest point of every instance_count series; raises if it cannot be read."""
        end = self.now()
        label = ("resource.labels.revision_name", revision) if revision else (
            "resource.labels.service_name", SERVICE)
        params = urllib.parse.urlencode({
            "filter": ('metric.type="run.googleapis.com/container/instance_count" AND '
                       f'{label[0]}="{label[1]}"'),
            "interval.startTime": utc(end - dt.timedelta(minutes=minutes)),
            "interval.endTime": utc(end),
        })
        token = self.run(["gcloud", "auth", "print-access-token"], what="token").stdout.strip()
        request = urllib.request.Request(
            f"https://monitoring.googleapis.com/v3/projects/{self.project}/timeSeries?{params}",
            headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = json.load(response)
        except Exception as exc:
            raise Stop(f"instance metric unreadable: {type(exc).__name__}") from None
        if payload.get("nextPageToken"):
            raise Stop("instance metric is paginated: not evaluated")
        points = []
        for series in payload.get("timeSeries", []):
            newest = series["points"][0]
            moment = dt.datetime.fromisoformat(newest["interval"]["endTime"].replace("Z", "+00:00"))
            points.append((moment, int(newest["value"].get("int64Value", 0))))
        return points


class Activation:
    def __init__(self, ops, attempt: int = 1) -> None:
        self.ops, self.attempt = ops, attempt
        self.scope = f"a{attempt}c1"
        self.previous = self.rollback = self.candidate = self.fault = None
        self.rollback_serves = self.revoked = self.changed = False
        # Set before the call: a failed or timed-out call may still have applied.
        self.role_pending = self.key_pending = False
        self.staging = self.new_staging = ""
        self.account = ""
        self.keys = ("", "")
        self.key_version = self.ops_version = self.fault_version = None
        self.previous_max = "3"

    # -- checks -------------------------------------------------------------
    def preconditions(self) -> None:
        report = self.ops.report()
        revisions = report["reachable_revisions"]
        if len(revisions) != 1 or not report["template_clean"]:
            raise Stop("expected exactly one reachable revision and a clean template")
        self.previous, entry = next(iter(revisions.items()))
        if entry["percent"] != 100 or entry["tags"]:
            raise Stop("the serving revision must have all traffic and no tag")
        if entry["history_flag"] != "unset" or entry["engines"]["operational"]:
            raise Stop("history or the operational connection is already configured")
        if entry["engines"]["retrieval"] or entry["metrics_flag"] not in ("unset", "false"):
            raise Stop("retrieval engine or metrics flag set: the budget and grants do not cover it")
        self.previous_max = entry["max_instances"]
        service = self.ops.service()
        spec = service["spec"]["template"]["spec"]
        if not spec["containers"][0]["image"].endswith(f":{IMAGE_TAG}"):
            raise Stop("deployed image is not the validated one")
        env = {item["name"]: item for item in spec["containers"][0].get("env", [])}
        reference = env.get("STAGING_KEY", {}).get("valueFrom", {}).get("secretKeyRef")
        if not reference:
            raise Stop("STAGING_KEY is not a secret reference")
        self.staging, self.account = reference["name"], spec.get("serviceAccountName", "")
        # The old key is read as `latest`, so that must be what is serving.
        if self.key_reference(self.ops.revision(self.previous)) != (self.staging, "latest") \
                or reference["key"] != "latest":
            raise Stop("the serving revision and the template must read the key secret as latest")
        self.new_staging = self.staging + NEW_KEY_SUFFIX
        if self.ops.secret_exists(self.new_staging):
            raise Stop(f"secret {self.new_staging} already exists: review and delete it first")
        if not self.account:
            raise Stop("the service has no explicit runtime account")
        if not self.ops.instance_points(None, 7 * 24 * 60):
            raise Stop("the instance metric returns nothing: cannot prove a revision is idle")
        self.ops.log_count(self.previous, 'severity>=DEFAULT', self.ops.now(), self.ops.now())

    @staticmethod
    def key_reference(body: dict) -> tuple:
        """(secret name, version) the application key comes from, in a revision or template."""
        for item in body["spec"]["containers"][0].get("env", []):
            if item["name"] == "STAGING_KEY":
                ref = item.get("valueFrom", {}).get("secretKeyRef", {})
                return ref.get("name"), ref.get("key")
        return None, None

    def budget(self) -> None:
        numbers = self.ops.database_numbers()
        try:
            result = budget_gate.budget(
                declared=DECLARED, engines=ENGINES, instances=INSTANCES, **numbers)
        except ValueError as exc:
            raise Stop(f"connection budget refused: {exc}") from None
        self.ops.say(f"budget {numbers} declared={DECLARED} -> {result}")
        if not result["fits"]:
            raise Stop("connection budget does not fit")

    def check_revision(self, name: str, *, history: bool, operational: bool) -> None:
        body = self.ops.revision(name)
        key = self.key_reference(body)
        if key != (self.new_staging, str(self.key_version)):
            raise Stop(f"revision {name} does not read the planned key secret and version: {key}")
        got = cloud_preflight.describe_revision(body)
        pinned = got["secret_references"]
        if (got["max_instances"] != "1"
                or (got["history_flag"] == "true") != history
                or got["engines"]["operational"] != operational
                or got["engines"]["retrieval"] or got["process_override"]
                or (operational and pinned.get("DATABASE_URL_OPS") != "pinned")):
            raise Stop(f"revision {name} is not configured as planned: {got}")

    def gate(self) -> None:
        report = self.ops.report()
        # The report only says pinned or latest: the secret's name is compared here.
        template = self.key_reference(self.ops.service()["spec"]["template"])
        serving = [self.key_reference(self.ops.revision(name))
                   for name, entry in report["reachable_revisions"].items()
                   if entry["percent"] == 100]
        if not report["template_clean"] or serving != [template]:
            raise Stop("template gate: the template does not match what is serving")
        self.ops.say("template gate: clean")

    def access(self, revision: str, tag: str | None) -> None:
        url = self.ops.url(tag)
        for attempt in (1, 2):  # free requests; a just-moved route may need a moment
            code = self.ops.probe("access", "--revision", revision, base_url=url, keys=self.keys)
            if code == 0:
                return
            if attempt == 1:
                self.ops.sleep(30)
        raise Stop(f"access checks failed on {revision}")

    def paid(self, phase: str, url: str) -> None:
        code = self.ops.probe(
            phase, "--spend", str(self.ops.spend), "--attempt", str(self.attempt),
            base_url=url, keys=self.keys)
        if code == 3:
            raise Stop("ISOLATION LEAK")
        if code != 0:
            raise Stop(f"{phase}: not passed (exit {code})")

    def cases(self, phase: str) -> dict:
        prefix = f"{self.scope}/{phase}/"
        return {key[len(prefix):]: entry
                for key, entry in self.ops.probe_state().get("cases", {}).items()
                if key.startswith(prefix)}

    def degradation_logged(self, revision: str, entry: dict, expected: bool) -> bool:
        """Whether the degradation line appeared while this case ran.

        Absence counts only once the access log of the same turns has arrived.
        """
        turns = entry["turns"]
        start = dt.datetime.fromisoformat(turns[0]["sent_at"]) - dt.timedelta(seconds=2)
        last = turns[-1]
        end = (dt.datetime.fromisoformat(last["sent_at"])
               + dt.timedelta(milliseconds=last["latency_ms"] or 60_000, seconds=5))
        degraded = (f'textPayload:"chat_memory.degraded" AND '
                    f'textPayload:"tenant_id={OWNER_TENANT}"')
        served = f'jsonPayload.path="/chat" AND jsonPayload.tenant_id="{OWNER_TENANT}"'
        ingested = False
        for _ in range(18):
            if self.ops.log_count(revision, degraded, start, end):
                return True
            if ingested and not expected:
                return False
            ingested = self.ops.log_count(revision, served, start, end) >= len(turns)
            self.ops.sleep(20)
        if expected and ingested:
            return False
        raise Stop("logs did not arrive: the condition cannot be judged")

    def log_evidence(self, phase: str, revision: str) -> None:
        for case, entry in self.cases(phase).items():
            seen = self.degradation_logged(revision, entry, expected=True)
            code = self.ops.probe(
                "log", "--case", f"{phase}/{case}", "--log-seen", "yes" if seen else "no",
                "--attempt", str(self.attempt))
            if code != 0:
                raise Stop(f"{phase}/{case}: no degradation log")

    def no_degradation(self, phase: str, revision: str) -> None:
        cases = self.cases(phase)
        if not cases:
            raise Stop(f"{phase}: no recorded case")
        for case, entry in cases.items():
            if self.degradation_logged(revision, entry, expected=False):
                raise Stop(f"{phase}/{case}: history degraded")
        self.ops.say(f"{phase}: no degradation log")

    def wait_idle(self, revision: str) -> None:
        self.ops.say(f"waiting until {revision} has no instances (up to 25 minutes)")
        since = self.ops.now()
        while self.ops.now() - since < dt.timedelta(minutes=25):
            elapsed = self.ops.now() - since
            points = self.ops.instance_points(revision, 30)
            fresh = self.ops.now() - dt.timedelta(minutes=10)
            if elapsed >= dt.timedelta(minutes=10) and all(
                    value == 0 or moment < fresh for moment, value in points):
                self.ops.say(f"{revision}: idle")
                return
            self.ops.sleep(60)
        raise Stop(f"{revision} still has instances: no further revision may be created")

    # -- steps --------------------------------------------------------------
    def provision(self) -> None:
        password = secrets.token_hex(32)
        self.changed = self.role_pending = True
        self.ops.sql_file("provision.sql", {"CHAT_OPS_PASSWORD": password})
        self.ops.sql_file("verify.sql")
        self.ops.check_chat_ops(password)
        self.ops.say("chat_ops: verification and live privilege/limit checks passed")
        self.ops_version = self.ops.add_version(OPS_SECRET, self.ops.ops_url(password))
        self.ops.allow_runtime(OPS_SECRET, self.account)

    def rotate(self) -> None:
        # Fails if the newest version is disabled: the serving revision would be broken.
        old = self.ops.read_secret(self.staging, "latest")
        new = secrets.token_urlsafe(32)
        self.keys = (new, old)
        self.changed = self.key_pending = True
        self.key_version = self.ops.add_version(self.new_staging, new)  # creates the secret
        self.ops.say(f"STAGING_KEY: secret {self.new_staging} version {self.key_version}")
        self.ops.allow_runtime(self.new_staging, self.account)
        self.ops.say(f"waiting {IAM_WAIT_S // 60} minutes for the access grant to propagate")
        self.ops.sleep(IAM_WAIT_S)
        self.rollback = self.ops.new_revision("rollback revision", [
            "--tag=rollback", "--max-instances=1",
            f"--update-secrets=STAGING_KEY={self.new_staging}:{self.key_version}"])
        self.check_revision(self.rollback, history=False, operational=False)
        self.access(self.rollback, "rollback")
        self.ops.set_traffic(self.rollback)
        self.rollback_serves = True
        self.access(self.rollback, None)
        self.disable_old_keys()
        self.gate()

    def disable_old_keys(self) -> None:
        """Only once nothing with traffic or a tag reads the old secret."""
        reachable = self.ops.report()["reachable_revisions"]
        old = sorted(name for name in reachable
                     if self.key_reference(self.ops.revision(name))[0] != self.new_staging)
        if old or not any(e["percent"] == 100 for e in reachable.values()):
            raise Stop(f"old key kept enabled: still needed by {old or 'unknown traffic'}")
        for version in self.ops.enabled_versions(self.staging):
            self.ops.disable_version(self.staging, version)
        self.ops.say("old key versions disabled")

    def serving_now(self) -> str | None:
        for target in self.ops.service()["status"].get("traffic", []):
            if target.get("percent") == 100:
                return target["revisionName"]
        return None

    def validate_candidate(self) -> None:
        self.candidate = self.ops.new_revision("candidate revision", [
            "--tag=candidate",
            f"--update-secrets=DATABASE_URL_OPS={OPS_SECRET}:{self.ops_version}",
            f"--update-env-vars={HISTORY}=true"])
        self.check_revision(self.candidate, history=True, operational=True)
        self.access(self.candidate, "candidate")
        url = self.ops.url("candidate")

        self.paid("revoked-setup", url)
        self.revoked = True
        self.ops.sql("REVOKE SELECT ON conversations, messages FROM chat_ops")
        self.paid("revoked", url)
        self.log_evidence("revoked", self.candidate)
        self.restore_grant()
        self.paid("restored", url)
        self.no_degradation("restored", self.candidate)

        self.paid("continuity", url)
        self.no_degradation("continuity", self.candidate)
        self.paid("isolation", url)
        used = self.ops.sql("SELECT count(*) FROM pg_stat_activity WHERE usename = 'chat_ops'")
        limit = self.ops.sql("SELECT rolconnlimit FROM pg_roles WHERE rolname = 'chat_ops'")
        self.ops.say(f"chat_ops connections in use {used}, limit {limit}")
        if limit != "5" or int(used) > 5:
            raise Stop("chat_ops connection limit is not as required")
        self.ops.remove_tag("candidate")

    def restore_grant(self) -> None:
        self.ops.sql("GRANT SELECT ON conversations, messages TO chat_ops")
        self.ops.sql_file("verify.sql")
        self.revoked = False
        self.ops.say("grant restored and verified")

    def validate_fault(self) -> None:
        self.budget()
        self.fault_version = self.ops.add_version(OPS_SECRET, FAULT_URL)
        self.fault = self.ops.new_revision("fault revision", [
            "--tag=fault",
            f"--update-secrets=DATABASE_URL_OPS={OPS_SECRET}:{self.fault_version}"])
        self.check_revision(self.fault, history=True, operational=True)
        self.access(self.fault, "fault")
        self.paid("degradation", self.ops.url("fault"))
        self.log_evidence("degradation", self.fault)
        self.ops.remove_tag("fault")

    def restore_candidate_template(self) -> None:
        self.wait_idle(self.candidate)
        self.budget()
        self.ops.new_revision("template restore (never invoked)", [
            f"--update-secrets=DATABASE_URL_OPS={OPS_SECRET}:{self.ops_version}"])
        self.ops.delete_revision(self.fault)
        self.fault = None
        self.ops.disable_version(OPS_SECRET, self.fault_version)

    def promote_and_drill(self) -> None:
        self.ops.set_traffic(self.candidate)
        self.access(self.candidate, None)
        self.gate()
        url = self.ops.url()
        self.ops.sleep(30)
        self.paid("drill-setup", url)
        self.ops.set_traffic(self.rollback)
        self.ops.sleep(30)
        self.access(self.rollback, None)
        self.paid("drill-rollback", url)
        self.ops.set_traffic(self.candidate)
        self.ops.sleep(30)
        self.paid("drill-return", url)
        self.access(self.candidate, None)
        # Superseded revisions keep neither traffic nor tag.
        self.ops.remove_tag("rollback")
        self.gate()
        self.confirm(self.candidate)

    def confirm(self, serving: str) -> None:
        """The final state, read twice five minutes apart."""
        def read() -> tuple:
            report = self.ops.report()
            # Every revision with traffic OR a tag: a superseded one may have neither.
            reachable = {name: (e["percent"], sorted(e["tags"]))
                         for name, e in report["reachable_revisions"].items()}
            return reachable, report["template_clean"]

        first = read()
        self.ops.sleep(CONFIRM_GAP_S)
        second = read()
        if (first != second or not first[1] or list(first[0]) != [serving]
                or first[0][serving][0] != 100):
            raise Stop(f"final state not confirmed: {first} then {second}")
        self.ops.say(f"confirmed twice: {serving} serves, template clean")

    def summary(self) -> None:
        state = self.ops.probe_state()
        for phase, needed in (("continuity", 5), ("isolation", 4), ("degradation", 2)):
            passed = sum(e["verdict"] == "pass" for e in self.cases(phase).values())
            self.ops.say(f"{phase}: {passed}/{needed}")
            if passed != needed:
                raise Stop(f"{phase}: {passed}/{needed}")
        self.ops.say(f"paid requests {state.get('requests')}, "
                     f"charged worst case USD {state.get('charged_usd')}")

    def step(self, action) -> None:
        """Each activation step ends within 30 minutes; later is a failure."""
        started = self.ops.now()
        action()
        if self.ops.now() - started > STEP_LIMIT:
            raise Stop(f"step {action.__name__} exceeded 30 minutes")

    def run(self) -> None:
        self.preconditions()
        self.ops.sql_file("preflight.sql")
        self.budget()
        self.step(self.provision)
        self.budget()
        self.step(self.rotate)
        self.wait_idle(self.previous)
        self.budget()
        self.step(self.validate_candidate)
        self.step(self.validate_fault)
        self.step(self.restore_candidate_template)
        self.step(self.promote_and_drill)
        self.summary()

    # -- failure ------------------------------------------------------------
    def reconcile(self) -> bool:
        """Wait until the pending operation is terminal.

        `Ready` alone may still describe the state before the change: the
        controller must also have observed the latest generation, and two reads
        a minute apart must show the same state.
        """
        since = self.ops.now()
        last = None
        while self.ops.now() - since < dt.timedelta(seconds=RECONCILE_S):
            current = None
            try:
                service = self.ops.service()
                generation = service["metadata"].get("generation")
                status = service["status"]
                ready = next((c["status"] for c in status.get("conditions", [])
                              if c["type"] == "Ready"), "Unknown")
                if (generation is not None and ready != "Unknown"
                        and status.get("observedGeneration") == generation):
                    current = json.dumps(
                        [generation, ready, status.get("traffic"),
                         status.get("latestCreatedRevisionName"),
                         status.get("latestReadyRevisionName")], sort_keys=True)
            except Stop:
                pass
            if current is not None and current == last:
                return True
            last = current
            self.ops.sleep(60)
        return False

    def abort(self) -> bool:
        """Roll back. True only if the resulting state was confirmed."""
        say = self.ops.say
        problems = []

        def attempt(what, action) -> None:
            try:
                action()
            except Exception as exc:  # one failed step must not skip the others
                problems.append(what)
                say(f"ROLLBACK STEP FAILED ({what}): {self.ops.mask(str(exc))}")

        if self.revoked:
            attempt("restore grant", self.restore_grant)
        # A traffic change that failed or timed out may still have applied:
        # what serves is read, not assumed. Anything but the previous revision
        # means the rotation took effect, so the rollback revision must serve.
        if self.rollback and not self.rollback_serves:
            def read_traffic() -> None:
                self.rollback_serves = self.serving_now() != self.previous
            attempt("read traffic", read_traffic)
        serving = self.rollback if self.rollback_serves else self.previous
        if self.rollback_serves:
            attempt("traffic to rollback", lambda: self.ops.set_traffic(self.rollback))
        tags: list[str] = []
        attempt("read tags", lambda: tags.extend(
            t["tag"] for t in self.ops.service()["status"].get("traffic", []) if t.get("tag")))
        for tag in tags:
            if tag in ("candidate", "fault") or (tag == "rollback" and not self.rollback_serves):
                attempt(f"remove tag {tag}", lambda tag=tag: self.ops.remove_tag(tag))
        if self.key_pending:
            attempt("restore template", self.restore_template)
        if self.rollback_serves and self.key_version is not None:
            attempt("disable old keys", self.disable_old_keys)
        if self.fault:
            attempt("delete fault revision", lambda: self.ops.delete_revision(self.fault))
        if self.fault_version is not None:
            attempt("disable fault secret", lambda: self.ops.disable_version(
                OPS_SECRET, self.fault_version))
        if serving:
            attempt("confirm state", lambda: self.confirm(serving))
        if self.key_pending and self.rollback_serves:
            say(f"STAGING_KEY: the service now needs secret {self.new_staging} version "
                f"{self.key_version}; update the local frontend.")
        elif self.key_pending:
            say(f"STAGING_KEY: no version was added to {self.staging}; the current key stays. "
                f"Secret {self.new_staging} may exist, unused: delete it before another run.")
        if self.role_pending:
            say("The database role chat_ops may remain, with its grants and an unstored "
                "password (allowed). A new run resets the password.")
        return not problems

    def restore_template(self) -> None:
        if self.ops.report()["template_clean"]:
            return
        if not self.rollback_serves:
            self.ops.new_revision("template restore after a failed rotation", [
                f"--update-secrets=STAGING_KEY={self.staging}:latest",
                f"--max-instances={'default' if self.previous_max == 'unset' else self.previous_max}"])
        else:
            container = self.ops.service()["spec"]["template"]["spec"]["containers"][0]
            names = {item["name"] for item in container.get("env", [])}
            flags = []
            if "DATABASE_URL_OPS" in names:
                flags.append("--remove-secrets=DATABASE_URL_OPS")
            if HISTORY in names:
                flags.append(f"--remove-env-vars={HISTORY}")
            if flags:
                self.ops.new_revision("template restore, history off", flags)
        self.gate()


def activate(ops, attempt: int) -> int:
    run = Activation(ops, attempt)
    try:
        run.run()
    except (KeyboardInterrupt, Exception) as exc:  # nothing may skip the rollback
        with shielded(ops):
            reason = ops.mask(str(exc)) or type(exc).__name__
            ops.say(f"STOP: {reason}")
            if not run.changed:
                ops.say("nothing was changed")
                return 2
            if isinstance(exc, ControlTimeout) and not run.reconcile():
                ops.say("operation not terminal after 15 minutes: no further change. "
                        "Recover manually.")
                return 3
            ops.say("rolling back: interrupts are ignored until it ends")
            safe = run.abort()
            ops.say("rolled back and confirmed" if safe else
                    "ROLLBACK INCOMPLETE: do not deploy; recover manually")
            return 1 if safe else 3
    ops.say(f"ACCEPTED. Candidate serves. New key: secret {run.new_staging} version "
            f"{run.key_version}; update the local frontend.")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--app-role")
    parser.add_argument("--spend", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, default=Path.home() / "orq46-activation")
    parser.add_argument("--attempt", type=int, choices=(1, 2), default=1)
    parser.add_argument("--plan", action="store_true", help="read-only cloud checks only")
    args = parser.parse_args(argv)

    workdir = args.workdir.resolve()
    if workdir == REPO or REPO in workdir.parents:
        print("refused: the workdir is inside the repository", file=sys.stderr)
        return 2
    ops = Ops(workdir, args.spend.resolve(), args.app_role)
    try:
        spend = json.loads(args.spend.read_text())
        probes = importlib.util.spec_from_file_location("orq46_probes", RUN_PROBES)
        module = importlib.util.module_from_spec(probes)
        probes.loader.exec_module(module)
        worst = module.worst_case_usd(spend)
        if worst * module.MAX_REQUESTS > module.MAX_USD or not spend.get("model_id"):
            raise Stop("the spend file does not keep 40 requests under USD 1 on a capped model")
        ops.run(["git", "-C", str(REPO), "diff", "--quiet", "HEAD", "--", str(RUN_PROBES.parent)],
                what="the probe files differ from the committed ones")
        _ = ops.project
        if args.plan:
            Activation(ops).preconditions()
            print(f"read-only cloud checks passed; worst case USD {worst} per request")
            return 0
        if not args.app_role:
            raise Stop("--app-role is required")
        workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if ops.probe_state().get("cases") and args.attempt == 1:
            raise Stop("this workdir already holds attempt 1: use --attempt 2")
        ops.run(["docker", "image", "inspect", PSQL_IMAGE], what="psql image (docker pull it)")
        ops.ask_database()
    except Exception as exc:
        print(f"refused: {ops.mask(str(exc))}", file=sys.stderr)
        return 2
    previous = {number: signal.getsignal(number) for number in SHIELDED}
    for number in INTERRUPTS:
        signal.signal(number, interrupted)
    try:
        return activate(ops, args.attempt)
    finally:
        restore_signals(previous)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
