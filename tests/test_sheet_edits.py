"""Tests for editing inventory.xlsx and `y2y apply-edits`."""

from __future__ import annotations

from datetime import datetime

import pytest
from click.testing import CliRunner
from openpyxl import load_workbook

from pipeline import export_xlsx, inventory_manager, lifecycle, migrate, sheet_edits
from pipeline.__main__ import cli


@pytest.fixture(autouse=True)
def _no_agol(monkeypatch, tmp_path):
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "false")
    monkeypatch.setenv("Y2Y_BACKUP_DIR", str(tmp_path / "backups"))


def _xlsx(project_tree):
    return project_tree["root"] / "inventory" / "inventory.xlsx"


def _export(project_tree, **kwargs):
    out = _xlsx(project_tree)
    export_xlsx.export(project_tree["db"], out, **kwargs)
    return out


def _edit(path, edits: dict[str, dict[str, object]]) -> None:
    """Type values into the inventory sheet, the way Excel would save them."""
    wb = load_workbook(path)
    ws = wb[export_xlsx.INVENTORY_SHEET_NAME]
    headers = [c.value for c in ws[1]]
    id_col = headers.index("dataset_id")
    for row in ws.iter_rows(min_row=2):
        for name, value in edits.get(row[id_col].value, {}).items():
            row[headers.index(name)].value = value
    wb.save(path)


def _run(project_tree, *args):
    return CliRunner().invoke(
        cli, ["--root", str(project_tree["root"]), *args], catch_exceptions=False,
    )


def _row(project_tree, dataset_id):
    return inventory_manager.get_dataset(project_tree["db"], dataset_id)


# --- the workbook ---------------------------------------------------------

def test_export_has_hidden_copy_and_dropdowns(project_tree, populate_dataset) -> None:
    populate_dataset(filename="streams_a.gpkg")
    wb = load_workbook(_export(project_tree))

    snap = wb[export_xlsx.SNAPSHOT_SHEET_NAME]
    assert snap.sheet_state == "veryHidden"
    inv = wb[export_xlsx.INVENTORY_SHEET_NAME]
    assert [c.value for c in snap[2]] == [c.value for c in inv[2]]

    headers = [c.value for c in inv[1]]
    dropdowns = {}
    for dv in inv.data_validations.dataValidation:
        column = str(dv.sqref).split(":")[0].rstrip("0123456789")
        dropdowns[headers[inv[f"{column}1"].column - 1]] = dv.formula1
    assert dropdowns["update_frequency"] == '"NA,quarterly,biannually,annually"'
    assert set(dropdowns) == {
        "update_frequency", "status", "authoritative", "agol_format", "classification",
    }


def test_editable_fields_follow_update(monkeypatch) -> None:
    fields = sheet_edits.editable_fields()
    assert "update_frequency" in fields and "title" in fields
    # Pipeline-written columns are never editable, even where update allows them.
    assert "agol_item_id" not in fields and "next_update_due" not in fields

    # A column that `y2y update` stops allowing stops being editable.
    monkeypatch.setattr(
        lifecycle, "UPDATABLE_FIELDS", lifecycle.UPDATABLE_FIELDS - {"title"},
    )
    assert "title" not in sheet_edits.editable_fields()


# --- finding and applying edits -------------------------------------------

def test_bulk_edit_round_trip(project_tree, populate_dataset) -> None:
    a, _ = populate_dataset(filename="streams_a.gpkg")
    b, _ = populate_dataset(filename="streams_b.gpkg")
    c, _ = populate_dataset(filename="streams_c.gpkg")
    out = _export(project_tree)
    _edit(out, {
        a: {"update_frequency": "annually"},
        b: {"update_frequency": "Quarterly", "tags": "water, alberta",
            "temporal_start": 2020, "authoritative": "no"},
    })

    dry = _run(project_tree, "apply-edits", "--dry-run")
    assert dry.exit_code == 0 and "5 change(s) to 2 dataset(s)" in dry.output
    assert _row(project_tree, a)["update_frequency"] == "NA"

    result = _run(project_tree, "apply-edits", "--yes")
    assert result.exit_code == 0, result.output
    assert _row(project_tree, a)["update_frequency"] == "annually"
    assert _row(project_tree, a)["next_update_due"]
    row_b = _row(project_tree, b)
    assert row_b["update_frequency"] == "quarterly"
    assert row_b["tags"] == "water;alberta"
    assert row_b["temporal_start"] == "2020-01-01T00:00:00Z"
    assert row_b["authoritative"] == 0
    assert _row(project_tree, c)["update_frequency"] == "NA"

    # One changelog entry per edited dataset, and a backup was made.
    log = [r for r in inventory_manager.load_changelog(project_tree["db"])
           if r["action"] == "update"]
    assert sorted(r["dataset_id"] for r in log) == sorted([a, b])
    assert list(migrate.default_backup_dir().glob("*before-apply-edits*.db"))

    # The sheet was rewritten, so a second run finds nothing.
    assert not export_xlsx.has_unapplied_edits(out)
    again = _run(project_tree, "apply-edits", "--yes")
    assert "no edits to apply" in again.output


