-- ORQ-46: provision the read-only chat_ops role (history read path, ADR-011/012).
--
-- Safe to re-run. Everything happens in one transaction: if the role, or what
-- PUBLIC holds, exceeds the privilege contract, nothing is changed; if the final
-- verification fails, every change is rolled back.
--
-- Requires psql 15+, a database already at the Alembic head, and a login that
-- can create roles and grant on the database, schema public and both tables.
-- The connection comes from the PG* environment variables and the password from
-- CHAT_OPS_PASSWORD (required to create the role; if set for an existing role it
-- replaces the password). Never put either on the command line or in a file.
--
--   psql -X -f scripts/chat_ops/provision.sql
--
-- The server may log a failing statement, so rotate the password if the run
-- fails on the CREATE ROLE or ALTER ROLE statement itself.
\set ON_ERROR_STOP on
\set ECHO none

\set ops_password ''
\getenv ops_password CHAT_OPS_PASSWORD
SELECT :'ops_password' <> '' AS has_password,
       EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chat_ops') AS role_exists \gset

BEGIN;

\echo 'Baseline held by PUBLIC (recorded, never altered):'
SELECT o.kind, o.name, string_agg(x.privilege_type, ',' ORDER BY x.privilege_type) AS privileges
FROM (
    SELECT 'database' AS kind, '(current)' AS name,
           coalesce(datacl, acldefault('d', datdba)) AS acl
    FROM pg_database WHERE datname = current_database()
    UNION ALL
    SELECT 'schema', nspname, coalesce(nspacl, acldefault('n', nspowner))
    FROM pg_namespace
    WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
    UNION ALL
    SELECT 'relation', n.nspname || '.' || c.relname, c.relacl
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    SELECT 'type', n.nspname || '.' || t.typname, t.typacl
    FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    SELECT 'function', n.nspname || '.' || p.proname, coalesce(p.proacl, acldefault('f', p.proowner))
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
) AS o, LATERAL aclexplode(o.acl) AS x
WHERE x.grantee = 0
GROUP BY o.kind, o.name
ORDER BY o.kind, o.name;

-- Stop before changing anything.
\ir check_overprivilege.sql

\if :role_exists
    ALTER ROLE chat_ops LOGIN CONNECTION LIMIT 5;
    \if :has_password
        SELECT format('ALTER ROLE chat_ops PASSWORD %L', :'ops_password') \gexec
    \endif
\else
    \if :has_password
        -- New roles are NOSUPERUSER, NOBYPASSRLS, NOCREATEDB, NOCREATEROLE and
        -- NOREPLICATION by default; naming those would require a superuser.
        SELECT format('CREATE ROLE chat_ops LOGIN CONNECTION LIMIT 5 PASSWORD %L',
                      :'ops_password') \gexec
    \else
        DO $$ BEGIN
            RAISE EXCEPTION 'chat_ops provision: CHAT_OPS_PASSWORD is required to create the role';
        END $$;
    \endif
\endif

SELECT format('GRANT CONNECT ON DATABASE %I TO chat_ops', current_database()) \gexec
GRANT USAGE ON SCHEMA public TO chat_ops;
GRANT SELECT ON public.conversations, public.messages TO chat_ops;

\ir verify.sql

COMMIT;
