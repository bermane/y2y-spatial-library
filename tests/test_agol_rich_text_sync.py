"""Formatted descriptions through push, compare, pull and the CLI.

No AGOL contact: the GIS and its items are MagicMocks, as in
tests/test_agol_sync.py and tests/test_agol_push.py.
"""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from pipeline import agol_config, agol_sync, inventory_manager
from pipeline.__main__ import cli
from tests.test_agol_push import _full_row, _make_gis
from tests.test_agol_sync import _make_drifted_agol_item

LAST_SYNC = "2026-12-01T00:00:00Z"


@pytest.fixture
def _config_no_cache() -> agol_config.AgolConfig:
    """A config with the group id already known, so nothing looks it up."""
    return agol_config.AgolConfig(conservation_atlas_group_id="cached_group_xyz")


def _ms(iso: str) -> int:
    dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def _insert(db, dataset_id: str, *, description: str = "Description.",
            sync_status: str = "conflict", last_synced_at: str | None = LAST_SYNC):
    row = _full_row(
        dataset_id=dataset_id, file_path=f"Water/{dataset_id}.gpkg",
        sync_status=sync_status, agol_item_id=f"item_{dataset_id}",
    )
    row["description"] = description
    row["last_synced_at"] = last_synced_at
    inventory_manager.insert_dataset(db, row)
    return row


# ----- compare ---------------------------------------------------------------


def test_diff_ignores_how_agol_spells_supported_formatting() -> None:
    row = _full_row(dataset_id="ds_a", file_path="Water/a.gpkg")
    row["description"] = "**Overview**\n\nBody text.\n\n- one\n- two"
    item = _make_drifted_agol_item(description=(
        "<div><p><strong>Overview</strong></p><p>Body&nbsp;text.</p>"
        "<ul><li><p>one</p></li><li>two</li></ul></div>"
    ))
    assert agol_sync._diff_adoption_fields(row, item) == []


def test_diff_matches_what_push_sends() -> None:
    row = _full_row(dataset_id="ds_a", file_path="Water/a.gpkg")
    row["description"] = "**T**\nline\n\n1. a\n2. b\n\n[x](https://y2y.net) & more"
    sent = agol_sync.compute_item_properties(row)["description"]
    assert sent.startswith("<p><b>T</b><br>line</p><ol>")
    item = _make_drifted_agol_item(description=sent)
    assert agol_sync._diff_adoption_fields(row, item) == []


def test_diff_leaves_plain_text_from_older_pushes_alone() -> None:
    row = _full_row(dataset_id="ds_a", file_path="Water/a.gpkg")
    row["description"] = "Line one\nLine two"
    for stored in ("Line one\nLine two", "<p>Line one Line two</p>"):
        item = _make_drifted_agol_item(description=stored)
        assert agol_sync._diff_adoption_fields(row, item) == []


def test_diff_reports_agol_formatting_in_marks_form() -> None:
    row = _full_row(dataset_id="ds_a", file_path="Water/a.gpkg")
    item = _make_drifted_agol_item(
        description="<p><b>Title</b></p><p>Description.</p>",
    )
    assert agol_sync._diff_adoption_fields(row, item) == [
        ("description", "**Title**\n\nDescription.", "Description."),
    ]


def test_diff_flags_styling_the_catalogue_cannot_hold() -> None:
    row = _full_row(dataset_id="ds_a", file_path="Water/a.gpkg")
    item = _make_drifted_agol_item(
        description='<p><span style="color:#f00">Description.</span></p>',
    )
    diffs = agol_sync._diff_adoption_fields(row, item)
    assert [d[0] for d in diffs] == ["description"]


def test_terms_of_use_and_acknowledgements_stay_plain() -> None:
    row = _full_row(dataset_id="ds_a", file_path="Water/a.gpkg")
    row["terms_of_use"] = "**Not** bold"
    row["acknowledgements"] = "- not a list"
    props = agol_sync.compute_item_properties(row)
    assert props["licenseInfo"] == "**Not** bold"
    assert props["accessInformation"] == "- not a list"
    assert props["snippet"] == "Summary."


# ----- pull --accept ---------------------------------------------------------


