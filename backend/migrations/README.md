# Versioned hardening schema

Application import and startup perform no DDL. Set `DATABASE_URL` explicitly in the shell, back up existing history, then run `uv run alembic upgrade head` from `backend/`. `/health/ready` requires the expected revision and model columns.

Revision `20261204_01` installs a fresh schema or expands a clean legacy schema. It preserves rows, installs constraints, binds unambiguous historical aliases, and claims legacy pending attempts as uncertain. It never places calls. MySQL provider identifiers use binary collation for exact matching. DDL can commit partially in MySQL; the revision checks existing objects so upgrade is resumable.

Before upgrading legacy data, generate a read-only manifest:

```
uv run python tools/audit_history.py --output history-manifest.json
```

Duplicate call ownership, orphan attempts, dangling current-attempt links, and invalid coordinates/counts block migration before business DDL. Repair requires reviewed evidence and preserved original values; the tool never guesses owners, manufactures missing attempts, or erases history. The earlier unversioned `scripts/migrate_db_integrity.py` is superseded by Alembic.

Rollback a running deployment to a compatible application and agent bundle after pausing new side effects and reconciling uncertain attempts. Never drop accepted history to downgrade. An empty disposable schema supports the explicit test-only `alembic -x allow_empty_downgrade=1 downgrade base`; populated schemas refuse it.

Tests cover SQLite fresh/legacy/blocked/rollback paths and real MySQL fresh/legacy, constraints, case-sensitive ownership, callback and dispatch concurrency, GPS precedence, and process ownership. Run `uv run python tools/verify_mysql.py` to create and remove uniquely named disposable test schemas using the local server. This command never modifies the operational schema. CI supplies a separate `SAVIOR_TEST_MYSQL_URL` and fails closed when the required MySQL lane is absent.
