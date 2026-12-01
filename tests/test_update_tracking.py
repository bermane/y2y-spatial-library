"""Tests for update tracking: the two columns, snooze, and the reminder."""

from __future__ import annotations

import importlib
import os
import sqlite3
from contextlib import closing
from datetime import date, timedelta

import pytest
from click.testing import CliRunner
from openpyxl import load_workbook

from pipeline import (
    db as _db,
)
from pipeline import (
    export_xlsx,
    ingest,
    inventory_manager,
    lifecycle,
    pending_sheet,
    reconcile,
    steward_fields,
    update_tracking,
)
from pipeline.__main__ import cli

m013 = importlib.import_module("pipeline.migrations.013_update_tracking_columns")

TODAY = update_tracking.today_utc()


def _stored(day: date) -> str:
    return update_tracking.to_stored(day)


def _ingest(project_tree, valid_gpkg_factory, **fields):
    """Scan one file, fill the row (plus ``fields``), approve.

    Returns ``(dataset_id, pending_row_after_approve_or_None)``.
    """
    filename = "streams_2024.gpkg"
    valid_gpkg_factory(filename, dest_dir=project_tree["incoming"])
    ingest.scan(
        project_tree["incoming"], project_tree["processing"], project_tree["rejected"],
    )
    pending_path = project_tree["processing"] / pending_sheet.PENDING_FILENAME
    rows = pending_sheet.load_pending(pending_path)
    row = rows[0]
    row.update(
        ready=True, category="Water", data_steward="Tester", title="Streams",
        summary="s", description="d", tags="test", terms_of_use="t",
        acknowledgements="a",
    )
    row.update(fields)
    pending_sheet.save_pending(pending_path, rows)
    ingest.approve(
        project_tree["processing"], project_tree["library"], project_tree["db"],
        actor="tester",
    )
    left = pending_sheet.load_pending(pending_path)
    return row["dataset_id"], (left[0] if left else None)


def _get(project_tree, dataset_id):
    return inventory_manager.get_dataset(project_tree["db"], dataset_id)


def _set(project_tree, dataset_id, **fields):
    inventory_manager.update_dataset(project_tree["db"], dataset_id, fields)


# --- parsing and review dates -------------------------------------------

@pytest.mark.parametrize(
    ("typed", "stored"),
    [("NA", "NA"), ("na", "NA"), (" n/a ", "NA"), ("quarterly", "quarterly"),
     ("Biannually", "biannually"), (" ANNUALLY ", "annually")],
)
def test_parse_update_frequency(typed, stored) -> None:
    assert steward_fields.parse_update_frequency(typed) == stored


@pytest.mark.parametrize("typed", [None, "", "yearly", "monthly", 12, True])
def test_parse_update_frequency_rejects(typed) -> None:
    with pytest.raises(ValueError, match="update_frequency must be one of"):
        steward_fields.parse_update_frequency(typed)


@pytest.mark.parametrize(
    ("frequency", "after", "expected"),
    [
        ("quarterly", date(2026, 12, 1), date(2027, 1, 1)),
        ("quarterly", date(2027, 1, 1), date(2027, 4, 1)),
        ("quarterly", date(2027, 8, 15), date(2027, 10, 1)),
        ("biannually", date(2026, 12, 1), date(2027, 4, 1)),
        ("biannually", date(2027, 4, 1), date(2027, 10, 1)),
        ("biannually", date(2027, 10, 1), date(2028, 4, 1)),
        ("annually", date(2027, 3, 31), date(2027, 4, 1)),
        ("annually", date(2027, 4, 1), date(2028, 4, 1)),
    ],
)
def test_next_review_date(frequency, after, expected) -> None:
    assert update_tracking.next_review_date(frequency, after) == expected


def test_biannual_dates_are_shared_by_every_frequency() -> None:
    dates = update_tracking.REVIEW_DATES
    assert dates["biannually"] == ((4, 1), (10, 1))
    assert set(dates["biannually"]) <= set(dates["quarterly"])
    assert set(dates["annually"]) <= set(dates["biannually"])


