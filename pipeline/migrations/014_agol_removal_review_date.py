"""Migration 014 — add ``datasets.agol_removal_review_date``.

Why
---
Maintainer decision (2026-12-01): deprecating a dataset no longer
always deletes its ArcGIS Online layer. A layer that is still in use
(in a web map in the organisation, or requested in the last six
months) stays on AGOL, marked Deprecated, and comes up for a
delete-or-snooze decision at the next removal review (1 April or
1 October). The catalogue has to remember that date.

What this migration does
------------------------
1. Adds ``agol_removal_review_date TEXT`` (ISO-8601 date, nullable) to
   ``datasets``. Every existing row gets NULL: no layer is being kept.
2. Records itself in ``schema_migrations``.

The column is written only by the AGOL sync. It is plain TEXT holding
an ISO date, which ports to a PostGIS ``date`` column unchanged
(DESIGN.md §13).

Behaviour
---------
* **Idempotent.** Refuses to run if version ``'014'`` is already in
  ``schema_migrations``.
* **Fresh catalogues need nothing.** A catalogue created by this
  release (or later) already has the column. The migration detects
  that, records itself, and changes nothing.
* **No prerequisite check**, as for migrations 011 and 012. Order
  relative to other migrations does not matter.

Usage
-----
Pause OneDrive sync first, then::

    python pipeline/migrations/014_agol_removal_review_date.py --db <path to inventory.db>
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from pipeline import db as _db
from pipeline.utils import utc_now_iso

MIGRATION_VERSION = "014"
MIGRATION_DESCRIPTION = (
    "Add datasets.agol_removal_review_date (TEXT, ISO date, nullable)"
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = PROJECT_ROOT / "inventory" / "inventory.db"

_COLUMN = "agol_removal_review_date"
_ADD_COLUMN_SQL = f"ALTER TABLE datasets ADD COLUMN {_COLUMN} TEXT"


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
        has_column = _COLUMN in cols
        n_rows = conn.execute("SELECT COUNT(*) FROM datasets").fetchone()[0]

    if has_column:
        print(f"datasets.{_COLUMN} already exists; recording the migration only.")
    else:
        print(f"Adding datasets.{_COLUMN} ({n_rows} existing row(s) stay empty)...")

    try:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("BEGIN")
            try:
                if not has_column:
                    conn.execute(_ADD_COLUMN_SQL)
                    cols = {
                        r[1] for r in conn.execute("PRAGMA table_info(datasets)")
                    }
                    if _COLUMN not in cols:
                        raise RuntimeError("column was not added")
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
