"""Tests for external reference layers (pipeline/external.py).

No test here touches the network or ArcGIS Online: the one function
that talks to a provider's server, ``external.fetch_json``, is replaced
in every test that would reach it.
"""

from __future__ import annotations

from datetime import date
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from pipeline import (
    agol_config,
    agol_group_audit,
    agol_sync,
    external,
    ingest,
    inventory_manager,
    lifecycle,
    pending_sheet,
    reconcile,
)
from pipeline.__main__ import cli

# The layer that prompted the feature: BC's Grizzly Bear Population Units.
BC_URL = (
    "https://maps.gov.bc.ca/arcgis/rest/services/whse/"
    "bcgw_pub_whse_wildlife_inventory/MapServer/8"
)
BC_REPLY: dict[str, Any] = {
    "id": 8,
    "name": "Grizzly Bear Population Units",
    "type": "Feature Layer",
    "description": "Boundaries identifying similar behavioural ecotypes.",
    "copyrightText": "Copyright (c) Province of British Columbia",
    "geometryType": "esriGeometryPolygon",
    "extent": {"spatialReference": {"wkid": 102190, "latestWkid": 3005}},
}


@pytest.fixture
def bc_service(monkeypatch):
    """Make the BC service answer without touching the network."""
    calls: list[str] = []

    def _fake(url: str, *, timeout: int = 30) -> dict[str, Any]:
        calls.append(url)
        return dict(BC_REPLY)

    monkeypatch.setattr(external, "fetch_json", _fake)
    return calls


@pytest.fixture
def no_network(monkeypatch):
    def _refuse(url: str, *, timeout: int = 30) -> dict[str, Any]:
        raise AssertionError(f"test tried to reach {url}")

    monkeypatch.setattr(external, "fetch_json", _refuse)


def _fill(project_tree, **overrides: Any) -> dict[str, Any]:
    """Fill the single pending row the way a steward would."""
    pending_path = project_tree["processing"] / pending_sheet.PENDING_FILENAME
    rows = pending_sheet.load_pending(pending_path)
    row = rows[-1]
    row.update(
        ready=True,
        category="Species",
        subcategory="Grizzly Bear",
        data_steward="Tester",
        summary="Grizzly bear population units in BC.",
        tags="grizzly bear; BC",
        terms_of_use="Open Government Licence - British Columbia",
    )
    row.update(overrides)
    pending_sheet.save_pending(pending_path, rows)
    return row


def _add_and_approve(project_tree, **overrides: Any) -> str:
    result = external.add_external(
        BC_URL, project_tree["processing"], project_tree["db"],
    )
    _fill(project_tree, **overrides)
    outcome = ingest.approve(
        project_tree["processing"], project_tree["library"],
        project_tree["db"], actor="tester",
    )
    assert outcome.promoted == 1, pending_sheet.load_pending(
        project_tree["processing"] / pending_sheet.PENDING_FILENAME
    )
    return result.dataset_id


# --- service addresses -------------------------------------------------

def test_normalize_url_strips_query_and_trailing_slash() -> None:
    assert external.normalize_url(BC_URL + "/?f=pjson#top") == BC_URL


@pytest.mark.parametrize("url, message", [
    ("", "no service address"),
    ("http://maps.gov.bc.ca/arcgis/rest/services/a/MapServer", "https://"),
    ("https://example.org/data/layer.zip", "must end in"),
    ("https://example.org/arcgis/rest/services/a/MapServer?token=abc", "token"),
    ("https://user:pw@example.org/arcgis/rest/services/a/MapServer", "login"),
])
def test_normalize_url_rejects(url: str, message: str) -> None:
    with pytest.raises(external.ExternalError, match=message):
        external.normalize_url(url)


@pytest.mark.parametrize("suffix, item_type", [
    ("FeatureServer", "Feature Service"),
    ("FeatureServer/0", "Feature Service"),
    ("MapServer", "Map Service"),
    ("MapServer/8", "Feature Service"),
    ("ImageServer", "Image Service"),
    ("VectorTileServer", "Vector Tile Service"),
])
def test_item_type_for(suffix: str, item_type: str) -> None:
    url = f"https://example.org/arcgis/rest/services/a/{suffix}"
    assert external.item_type_for(url) == item_type


def test_item_type_for_rejects_numbered_image_service() -> None:
    with pytest.raises(external.ExternalError, match="layer number"):
        external.item_type_for(
            "https://example.org/arcgis/rest/services/a/ImageServer/0"
        )


# --- reading the service -----------------------------------------------

def test_inspect_service_reads_the_description(bc_service) -> None:
    info = external.inspect_service(BC_URL + "/")
    assert bc_service == [BC_URL]
    assert info.url == BC_URL
    assert info.item_type == "Feature Service"
    assert info.name == "Grizzly Bear Population Units"
    assert info.credits == "Copyright (c) Province of British Columbia"
    assert info.is_vector is True
    assert info.crs == "EPSG:3005"


