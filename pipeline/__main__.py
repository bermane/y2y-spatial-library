"""CLI entry point for the ``y2y`` command.

Subcommands:
    y2y ingest                        Phase 1 scan of queue/incoming/ → pending.xlsx
                                      (files, and addresses in external_layers.txt)
    y2y ingest --approve              Phase 2 approval — promote ready rows
    y2y update <id> --set k=v ...     Edit non-locked fields on an inventory row
    y2y rename <id> <new-path>        Move a file within library/ + update inventory
    y2y refresh <id>                  Re-snapshot a library file after in-place edit
    y2y tombstone <id> [--reason …]   Mark removed (soft delete) and erase the file
    y2y reconcile [--deep]            Drift report
    y2y reconcile --fix-renames       Interactively confirm rename pairs
    y2y export-xlsx [--out PATH]      Render inventory.db → inventory.xlsx (read-only)

Post-migration to SQLite (2026-04-29): the catalogue lives in
``inventory/inventory.db``. Lifecycle and reconcile commands take the
db path; ``export-xlsx`` is the only command that still produces an
xlsx, and it does so as a generated artifact.
"""

from __future__ import annotations

import os
from pathlib import Path

import click
from rich.console import Console

from pipeline import __version__

console = Console()


def _default_actor() -> str:
    """Best-effort actor name for changelog entries."""
    return os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"


def _parse_set_pairs(set_pairs: tuple[str, ...]) -> dict[str, object]:
    """Parse ``--set k=v`` repeated options into a dict."""
    out: dict[str, object] = {}
    for raw in set_pairs:
        if "=" not in raw:
            raise click.BadParameter(f"--set must be 'key=value', got: {raw!r}")
        key, _, value = raw.partition("=")
        out[key.strip()] = value
    return out


def _resolve_paths(
    root: Path, *, ensure_current: bool = True,
) -> tuple[Path, Path, Path]:
    """Return (db_path, library_root, xlsx_path).

    Every command that uses the catalogue gets its paths here, so this
    is also where the catalogue is brought up to the installed code
    (pending migrations are applied, after a backup; see
    ``pipeline/migrate.py``). It happens in the command body, so
    ``--help`` never triggers it. ``y2y migrate`` passes
    ``ensure_current=False`` and does the work itself.

    Post-migration 002 (library restructure): the spatial-data root is
    ``<root>/library/spatial`` rather than ``<root>/library``. file_path
    values in the catalogue are relative to this typed root, matching
    the schema's design intent that future dataset_types
    (``tabular``, ``imagery``, …) get sibling subtrees under ``library/``.
    """
    db_path = root / "inventory" / "inventory.db"
    if ensure_current:
        _ensure_catalogue_current(db_path)
    return (
        db_path,
        root / "library" / "spatial",
        root / "inventory" / "inventory.xlsx",
    )


@click.group()
@click.option(
    "--root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=None,
    help="Project/data root. Precedence: --root, then the Y2Y_ROOT "
         "environment variable, then the current working directory.",
)
@click.version_option(__version__, "--version", prog_name="y2y")
@click.pass_context
def cli(ctx: click.Context, root: Path | None) -> None:
    """Y2Y Spatial Library pipeline CLI."""
    ctx.ensure_object(dict)
    # Resolve the data root: explicit --root wins; else the Y2Y_ROOT env
    # var (set once, e.g. to a SharePoint library folder, so the steward
    # never retypes the path); else the current working directory.
    if root is None:
        env_root = os.environ.get("Y2Y_ROOT")
        root = Path(env_root) if env_root else Path.cwd()
    ctx.obj["root"] = Path(root).resolve()


def _print_migration_result(result) -> None:
    versions = ", ".join(m.version for m in result.applied)
    console.print(
        f"[green]catalogue updated[/green]: applied migration(s) {versions}"
    )
    for migration in result.applied:
        console.print(f"  {migration.version}  {migration.description}")
    console.print(f"  backup of the catalogue as it was: {result.backup_path}")


def _ensure_catalogue_current(db_path: Path) -> None:
    """Apply pending catalogue migrations; stop the command if that fails."""
    from . import migrate

    try:
        result = migrate.apply_pending(db_path)
    except migrate.MigrationError as exc:
        raise click.ClickException(str(exc))
    if result.applied:
        _print_migration_result(result)


@cli.command("migrate")
@click.option(
    "--status", "status_only", is_flag=True,
    help="Only show which migrations are applied and which are pending.",
)
@click.pass_context
def migrate_command(ctx: click.Context, status_only: bool) -> None:
    """Bring the catalogue up to date with the installed code.

    Applies every catalogue migration that has not been applied yet, in
    order, after saving a backup copy of the catalogue in the software
    folder's `backups` folder. Does nothing when the catalogue is
    already current.

    You rarely run this yourself: the update script runs it, and every
    `y2y` command checks the catalogue when it starts. Pause OneDrive
    sync first, as for any command.
    """
    from . import migrate

    db_path, _, _ = _resolve_paths(ctx.obj["root"], ensure_current=False)
    found = migrate.status(db_path)
    if not found.is_catalogue:
        console.print(
            f"No catalogue at {db_path} yet; nothing to migrate. A new "
            "catalogue starts up to date."
        )
        return

    if status_only:
        known = {m.version: m for m in migrate.known_migrations()}
        console.print(f"[bold]Catalogue[/bold] {db_path}")
        for version in found.applied:
            note = known[version].description if version in known else ""
            console.print(f"  applied  {version}  {note}")
        for migration in found.pending:
            console.print(
                f"  [yellow]pending[/yellow]  {migration.version}  "
                f"{migration.description}"
            )
        if found.unknown:
            console.print(
                "  [red]newer than this code:[/red] "
                + ", ".join(found.unknown)
                + ". Update the code before using this catalogue."
            )
        elif not found.pending:
            console.print("  [green]up to date[/green]")
        return

    try:
        result = migrate.apply_pending(db_path)
    except migrate.MigrationError as exc:
        raise click.ClickException(str(exc))
    if result.applied:
        _print_migration_result(result)
        _auto_export_xlsx(ctx)
    else:
        console.print("[green]catalogue is up to date[/green]; nothing to apply")


def _auto_export_xlsx(ctx: click.Context) -> None:
    """Regenerate inventory/inventory.xlsx from the current catalogue.

    Called at the success path of every command that mutates
    inventory.db so the rendered xlsx view stays current
    automatically. The xlsx is NOT a source of truth — it's a
    snapshot that stewards open in Excel to inspect catalogue
    state. Without auto-export, the file drifts behind the DB and
    stewards working from it see stale data.

    Silent on failure: we don't want a stuck Excel lock or a
    transient I/O hiccup to break the primary command's
    success-reporting flow. If the export fails, the steward can
    still manually run ``y2y export-xlsx`` later.

    Skipped when the catalogue file doesn't exist (e.g., a CLI
    invocation before the first migration).
    """
    from . import export_xlsx

    try:
        db_path, _, default_xlsx = _resolve_paths(ctx.obj["root"])
        if not db_path.exists():
            return
        export_xlsx.export(db_path, default_xlsx)
    except export_xlsx.UnappliedEditsError:
        # Never overwrite edits the steward has not applied yet.
        console.print(
            "[yellow]inventory.xlsx was not refreshed[/yellow]: it has edits "
            "that are not in the catalogue yet. Run `y2y apply-edits` to "
            "bring them in."
        )
    except Exception:
        # Auto-export is best-effort. Don't surface the failure;
        # the primary command's success message already printed.
        pass


# --- ingest ------------------------------------------------------------

