-- Append-only paper peak / day-start equity snapshots (Postgres).
-- trader_owner owns the table and is the migration role.
-- trader_app is not the owner: SELECT and EXECUTE on the append function only.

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

CREATE TABLE paper_equity_state (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    peak_equity_micros bigint NOT NULL CHECK (peak_equity_micros >= 0),
    day_start_equity_micros bigint NOT NULL CHECK (day_start_equity_micros >= 0),
    session_date text NOT NULL CHECK (session_date <> ''),
    asof_ts_us bigint NOT NULL CHECK (asof_ts_us > 0)
);

CREATE OR REPLACE FUNCTION paper_equity_reject_write()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'paper_equity % is rejected', TG_OP;
END;
$$;

REVOKE EXECUTE ON FUNCTION paper_equity_reject_write() FROM PUBLIC;

CREATE TRIGGER paper_equity_state_reject_row_write
BEFORE UPDATE OR DELETE ON paper_equity_state
FOR EACH ROW
EXECUTE FUNCTION paper_equity_reject_write();

CREATE TRIGGER paper_equity_state_reject_truncate
BEFORE TRUNCATE ON paper_equity_state
FOR EACH STATEMENT
EXECUTE FUNCTION paper_equity_reject_write();

CREATE FUNCTION paper_equity_state_append(
    peak_equity_micros bigint,
    day_start_equity_micros bigint,
    session_date text,
    asof_ts_us bigint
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
BEGIN
    PERFORM pg_advisory_xact_lock(814271203);
    assigned := nextval('public.paper_equity_state_event_id_seq');
    INSERT INTO public.paper_equity_state (
        event_id, recorded_at, peak_equity_micros, day_start_equity_micros,
        session_date, asof_ts_us
    ) OVERRIDING SYSTEM VALUE VALUES (
        assigned,
        clock_timestamp(),
        peak_equity_micros, day_start_equity_micros, session_date, asof_ts_us
    );
    RETURN json_build_object(
        'event_id', assigned,
        'peak_equity_micros', peak_equity_micros,
        'day_start_equity_micros', day_start_equity_micros,
        'session_date', session_date,
        'asof_ts_us', asof_ts_us
    );
END;
$fn$;

REVOKE EXECUTE ON FUNCTION paper_equity_state_append(
    bigint, bigint, text, bigint
) FROM PUBLIC;

ALTER TABLE paper_equity_state OWNER TO trader_owner;
ALTER SEQUENCE paper_equity_state_event_id_seq OWNER TO trader_owner;
ALTER FUNCTION paper_equity_reject_write() OWNER TO trader_owner;
ALTER FUNCTION paper_equity_state_append(
    bigint, bigint, text, bigint
) OWNER TO trader_owner;

REVOKE ALL ON TABLE paper_equity_state FROM PUBLIC;
REVOKE ALL ON TABLE paper_equity_state FROM trader_app;
GRANT SELECT ON TABLE paper_equity_state TO trader_app;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE paper_equity_state FROM trader_app;
REVOKE ALL ON SEQUENCE paper_equity_state_event_id_seq FROM PUBLIC, trader_app;

GRANT EXECUTE ON FUNCTION paper_equity_state_append(
    bigint, bigint, text, bigint
) TO trader_app;