def test_first_due_skips_a_review_date_within_30_days() -> None:
    first = update_tracking.first_due
    # Added 15 March: 1 April is 17 days away, so it is skipped.
    assert first("annually", added=date(2027, 3, 15)) == "2028-04-01T00:00:00Z"
    assert first("biannually", added=date(2027, 3, 15)) == "2027-10-01T00:00:00Z"
    assert first("quarterly", added=date(2027, 3, 15)) == "2027-07-01T00:00:00Z"
    # Added 1 February: 1 April is 59 days away, so it stands.
    assert first("annually", added=date(2027, 2, 1)) == "2027-04-01T00:00:00Z"
    assert first("NA", added=date(2027, 2, 1)) is None


# --- the check ----------------------------------------------------------

def _row(did, *, frequency="annually", due=None, status="active"):
    return {
        "dataset_id": did, "title": did, "file_path": f"Water/{did}.gpkg",
        "status": status, "update_frequency": frequency,
        "next_update_due": _stored(due) if due else None,
    }


def test_check_rows_sorts_due_and_upcoming() -> None:
    today = date(2027, 4, 8)
    result = update_tracking.check_rows(
        [
            _row("annual", due=date(2027, 4, 1)),
            _row("biannual", frequency="biannually", due=date(2027, 4, 1)),
            _row("old", frequency="quarterly", due=date(2027, 1, 1)),
            _row("soon", due=date(2027, 4, 20)),
            _row("later", frequency="quarterly", due=date(2027, 7, 1)),
            _row("unscheduled", frequency="NA"),
            _row("deprecated", due=date(2027, 1, 1), status="deprecated"),
            _row("tombstoned", due=date(2027, 1, 1), status="tombstoned"),
        ],
        today=today,
    )
    assert [i.dataset_id for i in result.due] == ["old", "annual", "biannual"]
    assert [i.dataset_id for i in result.upcoming] == ["soon"]
    assert result.tracked == 5


def test_render_markdown_lists_the_choices() -> None:
    today = date(2027, 4, 8)
    result = update_tracking.check_rows(
        [_row("annual", due=date(2027, 4, 1))], today=today,
    )
    text = "\n".join(update_tracking.render_markdown(result))
    assert "## Updates due" in text
    assert "updated annually, review date 2027-04-01" in text
    assert "y2y snooze" in text and "y2y refresh" in text

    empty = "\n".join(
        update_tracking.render_markdown(update_tracking.check_rows([], today=today))
    )
    # Nothing due and nothing coming up: no section at all.
    assert empty == ""


# --- ingest -------------------------------------------------------------

def test_scan_prefills_na_and_approve_stores_no_schedule(
    project_tree, valid_gpkg_factory,
) -> None:
    dataset_id, left = _ingest(project_tree, valid_gpkg_factory)
    assert left is None
    row = _get(project_tree, dataset_id)
    assert row["update_frequency"] == "NA"
    assert row["next_update_due"] is None


def test_approve_sets_the_first_review_date(project_tree, valid_gpkg_factory) -> None:
    dataset_id, _ = _ingest(
        project_tree, valid_gpkg_factory, update_frequency="Biannually",
    )
    row = _get(project_tree, dataset_id)
    assert row["update_frequency"] == "biannually"
    assert row["next_update_due"] == update_tracking.first_due("biannually", added=TODAY)


@pytest.mark.parametrize("typed", [None, "yearly", 12])
def test_approve_rejects_a_bad_frequency(
    project_tree, valid_gpkg_factory, typed,
) -> None:
    dataset_id, left = _ingest(
        project_tree, valid_gpkg_factory, update_frequency=typed,
    )
    assert _get(project_tree, dataset_id) is None
    assert "update_frequency must be one of" in left[pending_sheet.ERROR_COLUMN]


# --- y2y update ---------------------------------------------------------