@cli.command()
@click.option(
    "--approve",
    "approve_flag",
    is_flag=True,
    help="Phase 2: validate pending.xlsx and promote ready rows to library/.",
)
@click.option(
    "--actor",
    default=None,
    help="Name to record as the changelog actor at promotion. Defaults to $USER.",
)
@click.pass_context
def ingest(ctx: click.Context, approve_flag: bool, actor: str | None) -> None:
    """Phase 1 (default): scan queue/incoming/ → pending.xlsx (the review sheet).

    The review sheet is kept in the software folder's `pending` folder,
    outside the synced data folder. Each run prints where it is.

    Phase 2 (--approve): validate ready rows in pending.xlsx and promote
    into library/ + inventory.db.
    """
    from . import ingest as ingest_mod
    from . import inventory_manager, pending_sheet

    root: Path = ctx.obj["root"]
    incoming = root / "queue" / "incoming"
    processing = root / "queue" / "processing"
    rejected = root / "queue" / "rejected"
    db_path, library, _ = _resolve_paths(root)

    # The review sheet lives outside the synced data folder. A sheet
    # left in queue/processing/ by 0.9.3 or earlier is carried over once.
    pending_path = pending_sheet.default_pending_path()
    try:
        carried = pending_sheet.carry_over(
            processing / pending_sheet.PENDING_FILENAME, pending_path,
        )
    except inventory_manager.InventoryLockedError as exc:
        raise click.ClickException(str(exc))
    if carried:
        console.print(
            f"The review sheet has moved out of the synced data folder. "
            f"[bold]{carried}[/bold] waiting row(s) were carried over to "
            f"[cyan]{pending_path}[/cyan]"
        )

    if approve_flag:
        try:
            result = ingest_mod.approve(
                processing, library, db_path,
                actor=actor or _default_actor(),
                auto_push=True,
                pending_path=pending_path,
            )
        except inventory_manager.InventoryLockedError as exc:
            raise click.ClickException(str(exc))
        headline = "yellow" if result.failed else "green"
        console.print(
            f"[{headline}]approve complete[/{headline}] — "
            f"promoted: [bold]{result.promoted}[/bold], "
            f"failed: [bold]{result.failed}[/bold], "
            f"skipped: [bold]{result.skipped}[/bold] (ready=FALSE)"
        )
        if result.promoted:
            console.print(f"  catalogue:    [cyan]{db_path}[/cyan]")
        if result.already_in_catalogue:
            console.print(
                f"  removed [bold]{result.already_in_catalogue}[/bold] "
                f"leftover row(s) from pending.xlsx: already in the "
                f"catalogue, nothing to do"
            )
        if result.pending_deleted:
            console.print("  pending sheet drained and deleted")
        elif result.pending_path.exists():
            console.print(f"  remaining in: [cyan]{result.pending_path}[/cyan]")
        # When rows failed validation, point the steward at the
        # _validation_error column + remind them that ready was
        # flipped back to FALSE (so the row won't auto-retry on the
        # next approve until they re-check the box).
        if result.failed:
            console.print(
                f"  [yellow]→ See the [bold]_validation_error[/bold] "
                f"column in pending.xlsx: it gives the reason and what "
                f"to do. After fixing a row, set [bold]ready[/bold] back "
                f"to [bold]TRUE[/bold] and run `y2y ingest --approve` "
                f"again. If it says to delete the row, delete it."
                f"[/yellow]"
            )
        # Rev 3: surface VTPK reminders for newly-approved VTL rows
        # that don't yet have a VTPK on disk. Non-blocking; reconcile
        # will keep flagging them until the steward acts.
        if result.vtpk_reminders:
            console.print(
                f"[yellow]VTPK needed[/yellow] for "
                f"[bold]{len(result.vtpk_reminders)}[/bold] approved "
                f"row(s) targeted as vector-tile-layer:"
            )
            for rem in result.vtpk_reminders:
                console.print(
                    f"  · {rem.dataset_id}  (from {rem.gpkg_relative_path})"
                )
                console.print(
                    f"    Build VTPK in ArcGIS Pro from this GPKG, save as "
                    f"`{rem.expected_vtpk_path.name}`, drop in "
                    f"`queue/incoming/`, then run `y2y ingest`."
                )
        # Auto-export the rendered xlsx so it stays current.
        if result.promoted:
            _auto_export_xlsx(ctx)
        return

    scan_result = ingest_mod.scan(
        incoming, processing, rejected,
        library_root=library, db_path=db_path,
        actor=actor or _default_actor(),
        pending_path=pending_path,
    )

    console.print(
        f"[green]scan complete[/green] — "
        f"accepted: [bold]{scan_result.accepted}[/bold], "
        f"rejected: [bold]{scan_result.rejected}[/bold]"
    )
    if scan_result.accepted:
        console.print(f"  review sheet: [cyan]{scan_result.pending_path}[/cyan]")
    if scan_result.rejected:
        console.print(f"  rejections:   [cyan]{rejected}[/cyan] (see .rejected.yaml sidecars)")

    # --- external reference layers listed in external_layers.txt ---
    ext = scan_result.external_results
    if ext is not None:
        if ext.added:
            console.print(
                f"[green]external layers added to the review sheet[/green]: "
                f"[bold]{len(ext.added)}[/bold]"
            )
            for item in ext.added:
                console.print(f"  · {item.info.name}  ({item.info.url})")
                if item.note:
                    console.print(f"    {item.note}")
            if not scan_result.accepted:
                console.print(
                    f"  review sheet: [cyan]{scan_result.pending_path}[/cyan]"
                )
        if ext.failed:
            console.print(
                f"[yellow]external layers needing attention[/yellow]: "
                f"[bold]{len(ext.failed)}[/bold] "
                f"(left in external_layers.txt)"
            )
            for address, reason in ext.failed:
                console.print(f"  · {address}: {reason}")

    # --- VTPK ingest results (rev 3) ---
    moved: list = []
    if scan_result.vtpk_results:
        moved = [r for r in scan_result.vtpk_results if r.status == "moved"]
        problems = [r for r in scan_result.vtpk_results if r.status != "moved"]
        if moved:
            console.print(
                f"[green]VTPKs ingested[/green]: [bold]{len(moved)}[/bold]"
            )
            for r in moved:
                console.print(f"  · {r.message}")
        if problems:
            console.print(
                f"[yellow]VTPKs needing attention[/yellow]: "
                f"[bold]{len(problems)}[/bold]"
            )
            for r in problems:
                console.print(f"  · [{r.status}] {r.vtpk_path.name}: {r.message}")

    # Auto-export xlsx if any VTPK ingest moved a file (changelog
    # was appended). Phase 1 scan itself only writes to
    # pending.xlsx, not the catalogue, so we skip auto-export when
    # only source datasets were staged.
    if moved:
        _auto_export_xlsx(ctx)


# --- lifecycle: update / rename / refresh / tombstone -----------------

def _agol_auto_push_enabled() -> bool:
    """True iff the AGOL auto-sync hook is on (the default)."""
    from . import agol_config

    try:
        return bool(agol_config.load_config().auto_push)
    except Exception:
        return False


def _sync_statuses(db_path: Path, dataset_ids: list[str]) -> dict[str, str]:
    """The current ``sync_status`` of each dataset (missing rows left out)."""
    from . import inventory_manager

    if not db_path.exists():
        return {}
    found: dict[str, str] = {}
    for dataset_id in dataset_ids:
        row = inventory_manager.get_dataset(db_path, dataset_id)
        if row is not None:
            found[dataset_id] = row.get("sync_status") or "unpublished"
    return found


def _report_push_stopped(db_path: Path, before: dict[str, str]) -> None:
    """Say so when a push was stopped to protect an edit made on AGOL.

    ``before`` is :func:`_sync_statuses` taken before the command ran.
    A dataset that was not waiting on a pull then and is now was
    stopped by the push guard (``agol_sync._stop_push_for_agol_edit``).
    """
    if not before or not _agol_auto_push_enabled():
        return
    after = _sync_statuses(db_path, list(before))
    for dataset_id, status in after.items():
        if status == "pending_pull" and before.get(dataset_id) != "pending_pull":
            console.print(
                f"  [yellow]not sent to ArcGIS Online[/yellow]: "
                f"{dataset_id} was edited on ArcGIS Online after the last "
                "sync, so nothing there was overwritten. Your change is "
                "saved in the catalogue."
            )
            console.print(
                f"  Review with `y2y agol-sync pull {dataset_id}`, then "
                "`--accept` to keep the ArcGIS Online edit or `--reject` "
                "to overwrite it with the catalogue."
            )


def _confirm_agol_removal(
    db_path: Path, dataset_id: str, *, new_status: str, skip_confirm: bool,
) -> dict | None:
    """Warn and confirm before a status change takes a layer off AGOL.

    Returns the row as it stood before the change when it is linked to
    an AGOL item (so the caller can report the outcome afterwards), or
    None when the dataset is not on AGOL or does not exist. Aborts the
    command, changing nothing, if the steward answers no.
    """
    from . import inventory_manager

    if not db_path.exists():
        return None
    row = inventory_manager.get_dataset(db_path, dataset_id)
    if row is None or not row.get("agol_item_id"):
        return None
    if row.get("status") == "tombstoned":
        return None

    title = row.get("title") or dataset_id
    item_id = row["agol_item_id"]
    console.print(
        f"[yellow]'{title}' is published on ArcGIS Online "
        f"(item {item_id}).[/yellow]"
    )
    if not _agol_auto_push_enabled():
        console.print(
            "  Auto-push is off on this machine, so nothing on ArcGIS "
            "Online changes now. The next `y2y reconcile` "
            + (
                "checks whether the layer is still in use, then deletes "
                "it or keeps it marked Deprecated."
                if new_status == "deprecated"
                else "permanently deletes the layer."
            )
        )
        return row

    if new_status == "deprecated":
        console.print(
            "  Setting it to deprecated checks whether the layer is still "
            "in use: in a web map in the organisation, or requested in "
            "the last six months."
        )
        console.print(
            "  Not in use: the layer and its source item are permanently "
            "deleted from ArcGIS Online. Styling and pop-ups saved on the "
            "layer are lost."
        )
        console.print(
            "  In use: the layer stays, marked Deprecated, and comes up "
            "for a delete-or-snooze decision at the next removal review "
            "(1 April or 1 October)."
        )
    else:
        console.print(
            f"  Setting it to {new_status} permanently deletes that layer "
            "and its source item from ArcGIS Online."
        )
        console.print(
            "  Web maps and apps that use the layer will show it as "
            "broken. Styling and pop-ups saved on the layer are lost."
        )
    if (row.get("sync_status") or "") in ("pending_pull", "conflict"):
        console.print(
            "  Edits made on ArcGIS Online that were not pulled into the "
            "catalogue will be lost."
        )
    if new_status == "deprecated":
        console.print("  The library file and the catalogue row are kept.")
    if not skip_confirm and not click.confirm("Proceed?", default=False):
        console.print("[yellow]aborted[/yellow]: nothing was changed")
        raise click.exceptions.Exit(1)
    return row


