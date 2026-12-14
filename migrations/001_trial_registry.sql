-- Append-only trial registry (Postgres).
-- trader_owner owns the tables and is the migration role.
-- trader_app is not the owner: SELECT and EXECUTE on the append functions only.
-- Direct INSERT is revoked. trial_id and recorded_at are assigned inside the functions.

DO $roles$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trader_owner') THEN
        CREATE ROLE trader_owner NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trader_app') THEN
        CREATE ROLE trader_app NOLOGIN;
    END IF;
END
$roles$;

CREATE TABLE trial_registry (
    trial_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    experiment_id text NOT NULL CHECK (experiment_id <> ''),
    trial_key text NOT NULL CHECK (trial_key <> ''),
    kind text NOT NULL CHECK (
        kind <> ''
        AND kind IN ('backtest', 'fold', 'llm_eval', 'paper_period', 'pm_forecast')
    ),
    role text NOT NULL CHECK (role <> '' AND role IN ('candidate', 'baseline')),
    strategy_id text NOT NULL CHECK (strategy_id <> ''),
    strategy_version text NOT NULL CHECK (strategy_version <> ''),
    git_commit text NOT NULL CHECK (git_commit <> ''),
    data_snapshot_hash text NOT NULL CHECK (data_snapshot_hash <> ''),
    model_name_version text NOT NULL CHECK (model_name_version <> ''),
    prompt_hash text NOT NULL CHECK (prompt_hash <> ''),
    cost_model_version text NOT NULL CHECK (cost_model_version <> ''),
    thresholds_version text NOT NULL CHECK (thresholds_version <> ''),
    seed bigint NOT NULL,
    window_start date NOT NULL,
    window_end date NOT NULL,
    params_hash text NOT NULL CHECK (params_hash <> ''),
    prev_row_hash text NOT NULL,
    row_hash text NOT NULL CHECK (row_hash <> ''),
    CONSTRAINT trial_registry_window_order CHECK (window_end >= window_start),
    CONSTRAINT trial_registry_prev_hash_unique UNIQUE (prev_row_hash)
);

CREATE TABLE trial_registry_event (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trial_id bigint NOT NULL REFERENCES trial_registry (trial_id),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    event text NOT NULL CHECK (
        event <> ''
        AND event IN (
            'mlflow_linked', 'finished', 'failed', 'discarded', 'invalidated'
        )
    ),
    mlflow_run_id text NULL,
    detail text NOT NULL DEFAULT '',
    prev_row_hash text NOT NULL,
    row_hash text NOT NULL CHECK (row_hash <> ''),
    CONSTRAINT trial_registry_event_prev_hash_unique UNIQUE (prev_row_hash)
);

CREATE OR REPLACE FUNCTION trial_registry_reject_write()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'trial_registry % is rejected', TG_OP;
END;
$$;

REVOKE EXECUTE ON FUNCTION trial_registry_reject_write() FROM PUBLIC;

CREATE TRIGGER trial_registry_reject_row_write
BEFORE UPDATE OR DELETE ON trial_registry
FOR EACH ROW
EXECUTE FUNCTION trial_registry_reject_write();

CREATE TRIGGER trial_registry_reject_truncate
BEFORE TRUNCATE ON trial_registry
FOR EACH STATEMENT
EXECUTE FUNCTION trial_registry_reject_write();

CREATE TRIGGER trial_registry_event_reject_row_write
BEFORE UPDATE OR DELETE ON trial_registry_event
FOR EACH ROW
EXECUTE FUNCTION trial_registry_reject_write();

CREATE TRIGGER trial_registry_event_reject_truncate
BEFORE TRUNCATE ON trial_registry_event
FOR EACH STATEMENT
EXECUTE FUNCTION trial_registry_reject_write();

-- JSON text matching Python json.dumps(ensure_ascii=False, separators=(",", ":")).
-- NULL is hashed as "" , the same mapping as trial_registry._hash_value.
CREATE FUNCTION trial_registry_json_string(value text)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
SET search_path = pg_catalog
AS $fn$
DECLARE
    result text := '"';
    i integer;
    ch text;
    code integer;
BEGIN
    IF value IS NULL THEN
        value := '';
    END IF;
    FOR i IN 1..char_length(value) LOOP
        ch := substr(value, i, 1);
        code := ascii(ch);
        IF ch = '"' THEN
            result := result || '\' || '"';
        ELSIF ch = '\' THEN
            result := result || '\' || '\';
        ELSIF code = 8 THEN
            result := result || '\' || 'b';
        ELSIF code = 12 THEN
            result := result || '\' || 'f';
        ELSIF code = 10 THEN
            result := result || '\' || 'n';
        ELSIF code = 13 THEN
            result := result || '\' || 'r';
        ELSIF code = 9 THEN
            result := result || '\' || 't';
        ELSIF code < 32 THEN
            result := result || '\' || 'u00' || lpad(to_hex(code), 2, '0');
        ELSE
            result := result || ch;
        END IF;
    END LOOP;
    RETURN result || '"';
