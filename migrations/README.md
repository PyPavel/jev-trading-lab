# Trial registry

`trader_owner` owns the tables and the append functions. `trader_app` can
`SELECT` and `EXECUTE` those functions. It cannot `INSERT`.

`trial_registry_append` and `trial_registry_event_append` are `SECURITY DEFINER`
functions owned by `trader_owner`. Each call takes an advisory lock, reads the
chain tail, assigns `trial_id` or `event_id` with `nextval`, reads
`clock_timestamp()`, and computes `row_hash`. The caller does not choose the id
or the timestamp.

The row triggers reject `UPDATE`, `DELETE`, and `TRUNCATE` while they are
enabled, including for the table owner. They do not stop the owner or a
superuser from running `ALTER TABLE ... DISABLE TRIGGER` and then changing a
row. The hash chain is what detects that. `verify_trial_chain` and
`verify_event_chain` recompute `canonical_hash` from the stored fields and fail
if a field was changed.