def _report_agol_removal(
    db_path: Path, dataset_id: str, before: dict | None,
) -> None:
    """Say what happened on AGOL after a deprecate / tombstone."""
    from . import inventory_manager

    if before is None or not _agol_auto_push_enabled():
        return
    after = inventory_manager.get_dataset(db_path, dataset_id) or {}
    if not after.get("agol_item_id"):
        console.print(
            f"  [green]removed from ArcGIS Online[/green] "
            f"(item {before['agol_item_id']}): not in use"
        )
    elif after.get("agol_removal_review_date"):
        console.print(
            "  [yellow]kept on ArcGIS Online, marked Deprecated[/yellow]: "
            "the layer is still in use. Removal review on "
            f"{after['agol_removal_review_date']}."
        )
        console.print(
            f"  See what uses it with `y2y agol-sync usage {dataset_id}`."
        )
    else:
        console.print(
            "  [yellow]could not remove the layer from ArcGIS Online "
            "right now[/yellow]; it is still live. The next "
            "`y2y reconcile` will retry. See the changelog "
            "for the reason."
        )


@cli.command()
@click.argument("dataset_id")
@click.option(
    "--set", "set_pairs",
    multiple=True,
    help="Field to update, in 'key=value' form. May be repeated.",
)
@click.option(
    "--yes", "skip_confirm",
    is_flag=True,
    help="Skip the confirmation asked before deprecating a dataset that "
         "is published on ArcGIS Online.",
)
@click.option(
    "--actor",
    default=None,
    help="Name to record as the changelog actor. Defaults to $USER.",
)
@click.pass_context
def update(
    ctx: click.Context,
    dataset_id: str,
    set_pairs: tuple[str, ...],
    skip_confirm: bool,
    actor: str | None,
) -> None:
    """Update non-locked fields on an inventory row.

    Setting ``status=deprecated`` on a dataset that is published on
    ArcGIS Online (after a confirmation) deletes its layer there if
    nothing uses it. A layer that is still in a web map, or was
    requested in the last six months, stays and is marked Deprecated
    until the next removal review. The library file and the catalogue
    row are kept. Setting it back to ``active`` publishes it again.
    """
    from . import lifecycle

    if not set_pairs:
        raise click.UsageError("Provide at least one --set key=value")

    fields = _parse_set_pairs(set_pairs)
    db_path, library, _ = _resolve_paths(ctx.obj["root"])

    removal_row = None
    if str(fields.get("status") or "").strip().lower() == "deprecated":
        removal_row = _confirm_agol_removal(
            db_path, dataset_id,
            new_status="deprecated", skip_confirm=skip_confirm,
        )
        if removal_row is not None and removal_row.get("status") == "deprecated":
            removal_row = None  # already deprecated; nothing new to report

    sync_before = _sync_statuses(db_path, [dataset_id])
    try:
        row = lifecycle.update(
            db_path,
            dataset_id=dataset_id, fields=fields,
            actor=actor or _default_actor(),
            library_root=library, auto_push=True,
        )
    except lifecycle.LifecycleError as exc:
        raise click.ClickException(str(exc))

    console.print(
        f"[green]update complete[/green] — "
        f"dataset_id=[bold]{dataset_id}[/bold] fields=[bold]{list(fields)}[/bold]"
    )
    console.print(f"  date_modified: [cyan]{row.get('date_modified')}[/cyan]")
    if row.get("status") == "deprecated":
        _report_agol_removal(db_path, dataset_id, removal_row)
    _report_push_stopped(db_path, sync_before)
    _auto_export_xlsx(ctx)


@cli.command()
@click.argument("dataset_id")
@click.argument("new_path")
@click.option(
    "--actor",
    default=None,
    help="Name to record as the changelog actor. Defaults to $USER.",
)
@click.pass_context
def rename(ctx: click.Context, dataset_id: str, new_path: str, actor: str | None) -> None:
    """Rename/move a file within library/ and update its inventory row."""
    from . import lifecycle

    db_path, library, _ = _resolve_paths(ctx.obj["root"])
    sync_before = _sync_statuses(db_path, [dataset_id])

    try:
        row = lifecycle.rename(
            db_path, library,
            dataset_id=dataset_id, new_path=new_path,
            actor=actor or _default_actor(),
            auto_push=True,
        )
    except lifecycle.LifecycleError as exc:
        raise click.ClickException(str(exc))

    console.print(
        f"[green]rename complete[/green] — "
        f"dataset_id=[bold]{dataset_id}[/bold] file_path=[cyan]{row['file_path']}[/cyan]"
    )
    _report_push_stopped(db_path, sync_before)
    _auto_export_xlsx(ctx)


@cli.command()
@click.argument("dataset_id")
@click.option(
    "--actor",
    default=None,
    help="Name to record as the changelog actor. Defaults to $USER.",
)
@click.pass_context
def refresh(ctx: click.Context, dataset_id: str, actor: str | None) -> None:
    """Re-stat a library file after an in-place edit and update the snapshot.

    The file must still pass canonical validators — refresh refuses to
    record bad state in the inventory.

    For an external layer there is no file: refresh checks that the
    provider's service still answers and, if the layer was due for an
    update, moves the due date on.
    """
    from . import lifecycle

    from . import inventory_manager

    db_path, library, _ = _resolve_paths(ctx.obj["root"])
    before = inventory_manager.get_dataset(db_path, dataset_id) or {}
    sync_before = _sync_statuses(db_path, [dataset_id])

    try:
        row = lifecycle.refresh(
            db_path, library,
            dataset_id=dataset_id, actor=actor or _default_actor(),
            auto_push=True, advance_update_due=True,
        )
    except lifecycle.LifecycleError as exc:
        raise click.ClickException(str(exc))

    console.print(
        f"[green]refresh complete[/green] — "
        f"dataset_id=[bold]{dataset_id}[/bold]"
    )
    console.print(f"  date_modified: [cyan]{row.get('date_modified')}[/cyan]")
    if row.get("next_update_due") != before.get("next_update_due"):
        console.print(
            f"  the dataset was due for an update; next update due: "
            f"[cyan]{str(row.get('next_update_due'))[:10]}[/cyan]"
        )
    _report_push_stopped(db_path, sync_before)
    _auto_export_xlsx(ctx)


@cli.command()
@click.argument("dataset_id")
@click.option(
    "--until",
    default=None,
    help="Date to snooze the reminder to (YYYY-MM-DD). Default: the "
         "dataset's next review date.",
)
@click.option("--reason", default=None, help="Optional reason recorded in the changelog.")
@click.option(
    "--actor",
    default=None,
    help="Name to record as the changelog actor. Defaults to $USER.",
)
@click.pass_context
def snooze(
    ctx: click.Context,
    dataset_id: str,
    until: str | None,
    reason: str | None,
    actor: str | None,
) -> None:
    """Move a dataset's update reminder to a later date.

    Use it when `y2y reconcile` lists a dataset as due for an update
    and there is nothing new to bring in yet. Catalogue only: nothing
    changes on ArcGIS Online.

    Also use it for a deprecated dataset whose layer was kept on ArcGIS
    Online and is listed by `y2y reconcile` under "delete or
    snooze": it keeps the layer until the next removal review
    (1 April or 1 October). `--until` does not apply there.
    """
    from . import lifecycle

    db_path, _, _ = _resolve_paths(ctx.obj["root"])

    try:
        row = lifecycle.snooze(
            db_path,
            dataset_id=dataset_id, actor=actor or _default_actor(),
            until=until, reason=reason,
        )
    except lifecycle.LifecycleError as exc:
        raise click.ClickException(str(exc))

    if row.get("status") == "deprecated":
        console.print(
            f"[green]snoozed[/green] — dataset_id=[bold]{dataset_id}[/bold] "
            f"layer kept on AGOL; next removal review: "
            f"[cyan]{row.get('agol_removal_review_date')}[/cyan]"
        )
    else:
        console.print(
            f"[green]snoozed[/green] — dataset_id=[bold]{dataset_id}[/bold] "
            f"next update due: [cyan]{str(row.get('next_update_due'))[:10]}[/cyan]"
        )
    _auto_export_xlsx(ctx)


@cli.command()
@click.argument("dataset_id")
@click.option("--reason", default=None, help="Optional reason recorded in the changelog.")
@click.option(
    "--actor",
    default=None,
    help="Name to record as the changelog actor. Defaults to $USER.",
)
@click.option(
    "--yes", "skip_confirm",
    is_flag=True,
    help="Skip the confirmation prompts.",
)
@click.pass_context
def tombstone(
    ctx: click.Context,
    dataset_id: str,
    reason: str | None,
    actor: str | None,
    skip_confirm: bool,
) -> None:
    """Soft-delete a row (status=tombstoned) and erase its file from library/.

    If the dataset is published on ArcGIS Online, its layer there is
    removed as well.
    """
    from . import lifecycle

    db_path, library, _ = _resolve_paths(ctx.obj["root"])

    removal_row = _confirm_agol_removal(
        db_path, dataset_id,
        new_status="tombstoned", skip_confirm=True,
    )
    if not skip_confirm and not click.confirm(
        "Tombstone is irreversible — proceed?", default=False,
    ):
        raise click.Abort()

    try:
        lifecycle.tombstone(
            db_path, library,
            dataset_id=dataset_id, actor=actor or _default_actor(), reason=reason,
            auto_push=True,
        )
    except lifecycle.LifecycleError as exc:
        raise click.ClickException(str(exc))

    console.print(
        f"[yellow]tombstoned[/yellow] dataset_id=[bold]{dataset_id}[/bold] "
        "(file deleted, inventory row preserved as audit record)"
    )
    _report_agol_removal(db_path, dataset_id, removal_row)
    _auto_export_xlsx(ctx)


