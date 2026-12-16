"""The review sheet lives in the software folder, not in the data root.

The data root is synced by OneDrive. Excel cannot save a synced workbook
that the pipeline keeps rewriting, so ``y2y ingest`` keeps ``pending.xlsx``
in the ``pending`` folder beside the code and carries over a sheet left in
``queue/processing/`` by an earlier release.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from pipeline import ingest, inventory_manager, pending_sheet
from pipeline.__main__ import cli


def _run(project_tree, *args):
    return CliRunner().invoke(
        cli, ["--root", str(project_tree["root"]), *args],
    )


def _fill(row: dict) -> dict:
    row.update(
        ready=True, category="Water", data_steward="Tester",
        title="Test Title", summary="Test summary.",
        description="Test description.", tags="test",
        terms_of_use="Test terms.", acknowledgements="Test ack.",
    )
    return row


def test_sheet_folder_follows_the_environment(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("Y2Y_PENDING_DIR", str(tmp_path / "elsewhere"))
    assert pending_sheet.default_pending_dir() == tmp_path / "elsewhere"
    assert pending_sheet.default_pending_path() == (
        tmp_path / "elsewhere" / "pending.xlsx"
    )
    monkeypatch.delenv("Y2Y_PENDING_DIR")
    assert pending_sheet.default_pending_dir() == (
        pending_sheet.SOFTWARE_ROOT / "pending"
    )


def test_cli_scan_writes_the_sheet_outside_the_data_root(
    project_tree, valid_gpkg_factory,
) -> None:
    valid_gpkg_factory("streams_2024.gpkg", dest_dir=project_tree["incoming"])
    outcome = _run(project_tree, "ingest")
    assert outcome.exit_code == 0, outcome.output

    sheet = pending_sheet.default_pending_path()
    assert sheet.exists()
    assert project_tree["root"] not in sheet.parents
    assert not (project_tree["processing"] / "pending.xlsx").exists()
    assert not list(project_tree["root"].rglob("pending.xlsx"))
    # The printed path may be wrapped by the console; compare without breaks.
    assert str(sheet) in outcome.output.replace("\n", "")
    # The staged source stays in the data root.
    rows = pending_sheet.load_pending(sheet)
    assert len(rows) == 1
    assert (project_tree["processing"] / rows[0]["dataset_id"]).is_dir()


def test_cli_approve_reads_the_sheet_from_its_new_place(
    project_tree, valid_gpkg_factory,
) -> None:
    valid_gpkg_factory("streams_2024.gpkg", dest_dir=project_tree["incoming"])
    assert _run(project_tree, "ingest").exit_code == 0
    sheet = pending_sheet.default_pending_path()
    rows = [_fill(r) for r in pending_sheet.load_pending(sheet)]
    pending_sheet.save_pending(sheet, rows)

    outcome = _run(project_tree, "ingest", "--approve", "--actor", "t")
    assert outcome.exit_code == 0, outcome.output
    assert "promoted: 1" in outcome.output
    assert not sheet.exists()  # drained and deleted
    assert len(inventory_manager.load_inventory(project_tree["db"])) == 1


def test_old_sheet_in_the_data_root_is_carried_over_once(
    project_tree, valid_gpkg_factory,
) -> None:
    """A sheet written by 0.9.3 keeps its rows, filled cells included."""
    valid_gpkg_factory("streams_2024.gpkg", dest_dir=project_tree["incoming"])
    ingest.scan(  # library call with no pending_path: the old location
        project_tree["incoming"], project_tree["processing"],
        project_tree["rejected"],
    )
    old = project_tree["processing"] / "pending.xlsx"
    rows = [_fill(r) for r in pending_sheet.load_pending(old)]
    pending_sheet.save_pending(old, rows)

    outcome = _run(project_tree, "ingest")
    assert outcome.exit_code == 0, outcome.output
    assert "carried over" in outcome.output
    assert not old.exists()
    sheet = pending_sheet.default_pending_path()
    moved = pending_sheet.load_pending(sheet)
    assert [r["dataset_id"] for r in moved] == [rows[0]["dataset_id"]]
    assert moved[0]["title"] == "Test Title"
    assert moved[0]["ready"] is True

    again = _run(project_tree, "ingest", "--approve", "--actor", "t")
    assert again.exit_code == 0, again.output
    assert "carried over" not in again.output
    assert "promoted: 1" in again.output


def test_carry_over_keeps_rows_already_in_the_new_sheet(tmp_path: Path) -> None:
    old, new = tmp_path / "old" / "pending.xlsx", tmp_path / "new" / "pending.xlsx"
    pending_sheet.save_pending(new, [
        {"dataset_id": "ds_A", "title": "kept"},
    ])
    pending_sheet.save_pending(old, [
        {"dataset_id": "ds_A", "title": "older copy"},
        {"dataset_id": "ds_B", "title": "moved"},
    ])
    assert pending_sheet.carry_over(old, new) == 2
    assert not old.exists()
    assert [(r["dataset_id"], r["title"]) for r in pending_sheet.load_pending(new)] == [
        ("ds_A", "kept"), ("ds_B", "moved"),
    ]
    assert pending_sheet.carry_over(old, new) == 0


def test_carry_over_waits_while_excel_has_the_old_sheet_open(
    project_tree,
) -> None:
    old = project_tree["processing"] / "pending.xlsx"
    pending_sheet.save_pending(old, [{"dataset_id": "ds_A", "title": "x"}])
    (old.parent / "~$pending.xlsx").write_text("")

    with pytest.raises(inventory_manager.InventoryLockedError):
        pending_sheet.carry_over(old, pending_sheet.default_pending_path())
    outcome = _run(project_tree, "ingest")
    assert outcome.exit_code != 0
    assert "open in Excel" in outcome.output
    assert old.exists()
    assert not pending_sheet.default_pending_path().exists()
