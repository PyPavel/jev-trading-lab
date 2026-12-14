# Trial registry

Compose creates the roles `trader_owner`, `trader_app`, and `mlflow`, and the
databases. This migration is the only place that grants. It creates
`trader_owner` and `trader_app` only when they are missing, so an existing
role is left alone. `mlflow` is not used here.

`trader_owner` owns the tables and the append functions. `trader_app` can
`SELECT` and `EXECUTE` those functions. It cannot `INSERT` or `CREATE` in
`public`. A role with no grants cannot execute the functions. `EXECUTE` is
revoked from `PUBLIC` immediately after each `CREATE FUNCTION`.

The append functions are `SECURITY DEFINER` with
`SET search_path = pg_catalog, pg_temp`. Tables, sequences, and helper
functions are schema-qualified as `public.*`.

`trial_registry_append` and `trial_registry_event_append` are `SECURITY DEFINER`
functions owned by `trader_owner`. Each call takes an advisory lock, reads the
chain tail, assigns `trial_id` or `event_id` with `nextval`, reads
`clock_timestamp()`, and computes `row_hash`. The caller does not choose the id
or the timestamp.

Writers must use READ COMMITTED; under REPEATABLE READ, a race fails closed with a `prev_hash_unique` violation.

The row triggers reject `UPDATE`, `DELETE`, and `TRUNCATE` while they are
enabled, including for the table owner. They do not stop the owner or a
superuser from running `ALTER TABLE ... DISABLE TRIGGER` and then changing a
row. The hash chain is what detects that. `verify_trial_chain` and
`verify_event_chain` recompute `canonical_hash` from the stored fields and fail
if a field was changed.