def test_update_frequency_sets_the_next_review_date(
    project_tree, populate_dataset,
) -> None:
    dataset_id, _ = populate_dataset()
    row = lifecycle.update(
        project_tree["db"], dataset_id=dataset_id,
        fields={"update_frequency": "Quarterly"}, actor="t",
    )
    assert row["update_frequency"] == "quarterly"
    assert row["next_update_due"] == _stored(
        update_tracking.next_review_date("quarterly", TODAY)
    )


def test_update_frequency_na_clears_the_date(project_tree, populate_dataset) -> None:
    dataset_id, _ = populate_dataset()
    lifecycle.update(
        project_tree["db"], dataset_id=dataset_id,
        fields={"update_frequency": "annually"}, actor="t",
    )
    row = lifecycle.update(
        project_tree["db"], dataset_id=dataset_id,
        fields={"update_frequency": "na"}, actor="t",
    )
    assert row["update_frequency"] == "NA"
    assert row["next_update_due"] is None


def test_update_rejects_bad_values(project_tree, populate_dataset) -> None:
    dataset_id, _ = populate_dataset()
    with pytest.raises(lifecycle.LifecycleError, match="update_frequency must be"):
        lifecycle.update(
            project_tree["db"], dataset_id=dataset_id,
            fields={"update_frequency": "often"}, actor="t",
        )
    # The date is the pipeline's; the steward moves it with `y2y snooze`.
    with pytest.raises(lifecycle.LifecycleError, match="cannot update"):
        lifecycle.update(
            project_tree["db"], dataset_id=dataset_id,
            fields={"next_update_due": "2027-06-01"}, actor="t",
        )


def test_update_frequency_does_not_mark_the_row_for_a_push(
    project_tree, populate_dataset,
) -> None:
    dataset_id, _ = populate_dataset()
    _set(project_tree, dataset_id, sync_status="clean")

    lifecycle.update(
        project_tree["db"], dataset_id=dataset_id,
        fields={"update_frequency": "annually"}, actor="t",
    )
    assert _get(project_tree, dataset_id)["sync_status"] == "clean"

    # A published field in the same call still marks it.
    lifecycle.update(
        project_tree["db"], dataset_id=dataset_id,
        fields={"update_frequency": "quarterly", "summary": "New."}, actor="t",
    )
    assert _get(project_tree, dataset_id)["sync_status"] == "pending_push"


# --- snooze -------------------------------------------------------------

def _scheduled(
    project_tree, populate_dataset, *, due: date, frequency: str = "annually",
) -> str:
    dataset_id, _ = populate_dataset()
    _set(
        project_tree, dataset_id,
        update_frequency=frequency, next_update_due=_stored(due),
        sync_status="clean",
    )
    return dataset_id


def test_snooze_moves_to_the_next_review_date_and_logs(
    project_tree, populate_dataset,
) -> None:
    dataset_id = _scheduled(
        project_tree, populate_dataset,
        due=TODAY - timedelta(days=10), frequency="biannually",
    )
    row = lifecycle.snooze(
        project_tree["db"], dataset_id=dataset_id, actor="Brynn",
        reason="provider has not released 2026 data",
    )
    assert row["next_update_due"] == _stored(
        update_tracking.next_review_date("biannually", TODAY)
    )
    assert row["sync_status"] == "clean"

    entry = [
        r for r in inventory_manager.load_changelog(project_tree["db"])
        if r["dataset_id"] == dataset_id and r["field_changed"] == "next_update_due"
    ][-1]
    assert entry["action"] == "update"
    assert entry["actor"] == "Brynn"
    assert "provider has not released 2026 data" in entry["note"]


def test_snooze_on_a_fixed_day(project_tree, populate_dataset) -> None:
    dataset_id = _scheduled(
        project_tree, populate_dataset, due=date(2027, 4, 1), frequency="biannually",
    )
    row = lifecycle.snooze(
        project_tree["db"], dataset_id=dataset_id, actor="t", today=date(2027, 4, 8),
    )
    assert row["next_update_due"] == "2027-10-01T00:00:00Z"


