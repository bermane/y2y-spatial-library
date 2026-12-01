"""Bring a catalogue's schema up to the installed code, automatically.

Each schema change ships as a numbered script in
``pipeline/migrations/``. This module finds the ones a catalogue has
not had yet and applies them in order, so the steward never runs a
migration by hand:

* ``scripts/update_windows.ps1`` calls ``y2y migrate`` as its last
  step, so updating the code also updates the catalogue.
* Every ``y2y`` command runs the same check when it starts, as a safety
  net for an update that skipped that step.

Rules
-----
* **Backup first.** Before the first pending migration runs, the
  catalogue is copied to a dated file in the ``backups`` folder of the
  software folder, outside the data root. Nothing is copied when there
  is nothing to apply.
* **In order, all of them.** Every migration script numbered above
  :data:`BASELINE` that is not recorded in ``schema_migrations`` is
  pending, whatever its number. Each script is idempotent and
  transactional: one that finds its change already present only
  records itself.
* **Never guess.** If a script fails, the run stops there and the
  error names the backup. If the catalogue records a migration this
  code does not know, the catalogue is newer than the code and every
  command is refused until the code is updated.
* **New catalogues start current.** ``db.get_connection`` stamps a
  catalogue it has just created with every known migration
  (:func:`stamp_fresh`), since ``schema.sql`` already includes them.

Migrations 001 to 010 were one-time conversions of the pre-0.9.0
library. They are never applied automatically.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

from .utils import utc_now_iso

# Highest migration that is NOT applied automatically. A catalogue is
# expected to be at least here: 0.9.0 created catalogues from a
# schema.sql that already included everything up to 012.
BASELINE = "010"

_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

# The software folder (the repository checkout). Backups go beside the
# code, not in the data root, so they stay out of SharePoint.
SOFTWARE_ROOT = Path(__file__).resolve().parents[1]
BACKUP_DIR_ENV = "Y2Y_BACKUP_DIR"


def default_backup_dir() -> Path:
    """Where catalogue backups go.

    ``$Y2Y_BACKUP_DIR`` if set; else ``backups`` in the software folder
    (the checkout that holds ``pyproject.toml``); else
    ``~/.y2y/backups`` for an install that is not a checkout.
    """
    override = os.environ.get(BACKUP_DIR_ENV)
    if override:
        return Path(override)
    if (SOFTWARE_ROOT / "pyproject.toml").exists():
        return SOFTWARE_ROOT / "backups"
    return Path.home() / ".y2y" / "backups"


class MigrationError(Exception):
    """The catalogue could not be brought up to date."""


class Migration(NamedTuple):
    version: str          # '011'
    module: str           # 'pipeline.migrations.011_authoritative_column'
    description: str


class MigrationStatus(NamedTuple):
    is_catalogue: bool            # False: no file, or no schema_migrations table
    applied: list[str]            # versions recorded in the catalogue
    pending: list[Migration]      # known, above BASELINE, not recorded
    unknown: list[str]            # recorded, but newer than this code knows


class MigrationResult(NamedTuple):
    applied: list[Migration]
    backup_path: Path | None


def known_migrations() -> list[Migration]:
    """Every auto-applied migration shipped with this code, in order."""
    found: list[Migration] = []
    for path in sorted(_MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.py")):
        version = path.name[:3]
        if version <= BASELINE:
            continue
        module = f"pipeline.migrations.{path.stem}"
        description = str(
            getattr(importlib.import_module(module), "MIGRATION_DESCRIPTION", "")
        )
        found.append(Migration(version, module, description))
    return found


def _recorded_versions(db_path: Path) -> list[str] | None:
    """Versions in ``schema_migrations``, or None if this is no catalogue.

    Uses a plain read-only connection: the package's own helpers would
    create a missing database and select columns an old one lacks.
    """
    if not db_path.exists():
        return None
    try:
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as conn:
            rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
    except sqlite3.Error:
        return None
    return sorted(str(r[0]) for r in rows)


def status(db_path: Path) -> MigrationStatus:
    """What the catalogue at ``db_path`` has had, and what it still needs."""
    recorded = _recorded_versions(Path(db_path))
    if recorded is None:
        return MigrationStatus(False, [], [], [])
    known = known_migrations()
    newest = max([BASELINE, *(m.version for m in known)])
    return MigrationStatus(
        is_catalogue=True,
        applied=recorded,
        pending=[m for m in known if m.version not in recorded],
        unknown=[v for v in recorded if v > newest],
    )


def stamp_fresh(conn: sqlite3.Connection) -> None:
    """Record every known migration on a catalogue just made from schema.sql."""
    now = utc_now_iso()
    conn.executemany(
        "INSERT OR IGNORE INTO schema_migrations "
        "(version, description, applied_at) VALUES (?, ?, ?)",
        [
            (m.version, f"{m.description} (in the schema at creation)", now)
            for m in known_migrations()
        ],
    )
    conn.commit()


def backup_catalogue(
    db_path: Path, *, backup_dir: Path | None = None, label: str = "backup",
) -> Path:
    """Copy the catalogue to a dated file in the backups folder.

    Uses SQLite's online backup, so the copy is complete even when the
    catalogue has an open write-ahead log.
    """
    target_dir = Path(backup_dir) if backup_dir is not None else default_backup_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = utc_now_iso().replace("-", "").replace(":", "")
    target = target_dir / f"inventory_{stamp}_{label}.db"
    n = 1
    while target.exists():
        n += 1
        target = target_dir / f"inventory_{stamp}_{label}_{n}.db"
    with closing(sqlite3.connect(db_path)) as source, \
            closing(sqlite3.connect(target)) as dest:
        source.backup(dest)
    return target


def _refuse_newer(found: MigrationStatus) -> None:
    if found.unknown:
        raise MigrationError(
            "This catalogue was last used with a newer version of y2y "
            f"(it records migration(s) {', '.join(found.unknown)}, which "
            "this version does not know). Nothing was changed. Update the "
            "code with scripts\\update_windows.ps1 and try again."
        )


def apply_pending(
    db_path: Path, *, backup_dir: Path | None = None,
) -> MigrationResult:
    """Apply every pending migration to the catalogue, oldest first.

    A no-op (no backup, nothing written) when the file is not a
    catalogue or nothing is pending. Raises :class:`MigrationError` if
    the catalogue is newer than this code, the backup cannot be made,
    or a migration fails; in the last case the migrations before it
    stay applied and the error names the backup.
    """
    db_path = Path(db_path)
    found = status(db_path)
    if not found.is_catalogue:
        return MigrationResult([], None)
    _refuse_newer(found)
    if not found.pending:
        return MigrationResult([], None)

    first, last = found.pending[0].version, found.pending[-1].version
    # One backup per run that actually migrates, never one per command.
    try:
        backup_path = backup_catalogue(
            db_path, backup_dir=backup_dir,
            label=f"pre-migration_{first}-{last}",
        )
    except (OSError, sqlite3.Error) as exc:
        raise MigrationError(
            "The catalogue needs updating (migration(s) "
            f"{', '.join(m.version for m in found.pending)}), but the "
            f"backup could not be made, so nothing was changed: {exc}"
        ) from exc

    applied: list[Migration] = []
    for migration in found.pending:
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output), \
                    contextlib.redirect_stderr(output):
                code = importlib.import_module(migration.module).run(
                    db_path=db_path,
                )
        except Exception as exc:
            code, problem = 1, f"{output.getvalue().strip()} {exc}".strip()
        else:
            problem = output.getvalue().strip()
        if code != 0:
            done = ", ".join(m.version for m in applied) or "none"
            raise MigrationError(
                f"Catalogue migration {migration.version} failed: "
                f"{problem or 'no detail given'}\n"
                f"Applied before it: {done}. The catalogue as it was "
                f"before this update is saved at {backup_path}. Send this "
                "message to the maintainer before running y2y again."
            )
        applied.append(migration)
    return MigrationResult(applied, backup_path)
