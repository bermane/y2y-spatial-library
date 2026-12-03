"""Bring steward edits made in ``inventory.xlsx`` into the catalogue.

``inventory.db`` stays the source of truth. The steward edits blue and
orange cells in ``inventory.xlsx``, saves and closes it, and runs
``y2y apply-edits``. This module works out what was edited, checks it,
and applies it through :func:`pipeline.lifecycle.update`, the same code
as ``y2y update``. Validation, the changelog and the ArcGIS Online push
therefore behave exactly as they do for a single ``y2y update``.

How an edit is recognised
    The workbook carries a hidden copy of the inventory sheet as it was
    exported (``export_xlsx.SNAPSHOT_SHEET_NAME``). A cell is an edit
    when it differs from that copy. Three values are then in play: what
    was exported, what the steward typed, and what the catalogue holds
    now. If the catalogue has moved on since the export, the edit is a
    *conflict*: it is reported and left out, never applied over the
    newer value.

Which columns can be edited
    A steward-filled (blue or orange) column of the sheet that
    ``lifecycle.update`` accepts. Nothing is listed here: a column
    added later to the sheet and to ``lifecycle.UPDATABLE_FIELDS``
    becomes editable with no change to this module. Only a lighter
    shade (optional) column may be emptied.

All or nothing
    Every edit is first tried on a temporary copy of the catalogue. If
    any dataset's edits are refused there, nothing is applied.
"""

from __future__ import annotations

import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from . import export_xlsx, inventory_manager, lifecycle, steward_fields

# Date cells from Excel are handed to the temporal parser as they are.
_DATE_FIELDS: frozenset[str] = frozenset({"temporal_start", "temporal_end"})


class SheetEditError(Exception):
    """The workbook cannot be read for edits at all."""


@dataclass
class Change:
    """One field of one dataset, as it will change."""

    field: str
    old: str
    new: str


@dataclass
class DatasetEdit:
    """The edits to one dataset."""

    dataset_id: str
    title: str
    fields: dict[str, Any]
    changes: list[Change] = field(default_factory=list)
    # True when the edit deprecates a dataset that is on ArcGIS Online.
    retires_agol_layer: bool = False


@dataclass
class Plan:
    """What ``y2y apply-edits`` found in the workbook."""

    edits: list[DatasetEdit] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)

    @property
    def change_count(self) -> int:
        return sum(len(e.changes) for e in self.edits)


def editable_fields() -> list[str]:
    """Sheet columns the steward may edit, in sheet order."""
    updatable = lifecycle.UPDATABLE_FIELDS | lifecycle.EXTERNAL_UPDATABLE_FIELDS
    return [
        name for name, role in export_xlsx.column_roles().items()
        if role in export_xlsx.STEWARD_ROLES and name in updatable
    ]


def _typed_value(name: str, raw: Any) -> Any:
    """Turn a cell into the value handed to ``lifecycle.update``."""
    if name in _DATE_FIELDS and isinstance(raw, (datetime, date)):
        return raw
    return export_xlsx.cell_text(raw) or None


def _shown(name: str, value: Any) -> str:
    """A catalogue value as the sheet shows it."""
    return export_xlsx.cell_text(export_xlsx.display_value(name, value))


def _label(row: dict[str, Any], dataset_id: str) -> str:
    title = export_xlsx.cell_text(row.get("title"))
    return f"{title} ({dataset_id})" if title else dataset_id


