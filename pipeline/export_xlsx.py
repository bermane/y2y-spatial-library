"""Generate ``inventory/inventory.xlsx`` from the SQLite catalogue.

The xlsx is a **regenerated artifact** — a steward-friendly view of
``inventory.db``, which stays the source of truth. The steward may edit
the blue and orange columns and bring the edits into the catalogue with
``y2y apply-edits`` (see ``pipeline/sheet_edits.py``). Nothing typed in
the sheet reaches the catalogue any other way.

Layout choices:

* Columns are grouped by header colour, in the same order as
  ``pending.xlsx``: steward-filled and published to ArcGIS Online,
  steward-filled and catalogue-only, pipeline-filled, then the
  columns the ArcGIS Online sync writes. Every schema column is
  included, so the export is a faithful render.
* Header colour-coding matches ``pending.xlsx`` (see
  ``pipeline/sheet_style.py``): who fills a column and whether it is
  published to ArcGIS Online. A ``legend`` tab explains the colours.
* Columns with a fixed set of values (``steward_fields.SHEET_CHOICES``)
  get a dropdown.
* A hidden sheet ``_exported`` holds a copy of the inventory sheet as
  it was written. Comparing the two shows exactly which cells the
  steward has edited since, so ``y2y apply-edits`` never mistakes a
  stale value for an edit, and a re-export never silently overwrites
  edits that have not been applied (:class:`UnappliedEditsError`).
* A second sheet ``changelog`` exposes the audit log so the whole
  catalogue is browsable in one workbook.
* ``inventory.xlsx`` is rejected if Excel has it open (lock file
  present); the steward must close it before re-exporting.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.datavalidation import DataValidation

from . import inventory_manager, sheet_style, steward_fields

INVENTORY_SHEET_NAME = "inventory"
CHANGELOG_SHEET_NAME = "changelog"
# Hidden copy of the inventory sheet as exported (see module docstring).
SNAPSHOT_SHEET_NAME = "_exported"

# Header roles of the columns the steward fills (blue and orange). The
# lighter, optional shade may be left empty.
STEWARD_ROLES: frozenset[str] = frozenset({
    "agol_required", "agol_optional", "local_required", "local_optional",
})
OPTIONAL_ROLES: frozenset[str] = frozenset({"agol_optional", "local_optional"})


class UnappliedEditsError(Exception):
    """inventory.xlsx holds steward edits that are not in the catalogue yet."""

# (column_name, role). Roles drive the header colour and are defined in
# pipeline/sheet_style.py. The colours match pending.xlsx, so a column
# looks the same in both workbooks.
_INVENTORY_LAYOUT: list[tuple[str, str]] = [
    # blue: steward-filled, published to ArcGIS Online
    ("title", "agol_required"),
    ("summary", "agol_required"),
    ("description", "agol_required"),
    ("tags", "agol_required"),
    ("terms_of_use", "agol_required"),
    ("acknowledgements", "agol_required"),
    ("category", "agol_required"),
    ("subcategory", "agol_optional"),
    ("agol_format", "agol_required"),
    ("authoritative", "agol_required"),
    # orange: steward-filled, stays in the catalogue
    ("classification", "local_required"),
    ("status", "local_required"),
    ("data_steward", "local_required"),
    ("temporal_start", "local_optional"),
    ("temporal_end", "local_optional"),
    ("update_frequency", "local_required"),
    ("internal_notes", "local_optional"),
    # grey: pipeline-filled, in the same order as pending.xlsx: dates,
    # the file as it arrived (source_*), the file as stored in the
    # library (library_*), then the technical snapshot.
    ("date_added", "system"),
    ("date_modified", "system"),
    ("source_filename", "system"),
    ("source_format", "system"),
    ("source_crs", "system"),
    ("source_layer", "system"),
    ("source_url", "system"),
    ("file_path", "system"),
    ("library_format", "system"),
    ("library_crs", "system"),
    ("dataset_id", "system"),
    ("dataset_type", "system"),
    ("checksum_sha256", "system"),
    ("size_bytes", "system"),
    ("mtime", "system"),
    ("geographic_extent_bbox", "system"),
    ("footprint_wkt", "system"),
    ("feature_count", "system"),
    ("raster_width", "system"),
    ("raster_height", "system"),
    ("pixel_size_x", "system"),
    ("pixel_size_y", "system"),
    # Review date worked out from update_frequency (see
    # pipeline/update_tracking.py).
    ("next_update_due", "system"),
    # mauve: written by the ArcGIS Online sync
    ("agol_item_id", "agol_state"),
    ("agol_published_at", "agol_state"),
    ("last_synced_at", "agol_state"),
    ("sync_status", "agol_state"),
    ("agol_removal_review_date", "agol_state"),
]
_INVENTORY_COLUMN_NAMES: list[str] = [c for c, _ in _INVENTORY_LAYOUT]

_CHANGELOG_LAYOUT: list[tuple[str, str]] = [
    ("id", "system"),
    ("timestamp", "system"),
    ("dataset_id", "system"),
    ("action", "system"),
    ("field_changed", "system"),
    ("old_value", "system"),
    ("new_value", "system"),
    ("note", "system"),
    ("actor", "system"),
]
_CHANGELOG_COLUMN_NAMES: list[str] = [c for c, _ in _CHANGELOG_LAYOUT]


def _safety_check(out_path: Path) -> None:
    """Refuse to write if Excel has the target xlsx open (lock-file race)."""
    if out_path.exists():
        inventory_manager.assert_not_locked(out_path)


def column_roles() -> dict[str, str]:
    """Return ``{column_name: role}`` for the inventory sheet."""
    return dict(_INVENTORY_LAYOUT)


def cell_text(value: Any) -> str:
    """Return a cell value as comparable text; an empty cell is ``""``.

    Excel hands back numbers, dates and booleans for cells the pipeline
    wrote as text, and stores line breaks its own way. This puts both
    sides of a comparison in one form.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value).replace("_x000D_", "").replace("\r\n", "\n").strip()