END;
$fn$;

REVOKE EXECUTE ON FUNCTION trial_registry_json_string(text) FROM PUBLIC;

CREATE FUNCTION trial_registry_hash(namespace text, payload text)
RETURNS text
LANGUAGE sql
IMMUTABLE
SET search_path = pg_catalog, pg_temp
SET datestyle = 'ISO, YMD'
SET TimeZone = 'UTC'
SET extra_float_digits = 3
AS $fn$
    SELECT pg_catalog.encode(
        pg_catalog.sha256(
            pg_catalog.convert_to(
                '{"namespace":'
                    || public.trial_registry_json_string(namespace)
                    || ',"payload":'
                    || payload
                    || '}',
                'UTF8'
            )
        ),
        'hex'
    );
$fn$;

REVOKE EXECUTE ON FUNCTION trial_registry_hash(text, text) FROM PUBLIC;

CREATE FUNCTION trial_registry_append(
    experiment_id text,
    trial_key text,
    kind text,
    role text,
    strategy_id text,
    strategy_version text,
    git_commit text,
    data_snapshot_hash text,
    model_name_version text,
    prompt_hash text,
    cost_model_version text,
    thresholds_version text,
    seed bigint,
    window_start date,
    window_end date,
    params_hash text
)
RETURNS json
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET datestyle = 'ISO, YMD'
SET TimeZone = 'UTC'
SET extra_float_digits = 3
AS $fn$
#variable_conflict use_variable
DECLARE
    assigned bigint;
    recorded bigint;
    previous text;
    payload text;
    digest text;