def _print_agol_step(step) -> None:
    """Console summary of the ArcGIS Online part of ``y2y reconcile``."""
    if not step.ran:
        colour = "yellow" if step.problem else "dim"
        console.print(
            f"  [{colour}]ArcGIS Online steps skipped:[/{colour}] "
            f"{step.skipped_reason}"
        )
        return
    report = step.report
    console.print(
        f"  ArcGIS Online: [bold]{len(report.outcomes)}[/bold] rows checked"
    )
    for bucket in (
        "removed_retired", "kept_deprecated", "removal_review_due",
        "pushed", "pulled_flag", "error_retry_ok",
        "would_remove", "would_push",
        "clean_confirmed", "kept_waiting", "remove_failed", "push_failed",
        "error_retry_failed", "skipped",
    ):
        n = report.counts_by_bucket.get(bucket, 0)
        if n:
            colour = "red" if "failed" in bucket else (
                "yellow" if bucket in ("pulled_flag", "removal_review_due")
                else "cyan"
            )
            console.print(f"    [{colour}]{n:3d}[/{colour}]  {bucket}")
    if report.external_unreachable:
        console.print(
            f"    [yellow]{len(report.external_unreachable):3d}[/yellow]  "
            f"external services not responding"
        )
    audit = report.group_audit
    if audit is None:
        return
    if audit.error:
        console.print(
            f"  [yellow]group audit did not run:[/yellow] {audit.error}"
        )
        return
    colour = "yellow" if audit.findings_count else "green"
    console.print(
        f"  group audit ({audit.group_name}): "
        f"[{colour}]{audit.findings_count}[/{colour}] to review — "
        f"{len(audit.untracked_y2y) + len(audit.untracked_outside)} "
        f"layers not in the catalogue, "
        f"{len(audit.pipeline_orphans) + len(audit.should_be_gone)} "
        f"leftover layers, "
        f"{len(audit.not_in_group)} datasets not in the group, "
        f"{len(audit.missing_on_agol)} missing on AGOL"
    )
    if audit.shared_to_group:
        console.print(
            f"  [cyan]shared to the group by this run: "
            f"{len(audit.shared_to_group)}[/cyan]"
        )


# --- reconcile ---------------------------------------------------------

@cli.command()
@click.option("--deep", is_flag=True, help="Recompute SHA-256 checksums instead of stat-only.")
@click.option(
    "--fix-renames",
    is_flag=True,
    help="After reconcile, prompt to confirm and apply each detected rename. Implies --deep.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Change nothing in the catalogue or on ArcGIS Online. The report "
         "shows what a normal run would do.",
)
@click.option(
    "--local",
    is_flag=True,
    help="Skip the ArcGIS Online steps (sync and group audit).",
)
@click.option(
    "--agol",
    "force_agol",
    is_flag=True,
    help="Run the ArcGIS Online steps even though auto-push is off on this "
         "machine (Y2Y_AGOL_AUTO_PUSH=false). Not needed on the steward's "
         "machine.",
)
@click.option(
    "--actor",
    default=None,
    help="Name to record as the changelog actor when applying fixes. Defaults to $USER.",
)
@click.pass_context
def reconcile(
    ctx: click.Context,
    deep: bool,
    fix_renames: bool,
    dry_run: bool,
    local: bool,
    force_agol: bool,
    actor: str | None,
) -> None:
    """The weekly check: files, ArcGIS Online, the Atlas group, updates due.

    Runs every check in order and writes ONE report to
    ``reports/reconcile_<YYYY-MM-DD>.md`` (for example
    reconcile_2026-12-01.md). The report opens with
    a "Needs your attention" list.

    \b
    1. Saves a dated copy of inventory.db to the software folder's
       backups/ folder (the newest 8 are kept).
    2. Compares the library files with the catalogue. Refreshes the
       snapshot of a file that changed but still passes the checks.
    3. Syncs with ArcGIS Online: pushes pending changes, retries
       errors, removes retired layers, and flags layers edited on
       ArcGIS Online.
    4. Audits the Y2Y Conservation Atlas group: every layer in it
       must come from the catalogue (web maps excepted). A catalogue
       dataset missing from the group is shared to it.
    5. Lists the datasets due for an update check.

    The ArcGIS Online connection is checked first. If it is not
    working, the command stops before changing anything: fix the
    connection (`y2y agol-sync login`) and run it again. To run the
    other checks without ArcGIS Online on purpose, pass --local.
    """
    from . import lifecycle, update_tracking, weekly_reconcile

    root: Path = ctx.obj["root"]
    db_path, library, _ = _resolve_paths(root)
    reports = root / "reports"

    if local and force_agol:
        raise click.UsageError("Pass only one of --local / --agol.")
    if fix_renames and dry_run:
        raise click.UsageError(
            "--fix-renames applies changes; it cannot be combined with --dry-run."
        )
    if fix_renames:
        deep = True  # rename detection requires deep mode

    if local:
        run_agol, skip_reason = False, "--local was given"
    elif force_agol or _agol_auto_push_enabled():
        run_agol, skip_reason = True, ""
    else:
        run_agol, skip_reason = False, (
            "auto-push is off on this machine (Y2Y_AGOL_AUTO_PUSH=false); "
            "pass --agol to include them"
        )

    actor_name = actor or _default_actor()
    try:
        weekly = weekly_reconcile.run(
            library, db_path, reports,
            actor=actor_name, deep=deep, dry_run=dry_run,
            agol=run_agol, agol_skip_reason=skip_reason,
        )
    except weekly_reconcile.AgolUnavailableError as exc:
        raise click.ClickException(
            f"Could not connect to ArcGIS Online, so the weekly check did "
            f"not run and nothing was changed.\n  Reason: {exc}\n"
            f"  Fix the connection (check the internet, then "
            f"`y2y agol-sync login`) and run `y2y reconcile` again.\n"
            f"  To run only the checks that do not need ArcGIS Online, "
            f"use `y2y reconcile --local`."
        )
    result = weekly.files

    mode = "deep" if deep else "fast"
    if dry_run:
        mode += ", dry run: nothing changed"
    headline = "green" if not weekly.attention else "yellow"
    console.print(
        f"[{headline}]reconcile complete[/{headline}] (mode: {mode}) — "
        f"library files: [bold]{result.library_files}[/bold], "
        f"inventory rows: [bold]{result.inventory_rows}[/bold]"
    )
    console.print(
        f"  orphans: [bold]{len(result.orphans)}[/bold], "
        f"ghosts: [bold]{len(result.ghosts)}[/bold], "
        f"drift: [bold]{len(result.drift)}[/bold], "
        f"schema violations: [bold]{len(result.schema_violations)}[/bold], "
        f"renames: [bold]{len(result.renames)}[/bold]"
    )
    # Rev 3: VTPK invariants for vector-tile-layer rows.
    if result.vtpk_missing or result.vtpk_stale or result.vtpk_orphan:
        console.print(
            f"  VTPK missing: [bold]{len(result.vtpk_missing)}[/bold], "
            f"VTPK stale: [bold]{len(result.vtpk_stale)}[/bold], "
            f"VTPK orphan: [bold]{len(result.vtpk_orphan)}[/bold]"
        )
    if result.auto_resolved:
        console.print(
            f"  [dim]auto-resolved drift: {len(result.auto_resolved)} "
            f"(snapshot refreshed; see changelog)[/dim]"
        )
    _print_agol_step(weekly.agol)
    if result.updates.due:
        console.print(
            f"  [yellow]updates due: {len(result.updates.due)}[/yellow] "
            f"(reminder; see the report, then `y2y snooze` or update each one)"
        )
    if result.updates.upcoming:
        console.print(
            f"  [dim]updates due in the next {update_tracking.UPCOMING_DAYS} "
            f"days: {len(result.updates.upcoming)}[/dim]"
        )
    if weekly.backup.path is not None:
        console.print(f"  [dim]catalogue backup: {weekly.backup.path}[/dim]")
    elif weekly.backup.failed:
        console.print(
            f"  [yellow]catalogue backup failed:[/yellow] {weekly.backup.note}"
        )
    if weekly.attention:
        console.print(
            f"  [yellow]needs your attention: {len(weekly.attention)}[/yellow] "
            f"(listed at the top of the report)"
        )
    console.print(f"  report: [cyan]{weekly.report_path}[/cyan]")

    # Reconcile mutates the catalogue when it auto-resolves drift via
    # lifecycle.refresh, and when the ArcGIS Online step runs.
    # Auto-export so the rendered xlsx picks up the changes.
    if not dry_run and (result.auto_resolved or weekly.agol.ran):
        _auto_export_xlsx(ctx)

    if not fix_renames:
        return

    if not result.renames:
        console.print("[green]no rename candidates to confirm[/green]")
        return

    console.print()
    console.print(f"[bold]Confirm {len(result.renames)} rename candidate(s):[/bold]")
    actor_name = actor or _default_actor()
    applied = 0
    skipped = 0

    for finding in result.renames:
        if "→" not in finding.path:
            continue
        old_str, new_str = (s.strip() for s in finding.path.split("→", 1))

        console.print(f"  [cyan]{finding.dataset_id}[/cyan]: {old_str} → {new_str}")
        if not click.confirm("  apply this rename?", default=False):
            skipped += 1
            continue
        try:
            lifecycle.rename(
                db_path, library,
                dataset_id=finding.dataset_id or "",
                new_path=new_str, actor=actor_name,
            )
            applied += 1
        except lifecycle.LifecycleError as exc:
            console.print(f"  [red]failed:[/red] {exc}")
            skipped += 1

    console.print(
        f"[green]fix-renames done[/green] — applied: [bold]{applied}[/bold], "
        f"skipped: [bold]{skipped}[/bold]"
    )
    if applied:
        _auto_export_xlsx(ctx)