def test_accept_stores_marks_and_sends_the_cleaned_html_back(
    project_tree, _config_no_cache,
) -> None:
    db = project_tree["db"]
    _insert(db, "ds_acc")
    item = _make_drifted_agol_item(description=(
        "<h2>Overview</h2>"
        '<p><span style="color:#ff0000">Red</span> and <u>under</u> '
        "<strong>bold</strong></p>"
    ))
    gis = MagicMock()
    gis.content.get.return_value = item

    result = agol_sync.pull(
        db, "ds_acc", gis, _config_no_cache,
        library_root=project_tree["library"], actor="tester",
        resolution="accept_agol",
    )

    fresh = inventory_manager.get_dataset(db, "ds_acc")
    assert fresh["description"] == "**Overview**\n\nRed and under **bold**"
    assert fresh["sync_status"] == "clean"
    assert fresh["last_synced_at"] > LAST_SYNC
    # The cleaned version goes back, so AGOL loses the same styling now.
    item.update.assert_called_once_with(item_properties={
        "description": "<p><b>Overview</b></p><p>Red and under <b>bold</b></p>",
    })
    for name in ("heading style (kept as bold)", "text colour", "underline"):
        assert name in result.note
    log = inventory_manager.load_changelog(db)
    assert any("styling removed" in (r["note"] or "") for r in log)


def test_accept_without_a_description_change_sends_nothing(
    project_tree, _config_no_cache,
) -> None:
    db = project_tree["db"]
    _insert(db, "ds_title")
    item = _make_drifted_agol_item(title="New title on AGOL")
    gis = MagicMock()
    gis.content.get.return_value = item

    result = agol_sync.pull(
        db, "ds_title", gis, _config_no_cache,
        library_root=project_tree["library"], actor="tester",
        resolution="accept_agol",
    )
    assert result.sync_status_after == "clean"
    item.update.assert_not_called()
    assert inventory_manager.get_dataset(db, "ds_title")["title"] == (
        "New title on AGOL"
    )


def test_accept_keeps_the_catalogue_write_when_agol_refuses_the_resend(
    project_tree, _config_no_cache,
) -> None:
    """An AGOL failure must never block a catalogue write."""
    db = project_tree["db"]
    _insert(db, "ds_fail")
    item = _make_drifted_agol_item(description="<p><i>New</i> words</p>")
    item.update.side_effect = RuntimeError("AGOL 500")
    gis = MagicMock()
    gis.content.get.return_value = item

    result = agol_sync.pull(
        db, "ds_fail", gis, _config_no_cache,
        library_root=project_tree["library"], actor="tester",
        resolution="accept_agol",
    )
    fresh = inventory_manager.get_dataset(db, "ds_fail")
    assert fresh["description"] == "*New* words"
    assert fresh["sync_status"] == result.sync_status_after == "pending_push"
    assert "next push" in result.note


def test_preview_accept_is_read_only(project_tree) -> None:
    db = project_tree["db"]
    _insert(db, "ds_p1", sync_status="pending_pull")
    _insert(db, "ds_p2", sync_status="conflict")
    _insert(db, "ds_clean", sync_status="clean")
    item = _make_drifted_agol_item(
        description='<p style="text-align:center">Description.</p>',
    )
    gis = MagicMock()
    gis.content.get.return_value = item

    previews = agol_sync.preview_accept(db, gis)

    assert [p.dataset_id for p in previews] == ["ds_p1", "ds_p2"]
    assert all(p.fields == ["description"] for p in previews)
    assert all(p.dropped_styling == ["alignment"] for p in previews)
    item.update.assert_not_called()
    assert inventory_manager.get_dataset(db, "ds_p1")["sync_status"] == "pending_pull"
    assert inventory_manager.load_changelog(db) == []