def test_answering_no_changes_nothing(project_tree, populate_dataset) -> None:
    a, _ = populate_dataset(filename="streams_a.gpkg")
    out = _export(project_tree)
    _edit(out, {a: {"update_frequency": "annually"}})
    result = CliRunner().invoke(
        cli, ["--root", str(project_tree["root"]), "apply-edits"], input="n\n",
    )
    assert result.exit_code == 1 and "nothing was changed" in result.output
    assert _row(project_tree, a)["update_frequency"] == "NA"
    assert export_xlsx.has_unapplied_edits(out)  # her edits are still there


def test_one_bad_cell_blocks_everything(project_tree, populate_dataset) -> None:
    a, _ = populate_dataset(filename="streams_a.gpkg")
    b, _ = populate_dataset(filename="streams_b.gpkg")
    out = _export(project_tree)
    _edit(out, {
        a: {"update_frequency": "annually"},
        b: {"update_frequency": "monthly"},
    })
    result = _run(project_tree, "apply-edits", "--yes")
    assert result.exit_code != 0
    assert "update_frequency must be one of" in " ".join(result.output.split())
    assert _row(project_tree, a)["update_frequency"] == "NA"
    assert not any(
        r["action"] == "update"
        for r in inventory_manager.load_changelog(project_tree["db"])
    )


@pytest.mark.parametrize("field,value,expect", [
    ("title", None, "title cannot be left empty"),
    ("agol_format", "shapefile", "agol_format must be one of"),
    ("status", "tombstoned", "not allowed via 'update'"),
    ("category", "Species", "cannot update these fields"),
    ("temporal_end", "soon", "is not a date"),
])
def test_refused_values(project_tree, populate_dataset, field, value, expect) -> None:
    a, _ = populate_dataset(filename="streams_a.gpkg")
    out = _export(project_tree)
    _edit(out, {a: {field: value}})
    plan = sheet_edits.build_plan(project_tree["db"], out)
    assert len(plan.errors) == 1 and expect in plan.errors[0]
    assert not plan.edits
    with pytest.raises(sheet_edits.SheetEditError):
        sheet_edits.apply_plan(project_tree["db"], plan, actor="t")


def test_optional_cell_can_be_emptied_and_dates_are_read(
    project_tree, populate_dataset,
) -> None:
    a, _ = populate_dataset(filename="streams_a.gpkg")
    lifecycle.update(
        project_tree["db"], dataset_id=a,
        fields={"internal_notes": "old note", "temporal_start": "2019"}, actor="t",
    )
    out = _export(project_tree)
    _edit(out, {a: {"internal_notes": None, "temporal_start": datetime(2021, 6, 1)}})
    assert _run(project_tree, "apply-edits", "--yes").exit_code == 0
    row = _row(project_tree, a)
    assert row["internal_notes"] is None
    assert row["temporal_start"] == "2021-06-01T00:00:00Z"


def test_pipeline_columns_and_unknown_rows_are_ignored(
    project_tree, populate_dataset,
) -> None:
    a, _ = populate_dataset(filename="streams_a.gpkg")
    out = _export(project_tree)
    _edit(out, {a: {"checksum_sha256": "abc", "agol_item_id": "deadbeef"}})
    wb = load_workbook(out)
    ws = wb[export_xlsx.INVENTORY_SHEET_NAME]
    headers = [c.value for c in ws[1]]
    new_row = [None] * len(headers)
    new_row[headers.index("dataset_id")] = "ds_made_up"
    new_row[headers.index("title")] = "Typed in by hand"
    ws.append(new_row)
    wb.save(out)

    plan = sheet_edits.build_plan(project_tree["db"], out)
    assert not plan.edits and not plan.errors
    assert len(plan.ignored) == 3
    before = _row(project_tree, a)
    assert _run(project_tree, "apply-edits", "--yes").exit_code == 0
    assert _row(project_tree, a) == before