# --- export-xlsx -------------------------------------------------------

@cli.command("apply-edits")
@click.option(
    "--dry-run",
    is_flag=True,
    help="List the changes and stop. Nothing is changed.",
)
@click.option(
    "--yes", "skip_confirm",
    is_flag=True,
    help="Apply without asking for confirmation.",
)
@click.option(
    "--actor",
    default=None,
    help="Name to record as the changelog actor. Defaults to $USER.",
)
@click.pass_context
def apply_edits(
    ctx: click.Context, dry_run: bool, skip_confirm: bool, actor: str | None,
) -> None:
    """Bring edits made in inventory.xlsx into the catalogue.

    Edit the blue and orange columns of ``inventory/inventory.xlsx`` for
    as many datasets as needed, save, close Excel, then run this. It
    lists every change and asks before applying. Each change goes
    through the same checks as ``y2y update``; if any value is not
    valid, nothing is applied. The catalogue is backed up first.
    """
    from . import export_xlsx, inventory_manager, migrate, sheet_edits

    db_path, library, xlsx_path = _resolve_paths(ctx.obj["root"])
    if not db_path.exists():
        raise click.ClickException(f"catalogue not found at {db_path}.")

    try:
        plan = sheet_edits.build_plan(db_path, xlsx_path)
    except (sheet_edits.SheetEditError, inventory_manager.InventoryLockedError) as exc:
        raise click.ClickException(str(exc))

    for note in plan.ignored:
        console.print(f"[dim]ignored[/dim]  {note}", markup=True, highlight=False)
    for note in plan.conflicts:
        console.print(f"[yellow]conflict[/yellow] {note}", highlight=False)
    if plan.errors:
        for note in plan.errors:
            console.print(f"[red]error[/red]    {note}", highlight=False)
        raise click.ClickException(
            f"{len(plan.errors)} problem(s) found, so nothing was changed. "
            f"Fix the cells in {xlsx_path.name} and run `y2y apply-edits` again."
        )
    if not plan.edits:
        console.print("[green]no edits to apply[/green]; the catalogue is unchanged")
        if plan.conflicts and not dry_run:
            # The conflicting cells were reported; show the current values.
            export_xlsx.export(db_path, xlsx_path, discard_edits=True)
        return

    for edit in plan.edits:
        console.print(
            f"[bold]{edit.title or edit.dataset_id}[/bold] ({edit.dataset_id})",
            highlight=False,
        )
        for change in edit.changes:
            console.print(
                f"  {change.field}: {change.old!r} → {change.new!r}",
                highlight=False,
            )
    summary = f"{plan.change_count} change(s) to {len(plan.edits)} dataset(s)"
    if dry_run:
        console.print(f"[cyan]dry run[/cyan]: {summary}; nothing was changed")
        return

    # Deprecating a published dataset can delete its layer: spell it out.
    removal_rows = {
        edit.dataset_id: _confirm_agol_removal(
            db_path, edit.dataset_id, new_status="deprecated", skip_confirm=True,
        )
        for edit in plan.edits if edit.retires_agol_layer
    }
    if not skip_confirm and not click.confirm(f"Apply {summary}?", default=False):
        console.print("[yellow]aborted[/yellow]: nothing was changed")
        raise click.exceptions.Exit(1)

    try:
        backup_path = migrate.backup_catalogue(db_path, label="before-apply-edits")
    except Exception as exc:
        raise click.ClickException(
            f"the backup could not be made, so nothing was changed: {exc}"
        )
    sync_before = _sync_statuses(
        db_path, [edit.dataset_id for edit in plan.edits],
    )
    try:
        applied = sheet_edits.apply_plan(
            db_path, plan,
            actor=actor or _default_actor(),
            library_root=library, auto_push=True,
        )
    except sheet_edits.SheetEditError as exc:
        raise click.ClickException(
            f"{exc} The catalogue as it was before is saved at {backup_path}."
        )

    console.print(
        f"[green]apply-edits complete[/green] — {summary} "
        f"(backup: {backup_path})"
    )
    for edit in applied:
        if edit.dataset_id in removal_rows:
            _report_agol_removal(db_path, edit.dataset_id, removal_rows[edit.dataset_id])
    _report_push_stopped(db_path, sync_before)
    try:
        export_xlsx.export(db_path, xlsx_path, discard_edits=True)
    except Exception as exc:
        console.print(
            f"[yellow]inventory.xlsx could not be refreshed[/yellow] ({exc}). "
            f"Run `y2y export-xlsx --discard-edits`."
        )


@cli.command("export-xlsx")
@click.option(
    "--out",
    "out_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Output xlsx path. Defaults to inventory/inventory.xlsx under --root.",
)
@click.option(
    "--discard-edits",
    is_flag=True,
    help="Rewrite the sheet even if it has edits that were never applied "
         "with `y2y apply-edits`. Those edits are lost.",
)
@click.pass_context
def export_xlsx_cmd(
    ctx: click.Context, out_path: Path | None, discard_edits: bool,
) -> None:
    """Render the SQLite catalogue as inventory.xlsx.

    The xlsx is a steward-friendly view; it is **not** a source of
    truth. Edits to its blue and orange columns reach the catalogue
    only through ``y2y apply-edits``. A sheet with edits that have not
    been applied is left alone unless ``--discard-edits`` is given.
    """
    from . import export_xlsx, inventory_manager

    db_path, _, default_xlsx = _resolve_paths(ctx.obj["root"])
    target = out_path or default_xlsx

    if not db_path.exists():
        raise click.ClickException(
            f"catalogue not found at {db_path}. "
            f"Run pipeline/migrations/001_xlsx_to_sqlite.py first."
        )

    try:
        n_rows, n_log = export_xlsx.export(
            db_path, target, discard_edits=discard_edits,
        )
    except (
        inventory_manager.InventoryLockedError, export_xlsx.UnappliedEditsError,
    ) as exc:
        raise click.ClickException(str(exc))

    console.print(
        f"[green]export-xlsx complete[/green] — "
        f"datasets: [bold]{n_rows}[/bold], "
        f"changelog: [bold]{n_log}[/bold]"
    )
    console.print(f"  wrote: [cyan]{target}[/cyan]")
    console.print(
        "  [dim]This file is regenerated; it is not the source of truth.[/dim]"
    )


# --- agol-sync ---------------------------------------------------------
#
# AGOL integration sub-group. See DESIGN.md §15 for the design.
#
# Phase A ships login + init-categories + status (read-only). Phase B
# adds push. Phase C adds adopt + reconcile + auto-sync triggers.
# Phase D adds pull + conflict. Phase E adds unpublish.

@cli.group("agol-sync")
def agol_sync_group() -> None:
    """Catalogue ↔ ArcGIS Online integration commands."""


@agol_sync_group.command("login")
def agol_sync_login() -> None:
    """Interactive OAuth login; saves profile for subsequent agol-sync runs.

    Requires the OAuth client_id of your Y2Y AGOL app to be set in
    the environment variable ``Y2Y_AGOL_CLIENT_ID`` (or in
    ``~/.y2y/agol_config.yaml``). The browser will open for the
    consent flow once; thereafter credentials are cached at
    ``~/.arcgis/profile_y2y``.
    """
    from . import agol_config, agol_sync

    cfg = agol_config.load_config()
    try:
        gis = agol_sync.login_interactive(cfg)
    except agol_sync.AgolAuthError as exc:
        raise click.ClickException(str(exc))

    user = getattr(gis, "users", None)
    me = user.me if user else None
    console.print(
        f"[green]agol-sync login complete[/green] — "
        f"profile [bold]{cfg.profile_name}[/bold] cached"
    )
    if me is not None:
        console.print(f"  authenticated as: [cyan]{me.username}[/cyan] ({me.fullName})")
        console.print(f"  org: [cyan]{getattr(me, 'orgId', 'unknown')}[/cyan]")


