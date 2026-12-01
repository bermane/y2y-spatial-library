"""Migration 013 — add the update-tracking columns to ``datasets``.

Why
---
The steward records how often each dataset is expected to be updated,
and the weekly reconcile reminds them on fixed review dates (see
``pipeline/update_tracking.py``).

What this migration does
------------------------
1. Adds ``datasets.update_frequency`` as ``TEXT NOT NULL DEFAULT 'NA'``
   with a CHECK on ``NA`` / ``quarterly`` / ``biannually`` /
   ``annually``. Every existing row becomes ``NA``: no update schedule.
2. Adds ``datasets.next_update_due`` as nullable ``TEXT`` (ISO-8601
   UTC). Every existing row is NULL.
3. Records itself in ``schema_migrations``.

No other data changes. To put an existing dataset on a schedule
afterwards::

    y2y update <dataset_id> --set update_frequency=annually

Behaviour
---------
* **Idempotent.** Refuses to run if version ``'013'`` is already in
  ``schema_migrations``.
* **Fresh catalogues need nothing.** A catalogue created by this
  release (or later) already has the columns from ``schema.sql``. The
  migration detects that, records itself, and changes nothing.
* **No prerequisite check.** It does not rebuild the table, so it does
  not depend on earlier migrations having been recorded.
* **Audit.** No per-row changelog entries; this is a schema-only
  change. The ``schema_migrations`` row is the audit record.

Usage
-----
Pause OneDrive sync first, then::

    python pipeline/migrations/013_update_tracking_columns.py --db <path to inventory.db>
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from pipeline import db as _db
from pipeline.utils import utc_now_iso

MIGRATION_VERSION = "013"
MIGRATION_DESCRIPTION = (
    "Add datasets.update_frequency (default 'NA') and next_update_due"
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = PROJECT_ROOT / "inventory" / "inventory.db"

# (column name, ALTER statement), in schema.sql order.
_NEW_COLUMNS: tuple[tuple[str, str], ...] = (
    (
        "update_frequency",
        ("ALTER TABLE datasets ADD COLUMN update_frequency TEXT NOT NULL "
        "DEFAULT 'NA' CHECK (update_frequency IN "
        "('NA', 'quarterly', 'biannually', 'annually'))"),
    ),
    (
        "next_update_due",
        "ALTER TABLE datasets ADD COLUMN next_update_due TEXT",
    ),
)


def run(*, db_path: Path) -> int:
    if not db_path.exists():
        print(f"ERROR: catalogue not found at {db_path}", file=sys.stderr)
        return 1

    with closing(_db.get_connection(db_path)) as conn:
        applied = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = ?",
            (MIGRATION_VERSION,),
        ).fetchone()
        if applied is not None:
            print(
                f"ERROR: migration {MIGRATION_VERSION} already applied.",
                file=sys.stderr,
            )
            return 1

        cols = {r[1] for r in conn.execute("PRAGMA table_info(datasets)")}
        if not cols:
            print("ERROR: datasets table not found.", file=sys.stderr)
            return 1
        missing = [(name, sql) for name, sql in _NEW_COLUMNS if name not in cols]
        n_rows = conn.execute("SELECT COUNT(*) FROM datasets").fetchone()[0]

    if not missing:
        print("The update-tracking columns already exist; recording the migration only.")
    else:
        names = ", ".join(name for name, _ in missing)
        print(
            f"Adding datasets.{names} "
            f"({n_rows} existing row(s) get no update schedule)..."
        )

    try:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("BEGIN")
            try:
                for _, sql in missing:
                    conn.execute(sql)
                cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(datasets)")
                }
                if any(name not in cols for name, _ in _NEW_COLUMNS):
                    raise RuntimeError("columns were not added")
                conn.execute(
                    "INSERT INTO schema_migrations "
                    "(version, description, applied_at) VALUES (?, ?, ?)",
                    (MIGRATION_VERSION, MIGRATION_DESCRIPTION, utc_now_iso()),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
    except (sqlite3.Error, RuntimeError) as exc:
        print(f"ERROR: migration failed: {exc}", file=sys.stderr)
        return 1

    print(f"OK: migration {MIGRATION_VERSION} applied.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db", type=Path, default=DEFAULT_DB,
        help=f"Path to inventory.db (default: {DEFAULT_DB})",
    )
    args = parser.parse_args()
    return run(db_path=args.db)


if __name__ == "__main__":
    sys.exit(main())