def test_pull_all_pending_accept_takes_every_waiting_row(
    project_tree, _config_no_cache,
) -> None:
    db = project_tree["db"]
    _insert(db, "ds_p1", sync_status="pending_pull")
    _insert(db, "ds_p2", sync_status="conflict")
    _insert(db, "ds_clean", sync_status="clean")
    item = _make_drifted_agol_item(description="<p><b>New</b></p>")
    gis = MagicMock()
    gis.content.get.return_value = item

    results = agol_sync.pull_all_pending(
        db, gis, _config_no_cache,
        library_root=project_tree["library"], actor="tester",
        resolution="accept_agol",
    )
    assert sorted(r.dataset_id for r in results) == ["ds_p1", "ds_p2"]
    assert all(r.sync_status_after == "clean" for r in results)
    for did in ("ds_p1", "ds_p2"):
        assert inventory_manager.get_dataset(db, did)["description"] == "**New**"
    assert inventory_manager.get_dataset(db, "ds_clean")["description"] == (
        "Description."
    )


# ----- push guard ------------------------------------------------------------


def _existing_item(modified_iso: str | None) -> MagicMock:
    existing = MagicMock()
    existing.id = "item_ds_g"
    existing.sharing = MagicMock()
    existing.sharing.sharing_level = "ORGANIZATION"
    existing.related_items.return_value = []
    if modified_iso is not None:
        existing.modified = _ms(modified_iso)
    return existing


def test_push_stops_when_agol_was_edited_after_the_last_sync(
    project_tree, _config_no_cache, valid_gpkg_factory,
) -> None:
    db = project_tree["db"]
    valid_gpkg_factory("ds_g.gpkg", dest_dir=project_tree["library"] / "Water")
    _insert(db, "ds_g", description="Edited in the spreadsheet.",
            sync_status="pending_push")
    existing = _existing_item("2026-12-05T10:00:00Z")
    gis = _make_gis(existing_item=existing)

    result = agol_sync.push(
        db, "ds_g", gis, _config_no_cache,
        library_root=project_tree["library"], actor="tester",
        cache_dir=project_tree["root"] / ".y2y",
    )

    assert result.sync_status_after == "pending_pull"
    assert result.note.startswith(agol_sync.PUSH_STOPPED_PREFIX)
    assert result.error is None
    existing.update.assert_not_called()
    gis.content.add.assert_not_called()
    fresh = inventory_manager.get_dataset(db, "ds_g")
    # The catalogue edit is kept; only the push is held back.
    assert fresh["description"] == "Edited in the spreadsheet."
    assert fresh["sync_status"] == "pending_pull"
    assert fresh["last_synced_at"] == LAST_SYNC
    log = inventory_manager.load_changelog(db)
    assert any("push stopped" in (r["note"] or "") for r in log)


def test_push_goes_ahead_when_agol_is_not_newer(
    project_tree, _config_no_cache, valid_gpkg_factory,
) -> None:
    db = project_tree["db"]
    valid_gpkg_factory("ds_g.gpkg", dest_dir=project_tree["library"] / "Water")
    _insert(db, "ds_g", sync_status="pending_push",
            last_synced_at="2030-01-01T00:00:00Z")
    gis = _make_gis(existing_item=_existing_item("2026-12-05T10:00:00Z"))

    result = agol_sync.push(
        db, "ds_g", gis, _config_no_cache,
        library_root=project_tree["library"], actor="tester",
        cache_dir=project_tree["root"] / ".y2y",
    )
    assert result.sync_status_after == "clean"


def test_push_overwrites_on_purpose_when_asked(
    project_tree, _config_no_cache, valid_gpkg_factory,
) -> None:
    """`pull --reject` passes overwrite_agol_edits=True."""
    db = project_tree["db"]
    valid_gpkg_factory("ds_g.gpkg", dest_dir=project_tree["library"] / "Water")
    _insert(db, "ds_g", sync_status="pending_push")
    gis = _make_gis(existing_item=_existing_item("2026-12-05T10:00:00Z"))

    result = agol_sync.push(
        db, "ds_g", gis, _config_no_cache,
        library_root=project_tree["library"], actor="tester",
        cache_dir=project_tree["root"] / ".y2y",
        overwrite_agol_edits=True,
    )
    assert result.sync_status_after == "clean"