def test_inspect_service_refuses_a_secured_service(monkeypatch) -> None:
    monkeypatch.setattr(
        external, "fetch_json",
        lambda url, timeout=30: {"error": {"code": 499, "message": "Token Required"}},
    )
    with pytest.raises(external.ExternalError, match="needs a login"):
        external.inspect_service(BC_URL)


def test_inspect_service_refuses_a_raster_sublayer(monkeypatch) -> None:
    monkeypatch.setattr(
        external, "fetch_json",
        lambda url, timeout=30: {"name": "Hillshade", "type": "Raster Layer"},
    )
    with pytest.raises(external.ExternalError, match="not a feature layer"):
        external.inspect_service(BC_URL)


def test_check_alive(monkeypatch) -> None:
    monkeypatch.setattr(external, "fetch_json", lambda url, timeout=30: {"name": "x"})
    assert external.check_alive(BC_URL) is None

    attempts: list[str] = []

    def _down(url: str, *, timeout: int = 30) -> dict[str, Any]:
        attempts.append(url)
        raise external.ExternalError("server answered HTTP 404")

    monkeypatch.setattr(external, "fetch_json", _down)
    assert external.check_alive(BC_URL) == "server answered HTTP 404"
    assert len(attempts) == 2  # one retry


# --- add to the review sheet, then approve -----------------------------

