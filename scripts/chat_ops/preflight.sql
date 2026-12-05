-- ORQ-46 T2: read-only database preflight. Changes nothing.
--
--   psql -X -f scripts/chat_ops/preflight.sql          (connection from PG* variables)
--   psql -X -v app_role=NAME -f ...                    (if the application logs in
--                                                       as a role other than yours)
--
-- Prints no host, database name or password. Role names of other consumers are
-- not printed, only their connection count.
\set ON_ERROR_STOP on
\if :{?app_role}
\else
    SELECT current_user AS app_role \gset
\endif

BEGIN TRANSACTION READ ONLY;

-- A wrong name would report the application's connections as "other" and its
-- limit as blank.
SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_role') AS app_role_exists \gset
\if :app_role_exists
\else
    DO $$ BEGIN RAISE EXCEPTION 'preflight: app_role is not a role in this cluster'; END $$;
\endif

\echo 'server'
SELECT current_setting('server_version') AS server_version,
       (SELECT string_agg(version_num, ',') FROM public.alembic_version) AS alembic_version;

\echo 'chat_ops role (no row: absent)'
SELECT rolcanlogin, rolconnlimit, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole,
       rolreplication,
       (SELECT count(*) FROM pg_auth_members m WHERE m.member = r.oid) AS memberships
FROM pg_roles r WHERE rolname = 'chat_ops';

\echo 'chat_ops direct grants on history tables (no rows: none)'
SELECT c.relname, x.privilege_type
FROM pg_class c, LATERAL aclexplode(c.relacl) AS x
WHERE c.oid IN ('public.conversations'::regclass, 'public.messages'::regclass)
  AND x.grantee = (SELECT oid FROM pg_roles WHERE rolname = 'chat_ops')
ORDER BY 1, 2;

\echo 'chat_ops direct grants on database and schema public (no rows: none)'
SELECT o.label, x.privilege_type
FROM (
    SELECT 'current database' AS label, datacl AS acl
    FROM pg_database WHERE datname = current_database()
    UNION ALL
    SELECT 'schema public', nspacl FROM pg_namespace WHERE oid = 'public'::regnamespace
) AS o, LATERAL aclexplode(o.acl) AS x
WHERE x.grantee = (SELECT oid FROM pg_roles WHERE rolname = 'chat_ops')
ORDER BY 1, 2;

\echo 'operator capability'
SELECT rolsuper AS operator_superuser, rolcreaterole AS operator_createrole
FROM pg_roles WHERE rolname = current_user;

\echo 'connection limits (inputs of connection_budget.py)'
SELECT current_setting('max_connections')::int AS max_connections,
       current_setting('superuser_reserved_connections')::int
           + coalesce(current_setting('reserved_connections', true)::int, 0) AS reserved,
       (SELECT datconnlimit FROM pg_database WHERE datname = current_database())
           AS database_connection_limit,
       (SELECT rolconnlimit FROM pg_roles WHERE rolname = :'app_role') AS app_role_limit;

\echo 'client connections now, this session excluded'
SELECT count(*) FILTER (WHERE usename = :'app_role') AS application,
       count(*) FILTER (WHERE usename = 'chat_ops') AS chat_ops,
       count(*) FILTER (WHERE usename IS DISTINCT FROM :'app_role'
                          AND usename IS DISTINCT FROM 'chat_ops') AS other
FROM pg_stat_activity
-- Not backend_type: it is NULL for other roles' sessions unless the viewer has
-- pg_read_all_stats. usesysid and datname stay visible; background processes
-- have no database. Anything else counted only makes the budget stricter.
WHERE usesysid IS NOT NULL AND datname IS NOT NULL AND pid <> pg_backend_pid();

-- The baseline first, so it is recorded even when the check stops; then the
-- excess-privilege verdict. Same read-only transaction.
\ir public_baseline.sql
\ir check_overprivilege.sql
\echo 'privilege baseline: PASS (nothing beyond the contract)'

ROLLBACK;
