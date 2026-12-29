-- Append-only paper risk state (Postgres).
-- trader_owner owns the tables and is the migration role.
-- trader_app is not the owner: SELECT and EXECUTE on the append functions only.
-- Direct INSERT is revoked. event_id / order_id and recorded_at are assigned
-- inside the functions.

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

CREATE TABLE risk_halt_event (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    action text NOT NULL CHECK (
        action <> ''
        AND action IN ('HALT_TRIGGERED', 'HALT_RESET')
    ),
    reason text NOT NULL CHECK (reason <> ''),
    ts_us bigint NULL,
    equity_micros bigint NULL,
    peak_equity_micros bigint NULL
);

CREATE TABLE risk_approved_order (
    order_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    client_order_id text NOT NULL CHECK (client_order_id <> ''),
    approved_quantity_micros bigint NOT NULL CHECK (approved_quantity_micros >= 0),
    approved_notional_micros bigint NOT NULL CHECK (approved_notional_micros >= 0),
    asof_ts_us bigint NOT NULL CHECK (asof_ts_us > 0),
    CONSTRAINT risk_approved_order_client_order_id_unique UNIQUE (client_order_id)
);

CREATE OR REPLACE FUNCTION risk_state_reject_write()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'risk_state % is rejected', TG_OP;
END;
$$;

REVOKE EXECUTE ON FUNCTION risk_state_reject_write() FROM PUBLIC;

CREATE TRIGGER risk_halt_event_reject_row_write
BEFORE UPDATE OR DELETE ON risk_halt_event
FOR EACH ROW
EXECUTE FUNCTION risk_state_reject_write();

CREATE TRIGGER risk_halt_event_reject_truncate
BEFORE TRUNCATE ON risk_halt_event
FOR EACH STATEMENT
EXECUTE FUNCTION risk_state_reject_write();

CREATE TRIGGER risk_approved_order_reject_row_write
BEFORE UPDATE OR DELETE ON risk_approved_order
FOR EACH ROW
EXECUTE FUNCTION risk_state_reject_write();

CREATE TRIGGER risk_approved_order_reject_truncate
BEFORE TRUNCATE ON risk_approved_order
FOR EACH STATEMENT
EXECUTE FUNCTION risk_state_reject_write();

CREATE FUNCTION risk_halt_event_append(
    action text,
    reason text,
    ts_us bigint,
    equity_micros bigint,
    peak_equity_micros bigint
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
    PERFORM pg_advisory_xact_lock(814271101);
    assigned := nextval('public.risk_halt_event_event_id_seq');
    INSERT INTO public.risk_halt_event (
        event_id, recorded_at, action, reason, ts_us,
        equity_micros, peak_equity_micros
    ) OVERRIDING SYSTEM VALUE VALUES (
        assigned,
        clock_timestamp(),
        action, reason, ts_us, equity_micros, peak_equity_micros
    );
    RETURN json_build_object(
        'event_id', assigned,
        'action', action,
        'reason', reason,
        'ts_us', ts_us,
        'equity_micros', equity_micros,
        'peak_equity_micros', peak_equity_micros
    );
END;
$fn$;

REVOKE EXECUTE ON FUNCTION risk_halt_event_append(
    text, text, bigint, bigint, bigint
) FROM PUBLIC;

CREATE FUNCTION risk_approved_order_append(
    client_order_id text,
    approved_quantity_micros bigint,
    approved_notional_micros bigint,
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
    PERFORM pg_advisory_xact_lock(814271102);
    assigned := nextval('public.risk_approved_order_order_id_seq');
    INSERT INTO public.risk_approved_order (
        order_id, recorded_at, client_order_id,
        approved_quantity_micros, approved_notional_micros, asof_ts_us
    ) OVERRIDING SYSTEM VALUE VALUES (
        assigned,
        clock_timestamp(),
        client_order_id,
        approved_quantity_micros,
        approved_notional_micros,
        asof_ts_us
    );
    RETURN json_build_object(
        'order_id', assigned,
        'client_order_id', client_order_id,
        'approved_quantity_micros', approved_quantity_micros,
        'approved_notional_micros', approved_notional_micros,
        'asof_ts_us', asof_ts_us
    );
END;
$fn$;

REVOKE EXECUTE ON FUNCTION risk_approved_order_append(
    text, bigint, bigint, bigint
) FROM PUBLIC;

ALTER TABLE risk_halt_event OWNER TO trader_owner;
ALTER TABLE risk_approved_order OWNER TO trader_owner;
ALTER SEQUENCE risk_halt_event_event_id_seq OWNER TO trader_owner;
ALTER SEQUENCE risk_approved_order_order_id_seq OWNER TO trader_owner;
ALTER FUNCTION risk_state_reject_write() OWNER TO trader_owner;
ALTER FUNCTION risk_halt_event_append(
    text, text, bigint, bigint, bigint
) OWNER TO trader_owner;
ALTER FUNCTION risk_approved_order_append(
    text, bigint, bigint, bigint
) OWNER TO trader_owner;

REVOKE ALL ON TABLE risk_halt_event FROM PUBLIC;
REVOKE ALL ON TABLE risk_approved_order FROM PUBLIC;
REVOKE ALL ON TABLE risk_halt_event FROM trader_app;
REVOKE ALL ON TABLE risk_approved_order FROM trader_app;
GRANT SELECT ON TABLE risk_halt_event TO trader_app;
GRANT SELECT ON TABLE risk_approved_order TO trader_app;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE risk_halt_event FROM trader_app;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE risk_approved_order FROM trader_app;
REVOKE ALL ON SEQUENCE risk_halt_event_event_id_seq FROM PUBLIC, trader_app;
REVOKE ALL ON SEQUENCE risk_approved_order_order_id_seq FROM PUBLIC, trader_app;

GRANT EXECUTE ON FUNCTION risk_halt_event_append(
    text, text, bigint, bigint, bigint
) TO trader_app;
GRANT EXECUTE ON FUNCTION risk_approved_order_append(
    text, bigint, bigint, bigint
) TO trader_app;