def test_add_external_writes_a_pending_row_only(project_tree, bc_service) -> None:
    result = external.add_external(
        BC_URL, project_tree["processing"], project_tree["db"],
    )
    rows = pending_sheet.load_pending(result.pending_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["dataset_id"] == result.dataset_id
    assert row["source_url"] == BC_URL
    assert row["agol_format"] == "external-layer"
    assert row["title"] == "Grizzly Bear Population Units"
    assert row["authoritative"] == "yes"
    assert row["acknowledgements"] == "Copyright (c) Province of British Columbia"
    assert row["category"] == "Species"
    assert row["target_filename"] is None
    assert not row["ready"]
    # Nothing in the catalogue or the library yet.
    assert inventory_manager.load_inventory(project_tree["db"]) == []
    assert list(project_tree["library"].rglob("*.*")) == []


def test_add_external_refuses_a_duplicate(project_tree, bc_service) -> None:
    external.add_external(BC_URL, project_tree["processing"], project_tree["db"])
    with pytest.raises(external.ExternalError, match="already waiting"):
        external.add_external(
            BC_URL + "/", project_tree["processing"], project_tree["db"],
        )


def test_approve_creates_a_catalogue_row_without_a_file(
    project_tree, bc_service,
) -> None:
    dataset_id = _add_and_approve(project_tree)
    row = inventory_manager.get_dataset(project_tree["db"], dataset_id)
    assert row is not None
    assert row["agol_format"] == "external-layer"
    assert row["source_url"] == BC_URL
    assert row["file_path"] is None
    assert row["library_format"] is None
    assert row["checksum_sha256"] is None
    assert row["category"] == "Species"
    assert row["subcategory"] == "Grizzly Bear"
    assert row["tags"] == "grizzly bear;BC"
    assert row["authoritative"] == 1
    assert row["classification"] == "vector"
    assert row["sync_status"] == "unpublished"
    assert row["status"] == "active"
    # The review sheet is drained and nothing was filed in the library.
    assert not (project_tree["processing"] / pending_sheet.PENDING_FILENAME).exists()
    assert list(project_tree["library"].rglob("*.*")) == []
    changelog = inventory_manager.load_changelog(project_tree["db"])
    assert [c["action"] for c in changelog] == ["add"]
    assert BC_URL in changelog[0]["note"]

    with pytest.raises(external.ExternalError, match="already in the catalogue"):
        external.add_external(
            BC_URL, project_tree["processing"], project_tree["db"],
        )


def test_approve_reports_missing_fields(project_tree, bc_service) -> None:
    external.add_external(BC_URL, project_tree["processing"], project_tree["db"])
    _fill(project_tree, terms_of_use=None, target_filename="grizzly.gpkg")
    outcome = ingest.approve(
        project_tree["processing"], project_tree["library"],
        project_tree["db"], actor="tester",
    )
    assert (outcome.promoted, outcome.failed) == (0, 1)
    row = pending_sheet.load_pending(outcome.pending_path)[0]
    assert "required field 'terms_of_use' is empty" in row["_validation_error"]
    assert "'target_filename' must be empty" in row["_validation_error"]
    assert not row["ready"]
    assert inventory_manager.load_inventory(project_tree["db"]) == []


def test_approve_refuses_a_changed_agol_format(project_tree, bc_service) -> None:
    external.add_external(BC_URL, project_tree["processing"], project_tree["db"])
    _fill(project_tree, agol_format="feature-layer")
    outcome = ingest.approve(
        project_tree["processing"], project_tree["library"],
        project_tree["db"], actor="tester",
    )
    assert (outcome.promoted, outcome.failed) == (0, 1)
    row = pending_sheet.load_pending(outcome.pending_path)[0]
    assert "must stay 'external-layer'" in row["_validation_error"]


def test_file_and_external_rows_approve_together(
    project_tree, bc_service, valid_gpkg_factory,
) -> None:
    valid_gpkg_factory("streams_2024.gpkg", dest_dir=project_tree["incoming"])
    ingest.scan(
        project_tree["incoming"], project_tree["processing"],
        project_tree["rejected"],
    )
    external.add_external(BC_URL, project_tree["processing"], project_tree["db"])
    pending_path = project_tree["processing"] / pending_sheet.PENDING_FILENAME
    rows = pending_sheet.load_pending(pending_path)
    assert len(rows) == 2
    for row in rows:
        row.update(
            ready=True, data_steward="Tester", summary="s", description="d",
            tags="NA", terms_of_use="t", acknowledgements="a",
        )
        row["category"] = "Species" if row.get("source_url") else "Water"
        row["subcategory"] = "Grizzly Bear" if row.get("source_url") else None
    pending_sheet.save_pending(pending_path, rows)

    outcome = ingest.approve(
        project_tree["processing"], project_tree["library"],
        project_tree["db"], actor="tester",
    )
    assert (outcome.promoted, outcome.failed) == (2, 0)
    by_format = {
        r["agol_format"]: r
        for r in inventory_manager.load_inventory(project_tree["db"])
    }
    assert by_format["feature-layer"]["file_path"] == "Water/streams_2024.gpkg"
    assert by_format["feature-layer"]["source_url"] is None
    assert by_format["external-layer"]["file_path"] is None


def test_cli_has_no_command_that_takes_an_address(project_tree, no_network) -> None:
    # Every ingestion goes through queue/incoming/ (external_layers.txt).
    result = CliRunner().invoke(
        cli, ["--root", str(project_tree["root"]), "add-external", BC_URL],
    )
    assert result.exit_code != 0
    assert "No such command" in result.output


# --- ArcGIS Online push ------------------------------------------------

def _gis() -> tuple[MagicMock, MagicMock]:
    gis = MagicMock()
    item = MagicMock()
    item.id = "ref_item_1"
    item.sharing = MagicMock()
    item.sharing.sharing_level = "PRIVATE"
    job = MagicMock()
    job.result.return_value = item
    gis.content.folders.create.return_value.add.return_value = job
    gis.content.folders.get.return_value.add.return_value = job
    gis.content.get.return_value = None
    return gis, item


@pytest.fixture
def config() -> agol_config.AgolConfig:
    return agol_config.AgolConfig(conservation_atlas_group_id="cached_group_xyz")


def test_push_creates_a_reference_item(project_tree, bc_service, config) -> None:
    dataset_id = _add_and_approve(project_tree)
    gis, item = _gis()

    result = agol_sync.push(
        project_tree["db"], dataset_id, gis, config,
        library_root=project_tree["library"], actor="tester",
    )

    assert result.sync_status_after == "clean"
    add = gis.content.folders.create.return_value.add
    add.assert_called_once()
    assert add.call_args.kwargs["url"] == BC_URL
    assert "file" not in add.call_args.kwargs  # nothing is uploaded
    props = add.call_args.kwargs["item_properties"]
    assert props.title == "Grizzly Bear Population Units"
    assert str(getattr(props.item_type, "value", props.item_type)) == "Feature Service"
    # Categories, tags and terms of use are Y2Y's own.
    update = item.update.call_args.kwargs["item_properties"]
    assert update["categories"] == ["/Categories/Species/Grizzly Bear"]
    assert update["tags"] == ["grizzly bear", "BC"]
    assert update["licenseInfo"] == "Open Government Licence - British Columbia"
    assert f"Y2Y:dataset_id:{dataset_id}" in update["typeKeywords"]
    # No source item, no thumbnail upload, no publish.
    gis.content.add.assert_not_called()
    item.publish.assert_not_called()
    assert all("thumbnail" not in c.kwargs for c in item.update.call_args_list)

    row = inventory_manager.get_dataset(project_tree["db"], dataset_id)
    assert row["agol_item_id"] == "ref_item_1"
    assert row["sync_status"] == "clean"
    assert row["agol_published_at"]


def test_push_updates_an_existing_reference_item(
    project_tree, bc_service, config,
) -> None:
    dataset_id = _add_and_approve(project_tree)
    inventory_manager.update_dataset(
        project_tree["db"], dataset_id,
        {"agol_item_id": "ref_item_1", "sync_status": "pending_push"},
    )
    gis, item = _gis()
    gis.content.get.return_value = item

    agol_sync.push(
        project_tree["db"], dataset_id, gis, config,
        library_root=project_tree["library"], actor="tester",
    )

    gis.content.folders.create.return_value.add.assert_not_called()
    item.delete.assert_not_called()  # never treated as a target switch
    update = item.update.call_args_list[0].kwargs["item_properties"]
    assert update["url"] == BC_URL
    assert update["title"] == "Grizzly Bear Population Units"


def test_push_refuses_a_target_override(project_tree, bc_service, config) -> None:
    dataset_id = _add_and_approve(project_tree)
    gis, _ = _gis()
    with pytest.raises(agol_sync.AgolError, match="external layer"):
        agol_sync.push(
            project_tree["db"], dataset_id, gis, config,
            library_root=project_tree["library"], actor="tester",
            target_override="feature-layer",
        )


def test_push_refuses_to_make_a_file_dataset_external(
    project_tree, populate_dataset, config,
) -> None:
    dataset_id, _ = populate_dataset()
    gis, _ = _gis()
    with pytest.raises(agol_sync.AgolError, match="not an external layer"):
        agol_sync.push(
            project_tree["db"], dataset_id, gis, config,
            library_root=project_tree["library"], actor="tester",
            target_override="external-layer",
        )


# --- lifecycle ---------------------------------------------------------

def test_update_changes_category_and_source_url(project_tree, bc_service) -> None:
    dataset_id = _add_and_approve(project_tree)
    db = project_tree["db"]

    row = lifecycle.update(
        db, dataset_id=dataset_id, actor="tester",
        fields={"category": "Biodiversity & Ecosystems"},
    )
    assert row["category"] == "Biodiversity & Ecosystems"
    assert row["subcategory"] is None  # the Species subcategory is dropped

    moved = BC_URL.replace("/MapServer/8", "/MapServer/12")
    row = lifecycle.update(
        db, dataset_id=dataset_id, actor="tester",
        fields={"source_url": moved + "/"},
    )
    assert row["source_url"] == moved

    with pytest.raises(lifecycle.LifecycleError, match="Map Service"):
        lifecycle.update(
            db, dataset_id=dataset_id, actor="tester",
            fields={"source_url": BC_URL.replace("/MapServer/8", "/MapServer")},
        )
    with pytest.raises(lifecycle.LifecycleError, match="cannot be changed"):
        lifecycle.update(
            db, dataset_id=dataset_id, actor="tester",
            fields={"agol_format": "feature-layer"},
        )


def test_file_datasets_cannot_use_the_external_fields(
    project_tree, populate_dataset,
) -> None:
    dataset_id, _ = populate_dataset()
    db = project_tree["db"]
    for fields in ({"category": "Species"}, {"source_url": BC_URL}):
        with pytest.raises(lifecycle.LifecycleError, match="cannot update"):
            lifecycle.update(db, dataset_id=dataset_id, actor="t", fields=fields)
    with pytest.raises(lifecycle.LifecycleError, match="cannot be changed"):
        lifecycle.update(
            db, dataset_id=dataset_id, actor="t",
            fields={"agol_format": "external-layer"},
        )


def test_rename_explains_there_is_no_file(project_tree, bc_service) -> None:
    dataset_id = _add_and_approve(project_tree)
    db, library = project_tree["db"], project_tree["library"]
    with pytest.raises(lifecycle.LifecycleError, match="no library file to move"):
        lifecycle.rename(
            db, library, dataset_id=dataset_id,
            new_path="Water/grizzly.gpkg", actor="t",
        )


# --- the same steward fields as a file dataset --------------------------

def test_update_frequency_works_as_for_a_file_dataset(
    project_tree, bc_service,
) -> None:
    result = external.add_external(
        BC_URL, project_tree["processing"], project_tree["db"],
    )
    pending = pending_sheet.load_pending(result.pending_path)
    assert pending[0]["update_frequency"] == "NA"

    _fill(project_tree, update_frequency="Annually")
    outcome = ingest.approve(
        project_tree["processing"], project_tree["library"],
        project_tree["db"], actor="tester",
    )
    assert outcome.promoted == 1
    row = inventory_manager.get_dataset(project_tree["db"], result.dataset_id)
    assert row["update_frequency"] == "annually"
    assert row["next_update_due"]

    row = lifecycle.update(
        project_tree["db"], dataset_id=result.dataset_id,
        fields={"update_frequency": "NA"}, actor="t", auto_push=False,
    )
    assert row["update_frequency"] == "NA"
    assert row["next_update_due"] is None


def test_approve_rejects_a_bad_update_frequency(project_tree, bc_service) -> None:
    external.add_external(BC_URL, project_tree["processing"], project_tree["db"])
    _fill(project_tree, update_frequency="weekly")
    outcome = ingest.approve(
        project_tree["processing"], project_tree["library"],
        project_tree["db"], actor="tester",
    )
    assert outcome.promoted == 0


def test_refresh_moves_a_due_review_date(project_tree, bc_service) -> None:
    dataset_id = _add_and_approve(project_tree, update_frequency="annually")
    db, library = project_tree["db"], project_tree["library"]

    # Not due yet: nothing changes.
    before = inventory_manager.get_dataset(db, dataset_id)
    row = lifecycle.refresh(
        db, library, dataset_id=dataset_id, actor="t", advance_update_due=True,
    )
    assert row["next_update_due"] == before["next_update_due"]

    inventory_manager.update_dataset(
        db, dataset_id, {"next_update_due": "2020-04-01T00:00:00Z"},
    )
    row = lifecycle.refresh(
        db, library, dataset_id=dataset_id, actor="t", advance_update_due=True,
    )
    assert row["next_update_due"] > "2026"
    last = inventory_manager.load_changelog(db)[-1]
    assert last["action"] == "refresh"
    assert "external layer reviewed" in (last.get("note") or last.get("detail") or "")


def test_refresh_refuses_when_the_service_is_down(project_tree, bc_service, monkeypatch) -> None:
    dataset_id = _add_and_approve(project_tree, update_frequency="annually")
    db = project_tree["db"]
    inventory_manager.update_dataset(
        db, dataset_id, {"next_update_due": "2020-04-01T00:00:00Z"},
    )
    monkeypatch.setattr(external, "check_alive", lambda url: "HTTP 404")
    with pytest.raises(lifecycle.LifecycleError, match="did not answer"):
        lifecycle.refresh(
            db, project_tree["library"], dataset_id=dataset_id, actor="t",
            advance_update_due=True,
        )
    row = inventory_manager.get_dataset(db, dataset_id)
    assert row["next_update_due"] == "2020-04-01T00:00:00Z"


# --- a list of addresses in the ingestion folder -------------------------

def test_scan_reads_the_address_list(project_tree, bc_service) -> None:
    incoming = project_tree["incoming"]
    list_path = incoming / "External_Layers.txt"
    # A byte-order mark, a comment and a blank line, as Notepad may leave.
    list_path.write_text(
        "# BC grizzly units\n\n" + BC_URL + "?f=json\n", encoding="utf-8-sig",
    )

    result = ingest.scan(
        incoming, project_tree["processing"], project_tree["rejected"],
        library_root=project_tree["library"], db_path=project_tree["db"],
    )

    assert result.accepted == 0 and result.rejected == 0
    assert result.external_results is not None
    assert [a.info.url for a in result.external_results.added] == [BC_URL]
    assert result.external_results.failed == ()
    assert not list_path.exists()
    rows = pending_sheet.load_pending(result.pending_path)
    assert [r["source_url"] for r in rows] == [BC_URL]
    assert inventory_manager.load_inventory(project_tree["db"]) == []


def test_scan_keeps_addresses_that_failed(project_tree, bc_service) -> None:
    incoming = project_tree["incoming"]
    list_path = incoming / external.URL_LIST_FILENAME
    list_path.write_text(
        f"# layers\n{BC_URL}\nhttp://example.org/not-a-service\n{BC_URL}\n",
        encoding="utf-8",
    )

    result = ingest.scan(
        incoming, project_tree["processing"], project_tree["rejected"],
        library_root=project_tree["library"], db_path=project_tree["db"],
    )

    ext = result.external_results
    assert len(ext.added) == 1
    assert [address for address, _ in ext.failed] == [
        "http://example.org/not-a-service", BC_URL,
    ]
    assert "already waiting" in ext.failed[1][1]
    assert list_path.read_text(encoding="utf-8") == (
        f"# layers\nhttp://example.org/not-a-service\n{BC_URL}\n"
    )


def test_scan_without_a_list_does_not_use_the_network(
    project_tree, no_network,
) -> None:
    result = ingest.scan(
        project_tree["incoming"], project_tree["processing"],
        project_tree["rejected"],
        library_root=project_tree["library"], db_path=project_tree["db"],
    )
    assert result.external_results is None


def test_cli_ingest_reports_the_address_list(project_tree, bc_service) -> None:
    (project_tree["incoming"] / external.URL_LIST_FILENAME).write_text(
        BC_URL + "\n", encoding="utf-8",
    )
    outcome = CliRunner().invoke(
        cli, ["--root", str(project_tree["root"]), "ingest"],
    )
    assert outcome.exit_code == 0, outcome.output
    assert "external layers added to the review sheet" in outcome.output
    assert "Grizzly Bear Population Units" in outcome.output


def test_tombstone_keeps_the_row(project_tree, bc_service) -> None:
    dataset_id = _add_and_approve(project_tree)
    row = lifecycle.tombstone(
        project_tree["db"], project_tree["library"],
        dataset_id=dataset_id, actor="t",
    )
    assert row["status"] == "tombstoned"
    assert row["source_url"] == BC_URL


# --- reconcile and group audit -----------------------------------------

def test_local_reconcile_ignores_external_rows(
    project_tree, bc_service, monkeypatch,
) -> None:
    _add_and_approve(project_tree)

    def _refuse(url: str, *, timeout: int = 30) -> dict[str, Any]:
        raise AssertionError("the local reconcile must stay offline")

    monkeypatch.setattr(external, "fetch_json", _refuse)
    result = reconcile.reconcile(
        project_tree["library"], project_tree["db"],
        project_tree["root"] / "reports", actor="tester",
    )
    assert result.schema_violations == []
    assert result.ghosts == []
    assert result.orphans == []


def test_external_service_check_reports_dead_services(
    project_tree, bc_service, monkeypatch,
) -> None:
    dataset_id = _add_and_approve(project_tree)
    rows = inventory_manager.load_inventory(project_tree["db"])

    assert agol_sync._check_external_services(rows) == ()

    def _down(url: str, *, timeout: int = 30) -> dict[str, Any]:
        raise external.ExternalError("server answered HTTP 404")

    monkeypatch.setattr(external, "fetch_json", _down)
    dead = agol_sync._check_external_services(rows)
    assert [(d.dataset_id, d.source_url) for d in dead] == [(dataset_id, BC_URL)]
    assert "404" in dead[0].reason

    # Deprecated layers are not checked.
    rows[0]["status"] = "deprecated"
    assert agol_sync._check_external_services(rows) == ()


def test_reconcile_report_lists_dead_services() -> None:
    lines = agol_sync._render_agol_reconcile(
        outcomes=[], buckets={},
        external_unreachable=(
            agol_sync.ExternalUnreachable(
                "ds_x", "Grizzly Bear Population Units", BC_URL,
                "server answered HTTP 404",
            ),
        ),
    )
    text = "\n".join(lines)
    assert "## External services not responding" in text
    assert BC_URL in text and "HTTP 404" in text


def test_group_audit_tracks_the_reference_and_flags_the_original(
    project_tree, bc_service, config,
) -> None:
    dataset_id = _add_and_approve(project_tree)
    inventory_manager.update_dataset(
        project_tree["db"], dataset_id,
        {"agol_item_id": "ref_item_1", "sync_status": "clean"},
    )

    def _item(**fields: Any) -> dict[str, Any]:
        return {"typeKeywords": [], "tags": [], "modified": None, **fields}

    ours = _item(
        id="ref_item_1", title="Grizzly Bear Population Units",
        type="Feature Service", owner="steward", orgId="our_org", url=BC_URL,
        typeKeywords=["Y2Y", f"Y2Y:dataset_id:{dataset_id}"],
    )
    theirs = _item(
        id="bc_item", title="Grizzly Bear Population Units",
        type="Feature Service", owner="Province.Of.British.Columbia",
        orgId="bc_org", url=BC_URL + "/", licenseInfo="OGL-BC",
    )
    gis = MagicMock()
    gis.properties.id = "our_org"
    gis.content.get.return_value = None

    from unittest import mock
    with mock.patch.object(
        agol_group_audit, "_list_group_items", return_value=[ours, theirs],
    ):
        audit = agol_group_audit.audit_group(project_tree["db"], gis, config)

    assert audit.error is None
    assert audit.tracked_count == 1
    assert [e.item_id for e in audit.untracked_outside] == ["bc_item"]
    assert dataset_id in audit.untracked_outside[0].note
    assert "remove this item from the group" in "\n".join(
        agol_group_audit.render_markdown(audit)
    )


# --- deprecation works as for a file dataset -----------------------------

def _published_external(project_tree, bc_service_calls) -> str:
    dataset_id = _add_and_approve(project_tree)
    inventory_manager.update_dataset(project_tree["db"], dataset_id, {
        "agol_item_id": "ref_item", "sync_status": "clean",
        "agol_published_at": "2026-12-01T00:00:00Z", "status": "deprecated",
    })
    return dataset_id


def _reference_gis(*, in_map: bool):
    gis = MagicMock()
    item = MagicMock()
    item.id = "ref_item"
    item.protected = False
    item.delete.return_value = True
    gis.content.get.side_effect = lambda item_id: item if item_id == "ref_item" else None
    web_map = MagicMock()
    web_map.id, web_map.type, web_map.title, web_map.owner = (
        "map1", "Web Map", "Staff map", "staff",
    )
    web_map.get_data.return_value = {
        "operationalLayers": [{"itemId": "ref_item" if in_map else "other"}],
    }
    gis.content.search.return_value = [web_map]
    item.usage.return_value = {"data": []}
    return gis, item


def test_deprecated_external_layer_in_a_web_map_is_kept(
    project_tree, bc_service, config,
) -> None:
    dataset_id = _published_external(project_tree, bc_service)
    gis, item = _reference_gis(in_map=True)

    result = agol_sync.retire_from_agol(
        project_tree["db"], dataset_id, gis, config, actor="t",
        today=date(2026, 12, 1),
    )

    item.delete.assert_not_called()
    assert result.action == "keep_deprecated"
    assert item.content_status == "deprecated"
    row = inventory_manager.get_dataset(project_tree["db"], dataset_id)
    assert row["agol_item_id"] == "ref_item"
    assert row["agol_removal_review_date"] == "2027-04-01"


def test_deprecated_external_layer_not_in_use_loses_only_our_item(
    project_tree, bc_service, config,
) -> None:
    dataset_id = _published_external(project_tree, bc_service)
    gis, item = _reference_gis(in_map=False)

    agol_sync.retire_from_agol(
        project_tree["db"], dataset_id, gis, config, actor="t",
        today=date(2026, 12, 1),
    )

    item.delete.assert_called_once_with(permanent=True)
    row = inventory_manager.get_dataset(project_tree["db"], dataset_id)
    assert row["agol_item_id"] is None
    assert row["source_url"] == BC_URL


# --- WMS and WFS links (BC) ---------------------------------------------

BC_WMS = (
    "https://openmaps.gov.bc.ca/geo/pub/"
    "WHSE_WILDLIFE_MANAGEMENT.WCP_FISH_SENSITIVE_WS_POLY/ows"
    "?service=WMS&request=GetCapabilities"
)
BC_WFS = BC_WMS.replace("service=WMS", "service=WFS")
BC_FSW_SERVICE = (
    "https://maps.gov.bc.ca/arcgis/rest/services/whse/"
    "bcgw_pub_whse_wildlife_management/MapServer"
)
BC_FSW_LAYERS: dict[str, Any] = {
    "layers": [
        {
            "id": 14,
            "name": "Fisheries Sensitive Watersheds - Proposed",
            "description": (
                "Feature class name is "
                "'WHSE_WILDLIFE_MANAGEMENT.WCP_FISH_SENSITIVE_WS_PROP_SP'."
            ),
        },
        {
            "id": 42,
            "name": "Fisheries Sensitive Watersheds",
            "description": (
                "Feature class name is "
                "'WHSE_WILDLIFE_MANAGEMENT.WCP_FISH_SENSITIVE_WS_POLY'. "
                "See metadata: https://catalogue.data.gov.bc.ca/dataset/x"
            ),
        },
    ],
}


@pytest.fixture
def bc_lookup(monkeypatch):
    """BC's REST services answer the lookup and the layer read."""
    calls: list[str] = []

    def _fake(url: str, *, timeout: int = 30) -> dict[str, Any]:
        calls.append(url)
        if url == BC_FSW_SERVICE + "/layers":
            return BC_FSW_LAYERS
        if url == BC_FSW_SERVICE + "/42":
            return {
                "id": 42, "name": "Fisheries Sensitive Watersheds",
                "type": "Feature Layer",
                "description": BC_FSW_LAYERS["layers"][1]["description"],
            }
        return {"error": {"code": 404, "message": "Service not found"}}

    monkeypatch.setattr(external, "fetch_json", _fake)
    return calls


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        (BC_WMS, "WMS"),
        (BC_WFS, "WFS"),
        ("https://x.org/geoserver/wms", "WMS"),
        ("https://x.org/geoserver/ows", "WMS/WFS"),
        ("https://x.org/a?SERVICE=wfs&REQUEST=GetCapabilities", "WFS"),
        (BC_URL, None),
        ("https://x.org/arcgis/rest/services/a/FeatureServer?f=json", None),
        ("", None),
    ],
)
def test_ogc_kind(url: str, kind: str | None) -> None:
    assert external.ogc_kind(url) == kind


