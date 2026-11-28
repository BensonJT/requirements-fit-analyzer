"""PostgreSQL connection and migrations for the application tracker.

The tracker lives in Postgres (database `resume`, schemas `tracker` and `jobs`), never in
DuckDB: the pipeline holds the DuckDB lock for hours. Since 2026-11 the live database is on Neon:
`RESUME_DB_URL` (from the environment or <repo>/.env) is its connection string. Nothing secret
is stored in code.

    python -m backend.tracker.db migrate [--db NAME]

Which database `connect()` opens:
- no name given and $TRACKER_PGDATABASE unset -> $RESUME_DB_URL when set (the live database);
- otherwise (tests, `--db NAME`, or no URL) -> local: $PGUSER (default postgres) on $PGHOST
  (default localhost), credentials from libpq (`~/.pgpass` or PG* variables).
A name always means local, so tests and scratch databases can never reach the live one.
"""
import argparse
import os
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

DEFAULT_DB = "resume"
REPO = Path(__file__).resolve().parents[2]
PG_DIR = REPO / "db" / "pg"


def _load_env():
    """Read <repo>/.env without overriding real environment variables (a missing file is fine)."""
    try:
        from dotenv import load_dotenv
        load_dotenv(REPO / ".env", override=False)
    except Exception:  # noqa: BLE001 - never block a connection over .env loading
        pass


def live_url():
    """The live database's connection string ($RESUME_DB_URL), or None."""
    _load_env()
    return os.environ.get("RESUME_DB_URL") or None


def connect(dbname=None):
    """Open a connection in autocommit mode with dict rows (see the module docstring for which
    database). Autocommit means each `with conn.transaction():` block in store.py is a real
    transaction and plain reads never leave a session idle-in-transaction.
    """
    if dbname is None and not os.environ.get("TRACKER_PGDATABASE"):
        url = live_url()
        if url:
            return psycopg.connect(url, autocommit=True, row_factory=dict_row, connect_timeout=15)
    dbname = dbname or os.environ.get("TRACKER_PGDATABASE") or DEFAULT_DB
    return psycopg.connect(
        host=os.environ.get("PGHOST", "localhost"),
        user=os.environ.get("PGUSER", "postgres"),
        dbname=dbname,
        autocommit=True,
        row_factory=dict_row,
    )


def migrate(conn):
    """Apply every db/pg/*.sql in name order. Each file is idempotent. Returns the file names."""
    applied = []
    for path in sorted(PG_DIR.glob("*.sql")):
        with conn.transaction():
            conn.execute(path.read_text(encoding="utf-8"))
        applied.append(path.name)
    return applied


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m backend.tracker.db", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("migrate", help="apply every db/pg/*.sql in name order, one transaction per file (each is idempotent); "
                                        "stops at the first failing file, earlier files stay applied")
    m.add_argument("--db", default=None, help="local database name; default: the live database as its owner ($NEON_RESUME_URL), else $TRACKER_PGDATABASE or resume")
    args = ap.parse_args(argv)
    _load_env()
    owner = os.environ.get("NEON_RESUME_URL")  # structure changes on the live database need its owner role
    if args.db is None and not os.environ.get("TRACKER_PGDATABASE") and owner:
        conn_cm = psycopg.connect(owner, autocommit=True, row_factory=dict_row, connect_timeout=15)
    else:
        conn_cm = connect(args.db)
    with conn_cm as conn:
        for name in migrate(conn):
            print(f"applied {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
