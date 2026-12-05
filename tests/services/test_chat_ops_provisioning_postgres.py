"""ORQ-46 T1 / AC2: chat_ops provisioning and verification scripts.

Destructive to cluster-level state (it creates and drops `chat_ops`), so it does
NOT reuse `RAG_TEST_DATABASE_URL`. It needs a dedicated, disposable container:

    docker run -d --name <name> --tmpfs /var/lib/postgresql/data \\
        -e POSTGRES_PASSWORD=<local> -p 127.0.0.1:<port>:5432 \\
        -v "$PWD/scripts:/work/scripts:ro" pgvector/pgvector:pg16

    CHAT_OPS_PROVISION_CONTAINER=<name> \\
    CHAT_OPS_PROVISION_DATABASE_URL=postgresql+asyncpg://postgres:<local>@127.0.0.1:<port>/postgres \\
    python -m pytest tests/services/test_chat_ops_provisioning_postgres.py

It refuses to run if `chat_ops` already exists in the cluster.
"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

CONTAINER = os.environ.get("CHAT_OPS_PROVISION_CONTAINER")
ADMIN_URL = os.environ.get("CHAT_OPS_PROVISION_DATABASE_URL")
REPO = Path(__file__).resolve().parents[2]
PASSWORD = "test"
TEMPLATE = "orq46_template"

pytestmark = pytest.mark.skipif(
    not (CONTAINER and ADMIN_URL),
    reason="CHAT_OPS_PROVISION_CONTAINER/_DATABASE_URL are not set (disposable cluster)",
)


def _psql(database: str, *args: str, password: str | None = None, user: str = "postgres"):
    command = ["docker", "exec", "-i"]
    if password is not None:
        command += ["-e", f"CHAT_OPS_PASSWORD={password}"]
    command += [CONTAINER, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", user, "-d", database]
    return subprocess.run(
        command + list(args), capture_output=True, text=True, timeout=30, check=False
    )


def _sql(database: str, statement: str) -> str:
    result = _psql(database, "-At", "-c", statement)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _provision(database: str, secret: str | None = PASSWORD, user: str = "postgres"):
    return _psql(
        database, "-f", "/work/scripts/chat_ops/provision.sql", password=secret, user=user
    )


def _verify(database: str):
    return _psql(database, "-f", "/work/scripts/chat_ops/verify.sql")


def _snapshot(database: str) -> str:
    return _sql(
        database,
        """
        SELECT 'role', rolname, rolcanlogin, rolconnlimit, rolsuper, rolcreatedb, rolcreaterole,
               rolbypassrls, rolreplication, rolpassword
          FROM pg_authid WHERE rolname = 'chat_ops';
        SELECT 'db', datacl FROM pg_database WHERE datname = current_database();
        SELECT 'ns', nspname, nspowner, nspacl FROM pg_namespace ORDER BY nspname;
        SELECT 'rel', oid::regclass, relowner, relacl FROM pg_class
          WHERE relnamespace = 'public'::regnamespace ORDER BY 2;
        SELECT 'def', defaclrole, defaclobjtype, defaclacl FROM pg_default_acl ORDER BY 2, 3;
        """,
    )


def _drop_scratch() -> None:
    for name in _sql(
        "postgres", f"SELECT datname FROM pg_database WHERE datname LIKE 'orq46_case_%'"
    ).split():
        _sql("postgres", f'DROP DATABASE "{name}" WITH (FORCE)')


def _drop_roles() -> None:
    for role in ("chat_ops", "orq46_admin", "orq46_group"):
        if _sql("postgres", f"SELECT 1 FROM pg_roles WHERE rolname = '{role}'"):
            _sql("postgres", f"DROP OWNED BY {role}")
            _sql("postgres", f"DROP ROLE {role}")


@pytest.fixture(scope="module", autouse=True)
def template():
    """A database at the Alembic head, migrated while chat_ops does not exist."""
    assert not _sql("postgres", "SELECT 1 FROM pg_roles WHERE rolname = 'chat_ops'"), (
        "chat_ops already exists: this is not a disposable cluster"
    )
    _sql("postgres", f"DROP DATABASE IF EXISTS {TEMPLATE} WITH (FORCE)")
    _sql("postgres", f"CREATE DATABASE {TEMPLATE}")
    url = ADMIN_URL.rsplit("/", 1)[0] + f"/{TEMPLATE}"
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(REPO),
        "APP_SETTINGS_ENV_FILE": "",
        "DATABASE_URL": url,
        "PRIMARY_PROVIDER": "stub",
    }
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "app/alembic.ini", "upgrade", "head"],
        cwd=REPO, env=env, check=True, capture_output=True, timeout=45,
    )
    yield
    _drop_scratch()
    _sql("postgres", f"DROP DATABASE {TEMPLATE} WITH (FORCE)")


@pytest.fixture
def database():
    name = f"orq46_case_{uuid.uuid4().hex[:8]}"
    _sql("postgres", f"CREATE DATABASE {name} TEMPLATE {TEMPLATE}")
    try:
        yield name
    finally:
        _drop_scratch()
        _drop_roles()


def test_first_run_and_rerun_pass_full_verification(database) -> None:
    first = _provision(database)
    assert first.returncode == 0, first.stderr
    assert "chat_ops verify: PASS" in first.stderr
    assert PASSWORD not in first.stdout + first.stderr

    second = _provision(database, secret=None)
    assert second.returncode == 0, second.stderr
    assert _verify(database).returncode == 0
    assert _sql(database, "SELECT rolconnlimit FROM pg_roles WHERE rolname='chat_ops'") == "5"


def test_role_can_read_history_and_cannot_write(database) -> None:
    assert _provision(database).returncode == 0
    read = _psql(database, "-c", "SELECT count(*) FROM messages", user="chat_ops")
    assert read.returncode == 0, read.stderr
    for statement in (
        "DELETE FROM messages",
        "UPDATE conversations SET tenant_id = 'x'",
        "SELECT * FROM usage_events",
        "CREATE TABLE public.intruder (id int)",
    ):
        denied = _psql(database, "-c", statement, user="chat_ops")
        assert "permission denied" in denied.stderr, statement


def test_creation_without_password_changes_nothing(database) -> None:
    before = _snapshot(database)
    result = _provision(database, secret=None)
    assert result.returncode != 0
    assert "CHAT_OPS_PASSWORD is required" in result.stderr
    assert _snapshot(database) == before


def test_missing_grants_are_added_and_reported(database) -> None:
    assert _provision(database).returncode == 0
    _sql(database, "REVOKE SELECT ON conversations, messages FROM chat_ops")
    revoked = _verify(database)
    assert revoked.returncode != 0
    assert "SELECT on table messages" in revoked.stderr
    assert _provision(database, secret=None).returncode == 0
    assert _verify(database).returncode == 0


# Cases that apply whether or not the role exists (baseline held by PUBLIC).
PUBLIC_CASES = {
    "table": "GRANT SELECT ON usage_events TO PUBLIC",
    "history-write": "GRANT INSERT ON messages TO PUBLIC",
    "column": "GRANT UPDATE (content) ON messages TO PUBLIC",
    "schema": "GRANT CREATE ON SCHEMA public TO PUBLIC",
    "system-schema": "GRANT CREATE ON SCHEMA information_schema TO PUBLIC",
    "database": "DO $$ BEGIN EXECUTE format('GRANT CREATE ON DATABASE %I TO PUBLIC', "
    "current_database()); END $$",
    "default-privilege": "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
    "GRANT SELECT ON TABLES TO PUBLIC",
    "security-definer": "CREATE FUNCTION public.elevated() RETURNS int LANGUAGE sql "
    "SECURITY DEFINER AS 'SELECT 1'",
}


@pytest.mark.parametrize("case", PUBLIC_CASES)
def test_public_baseline_that_allows_a_denied_action_stops_before_creating(database, case) -> None:
    _sql(database, PUBLIC_CASES[case])
    before = _snapshot(database)
    result = _provision(database)
    assert result.returncode != 0
    assert "privileges beyond the contract" in result.stderr
    assert _snapshot(database) == before
    assert not _sql(database, "SELECT 1 FROM pg_roles WHERE rolname = 'chat_ops'")


# Over-privilege held by an existing role.
ROLE_CASES = {
    "table": "GRANT SELECT ON usage_events TO chat_ops",
    "history-write": "GRANT DELETE ON messages TO chat_ops",
    "column": "GRANT UPDATE (content) ON messages TO chat_ops",
    "grant-option": "GRANT SELECT ON messages TO chat_ops WITH GRANT OPTION",
    "schema": "GRANT CREATE ON SCHEMA public TO chat_ops",
    "other-schema": "CREATE SCHEMA extra; GRANT USAGE ON SCHEMA extra TO chat_ops",
    "database": "DO $$ BEGIN EXECUTE format('GRANT TEMPORARY ON DATABASE %I TO chat_ops', "
    "current_database()); END $$",
    "default-privilege": "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
    "GRANT SELECT ON TABLES TO chat_ops",
    "ownership": "CREATE TABLE public.owned (id int); ALTER TABLE public.owned OWNER TO chat_ops",
    "function": "CREATE FUNCTION public.f() RETURNS int LANGUAGE sql AS 'SELECT 1'; "
    "GRANT EXECUTE ON FUNCTION public.f() TO chat_ops",
    "attribute": "ALTER ROLE chat_ops CREATEDB",
    "membership": "CREATE ROLE orq46_group; GRANT orq46_group TO chat_ops",
}


@pytest.mark.parametrize("case", ROLE_CASES)
def test_over_privileged_role_stops_without_changes(database, case) -> None:
    assert _provision(database).returncode == 0
    # A missing grant and a drifted limit prove nothing is applied on a stop.
    _sql(database, "REVOKE SELECT ON conversations FROM chat_ops")
    _sql(database, "ALTER ROLE chat_ops CONNECTION LIMIT 7")
    _sql(database, ROLE_CASES[case])
    before = _snapshot(database)

    result = _provision(database, secret="changeme")
    assert result.returncode != 0
    assert "privileges beyond the contract" in result.stderr
    assert _snapshot(database) == before
    assert _verify(database).returncode != 0


def test_preflight_counts_other_roles_for_a_non_superuser(database) -> None:
    _sql("postgres", "CREATE ROLE orq46_admin LOGIN CREATEROLE")
    _sql("postgres", "CREATE ROLE orq46_group LOGIN")
    # A managed database owner can read the migration head; this stand-in is not owner.
    _sql(database, "GRANT SELECT ON alembic_version TO orq46_admin")
    holder = subprocess.Popen(
        ["docker", "exec", CONTAINER, "psql", "-X", "-U", "orq46_group", "-d", database,
         "-c", "SELECT pg_sleep(8)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        _sql(database, "SELECT pg_sleep(1.5)")
        before = _snapshot(database)
        result = _psql(
            database, "-f", "/work/scripts/chat_ops/preflight.sql", user="orq46_admin"
        )
        assert result.returncode == 0, result.stderr
        counts = result.stdout.split("this session excluded")[1].split("\n")[3]
        assert [int(part) for part in counts.split("|")] == [0, 0, 1], result.stdout
        assert "Baseline held by PUBLIC" in result.stdout
        assert _snapshot(database) == before
    finally:
        holder.wait(timeout=20)


def test_preflight_stops_on_an_unknown_application_role(database) -> None:
    result = _psql(
        database, "-v", "app_role=orq46_missing", "-f", "/work/scripts/chat_ops/preflight.sql"
    )
    assert result.returncode != 0
    assert "app_role is not a role" in result.stderr
    assert "connection limits" not in result.stdout


def test_non_superuser_administrator_can_provision(database) -> None:
    """Managed databases do not give the operator a superuser."""
    _sql(database, "CREATE ROLE orq46_admin LOGIN CREATEROLE")
    _sql(database, f"ALTER DATABASE {database} OWNER TO orq46_admin")
    _sql(database, "ALTER SCHEMA public OWNER TO orq46_admin")
    _sql(database, "ALTER TABLE conversations OWNER TO orq46_admin")
    _sql(database, "ALTER TABLE messages OWNER TO orq46_admin")

    first = _provision(database, user="orq46_admin")
    assert first.returncode == 0, first.stderr
    second = _provision(database, user="orq46_admin")
    assert second.returncode == 0, second.stderr
    # Teardown order: the role granted by orq46_admin goes before the admin.
    _drop_scratch()