def test_push_dry_run_and_first_publish_skip_the_guard(
    project_tree, _config_no_cache, valid_gpkg_factory,
) -> None:
    db = project_tree["db"]
    valid_gpkg_factory("ds_g.gpkg", dest_dir=project_tree["library"] / "Water")
    _insert(db, "ds_g", sync_status="pending_push")
    gis = _make_gis(existing_item=_existing_item("2026-12-05T10:00:00Z"))

    result = agol_sync.push(
        db, "ds_g", gis, _config_no_cache,
        library_root=project_tree["library"], actor="tester", dry_run=True,
    )
    assert result.action == "push (dry-run)"
    assert inventory_manager.get_dataset(db, "ds_g")["sync_status"] == "pending_push"

    never_synced = {"dataset_id": "x", "agol_item_id": None, "last_synced_at": None}
    assert agol_sync._stop_push_for_agol_edit(
        db, never_synced, gis, actor="t", sync_status_before="unpublished",
    ) is None


# ----- CLI -------------------------------------------------------------------


@pytest.fixture
def _cli_agol(monkeypatch, project_tree):
    """Point the CLI at a fake AGOL holding one edited item."""
    item = _make_drifted_agol_item(
        description='<p><b>Title</b></p><p><u>Description.</u></p>',
    )
    gis = MagicMock()
    gis.content.get.return_value = item
    monkeypatch.setattr(agol_sync, "get_gis", lambda cfg: gis)
    monkeypatch.setattr(
        agol_config, "load_config",
        lambda *a, **k: agol_config.AgolConfig(
            conservation_atlas_group_id="cached_group_xyz", auto_push=False,
        ),
    )
    return item


def _run(project_tree, *args, input: str | None = None):
    return CliRunner().invoke(
        cli, ["--root", str(project_tree["root"]), *args],
        input=input, catch_exceptions=False,
    )


def test_cli_accept_lists_dropped_styling_and_asks_first(
    project_tree, _cli_agol,
) -> None:
    db = project_tree["db"]
    _insert(db, "ds_cli")

    declined = _run(project_tree, "agol-sync", "pull", "ds_cli", "--accept", input="n\n")
    assert declined.exit_code == 1
    assert "underline" in declined.output
    assert "nothing was changed" in declined.output
    assert inventory_manager.get_dataset(db, "ds_cli")["description"] == "Description."
    _cli_agol.update.assert_not_called()

    accepted = _run(project_tree, "agol-sync", "pull", "ds_cli", "--accept", input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert inventory_manager.get_dataset(db, "ds_cli")["description"] == (
        "**Title**\n\nDescription."
    )


def test_cli_all_pending_accept_confirms_once(project_tree, _cli_agol) -> None:
    db = project_tree["db"]
    _insert(db, "ds_one", sync_status="pending_pull")
    _insert(db, "ds_two", sync_status="pending_pull")

    result = _run(
        project_tree, "agol-sync", "pull", "--all-pending", "--accept", input="y\n",
    )
    assert result.exit_code == 0, result.output
    assert result.output.count("Accept the ArcGIS Online edits for 2 layer(s)?") == 1
    for did in ("ds_one", "ds_two"):
        row = inventory_manager.get_dataset(db, did)
        assert row["description"] == "**Title**\n\nDescription."
        assert row["sync_status"] == "clean"


def test_cli_all_pending_still_refuses_reject(project_tree, _cli_agol) -> None:
    result = _run(project_tree, "agol-sync", "pull", "--all-pending", "--reject")
    assert result.exit_code != 0
    assert "--reject" in result.output


def test_cli_reports_a_stopped_push(project_tree, monkeypatch, capsys) -> None:
    from pipeline import __main__ as main

    db = project_tree["db"]
    _insert(db, "ds_stop", sync_status="clean")
    monkeypatch.setattr(main, "_agol_auto_push_enabled", lambda: True)
    before = main._sync_statuses(db, ["ds_stop", "ds_missing"])
    assert before == {"ds_stop": "clean"}

    main._report_push_stopped(db, before)
    assert "not sent" not in capsys.readouterr().out

    inventory_manager.update_dataset(db, "ds_stop", {"sync_status": "pending_pull"})
    main._report_push_stopped(db, before)
    out = capsys.readouterr().out
    assert "not sent to ArcGIS Online" in out
    assert "y2y agol-sync pull ds_stop" in out
