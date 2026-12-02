#!/usr/bin/env bash
set -euo pipefail

pg_config=${PG_CONFIG:-pg_config}
psql=$("$pg_config" --bindir)/psql

"$psql" -XqAt -v ON_ERROR_STOP=1 "${PGDATABASE:-postgres}" <<'SQL'
DO $routing_modes$
DECLARE
    expected_modes constant text[] := ARRAY['off', 'shadow', 'qualified'];
    removed_modes constant text[] := ARRAY['allowlist', 'bound', 'shadow_p0'];
    removed_settings constant text[] := ARRAY[
        'pg_qi.bound_policy', 'pg_qi.bound_min_saving_ms',
        'pg_qi.bound_min_saving_percent', 'pg_qi.bound_key'
    ];
    actual_modes text[];
    active_mode text;
    removed_mode text;
    observed_mode text;
    removed_setting text;
    error_code text;
    failures text[] := ARRAY[]::text[];
BEGIN
    SELECT enumvals INTO actual_modes
    FROM pg_settings
    WHERE name = 'pg_qi.routing_mode' AND vartype = 'enum';

    IF actual_modes IS NULL THEN
        RAISE EXCEPTION 'pg_qi.routing_mode enum is not registered';
    END IF;
    IF cardinality(actual_modes) <> cardinality(expected_modes)
       OR NOT actual_modes @> expected_modes THEN
        failures := array_append(failures, format('enum values are %s, expected %s',
                                                  actual_modes, expected_modes));
    END IF;

    FOREACH active_mode IN ARRAY expected_modes LOOP
        EXECUTE format('SET pg_qi.routing_mode TO %L', active_mode);
        IF current_setting('pg_qi.routing_mode') <> active_mode THEN
            RAISE EXCEPTION 'could not set supported routing mode %', active_mode;
        END IF;

        FOREACH removed_mode IN ARRAY removed_modes LOOP
            error_code := '00000';
            BEGIN
                EXECUTE format('SET pg_qi.routing_mode TO %L', removed_mode);
            EXCEPTION WHEN invalid_parameter_value THEN
                error_code := SQLSTATE;
            END;

            observed_mode := current_setting('pg_qi.routing_mode');
            IF error_code <> '22023' OR observed_mode <> active_mode THEN
                failures := array_append(failures, format(
                    'SET %s from %s returned SQLSTATE %s with effective value %s',
                    removed_mode, active_mode, error_code, observed_mode));
                IF observed_mode <> active_mode THEN
                    EXECUTE format('SET pg_qi.routing_mode TO %L', active_mode);
                END IF;
            END IF;
        END LOOP;
    END LOOP;

    FOREACH removed_setting IN ARRAY removed_settings LOOP
        IF current_setting(removed_setting, true) IS NOT NULL THEN
            failures := array_append(failures, format('legacy setting %s remains registered',
                                                      removed_setting));
        END IF;
    END LOOP;

    IF cardinality(failures) <> 0 THEN
        RAISE EXCEPTION 'routing mode contract failed'
            USING DETAIL = array_to_string(failures, E'\n');
    END IF;
END
$routing_modes$;
\echo routing mode contract PASS
SQL
