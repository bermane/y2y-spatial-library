"""Migration 015 — external reference layers.

Why
---
A layer hosted by another organisation can now be catalogued as an
external reference layer (``agol_format = 'external-layer'``, see
``pipeline/external.py`` and DESIGN.md §15). Such a row has a
``source_url`` and no library file, so the columns that describe a
library file can no longer be ``NOT NULL`` for every row.

What this migration does
------------------------
SQLite cannot drop a ``NOT NULL`` or change a ``CHECK`` in place, so
the ``datasets`` table is rebuilt (the same procedure as migration
010), inside one transaction:

1. Reads the table's current definition from the database itself and
   edits it: ``file_path``, ``library_format``, ``checksum_sha256``,
   ``size_bytes``, ``mtime``, ``library_crs`` and ``classification``
   lose ``NOT NULL``; ``'external-layer'`` joins the ``agol_format``
   values; a ``source_url`` column is added; and a table ``CHECK``
   keeps the library-file columns required for every row that is not
   an external layer.
2. Copies every row, column for column, into the new table.
3. Swaps the tables and re-creates the indexes.
4. Records itself in ``schema_migrations``.

Because the definition is read from the database, columns added by
other migrations are kept whatever order the migrations ran in.

No data changes: every existing row keeps every value, and
``source_url`` is NULL for all of them.

Behaviour
---------
* **Idempotent.** Refuses to run if version ``'015'`` is already in
  ``schema_migrations``.
* **Fresh catalogues need nothing.** A catalogue created by this
  release (or later) already has ``source_url``. The migration detects
  that, records itself, and changes nothing.
* **All or nothing.** If any edit of the definition does not apply
  exactly once, or the row count differs after the copy, nothing is
  changed.

Usage
-----
Applied automatically by ``pipeline/migrate.py`` (``y2y migrate``, or
any ``y2y`` command). To run it by hand, pause OneDrive sync first,
then::

    python pipeline/migrations/015_external_layers.py --db <path to inventory.db>
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from pipeline.utils import utc_now_iso

MIGRATION_VERSION = "015"
MIGRATION_DESCRIPTION = (
    "External reference layers: add datasets.source_url and the "
    "'external-layer' agol_format; library-file columns may be NULL for them"
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = PROJECT_ROOT / "inventory" / "inventory.db"

_NEW_TABLE = "datasets_new"

# Columns that lose NOT NULL: (name, declared type).
_RELAXED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("file_path", "TEXT"),
    ("library_format", "TEXT"),
    ("checksum_sha256", "TEXT"),
    ("size_bytes", "INTEGER"),
    ("mtime", "TEXT"),
    ("library_crs", "TEXT"),
    ("classification", "TEXT"),
)

_ADDED_SQL = """,
    source_url TEXT,
    CHECK (
        (agol_format = 'external-layer' AND source_url IS NOT NULL)
        OR (
            COALESCE(agol_format, '') <> 'external-layer'
            AND source_url IS NULL
            AND file_path IS NOT NULL
            AND library_format IS NOT NULL
            AND checksum_sha256 IS NOT NULL
            AND size_bytes IS NOT NULL
            AND mtime IS NOT NULL
            AND library_crs IS NOT NULL
            AND classification IS NOT NULL
        )
    )