@pytest.mark.parametrize("link", [BC_WMS, BC_WFS, BC_WMS.lower()])
def test_bc_link_resolves_to_the_rest_layer(bc_lookup, link: str) -> None:
    resolved = external.resolve_ogc_link(link)
    assert resolved is not None
    assert resolved.url == BC_FSW_SERVICE + "/42"
    assert "ArcGIS REST address found and used" in resolved.note
    assert "WHSE_WILDLIFE_MANAGEMENT.WCP_FISH_SENSITIVE_WS_POLY" in resolved.note


def test_bc_link_naming_the_layer_in_the_query(bc_lookup) -> None:
    resolved = external.resolve_ogc_link(
        "https://openmaps.gov.bc.ca/geo/pub/ows?service=WFS&request=GetFeature"
        "&typeNames=pub:WHSE_WILDLIFE_MANAGEMENT.WCP_FISH_SENSITIVE_WS_POLY"
    )
    assert resolved is not None and resolved.url.endswith("/42")


def test_plain_address_is_not_resolved(no_network) -> None:
    assert external.resolve_ogc_link(BC_URL) is None


def test_bc_link_without_a_layer_is_refused(no_network) -> None:
    with pytest.raises(external.ExternalError, match="does not name one layer"):
        external.resolve_ogc_link(
            "https://openmaps.gov.bc.ca/geo/ows?SERVICE=WMS&REQUEST=GetCapabilities"
        )