def test_snooze_until_a_date(project_tree, populate_dataset) -> None:
    dataset_id = _scheduled(project_tree, populate_dataset, due=TODAY)
    until = TODAY + timedelta(days=45)
    row = lifecycle.snooze(
        project_tree["db"], dataset_id=dataset_id, actor="t",
        until=until.isoformat(),
    )
    assert row["next_update_due"] == _stored(until)


def test_snooze_refuses_bad_requests(project_tree, populate_dataset) -> None:
    dataset_id = _scheduled(project_tree, populate_dataset, due=TODAY)
    db = project_tree["db"]

    with pytest.raises(lifecycle.LifecycleError, match="after today"):
        lifecycle.snooze(db, dataset_id=dataset_id, actor="t", until=TODAY.isoformat())
    with pytest.raises(lifecycle.LifecycleError, match="next_update_due"):
        lifecycle.snooze(db, dataset_id=dataset_id, actor="t", until="soon")
    with pytest.raises(lifecycle.LifecycleError, match="not found"):
        lifecycle.snooze(db, dataset_id="ds_missing", actor="t")

    _set(project_tree, dataset_id, update_frequency="NA", next_update_due=None)
    with pytest.raises(lifecycle.LifecycleError, match="no update schedule"):
        lifecycle.snooze(db, dataset_id=dataset_id, actor="t")

    _set(project_tree, dataset_id, update_frequency="annually", status="deprecated")
    with pytest.raises(lifecycle.LifecycleError, match="deprecated"):
        lifecycle.snooze(db, dataset_id=dataset_id, actor="t")


def test_snooze_cli(project_tree, populate_dataset, monkeypatch) -> None:
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "false")
    dataset_id = _scheduled(project_tree, populate_dataset, due=TODAY)
    result = CliRunner().invoke(
        cli,
        ["--root", str(project_tree["root"]), "snooze", dataset_id,
         "--until", "2031-01-15", "--reason", "waiting"],
    )
    assert result.exit_code == 0, result.output
    assert "2031-01-15" in result.output
    assert _get(project_tree, dataset_id)["next_update_due"] == "2031-01-15T00:00:00Z"


# --- refresh and reconcile ----------------------------------------------

def _touch(project_tree, rel: str) -> None:
    """Change the library file's mtime so its snapshot has drifted."""
    path = project_tree["library"] / rel
    stat = path.stat()
    os.utime(path, (stat.st_atime, stat.st_mtime + 120))


def test_steward_refresh_of_a_due_dataset_moves_the_due_date(
    project_tree, populate_dataset,
) -> None:
    dataset_id, rel = populate_dataset()
    _set(
        project_tree, dataset_id,
        update_frequency="annually",
        next_update_due=_stored(TODAY - timedelta(days=3)),
    )
    _touch(project_tree, rel)

    row = lifecycle.refresh(
        project_tree["db"], project_tree["library"],
        dataset_id=dataset_id, actor="t", advance_update_due=True,
    )
    assert row["next_update_due"] == _stored(
        update_tracking.next_review_date("annually", TODAY)
    )


def test_refresh_leaves_a_dataset_that_is_not_due(
    project_tree, populate_dataset,
) -> None:
    dataset_id, rel = populate_dataset()
    due = _stored(TODAY + timedelta(days=90))
    _set(project_tree, dataset_id, update_frequency="annually", next_update_due=due)
    _touch(project_tree, rel)

    row = lifecycle.refresh(
        project_tree["db"], project_tree["library"],
        dataset_id=dataset_id, actor="t", advance_update_due=True,
    )
    assert row["next_update_due"] == due


def test_reconcile_reports_due_without_clearing_it(
    project_tree, populate_dataset,
) -> None:
    dataset_id, rel = populate_dataset()
    due = _stored(TODAY - timedelta(days=3))
    _set(project_tree, dataset_id, update_frequency="annually", next_update_due=due)
    _touch(project_tree, rel)  # reconcile auto-refreshes this drift

    result = reconcile.reconcile(
        project_tree["library"], project_tree["db"], project_tree["root"] / "reports",
        actor="t",
    )

    assert len(result.auto_resolved) == 1
    assert [i.dataset_id for i in result.updates.due] == [dataset_id]
    assert result.total_findings == 0  # a reminder, not a finding
    assert _get(project_tree, dataset_id)["next_update_due"] == due

    report = result.report_path.read_text(encoding="utf-8")
    assert "- Updates due (reminder): 1" in report
    assert "## Updates due" in report
    assert dataset_id in report.split("## Updates due", 1)[1]


