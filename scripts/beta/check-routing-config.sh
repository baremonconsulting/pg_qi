#!/usr/bin/env bash
set -euo pipefail

pg_config=${PG_CONFIG:-pg_config}
psql=$("$pg_config" --bindir)/psql

"$psql" -Xqw -v ON_ERROR_STOP=1 "$@" <<'SQL'
DO $routing_preflight$
DECLARE
    item record;
    rejected integer := 0;
BEGIN
    FOR item IN
        SELECT setting AS mode, sourcefile || ':' || sourceline AS origin
        FROM pg_catalog.pg_file_settings
        WHERE name = 'pg_qi.routing_mode'
        UNION ALL
        SELECT split_part(assignment, '=', 2),
               format('database %s, role %s',
                      coalesce(d.datname, 'all'), coalesce(r.rolname, 'all'))
        FROM pg_catalog.pg_db_role_setting s
        LEFT JOIN pg_catalog.pg_database d ON d.oid = s.setdatabase
        LEFT JOIN pg_catalog.pg_roles r ON r.oid = s.setrole
        CROSS JOIN LATERAL unnest(s.setconfig) AS configured(assignment)
        WHERE split_part(assignment, '=', 1) = 'pg_qi.routing_mode'
        UNION ALL
        SELECT current_setting('pg_qi.routing_mode', true), 'current connection'
        WHERE current_setting('pg_qi.routing_mode', true) IS NOT NULL
    LOOP
        IF item.mode IS NULL OR lower(item.mode) NOT IN ('off', 'shadow', 'qualified') THEN
            RAISE WARNING 'unsupported pg_qi.routing_mode % in %',
                quote_nullable(item.mode), item.origin;
            rejected := rejected + 1;
        END IF;
    END LOOP;
    IF rejected > 0 THEN
        RAISE EXCEPTION 'routing configuration preflight found % unsupported assignment(s)', rejected
            USING HINT = 'Update the reported configuration to off, shadow, or qualified before restarting PostgreSQL.';
    END IF;
END
$routing_preflight$;
\echo routing configuration preflight PASS
SQL
