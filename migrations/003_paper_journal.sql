-- Append-only paper order journal and halt commands (Postgres).
-- trader_owner owns the tables and is the migration role.
-- trader_app is not the owner: SELECT and EXECUTE on the append functions only.
-- Direct INSERT is revoked. event_id / command_id and recorded_at are assigned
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

CREATE TABLE paper_order_event (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    event_type text NOT NULL CHECK (
        event_type <> ''
        AND event_type IN (
            'ORDER_INTENT', 'ORDER_ACK', 'FILL', 'REJECT', 'CANCEL'
        )
    ),
    client_order_id text NOT NULL CHECK (client_order_id <> ''),
    symbol text NOT NULL CHECK (symbol <> ''),
    side text NOT NULL CHECK (side <> '' AND side IN ('BUY', 'SELL')),
    quantity_micros bigint NOT NULL CHECK (quantity_micros > 0),
    filled_quantity_micros bigint NOT NULL CHECK (filled_quantity_micros >= 0),
    price_micros bigint NULL CHECK (price_micros IS NULL OR price_micros > 0),
    broker_order_id text NULL,
    mlflow_run_id text NOT NULL CHECK (mlflow_run_id <> ''),
    strategy_id text NOT NULL CHECK (strategy_id <> ''),
    signal_id text NOT NULL CHECK (signal_id <> ''),
    asof_ts_us bigint NOT NULL CHECK (asof_ts_us > 0),
    reason text NULL
);

CREATE UNIQUE INDEX paper_order_event_intent_client_order_id_uidx
    ON paper_order_event (client_order_id)
    WHERE event_type = 'ORDER_INTENT';

CREATE TABLE paper_halt_command (
    command_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    action text NOT NULL CHECK (
        action <> ''
        AND action IN ('HALT', 'RESUME')
    ),
    reason text NOT NULL CHECK (reason <> ''),
    source text NOT NULL CHECK (source <> '')
);

CREATE OR REPLACE FUNCTION paper_journal_reject_write()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'paper_journal % is rejected', TG_OP;
END;
$$;

REVOKE EXECUTE ON FUNCTION paper_journal_reject_write() FROM PUBLIC;

CREATE TRIGGER paper_order_event_reject_row_write
BEFORE UPDATE OR DELETE ON paper_order_event
FOR EACH ROW
EXECUTE FUNCTION paper_journal_reject_write();

CREATE TRIGGER paper_order_event_reject_truncate
BEFORE TRUNCATE ON paper_order_event
FOR EACH STATEMENT
EXECUTE FUNCTION paper_journal_reject_write();

CREATE TRIGGER paper_halt_command_reject_row_write
BEFORE UPDATE OR DELETE ON paper_halt_command
FOR EACH ROW
EXECUTE FUNCTION paper_journal_reject_write();

CREATE TRIGGER paper_halt_command_reject_truncate
BEFORE TRUNCATE ON paper_halt_command
FOR EACH STATEMENT
EXECUTE FUNCTION paper_journal_reject_write();