def test_bc_layer_with_no_rest_address_is_refused(bc_lookup) -> None:
    # The service exists but holds no such layer.
    with pytest.raises(external.ExternalError, match="no ArcGIS REST address"):
        external.resolve_ogc_link(BC_WMS.replace("WS_POLY", "WS_OTHER"))
    # No service for that schema at all.
    with pytest.raises(external.ExternalError, match="no ArcGIS REST address"):
        external.resolve_ogc_link(BC_WMS.replace("WHSE_WILDLIFE_MANAGEMENT", "WHSE_NOPE"))


def test_bc_layer_found_twice_is_refused(monkeypatch) -> None:
    twice = {"layers": [dict(BC_FSW_LAYERS["layers"][1], id=n) for n in (7, 42)]}
    monkeypatch.setattr(external, "fetch_json", lambda url, timeout=30: twice)
    with pytest.raises(external.ExternalError, match="more than once"):
        external.resolve_ogc_link(BC_WMS)


def test_bc_lookup_failure_is_not_reported_as_missing(monkeypatch) -> None:
    def _down(url: str, *, timeout: int = 30) -> dict[str, Any]:
        raise external.ExternalError("could not reach the server: timed out")

    monkeypatch.setattr(external, "fetch_json", _down)
    with pytest.raises(external.ExternalError, match="try again later"):
        external.resolve_ogc_link(BC_WMS)


