# Schema migrations (expand/contract)

Zero-downtime deploys run both bot colors at the same time. A schema change is
therefore split into two phases in one file `db/migrations/NNNN_name.sql`:

```sql
-- @expand
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS foo TEXT NOT NULL DEFAULT '';
-- @contract
ALTER TABLE subscriptions DROP COLUMN IF EXISTS old_foo;
```

- `@expand`: additive SQL only (ADD COLUMN with a DEFAULT, CREATE TABLE/INDEX,
  backfill UPDATE). It runs in `scripts/vps-deploy.sh` on the idle color before
  the nginx cutover, while the old color still serves traffic.
- `@contract`: destructive SQL (DROP, TRUNCATE, DELETE, RENAME, TYPE change,
  SET NOT NULL). It runs inside `scripts/bot-maintenance.sh`, with the bot
  stopped, after the cutover.

`scripts/expand-contract.py --guard` refuses destructive SQL in `@expand`; the
deploy runs the guard first and fails before it touches traffic. Applied
migrations are recorded in the `schema_migrations` table.

CLI:

```bash
python3 scripts/expand-contract.py --guard
python3 scripts/expand-contract.py --phase expand            # in deploy, on idle
python3 scripts/expand-contract.py --check-needed contract   # exit 0 = pending
bash scripts/bot-maintenance.sh -- bash scripts/run-contract-migrations.sh
```