"""


class _DefinitionError(RuntimeError):
    """The stored table definition is not in the shape this migration expects."""


def _sub_once(pattern: str, replacement: str, text: str, what: str) -> str:
    new_text, count = re.subn(pattern, replacement, text, flags=re.IGNORECASE)
    if count != 1:
        raise _DefinitionError(
            f"expected exactly one {what} in the datasets definition, "
            f"found {count}"
        )
    return new_text


def build_new_definition(old_sql: str) -> str:
    """Return the ``CREATE TABLE datasets_new`` statement for ``old_sql``."""
    sql = _sub_once(
        r'^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?["`\[]?datasets["`\]]?',
        f"CREATE TABLE {_NEW_TABLE}",
        old_sql, "CREATE TABLE datasets",
    )
    for name, sql_type in _RELAXED_COLUMNS:
        sql = _sub_once(
            rf"(?<![A-Za-z0-9_])([\"`\[]?{name}[\"`\]]?)(\s+){sql_type}\s+NOT\s+NULL",
            rf"\g<1>\g<2>{sql_type}",
            sql, f"'{name} {sql_type} NOT NULL'",
        )
    sql = _sub_once(
        r"('imagery-layer')(\s*\))",
        r"\g<1>, 'external-layer'\g<2>",
        sql, "agol_format value list ending in 'imagery-layer'",
    )
    # The additions go on their own line before the closing bracket, so
    # a trailing "-- comment" on the last column cannot swallow them.
    sql = _sub_once(
        r"\)\s*STRICT\s*;?\s*$",
        _ADDED_SQL.replace("\\", "\\\\") + ") STRICT",
        sql, "closing ') STRICT'",
    )
    return sql


def run(*, db_path: Path) -> int:
    if not db_path.exists():
        print(f"ERROR: catalogue not found at {db_path}", file=sys.stderr)
        return 1

    # Plain connections throughout: the package's own helpers select
    # source_url, which a pre-015 catalogue lacks.
    with closing(sqlite3.connect(db_path)) as conn:
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "datasets" not in tables or "schema_migrations" not in tables:
            print("ERROR: datasets table not found.", file=sys.stderr)
            return 1
        if _NEW_TABLE in tables:
            print(
                f"ERROR: a leftover {_NEW_TABLE} table exists; a human "
                f"needs to look before this migration runs.",
                file=sys.stderr,
            )
            return 1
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

        columns = [r[1] for r in conn.execute("PRAGMA table_info(datasets)")]
        already_new = "source_url" in columns
        old_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'datasets'"
        ).fetchone()[0]
        index_sql = [
            r[0] for r in conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = 'datasets' AND sql IS NOT NULL ORDER BY name"
            )
        ]
        n_rows = conn.execute("SELECT COUNT(*) FROM datasets").fetchone()[0]

    if already_new:
        print("datasets.source_url already exists; recording the migration only.")
        new_sql = None
    else:
        try:
            new_sql = build_new_definition(old_sql)
        except _DefinitionError as exc:
            print(f"ERROR: {exc}. Nothing was changed.", file=sys.stderr)
            return 1
        print(f"Rebuilding the datasets table ({n_rows} row(s) kept as they are)...")

    try:
        with closing(sqlite3.connect(db_path)) as conn:
            conn.isolation_level = None  # explicit transactions only
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("BEGIN IMMEDIATE")
            try:
                if new_sql is not None:
                    conn.execute(new_sql)
                    column_list = ", ".join(columns)
                    conn.execute(
                        f"INSERT INTO {_NEW_TABLE} ({column_list}) "
                        f"SELECT {column_list} FROM datasets"
                    )
                    copied = conn.execute(
                        f"SELECT COUNT(*) FROM {_NEW_TABLE}"
                    ).fetchone()[0]
                    if copied != n_rows:
                        raise RuntimeError(
                            f"copied {copied} row(s), expected {n_rows}"
                        )
                    conn.execute("DROP TABLE datasets")
                    conn.execute(f"ALTER TABLE {_NEW_TABLE} RENAME TO datasets")
                    for statement in index_sql:
                        conn.execute(statement)
                    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
                    if violations:
                        raise RuntimeError(
                            f"foreign_key_check reported "
                            f"{len(violations)} violation(s)"
                        )
                conn.execute(
                    "INSERT INTO schema_migrations "
                    "(version, description, applied_at) VALUES (?, ?, ?)",
                    (MIGRATION_VERSION, MIGRATION_DESCRIPTION, utc_now_iso()),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.execute("PRAGMA foreign_keys = ON")
    except (sqlite3.Error, RuntimeError) as exc:
        print(f"ERROR: migration failed: {exc}. Nothing was changed.", file=sys.stderr)
        return 1

    print(f"OK: migration {MIGRATION_VERSION} applied.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--db", type=Path, default=DEFAULT_DB,
        help=f"Path to inventory.db (default: {DEFAULT_DB})",
    )
    args = parser.parse_args()
    return run(db_path=args.db)


if __name__ == "__main__":
    sys.exit(main())