def test_reconcile_cli_prints_the_reminder(
    project_tree, populate_dataset, monkeypatch,
) -> None:
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "false")
    dataset_id, _ = populate_dataset()
    _set(
        project_tree, dataset_id,
        update_frequency="annually", next_update_due=_stored(TODAY),
    )
    result = CliRunner().invoke(cli, ["--root", str(project_tree["root"]), "reconcile"])
    assert result.exit_code == 0, result.output
    assert "updates due: 1" in result.output


# --- sheets -------------------------------------------------------------

def test_export_shows_frequency_and_a_plain_date(
    project_tree, populate_dataset,
) -> None:
    plain, _ = populate_dataset()
    scheduled, _ = populate_dataset("lakes_2024.gpkg")
    _set(
        project_tree, scheduled,
        update_frequency="biannually", next_update_due="2027-10-01T00:00:00Z",
    )
    out = project_tree["root"] / "inventory" / "inventory.xlsx"
    export_xlsx.export(project_tree["db"], out)

    ws = load_workbook(out)[export_xlsx.INVENTORY_SHEET_NAME]
    headers = [c.value for c in ws[1]]
    rows = {
        r[headers.index("dataset_id")]: dict(zip(headers, r))
        for r in ws.iter_rows(min_row=2, values_only=True)
    }
    assert rows[plain]["update_frequency"] == "NA"
    assert rows[plain]["next_update_due"] is None
    assert rows[scheduled]["update_frequency"] == "biannually"
    assert rows[scheduled]["next_update_due"] == "2027-10-01"


def test_sheet_columns() -> None:
    pending = dict(pending_sheet.COLUMNS)
    assert pending["update_frequency"] == "local_required"
    # The review date is the pipeline's: not in the review sheet, grey
    # in the inventory view.
    assert "next_update_due" not in pending
    inventory = dict(export_xlsx._INVENTORY_LAYOUT)
    assert inventory["update_frequency"] == "local_required"
    assert inventory["next_update_due"] == "system"


# --- migration 013 ------------------------------------------------------

def _columns(db_path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {r[1] for r in conn.execute("PRAGMA table_info(datasets)")}


def _versions(db_path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}


def test_migration_adds_columns_to_pre_013_catalogue(
    project_tree, populate_dataset,
) -> None:
    dataset_id, _ = populate_dataset()
    db_path = project_tree["db"]
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("ALTER TABLE datasets DROP COLUMN update_frequency")
        conn.execute("ALTER TABLE datasets DROP COLUMN next_update_due")
        # A catalogue from before 013 does not record it either.
        conn.execute("DELETE FROM schema_migrations WHERE version = '013'")
        conn.commit()

    assert m013.run(db_path=db_path) == 0

    assert {"update_frequency", "next_update_due"} <= _columns(db_path)
    assert "013" in _versions(db_path)
    row = inventory_manager.get_dataset(db_path, dataset_id)
    assert row["update_frequency"] == "NA"
    assert row["next_update_due"] is None

    with closing(sqlite3.connect(db_path)) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE datasets SET update_frequency = 'monthly'")


def test_migration_on_fresh_catalogue_and_twice(tmp_path) -> None:
    db_path = tmp_path / "inventory.db"
    _db.get_connection(db_path).close()
    # A new catalogue is stamped with every migration; take 013's stamp
    # off to stand for one made by a release that had the columns only.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version = '013'")
        conn.commit()
    assert m013.run(db_path=db_path) == 0
    assert "013" in _versions(db_path)
    assert m013.run(db_path=db_path) == 1
    assert m013.run(db_path=tmp_path / "nope.db") == 1
