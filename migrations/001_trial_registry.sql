-- Append-only trial registry (Postgres).
-- trader_owner owns the tables and is the migration role.
-- trader_app is not the owner: INSERT and SELECT only.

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
    experiment_id text NOT NULL,
    trial_key text NOT NULL,
    kind text NOT NULL CHECK (
        kind IN ('backtest', 'fold', 'llm_eval', 'paper_period', 'pm_forecast')
    ),
    role text NOT NULL CHECK (role IN ('candidate', 'baseline')),
    strategy_id text NOT NULL,
    strategy_version text NOT NULL,
    git_commit text NOT NULL,
    data_snapshot_hash text NOT NULL,
    model_name_version text NOT NULL,
    prompt_hash text NOT NULL,
    cost_model_version text NOT NULL,
    thresholds_version text NOT NULL,
    seed bigint NOT NULL,
    window_start date NOT NULL,
    window_end date NOT NULL,
    params_hash text NOT NULL,
    prev_row_hash text NOT NULL,
    row_hash text NOT NULL,
    CONSTRAINT trial_registry_window_order CHECK (window_end >= window_start),
    CONSTRAINT trial_registry_prev_hash_unique UNIQUE (prev_row_hash)
);

CREATE TABLE trial_registry_event (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trial_id bigint NOT NULL REFERENCES trial_registry (trial_id),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    event text NOT NULL CHECK (
        event IN ('mlflow_linked', 'finished', 'failed', 'discarded', 'invalidated')
    ),
    mlflow_run_id text NULL,
    detail text NOT NULL DEFAULT '',
    prev_row_hash text NOT NULL,
    row_hash text NOT NULL,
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

ALTER TABLE trial_registry OWNER TO trader_owner;
ALTER TABLE trial_registry_event OWNER TO trader_owner;
ALTER FUNCTION trial_registry_reject_write() OWNER TO trader_owner;

REVOKE ALL ON TABLE trial_registry FROM PUBLIC;
REVOKE ALL ON TABLE trial_registry_event FROM PUBLIC;
REVOKE ALL ON TABLE trial_registry FROM trader_app;
REVOKE ALL ON TABLE trial_registry_event FROM trader_app;
GRANT SELECT, INSERT ON TABLE trial_registry TO trader_app;
GRANT SELECT, INSERT ON TABLE trial_registry_event TO trader_app;
REVOKE UPDATE, DELETE, TRUNCATE ON TABLE trial_registry FROM trader_app;
REVOKE UPDATE, DELETE, TRUNCATE ON TABLE trial_registry_event FROM trader_app;
GRANT USAGE, SELECT ON SEQUENCE trial_registry_trial_id_seq TO trader_app;
GRANT USAGE, SELECT ON SEQUENCE trial_registry_event_event_id_seq TO trader_app;