def test_deleted_and_sorted_rows_are_harmless(project_tree, populate_dataset) -> None:
    a, _ = populate_dataset(filename="streams_a.gpkg")
    b, _ = populate_dataset(filename="streams_b.gpkg")
    out = _export(project_tree)
    wb = load_workbook(out)
    ws = wb[export_xlsx.INVENTORY_SHEET_NAME]
    headers = [c.value for c in ws[1]]
    rows = {r[headers.index("dataset_id")]: list(r)
            for r in ws.iter_rows(min_row=2, values_only=True)}
    ws.delete_rows(2, 2)
    edited = rows[b]
    edited[headers.index("update_frequency")] = "biannually"
    ws.append(edited)  # b only, moved; a deleted from the sheet
    wb.save(out)

    assert _run(project_tree, "apply-edits", "--yes").exit_code == 0
    assert _row(project_tree, b)["update_frequency"] == "biannually"
    assert _row(project_tree, a)["status"] == "active"


# --- a sheet that is out of date ------------------------------------------

def test_stale_sheet_conflict_is_skipped_not_overwritten(
    project_tree, populate_dataset,
) -> None:
    a, _ = populate_dataset(filename="streams_a.gpkg")
    b, _ = populate_dataset(filename="streams_b.gpkg")
    out = _export(project_tree)
    # The catalogue moves on while the sheet is not refreshed.
    lifecycle.update(project_tree["db"], dataset_id=a,
                     fields={"title": "Newer title", "summary": "Newer summary."},
                     actor="t")
    _edit(out, {
        a: {"title": "Typed title"},             # conflict: skipped
        b: {"update_frequency": "annually"},     # fine: applied
    })
    result = _run(project_tree, "apply-edits", "--yes")
    assert result.exit_code == 0, result.output
    assert "conflict" in result.output
    row = _row(project_tree, a)
    # Neither her stale edit nor the untouched stale cells went in.
    assert row["title"] == "Newer title" and row["summary"] == "Newer summary."
    assert _row(project_tree, b)["update_frequency"] == "annually"


def test_export_does_not_overwrite_unapplied_edits(
    project_tree, populate_dataset,
) -> None:
    a, _ = populate_dataset(filename="streams_a.gpkg")
    out = _export(project_tree)
    _edit(out, {a: {"update_frequency": "annually"}})

    with pytest.raises(export_xlsx.UnappliedEditsError):
        export_xlsx.export(project_tree["db"], out)
    # Another command's automatic refresh leaves the sheet alone and says so.
    result = _run(project_tree, "update", a, "--set", "data_steward=Someone")
    assert result.exit_code == 0 and "apply-edits" in result.output
    assert export_xlsx.has_unapplied_edits(out)
    assert _run(project_tree, "export-xlsx").exit_code != 0

    # The edit still applies afterwards; the newer data_steward is kept.
    assert _run(project_tree, "apply-edits", "--yes").exit_code == 0
    row = _row(project_tree, a)
    assert row["update_frequency"] == "annually" and row["data_steward"] == "Someone"

    _edit(out, {a: {"update_frequency": "quarterly"}})
    assert _run(project_tree, "export-xlsx", "--discard-edits").exit_code == 0
    assert _row(project_tree, a)["update_frequency"] == "annually"


# --- files the command cannot use -----------------------------------------

def test_refuses_while_excel_has_the_file_open(project_tree, populate_dataset) -> None:
    a, _ = populate_dataset(filename="streams_a.gpkg")
    out = _export(project_tree)
    _edit(out, {a: {"update_frequency": "annually"}})
    (out.parent / f"~${out.name}").write_text("")
    result = _run(project_tree, "apply-edits", "--yes")
    assert result.exit_code != 0 and "open in Excel" in result.output
    assert _row(project_tree, a)["update_frequency"] == "NA"


def test_refuses_a_sheet_from_an_older_version(project_tree, populate_dataset) -> None:
    populate_dataset(filename="streams_a.gpkg")
    out = _export(project_tree)
    wb = load_workbook(out)
    del wb[export_xlsx.SNAPSHOT_SHEET_NAME]
    wb.save(out)
    result = _run(project_tree, "apply-edits", "--yes")
    assert result.exit_code != 0 and "older version" in result.output
    # A plain export replaces such a sheet without complaint.
    assert _run(project_tree, "export-xlsx").exit_code == 0
