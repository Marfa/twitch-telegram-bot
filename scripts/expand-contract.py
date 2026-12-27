#!/usr/bin/env python3
"""Expand/contract schema migrations for blue/green zero-downtime deploys.

A migration file is db/migrations/NNNN_name.sql and splits into two phases with
marker lines (SQL before the first marker is @expand):

    -- @expand
    ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS foo TEXT NOT NULL DEFAULT '';
    -- @contract
    ALTER TABLE subscriptions DROP COLUMN IF EXISTS old_foo;

@expand must be additive: both colors run at the same time during a deploy, so
old code keeps working against the new schema. @contract may destroy or rewrite
data; it runs only inside scripts/bot-maintenance.sh (bot stopped, env
BOT_MAINTENANCE_WINDOW=1).

Usage:
  scripts/expand-contract.py --guard                  # static check, no DB
  scripts/expand-contract.py --phase expand           # apply pending expand SQL
  scripts/expand-contract.py --phase contract         # apply pending contract SQL
  scripts/expand-contract.py --check-needed expand    # exit 0 if pending, 1 if none

MIGRATIONS_DIR overrides db/migrations (tests).
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "db" / "migrations"

_PHASE_MARKER_RE = re.compile(r"^\s*--\s*@(expand|contract)\s*$")
_DESTRUCTIVE_RES = (
    re.compile(
        r"\bDROP\s+(TABLE|INDEX|VIEW|COLUMN|TYPE|CONSTRAINT|SCHEMA|TRIGGER|FUNCTION|SEQUENCE)\b",
        re.I,
    ),
    re.compile(r"\bTRUNCATE\b", re.I),
    re.compile(r"\bDELETE\s+FROM\b", re.I),
    re.compile(r"\bRENAME\s+(TO|COLUMN)\b", re.I),
    re.compile(r"\bALTER\s+COLUMN\s+\S+\s+(TYPE\b|SET\s+NOT\s+NULL\b)", re.I),
)
_ADD_COLUMN_RE = re.compile(r"\bADD\s+COLUMN\b", re.I)


def migrations_dir() -> Path:
    override = (os.getenv("MIGRATIONS_DIR") or "").strip()
    return Path(override) if override else DEFAULT_MIGRATIONS_DIR


def strip_sql(sql: str) -> str:
    """Remove comments and string literals so keyword checks see only SQL."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and sql.startswith("--", i):
            end = sql.find("\n", i)
            i = n if end < 0 else end
            continue
        if ch == "/" and sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = n if end < 0 else end + 2
            out.append(" ")
            continue
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'" and sql.startswith("''", i):
                    i += 2
                    continue
                if sql[i] == "'":
                    i += 1
                    break
                i += 1
            out.append("''")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def split_statements(sql: str) -> list[str]:
    """Split comment-free SQL on semicolons outside string literals."""
    statements: list[str] = []
    buf: list[str] = []
    in_str = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if in_str:
            buf.append(ch)
            if ch == "'":
                if sql.startswith("''", i):
                    buf.append("'")
                    i += 2
                    continue
                in_str = False
            i += 1
            continue
        if ch == "'":
            in_str = True
            buf.append(ch)
        elif ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def parse_migration(text: str) -> dict[str, list[str]]:
    """Return {'expand': [...], 'contract': [...]} statements of one file."""
    phases: dict[str, list[str]] = {"expand": [], "contract": []}
    phase = "expand"
    buf: list[str] = []

    def flush() -> None:
        sql = strip_sql("\n".join(buf))
        phases[phase].extend(split_statements(sql))
        buf.clear()

    for line in text.splitlines():
        m = _PHASE_MARKER_RE.match(line)
        if m:
            flush()
            phase = m.group(1)
            continue
        buf.append(line)
    flush()
    return phases


def is_unsafe_for_expand(statement: str) -> bool:
    """True when a statement breaks old code or destroys data during dual-run."""
    sql = strip_sql(statement)
    if any(rx.search(sql) for rx in _DESTRUCTIVE_RES):
        return True
    # A NOT NULL column without DEFAULT rejects inserts from the old code.
    if _ADD_COLUMN_RE.search(sql):
        upper = sql.upper()
        if "NOT NULL" in upper and "DEFAULT" not in upper:
            return True
    return False


