-- ORQ-46: stop if chat_ops holds, or would inherit from PUBLIC, anything beyond
-- the privilege contract. Read-only. Safe whether or not the role exists.
--
-- Included by provision.sql (before any change) and by verify.sql.
-- Allowed direct grants: CONNECT on the current database, USAGE on schema
-- public, SELECT on public.conversations and public.messages. Everything held
-- by PUBLIC is baseline unless it allows a denied action.
\set ON_ERROR_STOP on

DO $check$
DECLARE
    ops oid := (SELECT oid FROM pg_roles WHERE rolname = 'chat_ops');
    -- Without the role, what PUBLIC holds is exactly what it would start with.
    target name := CASE WHEN ops IS NULL THEN 'public' ELSE 'chat_ops' END;
    db oid := (SELECT oid FROM pg_database WHERE datname = current_database());
    history oid[] := ARRAY[
        to_regclass('public.conversations')::oid, to_regclass('public.messages')::oid
    ];
    findings text[] := '{}';
    found text[];
    maintain text := CASE
        WHEN current_setting('server_version_num')::int >= 170000 THEN ',MAINTAIN' ELSE ''
    END;
BEGIN
    IF array_position(history, NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'chat_ops check: public.conversations or public.messages is missing';
    END IF;

    IF ops IS NOT NULL THEN
        -- Role attributes and memberships.
        SELECT array_agg('role attribute ' || attribute) INTO found
        FROM pg_roles r,
             LATERAL (VALUES
                 ('SUPERUSER', r.rolsuper), ('BYPASSRLS', r.rolbypassrls),
                 ('CREATEDB', r.rolcreatedb), ('CREATEROLE', r.rolcreaterole),
                 ('REPLICATION', r.rolreplication)
             ) AS a(attribute, enabled)
        WHERE r.oid = ops AND a.enabled;
        findings := findings || coalesce(found, '{}');

        SELECT array_agg('member of role ' || r.rolname) INTO found
        FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid
        WHERE m.member = ops;
        findings := findings || coalesce(found, '{}');

        -- Cross-check with the shared dependency catalog (all databases): every
        -- grant, ownership, default privilege or policy naming the role.
        SELECT array_agg(
            CASE WHEN s.dbid IN (0, db)
                THEN format('dependency %s on %s', s.deptype,
                            pg_describe_object(s.classid, s.objid, s.objsubid))
                ELSE format('dependency %s on an object in another database', s.deptype)
            END)
        INTO found
        FROM pg_shdepend s
        WHERE s.refclassid = 'pg_authid'::regclass AND s.refobjid = ops
          AND NOT (
              s.deptype = 'a' AND s.objsubid = 0 AND (
                  (s.classid = 'pg_database'::regclass AND s.objid = db)
                  OR (s.dbid = db AND s.classid = 'pg_namespace'::regclass
                      AND s.objid = 'public'::regnamespace)
                  OR (s.dbid = db AND s.classid = 'pg_class'::regclass
                      AND s.objid = ANY (history))
              )
          );
        findings := findings || coalesce(found, '{}');

        -- The allowed objects may carry only the allowed privilege.
        SELECT array_agg(format('direct %s%s on %s', x.privilege_type,
                                CASE WHEN x.is_grantable THEN ' WITH GRANT OPTION' ELSE '' END,
                                o.label))
        INTO found
        FROM (
            SELECT 'the current database' AS label, datacl AS acl, 'CONNECT' AS allowed
            FROM pg_database WHERE oid = db
            UNION ALL
            SELECT 'schema public', nspacl, 'USAGE'
            FROM pg_namespace WHERE oid = 'public'::regnamespace
            UNION ALL
            SELECT 'table ' || relname, relacl, 'SELECT'
            FROM pg_class WHERE oid = ANY (history)
        ) AS o, LATERAL aclexplode(o.acl) AS x
        WHERE x.grantee = ops AND (x.privilege_type <> o.allowed OR x.is_grantable);
        findings := findings || coalesce(found, '{}');
    END IF;

    -- Denied actions, evaluated as effective privileges (direct or via PUBLIC).
    IF has_database_privilege(target, db, 'CREATE') THEN
        findings := findings || 'CREATE on the current database'::text;
    END IF;

    -- "Any schema" includes the system ones; only per-session temporary
    -- schemas are skipped (TEMPORARY on the database is baseline).
    SELECT array_agg('CREATE on schema ' || nspname) INTO found
    FROM pg_namespace
    WHERE nspname !~ '^pg_(toast_)?temp_'
      AND has_schema_privilege(target, oid, 'CREATE');
    findings := findings || coalesce(found, '{}');

    SELECT array_agg('write on ' || c.relname) INTO found
    FROM pg_class c
    WHERE c.oid = ANY (history)
      AND (has_table_privilege(target, c.oid,
               'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER' || maintain)
           OR has_any_column_privilege(target, c.oid, 'INSERT,UPDATE,REFERENCES'));
    findings := findings || coalesce(found, '{}');

    -- Any privilege on other application relations. Extension members are not
    -- application tables; direct grants on them are caught above.
    SELECT array_agg(format('privilege on %s.%s', n.nspname, c.relname)) INTO found
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
      AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
      AND c.oid <> ALL (history)
      AND NOT EXISTS (
          SELECT 1 FROM pg_depend d
          WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
      )
      AND CASE WHEN c.relkind = 'S'
          THEN has_sequence_privilege(target, c.oid, 'USAGE,SELECT,UPDATE')
          ELSE has_table_privilege(target, c.oid,
                   'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER' || maintain)
               OR has_any_column_privilege(target, c.oid, 'SELECT,INSERT,UPDATE,REFERENCES')
          END;
    findings := findings || coalesce(found, '{}');

    -- Default privileges for PUBLIC would expose tables created later.
    SELECT array_agg(DISTINCT 'default privileges for PUBLIC on new tables or sequences'::text)
    INTO found
    FROM pg_default_acl d, LATERAL aclexplode(d.defaclacl) AS x
    WHERE x.grantee = 0 AND d.defaclobjtype IN ('r', 'S');
    findings := findings || coalesce(found, '{}');

    -- A SECURITY DEFINER function would act with its owner's rights.
    SELECT array_agg(format('EXECUTE on security definer function %s.%s', n.nspname, p.proname))
    INTO found
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
      AND p.prosecdef
      AND has_function_privilege(target, p.oid, 'EXECUTE')
      AND has_schema_privilege(target, n.oid, 'USAGE')
      AND NOT EXISTS (
          SELECT 1 FROM pg_depend d
          WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
      );
    findings := findings || coalesce(found, '{}');

    IF cardinality(findings) > 0 THEN
        RAISE EXCEPTION 'chat_ops check: privileges beyond the contract: %',
            array_to_string(findings, '; ');
    END IF;
END
$check$;