BEGIN
    PERFORM pg_advisory_xact_lock(814271001);
    SELECT row_hash INTO previous
    FROM public.trial_registry
    ORDER BY trial_id DESC
    LIMIT 1;
    IF NOT FOUND THEN
        previous := '';
    END IF;
    assigned := nextval('public.trial_registry_trial_id_seq');
    recorded := (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::bigint;
    payload :=
        '{'
        || '"cost_model_version":'
        || public.trial_registry_json_string(cost_model_version)
        || ',"data_snapshot_hash":'
        || public.trial_registry_json_string(data_snapshot_hash)
        || ',"experiment_id":' || public.trial_registry_json_string(experiment_id)
        || ',"git_commit":' || public.trial_registry_json_string(git_commit)
        || ',"kind":' || public.trial_registry_json_string(kind)
        || ',"model_name_version":'
        || public.trial_registry_json_string(model_name_version)
        || ',"params_hash":' || public.trial_registry_json_string(params_hash)
        || ',"prev_row_hash":' || public.trial_registry_json_string(previous)
        || ',"prompt_hash":' || public.trial_registry_json_string(prompt_hash)
        || ',"recorded_at":' || recorded::text
        || ',"role":' || public.trial_registry_json_string(role)
        || ',"seed":' || seed::text
        || ',"strategy_id":' || public.trial_registry_json_string(strategy_id)
        || ',"strategy_version":'
        || public.trial_registry_json_string(strategy_version)
        || ',"thresholds_version":'
        || public.trial_registry_json_string(thresholds_version)
        || ',"trial_id":' || assigned::text
        || ',"trial_key":' || public.trial_registry_json_string(trial_key)
        || ',"window_end":'
        || public.trial_registry_json_string(
            pg_catalog.to_char(window_end, 'YYYY-MM-DD')
        )
        || ',"window_start":'
        || public.trial_registry_json_string(
            pg_catalog.to_char(window_start, 'YYYY-MM-DD')
        )
        || '}';
    digest := public.trial_registry_hash('trial_registry', payload);
    INSERT INTO public.trial_registry (
        trial_id, recorded_at, experiment_id, trial_key, kind, role,
        strategy_id, strategy_version, git_commit, data_snapshot_hash,
        model_name_version, prompt_hash, cost_model_version, thresholds_version,
        seed, window_start, window_end, params_hash, prev_row_hash, row_hash
    ) OVERRIDING SYSTEM VALUE VALUES (
        assigned,
        timestamptz 'epoch' + (recorded * interval '1 microsecond'),
        experiment_id, trial_key, kind, role,
        strategy_id, strategy_version, git_commit, data_snapshot_hash,
        model_name_version, prompt_hash, cost_model_version, thresholds_version,
        seed, window_start, window_end, params_hash, previous, digest
    );
    RETURN json_build_object(
        'trial_id', assigned,
        'recorded_at', recorded,
        'experiment_id', experiment_id,
        'trial_key', trial_key,
        'kind', kind,
        'role', role,
        'strategy_id', strategy_id,
        'strategy_version', strategy_version,
        'git_commit', git_commit,
        'data_snapshot_hash', data_snapshot_hash,
        'model_name_version', model_name_version,
        'prompt_hash', prompt_hash,
        'cost_model_version', cost_model_version,
        'thresholds_version', thresholds_version,
        'seed', seed,
        'window_start', window_start,
        'window_end', window_end,
        'params_hash', params_hash,
        'prev_row_hash', previous,
        'row_hash', digest
    );
END;
$fn$;

REVOKE EXECUTE ON FUNCTION trial_registry_append(
    text, text, text, text, text, text, text, text, text, text, text, text,
    bigint, date, date, text
) FROM PUBLIC;

CREATE FUNCTION trial_registry_event_append(
    trial_id bigint,
    event text,
    mlflow_run_id text,
    detail text
)
RETURNS json
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET datestyle = 'ISO, YMD'
SET TimeZone = 'UTC'
SET extra_float_digits = 3
AS $fn$
#variable_conflict use_variable
DECLARE
    assigned bigint;
    recorded bigint;
    previous text;
    payload text;
    digest text;
BEGIN
    PERFORM pg_advisory_xact_lock(814271002);
    SELECT row_hash INTO previous
    FROM public.trial_registry_event
    ORDER BY event_id DESC
    LIMIT 1;
    IF NOT FOUND THEN
        previous := '';
    END IF;
    assigned := nextval('public.trial_registry_event_event_id_seq');
    recorded := (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::bigint;
    payload :=
        '{'
        || '"detail":' || public.trial_registry_json_string(detail)
        || ',"event":' || public.trial_registry_json_string(event)
        || ',"event_id":' || assigned::text
        || ',"mlflow_run_id":' || public.trial_registry_json_string(mlflow_run_id)
        || ',"prev_row_hash":' || public.trial_registry_json_string(previous)
        || ',"recorded_at":' || recorded::text
        || ',"trial_id":' || trial_id::text
        || '}';
    digest := public.trial_registry_hash('trial_registry_event', payload);
    INSERT INTO public.trial_registry_event (
        event_id, trial_id, recorded_at, event, mlflow_run_id, detail,
        prev_row_hash, row_hash
    ) OVERRIDING SYSTEM VALUE VALUES (
        assigned, trial_id,
        timestamptz 'epoch' + (recorded * interval '1 microsecond'),
        event, mlflow_run_id, detail, previous, digest
    );
    RETURN json_build_object(
        'event_id', assigned,
        'trial_id', trial_id,
        'recorded_at', recorded,
        'event', event,
        'mlflow_run_id', mlflow_run_id,
        'detail', detail,
        'prev_row_hash', previous,
        'row_hash', digest
    );
END;
$fn$;

REVOKE EXECUTE ON FUNCTION trial_registry_event_append(bigint, text, text, text)
    FROM PUBLIC;

ALTER TABLE trial_registry OWNER TO trader_owner;
ALTER TABLE trial_registry_event OWNER TO trader_owner;
ALTER SEQUENCE trial_registry_trial_id_seq OWNER TO trader_owner;
ALTER SEQUENCE trial_registry_event_event_id_seq OWNER TO trader_owner;
ALTER FUNCTION trial_registry_reject_write() OWNER TO trader_owner;
ALTER FUNCTION trial_registry_json_string(text) OWNER TO trader_owner;
ALTER FUNCTION trial_registry_hash(text, text) OWNER TO trader_owner;
ALTER FUNCTION trial_registry_append(
    text, text, text, text, text, text, text, text, text, text, text, text,
    bigint, date, date, text
) OWNER TO trader_owner;
ALTER FUNCTION trial_registry_event_append(bigint, text, text, text)
    OWNER TO trader_owner;

REVOKE ALL ON TABLE trial_registry FROM PUBLIC;
REVOKE ALL ON TABLE trial_registry_event FROM PUBLIC;
REVOKE ALL ON TABLE trial_registry FROM trader_app;
REVOKE ALL ON TABLE trial_registry_event FROM trader_app;
GRANT SELECT ON TABLE trial_registry TO trader_app;
GRANT SELECT ON TABLE trial_registry_event TO trader_app;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE trial_registry FROM trader_app;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE
    ON TABLE trial_registry_event FROM trader_app;
REVOKE ALL ON SEQUENCE trial_registry_trial_id_seq FROM PUBLIC, trader_app;
REVOKE ALL ON SEQUENCE trial_registry_event_event_id_seq FROM PUBLIC, trader_app;

GRANT EXECUTE ON FUNCTION trial_registry_append(
    text, text, text, text, text, text, text, text, text, text, text, text,
    bigint, date, date, text
) TO trader_app;
GRANT EXECUTE ON FUNCTION trial_registry_event_append(bigint, text, text, text)
    TO trader_app;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