def test_other_providers_wms_link_is_refused(no_network) -> None:
    with pytest.raises(external.ExternalError, match="this is a WMS link"):
        external.resolve_ogc_link(
            "https://example.org/geoserver/ows?service=WMS&request=GetCapabilities"
        )


def test_add_external_from_a_bc_wms_link(project_tree, bc_lookup) -> None:
    result = external.add_external(
        BC_WMS, project_tree["processing"], project_tree["db"],
    )
    row = pending_sheet.load_pending(result.pending_path)[0]
    # The REST address is what is stored and published, never the WMS link.
    assert row["source_url"] == BC_FSW_SERVICE + "/42"
    assert row["title"] == "Fisheries Sensitive Watersheds"
    assert row["agol_format"] == "external-layer"
    assert row["notes"].startswith("Added from a BC WMS link")
    assert result.note == row["notes"]
    assert result.info.item_type == "Feature Service"
    # The same layer by its WFS link or its own address is a duplicate.
    for again in (BC_WFS, BC_FSW_SERVICE + "/42"):
        with pytest.raises(external.ExternalError, match="already waiting"):
            external.add_external(
                again, project_tree["processing"], project_tree["db"],
            )


def test_plain_address_leaves_notes_empty(project_tree, bc_service) -> None:
    result = external.add_external(
        BC_URL, project_tree["processing"], project_tree["db"],
    )
    assert result.note is None
    assert pending_sheet.load_pending(result.pending_path)[0]["notes"] is None


