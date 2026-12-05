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

-- Presence is tested in the client shell, so the value is not sent just to look.
\set has_password `test -n "$CHAT_OPS_PASSWORD" && echo true || echo false`
\set ops_pw ''
\getenv ops_pw CHAT_OPS_PASSWORD
SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chat_ops') AS role_exists \gset

BEGIN;

\ir public_baseline.sql

-- Stop before changing anything.
\ir check_overprivilege.sql

\if :role_exists
    ALTER ROLE chat_ops LOGIN CONNECTION LIMIT 5;
    \if :has_password
        ALTER ROLE chat_ops PASSWORD :'ops_pw';
    \endif
\else
    \if :has_password
        -- New roles are NOSUPERUSER, NOBYPASSRLS, NOCREATEDB, NOCREATEROLE and
        -- NOREPLICATION by default; naming those would require a superuser.
        CREATE ROLE chat_ops LOGIN CONNECTION LIMIT 5 PASSWORD :'ops_pw';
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
