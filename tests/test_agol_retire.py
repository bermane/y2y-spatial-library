"""Deprecated and tombstoned datasets leave ArcGIS Online.

A row is "due for removal" when its status is ``deprecated`` or
``tombstoned`` and it still carries an ``agol_item_id``. The auto-sync
hook removes it right away; ``agol-sync reconcile`` is the safety net.
The library file (for deprecated rows) and the catalogue row are kept.

All AGOL access is mocked. Nothing here contacts ArcGIS Online.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from pipeline import agol_config, agol_sync, inventory_manager, lifecycle
from pipeline.__main__ import cli
from tests.test_agol_push import _full_row


@pytest.fixture
def config() -> agol_config.AgolConfig:
    return agol_config.AgolConfig(
        conservation_atlas_group_id="cached_group_xyz",
    )


def _published_row(db: Path, dataset_id: str = "ds_old", **overrides) -> dict:
    row = _full_row(
        dataset_id=dataset_id, file_path=f"Water/{dataset_id}.gpkg",
        sync_status="clean", agol_item_id=f"svc_{dataset_id}",
        agol_format="feature-layer",
    )
    row["agol_published_at"] = "2026-01-01T00:00:00Z"
    row["last_synced_at"] = "2026-01-02T00:00:00Z"
    row.update(overrides)
    inventory_manager.insert_dataset(db, row)
    return row


def _fake_gis(*, delete_error: Exception | None = None, delete_returns=True):
    """A GIS whose content.get() returns one service + one source item."""
    source_item = MagicMock()
    service_item = MagicMock()
    service_item.id = "svc"
    service_item.related_items.return_value = [source_item]
    if delete_error is not None:
        service_item.delete.side_effect = delete_error
    else:
        service_item.delete.return_value = delete_returns
    # Not in use, so a deprecated dataset's layer is deleted: no web
    # map in the organisation and no requests in the last six months.
    service_item.url = "https://services.arcgis.com/org/arcgis/rest/services/svc/FeatureServer"
    service_item.content_status = ""
    service_item.usage.return_value = {"data": []}
    gis = MagicMock()
    gis.content.get.return_value = service_item
    gis.content.search.return_value = []
    return gis, service_item, source_item


def _auto_push_on(monkeypatch, gis) -> MagicMock:
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "true")
    get_gis = MagicMock(return_value=gis)
    monkeypatch.setattr(agol_sync, "get_gis", get_gis)
    return get_gis


# --- deprecating through `update` -------------------------------------


def test_deprecating_published_row_removes_agol_items(
    project_tree, monkeypatch,
) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, service_item, source_item = _fake_gis()
    _auto_push_on(monkeypatch, gis)

    lifecycle.update(
        db, dataset_id="ds_old", fields={"status": "deprecated"},
        actor="tester", library_root=project_tree["library"], auto_push=True,
    )

    source_item.delete.assert_called_once_with(permanent=True)
    service_item.delete.assert_called_once_with(permanent=True)
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["status"] == "deprecated"
    assert fresh["agol_item_id"] is None
    assert fresh["agol_published_at"] is None
    assert fresh["sync_status"] == "unpublished"
    # The old item id survives in the changelog for the audit trail.
    log = inventory_manager.load_changelog(db)
    assert any("svc_ds_old" in (r["note"] or "") for r in log)


def test_deprecating_keeps_library_file_and_row(
    project_tree, populate_dataset, monkeypatch,
) -> None:
    db = project_tree["db"]
    dataset_id, rel = populate_dataset()
    inventory_manager.update_dataset(db, dataset_id, {
        "agol_item_id": "svc_real", "sync_status": "clean",
        "agol_format": "feature-layer",
    })
    gis, _, _ = _fake_gis()
    _auto_push_on(monkeypatch, gis)

    lifecycle.update(
        db, dataset_id=dataset_id, fields={"status": "deprecated"},
        actor="tester", library_root=project_tree["library"], auto_push=True,
    )

    assert (project_tree["library"] / rel).exists()
    fresh = inventory_manager.get_dataset(db, dataset_id)
    assert fresh is not None
    assert fresh["status"] == "deprecated"
    assert fresh["agol_item_id"] is None


def test_deprecating_with_auto_push_off_does_not_contact_agol(
    project_tree, monkeypatch,
) -> None:
    db = project_tree["db"]
    _published_row(db)
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "false")
    get_gis = MagicMock()
    monkeypatch.setattr(agol_sync, "get_gis", get_gis)

    lifecycle.update(
        db, dataset_id="ds_old", fields={"status": "deprecated"},
        actor="tester", library_root=project_tree["library"], auto_push=True,
    )

    get_gis.assert_not_called()
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["status"] == "deprecated"
    assert fresh["agol_item_id"] == "svc_ds_old"  # still due for removal
    # Not stranded in pending_push: deprecated rows are never marked dirty.
    assert fresh["sync_status"] == "clean"


def test_deprecating_when_agol_unreachable_keeps_link_and_audits(
    project_tree, monkeypatch,
) -> None:
    db = project_tree["db"]
    _published_row(db)
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "true")
    monkeypatch.setattr(
        agol_sync, "get_gis",
        MagicMock(side_effect=agol_sync.AgolAuthError("offline")),
    )

    lifecycle.update(
        db, dataset_id="ds_old", fields={"status": "deprecated"},
        actor="tester", library_root=project_tree["library"], auto_push=True,
    )

    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["status"] == "deprecated"  # the catalogue write landed
    assert fresh["agol_item_id"] == "svc_ds_old"
    log = inventory_manager.load_changelog(db)
    deferred = [r for r in log if "AGOL removal deferred" in (r["note"] or "")]
    assert len(deferred) == 1


def test_deprecating_unpublished_row_does_nothing_on_agol(
    project_tree, monkeypatch,
) -> None:
    db = project_tree["db"]
    row = _full_row(dataset_id="ds_never", file_path="Water/n.gpkg")
    inventory_manager.insert_dataset(db, row)
    gis, _, _ = _fake_gis()
    get_gis = _auto_push_on(monkeypatch, gis)

    lifecycle.update(
        db, dataset_id="ds_never", fields={"status": "deprecated"},
        actor="tester", library_root=project_tree["library"], auto_push=True,
    )

    get_gis.assert_not_called()
    fresh = inventory_manager.get_dataset(db, "ds_never")
    assert fresh["status"] == "deprecated"
    assert fresh["sync_status"] == "unpublished"


def test_reactivating_publishes_again_as_new_item(
    project_tree, monkeypatch,
) -> None:
    """deprecated + unpublished -> active hands the row to push()."""
    db = project_tree["db"]
    row = _full_row(dataset_id="ds_back", file_path="Water/b.gpkg")
    row["status"] = "deprecated"
    inventory_manager.insert_dataset(db, row)
    _auto_push_on(monkeypatch, MagicMock())

    def _fake_push(db_path, dataset_id, gis, config, **kwargs):
        inventory_manager.update_dataset(db_path, dataset_id, {
            "agol_item_id": "svc_new", "sync_status": "clean",
        })
        return agol_sync.SyncResult(
            dataset_id=dataset_id, action="push",
            sync_status_before="unpublished", sync_status_after="clean",
            agol_item_id="svc_new", note="ok",
        )

    push_mock = MagicMock(side_effect=_fake_push)
    monkeypatch.setattr(agol_sync, "push", push_mock)

    lifecycle.update(
        db, dataset_id="ds_back", fields={"status": "active"},
        actor="tester", library_root=project_tree["library"], auto_push=True,
    )

    push_mock.assert_called_once()
    fresh = inventory_manager.get_dataset(db, "ds_back")
    assert fresh["status"] == "active"
    assert fresh["agol_item_id"] == "svc_new"


# --- failed deletions keep the link ------------------------------------


@pytest.mark.parametrize("failure", ["raises", "returns_false"])
def test_unpublish_keeps_link_when_service_deletion_fails(
    project_tree, config, failure,
) -> None:
    db = project_tree["db"]
    _published_row(db)
    if failure == "raises":
        gis, _, _ = _fake_gis(delete_error=Exception("protected"))
    else:
        gis, _, _ = _fake_gis(delete_returns=False)

    result = agol_sync.unpublish(db, "ds_old", gis, config, actor="tester")

    assert result.error
    assert result.sync_status_after == "error"
    assert result.agol_item_id == "svc_ds_old"
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["agol_item_id"] == "svc_ds_old"
    assert fresh["agol_published_at"] == "2026-01-01T00:00:00Z"
    assert fresh["sync_status"] == "error"
    assert "unpublish failed" in (fresh["internal_notes"] or "")
    log = inventory_manager.load_changelog(db)
    assert any("unpublish failed" in (r["note"] or "") for r in log)


def test_unpublish_turns_off_delete_protection_first(
    project_tree, config,
) -> None:
    """An Authoritative layer is delete-protected on AGOL; retire clears it."""
    db = project_tree["db"]
    _published_row(db)
    gis, service_item, source_item = _fake_gis()
    service_item.protected = True
    service_item.protect.return_value = {"success": True}
    calls: list[str] = []
    service_item.protect.side_effect = (
        lambda **kw: calls.append("unprotect") or {"success": True}
    )
    source_item.delete.side_effect = lambda **kw: calls.append("source") or True
    service_item.delete.side_effect = lambda **kw: calls.append("service") or True

    result = agol_sync.unpublish(db, "ds_old", gis, config, actor="tester")

    assert result.error is None
    service_item.protect.assert_called_once_with(enable=False)
    assert calls == ["unprotect", "source", "service"]
    assert inventory_manager.get_dataset(db, "ds_old")["agol_item_id"] is None


def test_unpublish_leaves_unprotected_items_alone(project_tree, config) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, service_item, _ = _fake_gis()
    service_item.protected = False

    agol_sync.unpublish(db, "ds_old", gis, config, actor="tester")

    service_item.protect.assert_not_called()
    service_item.delete.assert_called_once()


@pytest.mark.parametrize("failure", ["raises", "success_false"])
def test_unpublish_deletes_nothing_when_protection_stays_on(
    project_tree, config, failure,
) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, service_item, source_item = _fake_gis()
    service_item.protected = True
    if failure == "raises":
        service_item.protect.side_effect = Exception("no privilege")
    else:
        service_item.protect.return_value = {"success": False}

    result = agol_sync.unpublish(db, "ds_old", gis, config, actor="tester")

    assert result.error
    source_item.delete.assert_not_called()
    service_item.delete.assert_not_called()
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["agol_item_id"] == "svc_ds_old"
    assert fresh["sync_status"] == "error"
    assert "delete protection" in (fresh["internal_notes"] or "")


def test_unpublish_source_only_failure_still_clears_link(
    project_tree, config,
) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, _, source_item = _fake_gis()
    source_item.delete.side_effect = Exception("source stuck")

    result = agol_sync.unpublish(db, "ds_old", gis, config, actor="tester")

    assert result.error is None
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["agol_item_id"] is None
    assert "unpublish warnings" in (fresh["internal_notes"] or "")


# --- reconcile is the safety net ---------------------------------------


def _reconcile(project_tree, gis, config, **kwargs):
    return agol_sync.reconcile_bidirectional(
        project_tree["db"], gis, config,
        library_root=project_tree["library"], actor="tester",
        reports_dir=project_tree["root"] / "reports", **kwargs,
    )


@pytest.mark.parametrize("status", ["deprecated", "tombstoned"])
def test_reconcile_removes_retired_rows_still_linked(
    project_tree, config, status,
) -> None:
    db = project_tree["db"]
    _published_row(db, status=status)
    gis, service_item, _ = _fake_gis()

    report = _reconcile(project_tree, gis, config)

    service_item.delete.assert_called_once_with(permanent=True)
    assert report.counts_by_bucket == {"removed_retired": 1}
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["status"] == status
    assert fresh["agol_item_id"] is None
    assert "Removed from AGOL" in report.report_path.read_text(encoding="utf-8")


def test_reconcile_dry_run_reports_removal_without_deleting(
    project_tree, config,
) -> None:
    db = project_tree["db"]
    _published_row(db, status="deprecated")
    gis, service_item, _ = _fake_gis()

    report = _reconcile(project_tree, gis, config, dry_run=True)

    service_item.delete.assert_not_called()
    gis.content.get.assert_not_called()
    assert "would check whether AGOL item" in report.outcomes[0].note
    # Not "skipped": the real run acts on these rows.
    assert report.counts_by_bucket == {"would_remove": 1}
    assert "Dry run: would be removed from AGOL" in report.report_path.read_text()
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["agol_item_id"] == "svc_ds_old"
    assert fresh["sync_status"] == "clean"


def test_reconcile_reports_failed_removal_and_retries_next_run(
    project_tree, config,
) -> None:
    db = project_tree["db"]
    _published_row(db, status="deprecated")
    gis, _, _ = _fake_gis(delete_error=Exception("protected"))

    report = _reconcile(project_tree, gis, config)
    assert report.counts_by_bucket == {"remove_failed": 1}
    assert inventory_manager.get_dataset(db, "ds_old")["agol_item_id"] == "svc_ds_old"

    gis_ok, _, _ = _fake_gis()
    report = _reconcile(project_tree, gis_ok, config)
    assert report.counts_by_bucket == {"removed_retired": 1}
    assert inventory_manager.get_dataset(db, "ds_old")["agol_item_id"] is None


def test_reconcile_leaves_unlinked_retired_rows_alone(
    project_tree, config,
) -> None:
    db = project_tree["db"]
    row = _full_row(dataset_id="ds_never", file_path="Water/n.gpkg")
    row["status"] = "deprecated"
    inventory_manager.insert_dataset(db, row)
    gis, _, _ = _fake_gis()

    report = _reconcile(project_tree, gis, config)

    assert report.outcomes == []
    gis.content.get.assert_not_called()


# --- tombstone ---------------------------------------------------------


def test_tombstone_removes_agol_items(project_tree, monkeypatch) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, service_item, _ = _fake_gis()
    _auto_push_on(monkeypatch, gis)

    lifecycle.tombstone(
        db, project_tree["library"],
        dataset_id="ds_old", actor="tester", auto_push=True,
    )

    service_item.delete.assert_called_once_with(permanent=True)
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["status"] == "tombstoned"
    assert fresh["agol_item_id"] is None


# --- CLI ---------------------------------------------------------------


def _invoke(project_tree, args, **kwargs):
    return CliRunner().invoke(
        cli, ["--root", str(project_tree["root"]), *args], **kwargs,
    )


def test_cli_update_declined_changes_nothing(project_tree, monkeypatch) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, service_item, _ = _fake_gis()
    _auto_push_on(monkeypatch, gis)

    result = _invoke(
        project_tree, ["update", "ds_old", "--set", "status=deprecated"],
        input="n\n",
    )

    assert result.exit_code != 0
    assert "permanently deleted" in result.output
    assert "marked Deprecated" in result.output
    service_item.delete.assert_not_called()
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["status"] == "active"
    assert fresh["agol_item_id"] == "svc_ds_old"


def test_cli_update_confirmed_removes_layer(project_tree, monkeypatch) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, service_item, _ = _fake_gis()
    _auto_push_on(monkeypatch, gis)

    result = _invoke(
        project_tree, ["update", "ds_old", "--set", "status=deprecated"],
        input="y\n",
    )

    assert result.exit_code == 0, result.output
    assert "removed from ArcGIS Online" in result.output
    service_item.delete.assert_called_once_with(permanent=True)
    assert inventory_manager.get_dataset(db, "ds_old")["agol_item_id"] is None


def test_cli_update_yes_skips_prompt(project_tree, monkeypatch) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, _, _ = _fake_gis()
    _auto_push_on(monkeypatch, gis)

    result = _invoke(
        project_tree,
        ["update", "ds_old", "--set", "status=deprecated", "--yes"],
    )

    assert result.exit_code == 0, result.output
    assert inventory_manager.get_dataset(db, "ds_old")["status"] == "deprecated"


def test_cli_update_auto_push_off_notes_later_removal(
    project_tree, monkeypatch,
) -> None:
    db = project_tree["db"]
    _published_row(db)
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "false")
    get_gis = MagicMock()
    monkeypatch.setattr(agol_sync, "get_gis", get_gis)

    result = _invoke(
        project_tree, ["update", "ds_old", "--set", "status=deprecated"],
    )

    assert result.exit_code == 0, result.output
    assert "Auto-push is off" in result.output
    get_gis.assert_not_called()
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["status"] == "deprecated"
    assert fresh["agol_item_id"] == "svc_ds_old"


def test_cli_update_other_fields_do_not_prompt(project_tree, monkeypatch) -> None:
    db = project_tree["db"]
    _published_row(db)
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "false")

    result = _invoke(project_tree, ["update", "ds_old", "--set", "title=New"])

    assert result.exit_code == 0, result.output
    assert "ArcGIS Online" not in result.output


def test_cli_status_lists_rows_due_for_removal(project_tree, monkeypatch) -> None:
    db = project_tree["db"]
    _published_row(db, status="deprecated")
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "false")

    result = _invoke(project_tree, ["agol-sync", "status"])

    assert result.exit_code == 0, result.output
    assert "still on AGOL" in result.output
    assert "ds_old" in result.output


def test_cli_tombstone_removes_layer_and_reports(project_tree, monkeypatch) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, service_item, _ = _fake_gis()
    _auto_push_on(monkeypatch, gis)

    result = _invoke(project_tree, ["tombstone", "ds_old", "--yes"])

    assert result.exit_code == 0, result.output
    assert "removed from ArcGIS Online" in result.output
    service_item.delete.assert_called_once_with(permanent=True)
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["status"] == "tombstoned"
    assert fresh["agol_item_id"] is None


def test_cli_tombstone_declined_changes_nothing(project_tree, monkeypatch) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, service_item, _ = _fake_gis()
    _auto_push_on(monkeypatch, gis)

    result = _invoke(project_tree, ["tombstone", "ds_old"], input="n\n")

    assert result.exit_code != 0
    service_item.delete.assert_not_called()
    assert inventory_manager.get_dataset(db, "ds_old")["status"] == "active"


def test_cli_unpublish_reports_failed_deletion(project_tree, monkeypatch) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, _, _ = _fake_gis(delete_error=Exception("protected"))
    _auto_push_on(monkeypatch, gis)

    result = _invoke(project_tree, ["agol-sync", "unpublish", "ds_old", "--yes"])

    assert result.exit_code != 0
    assert "unpublish failed" in result.output
    assert inventory_manager.get_dataset(db, "ds_old")["agol_item_id"] == "svc_ds_old"


# --- deprecated but still in use: kept, marked Deprecated ---------------


def _web_map(item_id: str, title: str, data: dict, owner: str = "staff"):
    web_map = MagicMock()
    web_map.id = item_id
    web_map.type = "Web Map"
    web_map.title = title
    web_map.owner = owner
    web_map.get_data.return_value = data
    return web_map


def _in_use_gis(*, requests: int = 0, in_map: bool = True):
    gis, service_item, source_item = _fake_gis()
    service_item.id = "svc_ds_old"
    using = _web_map("map1", "Staff map", {
        "operationalLayers": [{"itemId": "svc_ds_old", "title": "Old"}],
    })
    other = _web_map("map2", "Other map", {
        "operationalLayers": [{"itemId": "something_else"}],
    })
    gis.content.search.return_value = [using, other] if in_map else [other]
    service_item.usage.return_value = {
        "data": [{"etype": "svcusg", "num": [["1764547200000", str(requests)]]}],
    }
    return gis, service_item, source_item


def _retire(project_tree, gis, config, today=date(2026, 12, 1)):
    return agol_sync.retire_from_agol(
        project_tree["db"], "ds_old", gis, config, actor="tester", today=today,
    )


def test_layer_in_a_web_map_is_kept_and_marked_deprecated(
    project_tree, config,
) -> None:
    db = project_tree["db"]
    _published_row(db, status="deprecated")
    gis, service_item, source_item = _in_use_gis()

    result = _retire(project_tree, gis, config)

    service_item.delete.assert_not_called()
    source_item.delete.assert_not_called()
    assert service_item.content_status == "deprecated"
    assert result.action == "keep_deprecated"
    assert result.error is None
    assert "'Staff map' (staff)" in result.note
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["agol_item_id"] == "svc_ds_old"
    assert fresh["sync_status"] == "clean"
    assert fresh["agol_removal_review_date"] == "2027-04-01"
    assert agol_sync.is_kept_deprecated(fresh)
    assert not agol_sync.is_due_for_removal(fresh)


def test_layer_with_recent_requests_is_kept(project_tree, config) -> None:
    db = project_tree["db"]
    _published_row(db, status="deprecated")
    gis, service_item, _ = _in_use_gis(requests=12, in_map=False)

    result = _retire(project_tree, gis, config, today=date(2027, 5, 20))

    service_item.delete.assert_not_called()
    assert "12 request(s)" in result.note
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["agol_removal_review_date"] == "2027-10-01"


def test_unused_layer_is_deleted(project_tree, config) -> None:
    db = project_tree["db"]
    _published_row(db, status="deprecated")
    gis, service_item, _ = _in_use_gis(requests=0, in_map=False)

    result = _retire(project_tree, gis, config)

    service_item.delete.assert_called_once()
    assert result.action == "unpublish"
    assert "not in use" in result.note
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["agol_item_id"] is None
    assert fresh["agol_removal_review_date"] is None


@pytest.mark.parametrize("breakage", ["search", "usage", "unreadable_map"])
def test_layer_is_kept_when_the_check_cannot_be_completed(
    project_tree, config, breakage,
) -> None:
    db = project_tree["db"]
    _published_row(db, status="deprecated")
    gis, service_item, _ = _in_use_gis(requests=0, in_map=False)
    if breakage == "search":
        gis.content.search.side_effect = Exception("offline")
    elif breakage == "usage":
        service_item.usage.side_effect = Exception("no stats")
    else:
        gis.content.search.return_value[0].get_data.side_effect = Exception("x")

    result = _retire(project_tree, gis, config)

    service_item.delete.assert_not_called()
    assert result.action == "keep_deprecated"
    assert "Could not check fully" in result.note


def test_kept_layer_records_a_refused_badge(project_tree, config) -> None:
    db = project_tree["db"]
    _published_row(db, status="deprecated")
    gis, service_item, _ = _in_use_gis()

    class _Refusing:
        id = "svc_ds_old"
        url = None
        usage = service_item.usage

        @property
        def content_status(self):
            return ""

        @content_status.setter
        def content_status(self, value):
            pass  # AGOL declines silently

    gis.content.get.return_value = _Refusing()

    result = _retire(project_tree, gis, config)

    assert "Could NOT set the Deprecated badge" in result.note
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["agol_removal_review_date"] == "2027-04-01"
    assert "Deprecated badge" in fresh["internal_notes"]


def test_tombstoned_row_is_deleted_even_when_in_use(project_tree, config) -> None:
    db = project_tree["db"]
    _published_row(db, status="tombstoned")
    gis, service_item, _ = _in_use_gis(requests=50)

    result = _retire(project_tree, gis, config)

    service_item.delete.assert_called_once()
    assert result.action == "unpublish"
    gis.content.search.assert_not_called()


@pytest.mark.parametrize(("today", "expected"), [
    (date(2026, 12, 1), "2027-04-01"),
    (date(2027, 3, 31), "2027-04-01"),
    (date(2027, 4, 1), "2027-10-01"),
    (date(2027, 10, 1), "2028-04-01"),
])
def test_next_removal_review_date(today, expected) -> None:
    assert agol_sync.next_removal_review_date(today) == expected


def test_reconcile_keeps_in_use_layer_then_waits(project_tree, config) -> None:
    db = project_tree["db"]
    _published_row(db, status="deprecated")
    gis, service_item, _ = _in_use_gis()

    first = _reconcile(project_tree, gis, config, today=date(2026, 12, 1))
    assert first.counts_by_bucket == {"kept_deprecated": 1}

    second = _reconcile(project_tree, gis, config, today=date(2027, 1, 5))
    assert second.counts_by_bucket == {"kept_waiting": 1}
    service_item.delete.assert_not_called()
    assert "2027-04-01" in second.report_path.read_text(encoding="utf-8")


def test_reconcile_lists_due_review_until_acted_on(project_tree, config) -> None:
    db = project_tree["db"]
    _published_row(
        db, status="deprecated", agol_removal_review_date="2027-04-01",
    )
    gis, service_item, _ = _in_use_gis()

    for today in (date(2027, 4, 1), date(2027, 4, 8)):
        report = _reconcile(project_tree, gis, config, today=today)
        assert report.counts_by_bucket == {"removal_review_due": 1}
    service_item.delete.assert_not_called()
    text = report.report_path.read_text(encoding="utf-8")
    assert "delete or snooze" in text
    assert "y2y agol-sync unpublish ds_old" in text
    assert "'Staff map' (staff)" in text

    # Dry run lists it too, and still changes nothing.
    dry = _reconcile(
        project_tree, gis, config, dry_run=True, today=date(2027, 4, 8),
    )
    assert dry.counts_by_bucket == {"removal_review_due": 1}


def test_snooze_moves_review_to_next_date(project_tree, config) -> None:
    db = project_tree["db"]
    _published_row(
        db, status="deprecated", agol_removal_review_date="2027-04-01",
    )

    new = agol_sync.snooze_removal_review(
        db, "ds_old", actor="tester", reason="map owners need time",
        today=date(2027, 4, 8),
    )

    assert new == "2027-10-01"
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["agol_removal_review_date"] == "2027-10-01"
    gis, _, _ = _in_use_gis()
    report = _reconcile(project_tree, gis, config, today=date(2027, 4, 15))
    assert report.counts_by_bucket == {"kept_waiting": 1}


def test_snooze_refuses_rows_that_are_not_kept(project_tree) -> None:
    db = project_tree["db"]
    _published_row(db)
    with pytest.raises(agol_sync.AgolError):
        agol_sync.snooze_removal_review(db, "ds_old", actor="tester")


def test_unpublish_carries_out_the_deletion_and_clears_review(
    project_tree, config,
) -> None:
    db = project_tree["db"]
    _published_row(
        db, status="deprecated", agol_removal_review_date="2027-04-01",
    )
    gis, service_item, _ = _in_use_gis()

    agol_sync.unpublish(db, "ds_old", gis, config, actor="tester")

    service_item.delete.assert_called_once()
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["agol_item_id"] is None
    assert fresh["agol_removal_review_date"] is None


def test_cli_update_reports_kept_layer(project_tree, monkeypatch) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, service_item, _ = _in_use_gis()
    _auto_push_on(monkeypatch, gis)

    result = _invoke(
        project_tree, ["update", "ds_old", "--set", "status=deprecated", "--yes"],
    )

    assert result.exit_code == 0, result.output
    assert "kept on ArcGIS Online, marked Deprecated" in result.output
    service_item.delete.assert_not_called()
    assert inventory_manager.get_dataset(db, "ds_old")["status"] == "deprecated"


def test_cli_usage_lists_web_maps_and_requests(project_tree, monkeypatch) -> None:
    db = project_tree["db"]
    _published_row(db)
    gis, service_item, _ = _in_use_gis(requests=7)
    monkeypatch.setattr(agol_sync, "get_gis", MagicMock(return_value=gis))

    result = _invoke(project_tree, ["agol-sync", "usage", "ds_old"])

    assert result.exit_code == 0, result.output
    assert "Staff map" in result.output
    assert "Other map" not in result.output
    assert "7" in result.output
    assert "in use" in result.output
    service_item.delete.assert_not_called()


def test_cli_status_lists_kept_layers(project_tree, monkeypatch) -> None:
    db = project_tree["db"]
    _published_row(
        db, status="deprecated", agol_removal_review_date="2020-04-01",
    )
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "false")

    result = _invoke(project_tree, ["agol-sync", "status"])

    assert result.exit_code == 0, result.output
    assert "kept on AGOL" in result.output
    assert "delete or snooze" in result.output


def test_usage_matches_service_url_and_sums_dataframe_like_usage() -> None:
    from pipeline import agol_usage

    item = MagicMock()
    item.id = "abc123"
    item.url = "https://services.arcgis.com/Org/arcgis/rest/services/L/FeatureServer/"
    by_url = _web_map("m1", "By URL", {"operationalLayers": [{
        "url": "https://services.arcgis.com/org/ArcGIS/rest/services/L/FeatureServer/0",
    }]})
    scene = _web_map("m2", "Unrelated", {"operationalLayers": []})
    scene.type = "Web Scene"
    app = _web_map("m3", "An app", {"itemId": "abc123"})
    app.type = "Web Mapping Application"
    gis = MagicMock()
    gis.content.search.return_value = [by_url, scene, app]

    maps, scanned, problems = agol_usage.find_web_maps(gis, item)

    assert [m.title for m in maps] == ["By URL"]
    assert scanned == 2
    assert problems == []
    assert agol_usage._sum_usage([{"data": [{"num": [["1", "2"], ["2", "3"]]}]}]) == 5
    assert agol_usage._sum_usage({"data": []}) == 0
    assert agol_usage._sum_usage({"error": "nope"}) is None


def test_cli_snooze_moves_a_kept_layers_removal_review(project_tree) -> None:
    db = project_tree["db"]
    _published_row(
        db, status="deprecated", agol_removal_review_date="2020-04-01",
    )

    result = _invoke(project_tree, ["snooze", "ds_old", "--reason", "in use"])

    assert result.exit_code == 0, result.output
    assert "next removal review" in result.output
    fresh = inventory_manager.get_dataset(db, "ds_old")
    assert fresh["agol_removal_review_date"] == agol_sync.next_removal_review_date()
    assert fresh["agol_item_id"] == "svc_ds_old"

    refused = _invoke(project_tree, ["snooze", "ds_old", "--until", "2031-01-01"])
    assert refused.exit_code != 0
    assert "--until cannot be used" in refused.output


def test_cli_snooze_still_refuses_a_deprecated_row_with_no_kept_layer(
    project_tree,
) -> None:
    db = project_tree["db"]
    _published_row(db, status="deprecated", agol_item_id=None)

    result = _invoke(project_tree, ["snooze", "ds_old"])

    assert result.exit_code != 0
    assert "no layer" in result.output
