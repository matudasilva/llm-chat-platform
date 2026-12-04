-- ORQ-46: full chat_ops privilege verification. Read-only; exits non-zero on any
-- missing grant or excess privilege. Run it again after every manual change
-- (for example after restoring a revoked grant).
--
--   psql -X -f scripts/chat_ops/verify.sql      (connection from PG* variables)
\set ON_ERROR_STOP on
\ir check_overprivilege.sql

DO $verify$
DECLARE
    ops oid := (SELECT oid FROM pg_roles WHERE rolname = 'chat_ops');
    missing text[] := '{}';
    found text[];
BEGIN
    IF ops IS NULL THEN
        RAISE EXCEPTION 'chat_ops verify: role does not exist';
    END IF;

    IF NOT (SELECT rolcanlogin FROM pg_roles WHERE oid = ops) THEN
        missing := missing || 'LOGIN'::text;
    END IF;
    IF (SELECT rolconnlimit FROM pg_roles WHERE oid = ops) <> 5 THEN
        missing := missing || 'CONNECTION LIMIT 5'::text;
    END IF;

    -- Direct grants are required, so the role does not depend on the baseline.
    SELECT array_agg(format('%s on %s', o.required, o.label)) INTO found
    FROM (
        SELECT 'the current database' AS label, datacl AS acl, 'CONNECT' AS required
        FROM pg_database WHERE datname = current_database()
        UNION ALL
        SELECT 'schema public', nspacl, 'USAGE'
        FROM pg_namespace WHERE oid = 'public'::regnamespace
        UNION ALL
        SELECT 'table ' || relname, relacl, 'SELECT'
        FROM pg_class
        WHERE oid IN ('public.conversations'::regclass, 'public.messages'::regclass)
    ) AS o
    WHERE NOT EXISTS (
        SELECT 1 FROM aclexplode(o.acl) AS x
        WHERE x.grantee = ops AND x.privilege_type = o.required
    );
    missing := missing || coalesce(found, '{}');

    IF cardinality(missing) > 0 THEN
        RAISE EXCEPTION 'chat_ops verify: missing: %', array_to_string(missing, '; ');
    END IF;
    RAISE NOTICE 'chat_ops verify: PASS';
END
$verify$;