@agol_sync_group.command("init-categories")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would change but don't write to AGOL.",
)
@click.option(
    "--yes", "skip_confirm",
    is_flag=True,
    help="Skip the confirmation prompt (use for scripting).",
)
def agol_sync_init_categories(dry_run: bool, skip_confirm: bool) -> None:
    """Rewrite the AGOL org's category schema to match the catalogue typology.

    Builds the canonical schema from pipeline/taxonomy.py (10 top-level
    categories + 7 Species subcategories) and writes it to the org.
    Any pre-existing categories not in the canonical typology are
    orphaned — items tagged with them lose those tags.

    Requires org-admin privileges. Confirms before writing unless
    ``--yes`` is passed. Use ``--dry-run`` to preview the diff without
    making changes.
    """
    from . import agol_config, agol_sync

    cfg = agol_config.load_config()
    try:
        gis = agol_sync.get_gis(cfg)
        # First do a dry-run probe so we can show the diff.
        diff = agol_sync.ensure_org_categories(gis, cfg, apply=False)
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))

    if not diff.will_add and not diff.will_orphan:
        console.print(
            "[green]AGOL category schema already matches the catalogue typology[/green] "
            "— no changes needed"
        )
        return

    # Show the proposed diff.
    console.print("[bold]Proposed AGOL category schema changes:[/bold]")
    if diff.will_add:
        console.print(f"  [green]+ {len(diff.will_add)} to add:[/green]")
        for c in diff.will_add:
            console.print(f"      + {c}")
    if diff.will_orphan:
        console.print(
            f"  [red]- {len(diff.will_orphan)} to orphan "
            f"(items tagged with these will lose those tags):[/red]"
        )
        for c in diff.will_orphan:
            console.print(f"      - {c}")
    if diff.unchanged:
        console.print(
            f"  [dim]= {len(diff.unchanged)} unchanged: "
            f"{', '.join(diff.unchanged)}[/dim]"
        )

    if dry_run:
        console.print()
        console.print("[yellow]--dry-run: not writing[/yellow]")
        return

    console.print()
    if not skip_confirm and not click.confirm(
        "Rewrite the AGOL category schema with these changes?",
        default=False,
    ):
        console.print("[yellow]aborted[/yellow]")
        return

    try:
        applied = agol_sync.ensure_org_categories(gis, cfg, apply=True)
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))

    console.print(
        f"[green]wrote AGOL category schema[/green] — "
        f"added {len(applied.will_add)}, orphaned {len(applied.will_orphan)}"
    )


@agol_sync_group.command("status")
@click.option(
    "--deep",
    is_flag=True,
    help=(
        "Also query AGOL for each linked item's modified timestamp "
        "and flag rows where AGOL has drifted past the catalogue's "
        "last_synced_at."
    ),
)
@click.pass_context
def agol_sync_status(ctx: click.Context, deep: bool) -> None:
    """Show catalogue ↔ AGOL sync state for every active dataset."""
    from . import agol_config, agol_sync, inventory_manager

    db_path, _, _ = _resolve_paths(ctx.obj["root"])
    cfg = agol_config.load_config()

    rows = inventory_manager.load_inventory(db_path)
    active = [r for r in rows if r.get("status") == "active"]

    from collections import Counter
    counts = Counter(r.get("sync_status") for r in active)

    console.print(
        f"[bold]Catalogue ↔ AGOL status[/bold] — "
        f"{len(active)} active dataset(s)"
    )
    for status, n in sorted(counts.items(), key=lambda x: (x[0] or "")):
        console.print(f"  {n:3d}  {status}")
    console.print()
    # Show per-target breakdown so the steward can see how many of
    # each kind will be published when sync fires.
    target_counts = Counter(r.get("agol_format") for r in active)
    console.print("[bold]By agol_format:[/bold]")
    for target, n in sorted(target_counts.items(), key=lambda x: (x[0] or "")):
        console.print(f"  {n:3d}  {target}")

    due = [r for r in rows if agol_sync.is_due_for_removal(r)]
    if due:
        console.print()
        console.print(
            f"[yellow]{len(due)} deprecated / tombstoned dataset(s) still "
            f"on AGOL[/yellow]; the next `y2y reconcile` "
            f"deals with them:"
        )
        for r in due:
            console.print(
                f"  {r['dataset_id']}  {r.get('status')}  "
                f"item={r.get('agol_item_id')}"
            )

    kept = [r for r in rows if agol_sync.is_kept_deprecated(r)]
    if kept:
        console.print()
        console.print(
            f"[yellow]{len(kept)} deprecated dataset(s) kept on AGOL, "
            f"marked Deprecated, because the layer is still in use:[/yellow]"
        )
        for r in kept:
            due_now = agol_sync.is_removal_review_due(r)
            console.print(
                f"  {r['dataset_id']}  item={r.get('agol_item_id')}  "
                f"removal review {r.get('agol_removal_review_date')}"
                + ("  [red](due: delete or snooze)[/red]" if due_now else "")
            )

    if not deep:
        return

    # Deep mode: for every row that already has an agol_item_id,
    # fetch the AGOL item's modified timestamp and compare against
    # last_synced_at.
    linked = [r for r in active if r.get("agol_item_id")]
    if not linked:
        console.print()
        console.print(
            "[dim]--deep: no rows with agol_item_id yet; nothing to query[/dim]"
        )
        return

    try:
        gis = agol_sync.get_gis(cfg)
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))

    console.print()
    console.print(
        f"[bold]--deep: AGOL modified-timestamp check on "
        f"{len(linked)} linked row(s):[/bold]"
    )
    pull_candidates: list[agol_sync.PullCandidate] = []
    for row in linked:
        item_id = row["agol_item_id"]
        last_synced = row.get("last_synced_at")
        try:
            item = gis.content.get(item_id)
        except Exception as exc:  # pragma: no cover — defensive
            console.print(
                f"  [red]ERROR[/red] {row['dataset_id']} item={item_id}: {exc}"
            )
            continue
        if item is None:
            console.print(
                f"  [yellow]MISSING ON AGOL[/yellow] {row['dataset_id']} "
                f"item={item_id} (item was deleted or revoked)"
            )
            continue
        # AGOL's `modified` is a Unix millisecond timestamp.
        agol_modified = _format_agol_timestamp(getattr(item, "modified", None))
        marker = ""
        if last_synced and agol_modified and agol_modified > last_synced:
            marker = "  [bold yellow]DRIFTED ON AGOL[/bold yellow]"
            pull_candidates.append(agol_sync.PullCandidate(
                dataset_id=row["dataset_id"],
                agol_item_id=item_id,
                title=row.get("title") or "",
                last_synced_at=last_synced,
                agol_modified_at=agol_modified,
            ))
        console.print(
            f"  {row['dataset_id']}  last_synced={last_synced or '—'}  "
            f"agol_modified={agol_modified or '—'}{marker}"
        )

    if pull_candidates:
        console.print()
        console.print(
            f"[yellow]{len(pull_candidates)} row(s) need a pull "
            f"(Phase D — `y2y agol-sync pull <id>`)[/yellow]"
        )


def _format_agol_timestamp(ms: int | None) -> str | None:
    """AGOL's item.modified is Unix ms; render as ISO-8601 Z to match catalogue."""
    if ms is None:
        return None
    from datetime import datetime, timezone
    return (
        datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


# --- agol-sync push ----------------------------------------------------

_VALID_TARGETS = ("feature-layer", "vector-tile-layer", "imagery-layer")


@agol_sync_group.command("push")
@click.argument("dataset_id", required=False)
@click.option(
    "--all-dirty",
    is_flag=True,
    help="Push every row whose sync_status='pending_push' (no <dataset_id> argument).",
)
@click.option(
    "--all-unpublished",
    "all_unpublished",
    is_flag=True,
    help="Push every row whose sync_status='unpublished' — the initial "
         "bulk publish of the backlog (no <dataset_id> argument).",
)
@click.option(
    "--target",
    type=click.Choice(_VALID_TARGETS),
    default=None,
    help=(
        "Override the row's persisted agol_format for this one invocation. "
        "Use for ad-hoc testing; for durable per-dataset changes use "
        "`y2y update <id> --set agol_format=...`. Not allowed with batch flags."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be pushed without contacting AGOL.",
)
@click.option(
    "--actor",
    default=None,
    help="Name recorded in the changelog. Defaults to $USER.",
)
@click.pass_context
def agol_sync_push(
    ctx: click.Context,
    dataset_id: str | None,
    all_dirty: bool,
    all_unpublished: bool,
    target: str | None,
    dry_run: bool,
    actor: str | None,
) -> None:
    """Push a single dataset (or a batch) to AGOL.

    \b
    USAGE:
      y2y agol-sync push <dataset_id>             — push one row
      y2y agol-sync push --all-dirty              — push every pending_push row
      y2y agol-sync push --all-unpublished        — initial bulk publish of the backlog
      y2y agol-sync push <id> --dry-run           — preview without contacting AGOL
      y2y agol-sync push <id> --target vector-tile-layer
                                                  — ad-hoc target override
      y2y agol-sync push --all-unpublished --dry-run

    The publish target for each row comes from the catalogue's
    `agol_format` column unless overridden via --target. Every
    dataset is shared to the organisation and the Y2Y Conservation
    Atlas group.
    """
    from . import agol_config, agol_sync

    if all_dirty and all_unpublished:
        raise click.UsageError(
            "Pass only one of --all-dirty / --all-unpublished."
        )
    batch = all_dirty or all_unpublished
    if batch and dataset_id is not None:
        raise click.UsageError(
            "Cannot combine <dataset_id> argument with a batch flag "
            "(--all-dirty / --all-unpublished)."
        )
    if batch and target is not None:
        raise click.UsageError(
            "--target is per-row; not allowed with a batch flag. "
            "Use `y2y update <id> --set agol_format=...` to make a "
            "persistent change to a row's target."
        )
    if not batch and dataset_id is None:
        raise click.UsageError(
            "Either give a <dataset_id> or pass --all-dirty / "
            "--all-unpublished."
        )

    db_path, library, _ = _resolve_paths(ctx.obj["root"])
    cfg = agol_config.load_config()
    actor_name = actor or _default_actor()
    cache_dir = ctx.obj["root"] / ".y2y"

    try:
        gis = agol_sync.get_gis(cfg)
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))

    if batch:
        batch_fn = (
            agol_sync.push_all_dirty if all_dirty
            else agol_sync.push_all_unpublished
        )
        results = batch_fn(
            db_path, gis, cfg,
            library_root=library, actor=actor_name,
            dry_run=dry_run,
        )
        _print_push_results(results, dry_run=dry_run)
        # Auto-export if any row actually mutated the catalogue.
        if not dry_run and any(r.error is None for r in results):
            _auto_export_xlsx(ctx)
        return

    # Single-row push.
    try:
        result = agol_sync.push(
            db_path, dataset_id, gis, cfg,
            library_root=library, actor=actor_name,
            target_override=target,
            dry_run=dry_run, cache_dir=cache_dir,
        )
    except agol_sync.AgolToolingError as exc:
        # arcpy missing; surface as a click error with the SDK's
        # clear instructions.
        raise click.ClickException(str(exc))
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))

    _print_push_results([result], dry_run=dry_run)
    # push mutates the catalogue's agol_item_id / sync_status /
    # last_synced_at; auto-export so the xlsx view reflects it.
    # Dry-runs don't mutate, skip.
    if not dry_run:
        _auto_export_xlsx(ctx)