def read_rows(ws: Any) -> tuple[list[str], dict[str, dict[str, Any]], list[str]]:
    """Read a sheet with a ``dataset_id`` column.

    Returns ``(headers, rows_by_dataset_id, problems)``. ``problems``
    lists rows that could not be matched to a dataset (no id, or an id
    that appears twice); those rows are left out.
    """
    rows_iter = ws.iter_rows(values_only=True)
    headers = [cell_text(h) for h in next(rows_iter, ())]
    rows: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    for row_number, values in enumerate(rows_iter, start=2):
        if all(v is None for v in values):
            continue
        row = dict(zip(headers, values))
        dataset_id = cell_text(row.get("dataset_id"))
        if not dataset_id:
            problems.append(f"row {row_number} has no dataset_id")
        elif dataset_id in rows:
            problems.append(f"row {row_number} repeats dataset_id {dataset_id}")
        else:
            rows[dataset_id] = row
    return headers, rows, problems


def has_unapplied_edits(xlsx_path: Path) -> bool:
    """True if a steward-filled cell differs from the hidden exported copy.

    False for a missing or unreadable file, and for a workbook written
    before the hidden copy existed: there is nothing to protect there.
    """
    try:
        wb = load_workbook(xlsx_path, data_only=True)
        if SNAPSHOT_SHEET_NAME not in wb.sheetnames:
            return False
        _, current, _ = read_rows(wb[INVENTORY_SHEET_NAME])
        _, exported, _ = read_rows(wb[SNAPSHOT_SHEET_NAME])
    except Exception:  # noqa: BLE001 - an unreadable file has no edits to protect
        return False
    editable = [name for name, role in _INVENTORY_LAYOUT if role in STEWARD_ROLES]
    for dataset_id, row in current.items():
        before = exported.get(dataset_id)
        if before is None:
            continue
        if any(cell_text(row.get(c)) != cell_text(before.get(c)) for c in editable):
            return True
    return False