def load_migrations(directory: Path) -> list[tuple[str, dict[str, list[str]]]]:
    files = sorted(p for p in directory.glob("*.sql") if p.is_file())
    return [(p.stem, parse_migration(p.read_text(encoding="utf-8"))) for p in files]


def guard(directory: Path) -> list[str]:
    """List of errors: destructive SQL found in an @expand phase."""
    errors: list[str] = []
    for name, phases in load_migrations(directory):
        for stmt in phases["expand"]:
            if is_unsafe_for_expand(stmt):
                errors.append(f"{name}: @expand has unsafe SQL: {' '.join(stmt.split())[:120]}")
    return errors


def _dsn() -> str:
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        raise SystemExit("ERROR: DATABASE_URL is unset")
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    return url


def _pending(cur, migrations) -> list[tuple[str, str, list[str]]]:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            name TEXT NOT NULL,
            phase TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (name, phase)
        )
        """
    )
    cur.execute("SELECT name, phase FROM schema_migrations")
    applied = {(row[0], row[1]) for row in cur.fetchall()}
    pending: list[tuple[str, str, list[str]]] = []
    for name, phases in migrations:
        for phase in ("expand", "contract"):
            stmts = phases[phase]
            if not stmts or (name, phase) in applied:
                continue
            pending.append((name, phase, stmts))
    return pending


def run_phase(directory: Path, phase: str) -> int:
    if phase == "contract" and os.getenv("BOT_MAINTENANCE_WINDOW") != "1":
        print(
            "ERROR: contract migrations destroy data; run them through "
            "scripts/bot-maintenance.sh (BOT_MAINTENANCE_WINDOW=1)",
            file=sys.stderr,
        )
        return 1
    errors = guard(directory)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1
    migrations = load_migrations(directory)
    import psycopg  # noqa: PLC0415

    with psycopg.connect(_dsn(), connect_timeout=30) as conn:
        with conn.cursor() as cur:
            pending = _pending(cur, migrations)
            todo = [p for p in pending if p[1] == phase]
            if phase == "contract":
                # Never contract what expand has not applied yet.
                for name, _phase, _stmts in todo:
                    cur.execute(
                        "SELECT 1 FROM schema_migrations WHERE name = %s AND phase = 'expand'",
                        (name,),
                    )
                    if cur.fetchone() is None:
                        print(
                            f"ERROR: {name}: contract before expand; deploy the expand phase first",
                            file=sys.stderr,
                        )
                        return 1
            if not todo:
                print(f"expand-contract: no pending {phase} migrations")
                return 0
            for name, _phase, stmts in todo:
                with conn.transaction():
                    for stmt in stmts:
                        cur.execute(stmt)
                    cur.execute(
                        "INSERT INTO schema_migrations (name, phase) VALUES (%s, %s)",
                        (name, phase),
                    )
                print(f"expand-contract: applied {phase} {name}")
            conn.commit()
    return 0


def check_needed(directory: Path, phase: str) -> int:
    """Exit 0 when at least one migration of the phase is pending, else 1."""
    import psycopg  # noqa: PLC0415

    migrations = load_migrations(directory)
    with psycopg.connect(_dsn(), connect_timeout=30) as conn:
        with conn.cursor() as cur:
            pending = _pending(cur, migrations)
            conn.commit()
    todo = [p for p in pending if p[1] == phase]
    if todo:
        print(f"expand-contract: {len(todo)} pending {phase} migration(s)")
        return 0
    return 1


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    directory = migrations_dir()
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd = args[0]
    if cmd == "--guard":
        if not directory.is_dir():
            print(f"expand-contract: {directory} does not exist; nothing to guard")
            return 0
        errors = guard(directory)
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        if errors:
            print(
                "ERROR: move destructive SQL under a '-- @contract' marker in the migration file",
                file=sys.stderr,
            )
            return 1
        print("expand-contract: guard ok")
        return 0
    if cmd == "--phase":
        if len(args) != 2 or args[1] not in ("expand", "contract"):
            print("ERROR: --phase needs expand|contract", file=sys.stderr)
            return 2
        return run_phase(directory, args[1])
    if cmd == "--check-needed":
        if len(args) != 2 or args[1] not in ("expand", "contract"):
            print("ERROR: --check-needed needs expand|contract", file=sys.stderr)
            return 2
        return check_needed(directory, args[1])
    print(f"ERROR: unknown argument: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
