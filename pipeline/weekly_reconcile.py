"""The weekly check: one command, one report.

``y2y reconcile`` runs every weekly check in order and writes a single
report to ``reports/reconcile_<YYYY-MM-DD>.md``:

1. **Backup.** A dated copy of ``inventory.db`` is saved to a
   ``backups`` folder inside the software folder (outside SharePoint),
   before anything else changes. The newest :data:`BACKUPS_TO_KEEP`
   copies are kept.
2. **Files and catalogue.** :func:`pipeline.reconcile.reconcile`.
3. **ArcGIS Online sync and group audit.**
   :func:`pipeline.agol_sync.reconcile_bidirectional`.
4. **Updates due.** :mod:`pipeline.update_tracking` (run as part of
   step 2, reported last).

The report opens with a "Needs your attention" list, then one part per
step.

The ArcGIS Online connection is checked FIRST, before anything is
changed. If this machine is not logged in or AGOL can't be reached, the
run stops with :class:`AgolUnavailableError` and does nothing: the
weekly check is only complete with AGOL, so the steward fixes the
connection and runs it again. Skipping AGOL is a deliberate choice
(``--local``), never automatic. If AGOL fails part-way through, after
the local steps have run, the report is still written and says so.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any, NamedTuple

from . import migrate, update_tracking
from . import reconcile as reconcile_mod

# How many dated copies of inventory.db to keep (about two months of
# weekly runs).
BACKUPS_TO_KEEP = 8

_BACKUP_LABEL = "weekly"


class AgolUnavailableError(Exception):
    """ArcGIS Online could not be reached, so the weekly check did not start."""


class BackupResult(NamedTuple):
    """Outcome of the catalogue backup step."""

    path: Path | None       # the copy written; None when skipped/failed
    kept: int               # copies in the folder after pruning
    note: str               # why it was skipped or failed; '' on success
    failed: bool = False


class AgolStep(NamedTuple):
    """Outcome of the ArcGIS Online step."""

    ran: bool
    # Why the step did not run (or stopped part-way); '' when it ran.
    skipped_reason: str = ""
    # True when the step stopped part-way (AGOL failed mid-run)
    # rather than being skipped by choice (--local, or auto-push off on this machine).
    problem: bool = False
    # A pipeline.agol_sync.ReconcileReport when the step ran.
    report: Any = None


class WeeklyResult(NamedTuple):
    report_path: Path
    files: reconcile_mod.ReconcileResult
    agol: AgolStep
    backup: BackupResult
    attention: list[str]
    dry_run: bool


# ----------------------------------------------------------------------------
# Backup
# ----------------------------------------------------------------------------

def default_backup_dir() -> Path:
    """Where catalogue backups go: ``backups/`` in the software folder.

    The same folder the automatic migrations use
    (:func:`pipeline.migrate.default_backup_dir`). It is deliberately
    outside SharePoint/OneDrive, so the copies are not synced and
    survive a problem with the synced data folder. ``Y2Y_BACKUP_DIR``
    overrides the location.
    """
    return migrate.default_backup_dir()


def backup_catalogue(
    db_path: Path,
    backups_dir: Path,
    *,
    keep: int = BACKUPS_TO_KEEP,
) -> BackupResult:
    """Save a dated copy of ``inventory.db`` and prune old weekly copies.

    The copy is made by :func:`pipeline.migrate.backup_catalogue`
    (SQLite's online backup) and named
    ``inventory_<UTC timestamp>_weekly.db``. Only the weekly copies are
    pruned, to the newest ``keep``; a copy made before a migration is
    never deleted here. Never raises: a failed backup is reported and
    the weekly check carries on.
    """
    if not Path(db_path).exists():
        return BackupResult(None, 0, "there is no catalogue yet")
    try:
        target = migrate.backup_catalogue(
            db_path, backup_dir=backups_dir, label=_BACKUP_LABEL,
        )
        copies = sorted(
            p for p in backups_dir.glob(f"inventory_*_{_BACKUP_LABEL}*.db")
            if p.is_file()
        )
        for old in copies[:-keep] if keep > 0 else []:
            old.unlink()
            copies.remove(old)
    except (OSError, sqlite3.Error) as exc:
        return BackupResult(
            None, 0, f"{exc.__class__.__name__}: {exc}", failed=True,
        )
    return BackupResult(target, len(copies), "")


# ----------------------------------------------------------------------------
# The run
# ----------------------------------------------------------------------------

def _connect_agol() -> tuple[Any, Any]:
    from . import agol_config, agol_sync

    cfg = agol_config.load_config()
    return agol_sync.get_gis(cfg), cfg


def run(
    library_root: Path,
    db_path: Path,
    reports_dir: Path,
    *,
    actor: str,
    deep: bool = False,
    dry_run: bool = False,
    agol: bool = True,
    agol_skip_reason: str = "",
    backups_dir: Path | None = None,
    connect: Callable[[], tuple[Any, Any]] | None = None,
) -> WeeklyResult:
    """Run every weekly check and write the single report.

    Args:
        agol: Run the ArcGIS Online steps. When False,
            ``agol_skip_reason`` says why (shown in the report).
        dry_run: Change nothing: no backup, no drift refresh, no AGOL
            or catalogue writes. The report shows what would happen.
        backups_dir: Defaults to :func:`default_backup_dir`.
        connect: Returns ``(gis, config)``; injectable for tests.
    """
    # 0. ArcGIS Online must be reachable before anything is changed.
    connection: tuple[Any, Any] | None = None
    if agol:
        try:
            connection = (connect or _connect_agol)()
        except Exception as exc:  # any failure means "stop"
            raise AgolUnavailableError(str(exc)) from exc

    reports_dir.mkdir(parents=True, exist_ok=True)

    # 1. Backup, before anything changes.
    if dry_run:
        backup = BackupResult(None, 0, "dry run")
    else:
        backup = backup_catalogue(
            db_path, backups_dir if backups_dir is not None
            else default_backup_dir(),
        )

    # 2. Files and catalogue (also collects the updates due).
    files = reconcile_mod.reconcile(
        library_root, db_path, reports_dir,
        actor=actor, deep=deep,
        apply_drift=not dry_run, write_report=False,
    )

    # 3. ArcGIS Online sync and group audit.
    agol_step = _run_agol(
        library_root, db_path, reports_dir,
        actor=actor, dry_run=dry_run, enabled=agol,
        skip_reason=agol_skip_reason, connection=connection,
    )

    attention = _attention(files, agol_step, backup)
    today = date.today()
    report_path = _report_path(reports_dir, today)
    lines = _render(
        library_root=library_root, db_path=db_path, today=today, deep=deep,
        dry_run=dry_run, files=files, agol=agol_step, backup=backup,
        attention=attention,
    )
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return WeeklyResult(
        report_path=report_path, files=files, agol=agol_step,
        backup=backup, attention=attention, dry_run=dry_run,
    )


def _run_agol(
    library_root: Path,
    db_path: Path,
    reports_dir: Path,
    *,
    actor: str,
    dry_run: bool,
    enabled: bool,
    skip_reason: str,
    connection: tuple[Any, Any] | None,
) -> AgolStep:
    from . import agol_sync

    if not enabled or connection is None:
        return AgolStep(ran=False, skipped_reason=skip_reason or "not requested")
    gis, cfg = connection
    try:
        report = agol_sync.reconcile_bidirectional(
            db_path, gis, cfg,
            library_root=library_root, actor=actor,
            reports_dir=reports_dir, dry_run=dry_run, write_report=False,
        )
    except Exception as exc:  # noqa: BLE001 - AGOL must never block the check
        return AgolStep(
            ran=False, problem=True,
            skipped_reason=(
                f"the ArcGIS Online step stopped part-way "
                f"({exc.__class__.__name__}: {exc})"
            ),
        )
    return AgolStep(ran=True, report=report)


# ----------------------------------------------------------------------------
# Report
# ----------------------------------------------------------------------------

def _report_path(reports_dir: Path, today: date) -> Path:
    """``reconcile_YYYY-MM-DD.md``; a second run that day gets ``_2``."""
    path = reports_dir / f"reconcile_{today.isoformat()}.md"
    n = 2
    while path.exists():
        path = reports_dir / f"reconcile_{today.isoformat()}_{n}.md"
        n += 1
    return path


def plain_date(day: date) -> str:
    """A date the steward can read at a glance, e.g. ``1 December 2026``."""
    return f"{day.day} {day:%B %Y}"


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _attention(
    files: reconcile_mod.ReconcileResult,
    agol: AgolStep,
    backup: BackupResult,
) -> list[str]:
    """The short list at the top of the report."""
    items: list[str] = []

    def add(n: int, one: str, many: str, where: str) -> None:
        if n:
            items.append(f"{_count(n, one, many)} (see \"{where}\")")

    add(len(files.orphans), "file in the library is",
        "files in the library are", "Orphans")
    if files.orphans:
        items[-1] = items[-1].replace(" (see", " not in the catalogue (see")
    add(len(files.ghosts), "catalogue dataset has no file",
        "catalogue datasets have no file", "Ghosts")
    add(len(files.drift), "file changed and no longer passes the checks",
        "files changed and no longer pass the checks", "Drift")
    add(len(files.schema_violations), "schema violation",
        "schema violations", "Schema violations")
    add(len(files.renames), "moved or renamed file to confirm",
        "moved or renamed files to confirm", "Renames")
    add(len(files.vtpk_missing) + len(files.vtpk_stale)
        + len(files.vtpk_orphan), "vector tile package problem",
        "vector tile package problems", "VTL rows")

    if agol.problem:
        items.append(
            f"The ArcGIS Online steps did not finish: {agol.skipped_reason}"
        )
    if agol.ran:
        buckets = agol.report.counts_by_bucket
        add(buckets.get("push_failed", 0) + buckets.get("error_retry_failed", 0),
            "dataset could not be pushed to ArcGIS Online",
            "datasets could not be pushed to ArcGIS Online", "Push failed")
        add(buckets.get("remove_failed", 0),
            "retired layer could not be removed from ArcGIS Online",
            "retired layers could not be removed from ArcGIS Online",
            "Removal from AGOL failed")
        add(buckets.get("removal_review_due", 0),
            "deprecated layer still on ArcGIS Online is due for review",
            "deprecated layers still on ArcGIS Online are due for review",
            "delete or snooze")
        add(buckets.get("pulled_flag", 0),
            "layer was edited on ArcGIS Online",
            "layers were edited on ArcGIS Online", "AGOL drift detected")
        add(len(agol.report.external_unreachable),
            "external layer's service is not responding",
            "external layers' services are not responding",
            "External services not responding")
        audit = agol.report.group_audit
        if audit is not None:
            if audit.error:
                items.append(f"The group audit did not run: {audit.error}")
            else:
                add(len(audit.untracked_y2y) + len(audit.untracked_outside),
                    "layer in the group is not in the catalogue",
                    "layers in the group are not in the catalogue",
                    "Group audit")
                add(len(audit.pipeline_orphans) + len(audit.should_be_gone),
                    "leftover layer in the group",
                    "leftover layers in the group", "Group audit")
                add(len(audit.not_in_group),
                    "catalogue dataset could not be shared to the group",
                    "catalogue datasets could not be shared to the group",
                    "Group audit")
                add(len(audit.missing_on_agol),
                    "catalogue dataset's ArcGIS Online item is gone",
                    "catalogue datasets' ArcGIS Online items are gone",
                    "Group audit")

    add(len(files.updates.due), "dataset is due for an update check",
        "datasets are due for an update check", "Updates due")
    if backup.failed:
        items.append(f"The catalogue backup failed: {backup.note}")
    return items


def _render(
    *,
    library_root: Path,
    db_path: Path,
    today: date,
    deep: bool,
    dry_run: bool,
    files: reconcile_mod.ReconcileResult,
    agol: AgolStep,
    backup: BackupResult,
    attention: list[str],
) -> list[str]:
    lines: list[str] = [
        f"# Weekly reconcile report: {plain_date(today)}",
        "",
    ]
    if dry_run:
        lines.extend(["**Dry run: nothing was changed.**", ""])
    lines.extend([
        f"- Date: {plain_date(today)}",
        (f"- Check type: {'deep (every file re-read)' if deep else 'fast'}"),
        f"- Library root: `{library_root}`",
        f"- Inventory:    `{db_path}`",
        "",
        "## Needs your attention",
        "",
    ])
    if attention:
        lines.extend(f"- {item}" for item in attention)
    else:
        lines.append("_Nothing. Every check passed._")
    lines.append("")

    # Only what there is to report: after the files summary, a check
    # with nothing to say adds no section, just its name in the closing
    # "nothing to report" list.
    quiet: list[str] = []
    lines.extend(files.report_lines)

    if agol.ran:
        lines.extend(agol.report.report_lines)
        text = "\n".join(agol.report.report_lines)
        if ("## ArcGIS Online sync" not in text
                and "## External services" not in text):
            quiet.append("ArcGIS Online sync")
        if "## Group audit" not in text:
            quiet.append("Atlas group audit")
    else:
        lines.extend([
            "## ArcGIS Online sync and group audit",
            "",
            (f"_Did not finish: {agol.skipped_reason}._" if agol.problem
             else f"_Skipped: {agol.skipped_reason}._"),
            "",
        ])
        if agol.problem:
            lines.extend([
                ("The other checks in this report are complete. Run "
                 "`y2y agol-sync status` to check the connection (and "
                 "`y2y agol-sync login` if it has expired), then run "
                 "`y2y reconcile` again."),
                "",
            ])

    lines.extend(update_tracking.render_markdown(files.updates))
    if not files.updates.due:
        quiet.append("updates due")

    if quiet:
        lines.extend([
            "## Checked, nothing to report", "",
            *[f"- {name}" for name in quiet], "",
        ])

    lines.extend(["## Catalogue backup", ""])
    if backup.path is not None:
        lines.append(
            f"A copy of `inventory.db` from before this run was saved to "
            f"`{backup.path}`. The newest {BACKUPS_TO_KEEP} copies are kept "
            f"({backup.kept} there now)."
        )
    elif backup.failed:
        lines.append(f"_The backup failed: {backup.note}._")
    else:
        lines.append(f"_No backup was made: {backup.note}._")
    lines.append("")
    return lines