def build_plan(db_path: Path, xlsx_path: Path) -> Plan:
    """Read the workbook and work out what would change. Writes nothing."""
    if not xlsx_path.exists():
        raise SheetEditError(
            f"{xlsx_path} does not exist. Run `y2y export-xlsx` to create it."
        )
    inventory_manager.assert_not_locked(xlsx_path)
    try:
        wb = load_workbook(xlsx_path, data_only=True)
    except Exception as exc:  # noqa: BLE001 - any read failure gets one message
        raise SheetEditError(f"{xlsx_path.name} could not be read: {exc}") from None
    if (
        export_xlsx.INVENTORY_SHEET_NAME not in wb.sheetnames
        or export_xlsx.SNAPSHOT_SHEET_NAME not in wb.sheetnames
    ):
        raise SheetEditError(
            f"{xlsx_path.name} was written by an older version of y2y and "
            f"cannot be used for edits. Run `y2y export-xlsx`, then make "
            f"your edits in the fresh sheet."
        )

    headers, sheet_rows, problems = export_xlsx.read_rows(
        wb[export_xlsx.INVENTORY_SHEET_NAME]
    )
    _, exported_rows, _ = export_xlsx.read_rows(wb[export_xlsx.SNAPSHOT_SHEET_NAME])
    catalogue = {
        r["dataset_id"]: r for r in inventory_manager.load_inventory(db_path)
    }
    roles = export_xlsx.column_roles()
    editable = set(editable_fields())

    plan = Plan()
    plan.ignored.extend(f"{p}; the row was ignored" for p in problems)

    for dataset_id, row in sheet_rows.items():
        exported = exported_rows.get(dataset_id)
        current = catalogue.get(dataset_id)
        if exported is None or current is None:
            plan.ignored.append(
                f"{dataset_id}: not a dataset in the catalogue; the row was "
                f"ignored. Datasets are added with `y2y ingest`."
            )
            continue
        label = _label(exported, dataset_id)
        fields: dict[str, Any] = {}
        for name in headers:
            if name not in roles or name == "dataset_id":
                continue
            typed = export_xlsx.cell_text(row.get(name))
            if typed == export_xlsx.cell_text(exported.get(name)):
                continue  # not edited
            if name not in editable:
                plan.ignored.append(
                    f"{label}: {name} is not a column you can edit here; "
                    f"the change was ignored"
                )
                continue
            now = _shown(name, current.get(name))
            if typed == now:
                continue  # the catalogue already holds this value
            if export_xlsx.cell_text(exported.get(name)) != now:
                plan.conflicts.append(
                    f"{label}: {name} changed in the catalogue after this "
                    f"sheet was written (now {now!r}); your edit {typed!r} "
                    f"was not applied"
                )
                continue
            if not typed and roles[name] not in export_xlsx.OPTIONAL_ROLES:
                plan.errors.append(f"{label}: {name} cannot be left empty")
                continue
            fields[name] = _typed_value(name, row.get(name))
        if fields:
            plan.edits.append(DatasetEdit(
                dataset_id=dataset_id,
                title=export_xlsx.cell_text(current.get("title")),
                fields=fields,
            ))

    _trial_run(db_path, plan)
    return plan


def _refusal(edit: DatasetEdit, exc: Exception) -> str:
    """Word a refused edit for the steward."""
    label = f"{edit.title} ({edit.dataset_id})" if edit.title else edit.dataset_id
    if isinstance(exc, sqlite3.IntegrityError):
        hints = [
            f"{name} must be one of {', '.join(steward_fields.SHEET_CHOICES[name])}"
            for name in edit.fields if name in steward_fields.SHEET_CHOICES
        ]
        typed = ", ".join(f"{k}={v!r}" for k, v in edit.fields.items())
        return (
            f"{label}: the catalogue does not accept {typed}"
            + (f". {'; '.join(hints)}" if hints else f" ({exc})")
        )
    return f"{label}: {exc}"


def _trial_run(db_path: Path, plan: Plan) -> None:
    """Try every edit on a throwaway copy of the catalogue.

    Fills in each edit's ``changes`` (as the catalogue will store them),
    drops edits that turn out to change nothing, and records refusals in
    ``plan.errors``. The real catalogue is only read.
    """
    if not plan.edits:
        return
    kept: list[DatasetEdit] = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        trial_db = Path(tmp) / "trial.db"
        with closing(sqlite3.connect(db_path)) as source, \
                closing(sqlite3.connect(trial_db)) as dest:
            source.backup(dest)
        for edit in plan.edits:
            before = inventory_manager.get_dataset(trial_db, edit.dataset_id) or {}
            try:
                after = lifecycle.update(
                    trial_db, dataset_id=edit.dataset_id,
                    fields=dict(edit.fields), actor="apply-edits trial",
                )
            except (lifecycle.LifecycleError, sqlite3.IntegrityError) as exc:
                plan.errors.append(_refusal(edit, exc))
                continue
            edit.changes = [
                Change(name, _shown(name, before.get(name)), _shown(name, after.get(name)))
                for name in edit.fields
                if before.get(name) != after.get(name)
            ]
            edit.retires_agol_layer = bool(
                before.get("agol_item_id")
                and before.get("status") != "deprecated"
                and after.get("status") == "deprecated"
            )
            if edit.changes:
                kept.append(edit)
    plan.edits = kept


def apply_plan(
    db_path: Path,
    plan: Plan,
    *,
    actor: str,
    library_root: Path | None = None,
    auto_push: bool = False,
) -> list[DatasetEdit]:
    """Apply a checked plan to the catalogue. Returns the edits applied.

    Refuses a plan that has errors. Each dataset goes through
    :func:`lifecycle.update`, so each gets its own changelog entry.
    """
    if plan.errors:
        raise SheetEditError("the edits have errors; nothing was applied")
    applied: list[DatasetEdit] = []
    for edit in plan.edits:
        try:
            lifecycle.update(
                db_path, dataset_id=edit.dataset_id, fields=dict(edit.fields),
                actor=actor, library_root=library_root, auto_push=auto_push,
            )
        except (lifecycle.LifecycleError, sqlite3.IntegrityError) as exc:
            raise SheetEditError(
                f"stopped at {edit.dataset_id}: {exc}. "
                f"{len(applied)} of {len(plan.edits)} datasets were updated "
                f"before this."
            ) from None
        applied.append(edit)
    return applied