def test_note_becomes_internal_notes_at_approve(project_tree, bc_lookup) -> None:
    external.add_external(BC_WMS, project_tree["processing"], project_tree["db"])
    _fill(
        project_tree, category="Water", subcategory=None,
        acknowledgements="Province of British Columbia",
        description="Fisheries sensitive watersheds.",
    )
    outcome = ingest.approve(
        project_tree["processing"], project_tree["library"],
        project_tree["db"], actor="tester",
    )
    assert outcome.promoted == 1
    row = inventory_manager.load_inventory(project_tree["db"])[0]
    assert row["source_url"] == BC_FSW_SERVICE + "/42"
    assert row["internal_notes"].startswith("Added from a BC WMS link")


def test_cli_ingest_says_how_a_bc_wms_link_was_resolved(
    project_tree, bc_lookup,
) -> None:
    (project_tree["incoming"] / external.URL_LIST_FILENAME).write_text(
        BC_WMS + "\n", encoding="utf-8",
    )
    result = CliRunner().invoke(
        cli, ["--root", str(project_tree["root"]), "ingest"],
    )
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "MapServer/42" in flat.replace(" ", "")
    assert "ArcGIS REST address found and used" in flat


def test_address_list_accepts_bc_wms_links(project_tree, bc_lookup) -> None:
    list_path = project_tree["incoming"] / external.URL_LIST_FILENAME
    list_path.write_text(
        BC_WMS + "\nhttps://example.org/ows?service=WMS\n", encoding="utf-8",
    )
    result = ingest.scan(
        project_tree["incoming"], project_tree["processing"],
        project_tree["rejected"],
        library_root=project_tree["library"], db_path=project_tree["db"],
    )
    ext = result.external_results
    assert [a.info.url for a in ext.added] == [BC_FSW_SERVICE + "/42"]
    assert [address for address, _ in ext.failed] == [
        "https://example.org/ows?service=WMS",
    ]
    assert "this is a WMS link" in ext.failed[0][1]
    assert list_path.read_text(encoding="utf-8") == (
        "https://example.org/ows?service=WMS\n"
    )
