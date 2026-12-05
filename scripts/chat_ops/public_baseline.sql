-- ORQ-46: what PUBLIC holds, recorded and never altered. Read-only; included by
-- preflight.sql and provision.sql.
\set ON_ERROR_STOP on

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
    SELECT 'type', n.nspname || '.' || t.typname, coalesce(t.typacl, acldefault('T', t.typowner))
    FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    SELECT 'function', n.nspname || '.' || p.proname, coalesce(p.proacl, acldefault('f', p.proowner))
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    SELECT 'column', a.attrelid::regclass::text || '.' || a.attname, a.attacl
    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    UNION ALL
    SELECT 'language', lanname, coalesce(lanacl, acldefault('l', lanowner)) FROM pg_language
    UNION ALL
    SELECT 'tablespace', spcname, spcacl FROM pg_tablespace
    UNION ALL
    SELECT 'foreign-data wrapper', fdwname, fdwacl FROM pg_foreign_data_wrapper
    UNION ALL
    SELECT 'foreign server', srvname, srvacl FROM pg_foreign_server
    UNION ALL
    SELECT 'large object', oid::text, lomacl FROM pg_largeobject_metadata
    UNION ALL
    SELECT 'parameter', parname, paracl FROM pg_parameter_acl
    UNION ALL
    SELECT 'default privilege', defaclobjtype::text || ' of role ' || defaclrole::regrole::text,
           defaclacl
    FROM pg_default_acl
) AS o, LATERAL aclexplode(o.acl) AS x
WHERE x.grantee = 0
GROUP BY o.kind, o.name
ORDER BY o.kind, o.name;