def _print_push_results(results, *, dry_run: bool) -> None:
    """Render a per-result line for `y2y agol-sync push` output."""
    if not results:
        console.print("[yellow]no rows to push[/yellow]")
        return

    from . import agol_sync

    stopped = [
        r for r in results
        if r.error is None and r.note.startswith(agol_sync.PUSH_STOPPED_PREFIX)
    ]
    n_ok = sum(1 for r in results if r.error is None) - len(stopped)
    n_err = len(results) - n_ok - len(stopped)

    if dry_run:
        console.print(
            f"[bold]Dry-run: would push {len(results)} row(s)[/bold]"
        )
    else:
        headline = "green" if n_err == 0 and not stopped else "yellow"
        console.print(
            f"[{headline}]push complete[/{headline}] — "
            f"ok: [bold]{n_ok}[/bold], failed: [bold]{n_err}[/bold]"
            + (
                f", not sent (edited on ArcGIS Online): "
                f"[bold]{len(stopped)}[/bold]" if stopped else ""
            )
        )

    for r in results:
        if r in stopped:
            console.print(
                f"  [yellow]![/yellow] {r.dataset_id}: {r.note}",
                highlight=False,
            )
        elif r.error:
            console.print(
                f"  [red]✗[/red] {r.dataset_id}: {r.error}"
            )
        else:
            marker = "[dim](dry-run)[/dim]" if dry_run else ""
            console.print(
                f"  [green]✓[/green] {r.dataset_id} → "
                f"item={r.agol_item_id or '—'}  status={r.sync_status_after}  {marker}"
            )
            if dry_run and r.note:
                # Indent the multi-line dry-run plan.
                for line in r.note.splitlines():
                    console.print(f"      {line}")


@agol_sync_group.command("adopt")
@click.argument("dataset_id")
@click.option(
    "--actor", default=None,
    help="Name to record as the changelog actor. Defaults to $USER.",
)
@click.pass_context
def agol_sync_adopt(
    ctx: click.Context, dataset_id: str, actor: str | None,
) -> None:
    """Bring one pre-existing AGOL item under catalogue sync management.

    For a row whose ``agol_item_id`` is set but ``sync_status`` is
    still ``'unpublished'`` (typically published to AGOL manually
    before this integration existed), fetch the AGOL item and diff
    it against the catalogue field-by-field. Mark the row
    ``'clean'`` (no drift) or ``'conflict'`` (drift; resolve via
    Phase D pull). Adoption never mutates AGOL.

    Migration 009 runs this same logic across every adoption
    candidate at once. Use this ad-hoc command for one-off rows
    that get an ``agol_item_id`` later (e.g. a steward manually
    publishes another item and wires it into the catalogue).
    """
    from . import agol_config, agol_sync

    db_path, _, _ = _resolve_paths(ctx.obj["root"])
    cfg = agol_config.load_config()

    try:
        gis = agol_sync.get_gis(cfg)
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))

    try:
        result = agol_sync.adopt_row(
            db_path, dataset_id, gis, cfg,
            actor=actor or _default_actor(),
        )
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))

    colour = "green" if result.sync_status_after == "clean" else "yellow"
    console.print(
        f"[{colour}]adopt complete[/{colour}] — "
        f"{result.dataset_id} → sync_status={result.sync_status_after}"
    )
    console.print(f"  {result.note}")
    _auto_export_xlsx(ctx)


@agol_sync_group.command("pull")
@click.argument("dataset_id", required=False)
@click.option(
    "--all-pending", "all_pending", is_flag=True,
    help="Every layer that is waiting on a pull. Alone: show what "
         "changed on ArcGIS Online for each. With --accept: keep the "
         "ArcGIS Online edits for all of them, after one confirmation. "
         "Cannot be combined with a dataset_id or with --reject.",
)
@click.option(
    "--accept", "accept", is_flag=True,
    help="Absorb AGOL's drifted text fields into the catalogue "
         "(title / summary / description / tags / acknowledgements / "
         "terms_of_use). The description is stored with simple "
         "formatting marks; styling the catalogue cannot hold is listed "
         "first and removed from ArcGIS Online once you confirm. The "
         "`categories` diff is filesystem-bound "
         "and skipped with an internal_notes annotation; change the "
         "category with `y2y rename` if needed. Marks sync_status='clean'.",
)
@click.option(
    "--reject", "reject", is_flag=True,
    help="Re-push catalogue values to AGOL, overwriting whatever "
         "drifted there. Flips sync_status to pending_push first and "
         "delegates to push().",
)
@click.option(
    "--yes", "-y", "skip_confirm", is_flag=True,
    help="With --accept: do not ask for confirmation.",
)
@click.option(
    "--actor", default=None,
    help="Name to record as the changelog actor. Defaults to $USER.",
)
@click.pass_context
def agol_sync_pull(
    ctx: click.Context,
    dataset_id: str | None,
    all_pending: bool,
    accept: bool,
    reject: bool,
    skip_confirm: bool,
    actor: str | None,
) -> None:
    """Pull AGOL state back into the catalogue.

    Three single-row modes (gated by --accept / --reject):

    \b
    * No flag (default):     fetch + diff + mark sync_status='conflict',
                             log structured diff for steward review.
    * --accept:              catalogue absorbs AGOL's text-field values.
    * --reject:              re-push catalogue values to AGOL.

    Batch mode (--all-pending): iterates every pending_pull row and
    surfaces its diff. Add --accept to keep the ArcGIS Online edits for
    every waiting layer after one confirmation.

    --accept first lists what will change, including any description
    styling the catalogue cannot hold (colour, font size, underline,
    images, tables). That styling is removed from ArcGIS Online.
    """
    from . import agol_config, agol_sync

    if accept and reject:
        raise click.UsageError("--accept and --reject are mutually exclusive")
    if all_pending and reject:
        raise click.UsageError(
            "--all-pending cannot be combined with --reject. Overwrite "
            "ArcGIS Online one layer at a time with `pull <id> --reject`."
        )
    if all_pending and dataset_id:
        raise click.UsageError(
            "--all-pending and a dataset_id argument are mutually exclusive"
        )
    if not all_pending and not dataset_id:
        raise click.UsageError(
            "either pass a dataset_id or use --all-pending"
        )

    db_path, library, _ = _resolve_paths(ctx.obj["root"])
    cfg = agol_config.load_config()
    try:
        gis = agol_sync.get_gis(cfg)
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))

    resolution: str | None = None
    if accept:
        resolution = "accept_agol"
    elif reject:
        resolution = "reject_agol"

    actor_name = actor or _default_actor()

    if accept:
        # Show what accepting will change, and what styling is lost,
        # before anything is written. One confirmation covers the batch.
        try:
            previews = agol_sync.preview_accept(
                db_path, gis, None if all_pending else [dataset_id],
            )
        except agol_sync.AgolError as exc:
            raise click.ClickException(str(exc))
        to_accept = [p for p in previews if p.fields and not p.error]
        for p in previews:
            if p.error:
                console.print(
                    f"[red]{p.dataset_id}[/red] {p.title}: {p.error}",
                    highlight=False,
                )
            elif p.fields:
                console.print(
                    f"[bold]{p.dataset_id}[/bold] {p.title}: takes "
                    f"{', '.join(p.fields)} from ArcGIS Online",
                    highlight=False,
                )
                if p.dropped_styling:
                    console.print(
                        "  [yellow]description styling that will be "
                        "removed[/yellow]: "
                        + ", ".join(p.dropped_styling),
                        highlight=False,
                    )
        if all_pending and not to_accept:
            console.print(
                "[green]nothing to accept[/green]: no layer is waiting "
                "on a pull with a difference."
            )
        if to_accept:
            if any(p.dropped_styling for p in to_accept):
                console.print(
                    "The words are kept. Only the styling listed above is "
                    "removed, in the catalogue and on ArcGIS Online."
                )
            question = (
                f"Accept the ArcGIS Online edits for {len(to_accept)} "
                "layer(s)?" if all_pending
                else "Accept the ArcGIS Online edits for this layer?"
            )
            if not skip_confirm and not click.confirm(question, default=False):
                console.print("[yellow]aborted[/yellow]: nothing was changed")
                raise click.exceptions.Exit(1)

    if all_pending:
        results = agol_sync.pull_all_pending(
            db_path, gis, cfg,
            library_root=library, actor=actor_name,
            resolution=resolution,
        )
        if not results:
            console.print(
                "[green]pull --all-pending complete[/green] — "
                "no layer is waiting on a pull."
            )
            return
        console.print(
            f"[green]pull --all-pending complete[/green] — "
            f"[bold]{len(results)}[/bold] row(s) "
            + ("accepted:" if accept else "surfaced:")
        )
        for r in results:
            colour = "red" if r.error else (
                "yellow" if r.sync_status_after == "conflict" else "cyan"
            )
            console.print(
                f"  [{colour}]{r.dataset_id}[/{colour}] → "
                f"{r.sync_status_after}: {r.note}"
            )
        _auto_export_xlsx(ctx)
        return

    # Single-row mode.
    try:
        result = agol_sync.pull(
            db_path, dataset_id, gis, cfg,
            library_root=library, actor=actor_name,
            resolution=resolution,
        )
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))

    colour = (
        "red" if result.error else
        "green" if result.sync_status_after == "clean" else
        "yellow"
    )
    console.print(
        f"[{colour}]pull complete[/{colour}] — "
        f"{result.dataset_id} → sync_status={result.sync_status_after}"
    )
    console.print(f"  {result.note}")
    _auto_export_xlsx(ctx)