CREATE FUNCTION paper_order_event_append(
    event_type text,
    client_order_id text,
    symbol text,
    side text,
    quantity_micros bigint,
    filled_quantity_micros bigint,
    price_micros bigint,
    broker_order_id text,
    mlflow_run_id text,
    strategy_id text,
    signal_id text,
    asof_ts_us bigint,
    reason text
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
    intent_row public.paper_order_event%ROWTYPE;
    last_row public.paper_order_event%ROWTYPE;
    previous_filled bigint;
    last_found boolean;
BEGIN
    PERFORM pg_advisory_xact_lock(814271201);

    SELECT e.*
    INTO last_row
    FROM public.paper_order_event AS e
    WHERE e.client_order_id = paper_order_event_append.client_order_id
    ORDER BY e.event_id DESC
    LIMIT 1;
    last_found := FOUND;

    IF last_found
        AND last_row.event_type = paper_order_event_append.event_type
        AND last_row.symbol = paper_order_event_append.symbol
        AND last_row.side = paper_order_event_append.side
        AND last_row.quantity_micros = paper_order_event_append.quantity_micros
        AND last_row.filled_quantity_micros
            = paper_order_event_append.filled_quantity_micros
        AND last_row.price_micros
            IS NOT DISTINCT FROM paper_order_event_append.price_micros
        AND last_row.broker_order_id
            IS NOT DISTINCT FROM paper_order_event_append.broker_order_id
        AND last_row.mlflow_run_id = paper_order_event_append.mlflow_run_id
        AND last_row.strategy_id = paper_order_event_append.strategy_id
        AND last_row.signal_id = paper_order_event_append.signal_id
        AND last_row.asof_ts_us = paper_order_event_append.asof_ts_us
        AND last_row.reason IS NOT DISTINCT FROM paper_order_event_append.reason
    THEN
        RETURN json_build_object(
            'event_id', last_row.event_id,
            'event_type', last_row.event_type,
            'client_order_id', last_row.client_order_id,
            'symbol', last_row.symbol,
            'side', last_row.side,
            'quantity_micros', last_row.quantity_micros,
            'filled_quantity_micros', last_row.filled_quantity_micros,
            'price_micros', last_row.price_micros,
            'broker_order_id', last_row.broker_order_id,
            'mlflow_run_id', last_row.mlflow_run_id,
            'strategy_id', last_row.strategy_id,
            'signal_id', last_row.signal_id,
            'asof_ts_us', last_row.asof_ts_us,
            'reason', last_row.reason
        );
    END IF;

    IF paper_order_event_append.event_type = 'ORDER_INTENT' THEN
        IF EXISTS (
            SELECT 1
            FROM public.paper_order_event AS e
            WHERE e.client_order_id = paper_order_event_append.client_order_id
              AND e.event_type = 'ORDER_INTENT'
        ) THEN
            RAISE EXCEPTION 'duplicate ORDER_INTENT for client_order_id'
                USING ERRCODE = '23505';
        END IF;
    ELSE
        SELECT e.*
        INTO intent_row
        FROM public.paper_order_event AS e
        WHERE e.client_order_id = paper_order_event_append.client_order_id
          AND e.event_type = 'ORDER_INTENT';
        IF NOT FOUND THEN
            RAISE EXCEPTION
                'paper journal event has no matching ORDER_INTENT'
                USING ERRCODE = 'P0001';
        END IF;
        IF intent_row.symbol <> paper_order_event_append.symbol THEN
            RAISE EXCEPTION 'paper journal symbol does not match ORDER_INTENT'
                USING ERRCODE = '23514';
        END IF;
        IF intent_row.side <> paper_order_event_append.side THEN
            RAISE EXCEPTION 'paper journal side does not match ORDER_INTENT'
                USING ERRCODE = '23514';
        END IF;
        IF intent_row.quantity_micros <> paper_order_event_append.quantity_micros THEN
            RAISE EXCEPTION 'paper journal quantity does not match ORDER_INTENT'
                USING ERRCODE = '23514';
        END IF;
        IF last_found AND (
            last_row.event_type IN ('REJECT', 'CANCEL')
            OR (
                last_row.event_type = 'FILL'
                AND last_row.filled_quantity_micros = intent_row.quantity_micros
            )
        ) THEN
            RAISE EXCEPTION 'paper journal event follows a terminal order state'
                USING ERRCODE = '55000';
        END IF;
        IF paper_order_event_append.event_type = 'FILL' THEN
            SELECT COALESCE(MAX(e.filled_quantity_micros), 0)
            INTO previous_filled
            FROM public.paper_order_event AS e
            WHERE e.client_order_id = paper_order_event_append.client_order_id
              AND e.event_type = 'FILL';
            IF paper_order_event_append.filled_quantity_micros <= previous_filled THEN
                RAISE EXCEPTION
                    'FILL filled_quantity_micros must increase'
                    USING ERRCODE = '22023';
            END IF;
            IF paper_order_event_append.filled_quantity_micros
                > intent_row.quantity_micros
            THEN
                RAISE EXCEPTION
                    'FILL filled_quantity_micros exceeds ORDER_INTENT quantity'
                    USING ERRCODE = '22023';
            END IF;
        END IF;
    END IF;

    assigned := nextval('public.paper_order_event_event_id_seq');
    INSERT INTO public.paper_order_event (
        event_id, recorded_at, event_type, client_order_id, symbol, side,
        quantity_micros, filled_quantity_micros, price_micros, broker_order_id,
        mlflow_run_id, strategy_id, signal_id, asof_ts_us, reason
    ) OVERRIDING SYSTEM VALUE VALUES (
        assigned,
        clock_timestamp(),
        event_type, client_order_id, symbol, side,
        quantity_micros, filled_quantity_micros, price_micros, broker_order_id,
        mlflow_run_id, strategy_id, signal_id, asof_ts_us, reason
    );
    RETURN json_build_object(
        'event_id', assigned,
        'event_type', event_type,
        'client_order_id', client_order_id,
        'symbol', symbol,
        'side', side,
        'quantity_micros', quantity_micros,
        'filled_quantity_micros', filled_quantity_micros,
        'price_micros', price_micros,
        'broker_order_id', broker_order_id,
        'mlflow_run_id', mlflow_run_id,
        'strategy_id', strategy_id,
        'signal_id', signal_id,
        'asof_ts_us', asof_ts_us,
        'reason', reason
    );
END;
$fn$;

REVOKE EXECUTE ON FUNCTION paper_order_event_append(
    text, text, text, text, bigint, bigint, bigint, text, text, text, text,
    bigint, text
) FROM PUBLIC;

CREATE FUNCTION paper_halt_command_append(
    action text,
    reason text,
    source text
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
    PERFORM pg_advisory_xact_lock(814271202);
    assigned := nextval('public.paper_halt_command_command_id_seq');
    INSERT INTO public.paper_halt_command (
        command_id, recorded_at, action, reason, source
    ) OVERRIDING SYSTEM VALUE VALUES (
        assigned,
        clock_timestamp(),
        action, reason, source
    );
    RETURN json_build_object(
        'command_id', assigned,
        'action', action,
        'reason', reason,
        'source', source
    );
END;
$fn$;

REVOKE EXECUTE ON FUNCTION paper_halt_command_append(text, text, text)
    FROM PUBLIC;

ALTER TABLE paper_order_event OWNER TO trader_owner;
ALTER TABLE paper_halt_command OWNER TO trader_owner;
ALTER SEQUENCE paper_order_event_event_id_seq OWNER TO trader_owner;
ALTER SEQUENCE paper_halt_command_command_id_seq OWNER TO trader_owner;
ALTER FUNCTION paper_journal_reject_write() OWNER TO trader_owner;
ALTER FUNCTION paper_order_event_append(
    text, text, text, text, bigint, bigint, bigint, text, text, text, text,
    bigint, text
) OWNER TO trader_owner;
ALTER FUNCTION paper_halt_command_append(text, text, text) OWNER TO trader_owner;

REVOKE ALL ON TABLE paper_order_event FROM PUBLIC;
REVOKE ALL ON TABLE paper_halt_command FROM PUBLIC;
REVOKE ALL ON TABLE paper_order_event FROM trader_app;
REVOKE ALL ON TABLE paper_halt_command FROM trader_app;
GRANT SELECT ON TABLE paper_order_event TO trader_app;
GRANT SELECT ON TABLE paper_halt_command TO trader_app;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE paper_order_event FROM trader_app;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE paper_halt_command FROM trader_app;
REVOKE ALL ON SEQUENCE paper_order_event_event_id_seq FROM PUBLIC, trader_app;
REVOKE ALL ON SEQUENCE paper_halt_command_command_id_seq FROM PUBLIC, trader_app;

GRANT EXECUTE ON FUNCTION paper_order_event_append(
    text, text, text, text, bigint, bigint, bigint, text, text, text, text,
    bigint, text
) TO trader_app;
GRANT EXECUTE ON FUNCTION paper_halt_command_append(text, text, text)
    TO trader_app;