def export(
    db_path: Path,
    out_path: Path,
    *,
    discard_edits: bool = False,
) -> tuple[int, int]:
    """Write a fresh xlsx to ``out_path`` from the catalogue at ``db_path``.

    Raises :class:`UnappliedEditsError`, leaving the file as it is, when
    the existing workbook holds steward edits that have not been applied
    and ``discard_edits`` is false.

    Returns ``(dataset_count, changelog_count)``.
    """
    _safety_check(out_path)
    if not discard_edits and out_path.exists() and has_unapplied_edits(out_path):
        raise UnappliedEditsError(
            f"{out_path.name} has edits that are not in the catalogue yet, "
            f"so it was not rewritten. Run `y2y apply-edits` to bring them "
            f"in, or `y2y export-xlsx --discard-edits` to throw them away."
        )

    inventory_rows = inventory_manager.load_inventory(db_path)
    changelog_rows = inventory_manager.load_changelog(db_path)

    out_path.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    # Default sheet → inventory.
    ws_inv = wb.active
    ws_inv.title = INVENTORY_SHEET_NAME
    _write_sheet(ws_inv, _INVENTORY_LAYOUT, _INVENTORY_COLUMN_NAMES, inventory_rows)
    _add_dropdowns(ws_inv, len(inventory_rows))

    ws_log = wb.create_sheet(CHANGELOG_SHEET_NAME)
    _write_sheet(ws_log, _CHANGELOG_LAYOUT, _CHANGELOG_COLUMN_NAMES, changelog_rows)

    sheet_style.write_legend_sheet(
        wb, [role for _, role in _INVENTORY_LAYOUT + _CHANGELOG_LAYOUT],
    )

    # Last, so the visible tabs keep their order.
    ws_snap = wb.create_sheet(SNAPSHOT_SHEET_NAME)
    ws_snap.append(_INVENTORY_COLUMN_NAMES)
    for row in inventory_rows:
        ws_snap.append(
            [display_value(name, row.get(name)) for name in _INVENTORY_COLUMN_NAMES]
        )
    ws_snap.sheet_state = "veryHidden"

    wb.save(out_path)
    return len(inventory_rows), len(changelog_rows)


def _add_dropdowns(ws: Any, n_rows: int) -> None:
    """Offer the allowed values on columns that have a fixed set."""
    last_row = max(n_rows + 1, 2)
    for col_idx, name in enumerate(_INVENTORY_COLUMN_NAMES, start=1):
        choices = steward_fields.SHEET_CHOICES.get(name)
        if not choices:
            continue
        validation = DataValidation(
            type="list", formula1='"' + ",".join(choices) + '"', allow_blank=True,
        )
        validation.error = f"Choose one of: {', '.join(choices)}"
        validation.errorTitle = name
        letter = ws.cell(row=1, column=col_idx).column_letter
        validation.add(f"{letter}2:{letter}{last_row}")
        ws.add_data_validation(validation)


def display_value(name: str, value: Any) -> Any:
    """Render a catalogue value the way the steward reads it."""
    if name == "authoritative":
        return steward_fields.format_authoritative(value)
    if name == "next_update_due":
        return steward_fields.format_due_date(value)
    return value


def _write_sheet(
    ws: Any,
    layout: list[tuple[str, str]],
    column_names: list[str],
    rows: list[dict[str, Any]],
) -> None:
    """Render header (with role-coloured fill) + body for one sheet."""
    for col_idx, (name, role) in enumerate(layout, start=1):
        sheet_style.style_header_cell(
            ws.cell(row=1, column=col_idx, value=name), role,
        )

    for row_idx, row in enumerate(rows, start=2):
        for col_idx, name in enumerate(column_names, start=1):
            ws.cell(row=row_idx, column=col_idx, value=display_value(name, row.get(name)))

    for col_idx, name in enumerate(column_names, start=1):
        letter = ws.cell(row=1, column=col_idx).column_letter
        ws.column_dimensions[letter].width = max(12, min(40, len(name) + 4))

    ws.freeze_panes = "A2"