@agol_sync_group.command("usage")
@click.argument("dataset_id")
@click.pass_context
def agol_sync_usage(ctx: click.Context, dataset_id: str) -> None:
    """Show whether a dataset's AGOL layer is still being used.

    Lists the web maps and scenes in the organisation that contain the
    layer, and the number of requests it received in the last six
    months. Read-only: nothing changes in the catalogue or on AGOL.
    Sign in as an administrator, or only the maps shared with you are
    scanned.

    This is the check that decides, when a dataset is deprecated,
    whether its layer is deleted or kept marked Deprecated.
    """
    from . import agol_config, agol_sync, agol_usage, inventory_manager

    db_path, _, _ = _resolve_paths(ctx.obj["root"])
    row = inventory_manager.get_dataset(db_path, dataset_id)
    if row is None:
        raise click.ClickException(f"dataset_id {dataset_id!r} not in catalogue")
    if not row.get("agol_item_id"):
        raise click.ClickException(
            f"dataset {dataset_id!r} is not published on ArcGIS Online"
        )
    cfg = agol_config.load_config()
    try:
        gis = agol_sync.get_gis(cfg)
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))
    item = gis.content.get(row["agol_item_id"])
    if item is None:
        raise click.ClickException(
            f"AGOL item {row['agol_item_id']!r} no longer exists"
        )

    usage = agol_usage.check_usage(gis, item)
    console.print(
        f"[bold]{row.get('title') or dataset_id}[/bold] "
        f"(item {row['agol_item_id']})"
    )
    if usage.web_maps:
        console.print(f"  In {len(usage.web_maps)} web map(s):")
        for m in usage.web_maps:
            console.print(f"    {m.title}  (owner {m.owner}, item {m.item_id})")
    else:
        console.print(
            f"  In no web map ({usage.maps_scanned} scanned)."
        )
    if usage.requests is None:
        console.print(
            f"  Requests in the last {agol_usage.USAGE_WINDOW_WORDS}: unknown"
        )
    else:
        console.print(
            f"  Requests in the last {agol_usage.USAGE_WINDOW_WORDS}: "
            f"{usage.requests}"
        )
    for problem in usage.problems:
        console.print(f"  [yellow]could not check fully:[/yellow] {problem}")
    verdict = (
        "[yellow]in use[/yellow]" if usage.in_use else "[green]not in use[/green]"
    )
    console.print(f"  Verdict: {verdict}")
    if row.get("agol_removal_review_date"):
        console.print(
            f"  Removal review: {row['agol_removal_review_date']}"
        )


@agol_sync_group.command("unpublish")
@click.argument("dataset_id")
@click.option(
    "--actor", default=None,
    help="Name to record as the changelog actor. Defaults to $USER.",
)
@click.confirmation_option(
    prompt="Permanently delete this dataset's AGOL item(s)? The "
           "catalogue row and library file are kept, and an active "
           "dataset can be re-pushed.",
)
@click.pass_context
def agol_sync_unpublish(
    ctx: click.Context, dataset_id: str, actor: str | None,
) -> None:
    """Delete a dataset's AGOL item(s) and clear the catalogue link.

    Permanently removes the AGOL service + any linked source item,
    then clears ``agol_item_id`` / ``agol_published_at`` /
    ``last_synced_at`` and sets ``sync_status='unpublished'``. The
    catalogue row keeps its status — only the AGOL representation
    is torn down. Re-publish an active row any time with
    `y2y agol-sync push`.

    If AGOL refuses the deletion, the catalogue link is kept and the
    row is marked ``sync_status='error'``, because the layer is still
    live. Tombstoning a dataset does this removal automatically, and so
    does deprecating one whose layer nothing uses. Use this command to
    take an active dataset off AGOL, or to delete a deprecated
    dataset's layer that was kept because it was still in use.
    """
    from . import agol_config, agol_sync

    db_path, _, _ = _resolve_paths(ctx.obj["root"])
    cfg = agol_config.load_config()
    try:
        gis = agol_sync.get_gis(cfg)
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))

    try:
        result = agol_sync.unpublish(
            db_path, dataset_id, gis, cfg,
            actor=actor or _default_actor(),
        )
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))

    if result.error:
        _auto_export_xlsx(ctx)
        raise click.ClickException(
            f"unpublish failed — {result.dataset_id} → "
            f"sync_status={result.sync_status_after}. {result.note}"
        )

    console.print(
        f"[green]unpublish complete[/green] — "
        f"{result.dataset_id} → sync_status={result.sync_status_after}"
    )
    console.print(f"  {result.note}")
    _auto_export_xlsx(ctx)


@agol_sync_group.command("restyle")
@click.argument("dataset_id")
@click.option(
    "--actor", default=None,
    help="Name to record as the changelog actor. Defaults to $USER.",
)
@click.option(
    "--yes", "skip_confirm", is_flag=True,
    help="Skip the confirmation prompt.",
)
@click.pass_context
def agol_sync_restyle(
    ctx: click.Context, dataset_id: str, actor: str | None,
    skip_confirm: bool,
) -> None:
    """Reset one published layer to the standard default style.

    Push sets a standard style when a layer is first published and
    never touches it again. This command puts that standard back on
    one layer, replacing any styling saved on the layer in AGOL. It
    changes the drawing style only: pop-ups and other layer settings
    are kept, and a style saved inside a web map is not changed.

    The style being replaced is saved first to
    ``reports/restyle_<dataset_id>_<timestamp>.json``. If that file
    cannot be written, the layer is left unchanged.

    A vector tile layer built from a package that was styled by
    attribute in ArcGIS Pro is refused, because that styling is kept.
    """
    from . import agol_config, agol_symbology, agol_sync, inventory_manager

    root = ctx.obj["root"]
    db_path, library_root, _ = _resolve_paths(root)

    row = inventory_manager.get_dataset(db_path, dataset_id)
    if row is None:
        raise click.ClickException(f"dataset_id {dataset_id!r} not in catalogue")
    if not row.get("agol_item_id"):
        raise click.ClickException(
            f"{dataset_id} is not published to AGOL; nothing to restyle"
        )

    if row.get("agol_format") == "external-layer":
        raise click.ClickException(
            f"{dataset_id} is an external layer; it keeps the provider's "
            f"own style and has no standard style to reset to"
        )

    console.print(
        f"restyle [bold]{row.get('title') or dataset_id}[/bold] "
        f"({row.get('agol_format')}, item {row.get('agol_item_id')})"
    )
    console.print(
        "  will apply: "
        + agol_symbology.describe_standard(row, row.get("agol_format") or "")
    )
    if not skip_confirm and not click.confirm(
        "Replace the style saved on this AGOL layer with the standard "
        "default? The current style is backed up to reports/ first.",
        default=False,
    ):
        console.print("[yellow]cancelled[/yellow] - layer left unchanged")
        return

    cfg = agol_config.load_config()
    try:
        gis = agol_sync.get_gis(cfg)
        backup_path, note = agol_symbology.restyle(
            db_path, dataset_id, gis,
            library_root=library_root,
            reports_dir=root / "reports",
            actor=actor or _default_actor(),
        )
    except agol_sync.AgolError as exc:
        raise click.ClickException(str(exc))

    console.print(f"[green]restyle complete[/green] - {dataset_id}")
    console.print(f"  previous style saved to {backup_path}")
    console.print(f"  {note}")


if __name__ == "__main__":
    cli()
