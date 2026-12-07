"""End-to-end Phase 3 (approve) tests with real GeoPackage fixtures.

In the three-phase model, approve runs the transformation, then strict
canonical validation, then snapshot, then promote, then archive source.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import geopandas as gpd
from shapely.geometry import Point

from pipeline import ingest, inventory_manager, pending_sheet


def _fill_required(row: dict[str, Any], **overrides: Any) -> None:
    row["ready"] = True
    row["category"] = "Water"  # display name == folder name for Water
    row["data_steward"] = "Ethan Berman"
    row["title"] = "Streams 2024 (Test)"
    row["summary"] = "A hypothetical streams dataset for testing."
    row["description"] = "Long-form description placeholder."
    row["tags"] = "streams;test;y2y"
    row["terms_of_use"] = "Internal use only; do not redistribute."
    row["acknowledgements"] = "Test fixture; not real data."
    row.update(overrides)


def _scan_then_load_row(
    project_tree, valid_gpkg_factory, filename: str = "streams_2024.gpkg",
):
    valid_gpkg_factory(filename, dest_dir=project_tree["incoming"])
    ingest.scan(project_tree["incoming"], project_tree["processing"], project_tree["rejected"])
    pending_path = project_tree["processing"] / pending_sheet.PENDING_FILENAME
    rows = pending_sheet.load_pending(pending_path)
    assert len(rows) == 1
    return pending_path, rows[0]


def _approve(project_tree):
    return ingest.approve(
        project_tree["processing"], project_tree["library"],
        project_tree["db"],
        actor="tester",
    )


# --- happy paths --------------------------------------------------------

def test_approve_promotes_a_complete_ready_row(project_tree, valid_gpkg_factory) -> None:
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row)
    pending_sheet.save_pending(pending_path, [row])

    result = _approve(project_tree)

    assert result.promoted == 1
    assert result.failed == 0
    assert result.pending_deleted is True

    assert (project_tree["library"] / "Water" / "streams_2024.gpkg").exists()
    # Per-dataset staging dir was archived (not left in processing)
    assert not (project_tree["processing"] / row["dataset_id"]).exists()

    # Source is archived to queue/archived/<dataset_id>/
    archived_root = project_tree["root"] / "queue" / "archived" / row["dataset_id"]
    assert archived_root.is_dir()
    assert (archived_root / "streams_2024.gpkg").exists()
    # The transient _canonical/ output dir is not archived
    assert not (archived_root / "_canonical").exists()

    inv_rows = inventory_manager.load_inventory(project_tree["db"])
    assert len(inv_rows) == 1
    promoted = inv_rows[0]
    assert promoted["file_path"] == "Water/streams_2024.gpkg"
    # Schema CHECKs are lowercase enum values; the pending sheet's
    # display-cased values get mapped at insert.
    assert promoted["library_format"] == "geopackage"
    assert promoted["source_format"] == "geopackage"
    assert promoted["source_filename"] == "streams_2024.gpkg"
    assert promoted["library_crs"] == "ESRI:102008"
    assert promoted["checksum_sha256"]
    assert promoted["dataset_type"] == "spatial"
    assert promoted["sync_status"] == "unpublished"
    # Spatial-properties columns backfilled from the canonical file.
    assert promoted["feature_count"] == 1
    assert promoted["footprint_wkt"] is not None
    # Pending-only fields don't make it into datasets.
    assert "ready" not in promoted
    assert "target_filename" not in promoted
    assert "source_size_mb" not in promoted
    # The catalogue's size is the library file's, in bytes.
    assert int(promoted["size_bytes"]) == (
        project_tree["library"] / "Water" / "streams_2024.gpkg"
    ).stat().st_size

    log = inventory_manager.load_changelog(project_tree["db"])
    add_entries = [r for r in log if r["action"] == "add" and r["dataset_id"] == row["dataset_id"]]
    assert len(add_entries) == 1


def test_approve_promotes_species_with_subcategory(project_tree, valid_gpkg_factory) -> None:
    pending_path, row = _scan_then_load_row(
        project_tree, valid_gpkg_factory, filename="grizzly_den_sites_2024.gpkg",
    )
    _fill_required(row, category="Species", subcategory="Grizzly Bear")
    pending_sheet.save_pending(pending_path, [row])

    assert _approve(project_tree).promoted == 1
    assert (
        project_tree["library"] / "Species" / "Grizzly_Bear" / "grizzly_den_sites_2024.gpkg"
    ).exists()


def test_approve_converts_shapefile_to_gpkg(project_tree) -> None:
    """Phase 3 converts source format → canonical and reprojects to ESRI:102008."""
    shp = project_tree["incoming"] / "roads_2024.shp"
    gdf = gpd.GeoDataFrame({"id": [1]}, geometry=[Point(-120.0, 50.0)], crs="EPSG:4326")
    gdf.to_file(shp, driver="ESRI Shapefile")

    ingest.scan(project_tree["incoming"], project_tree["processing"], project_tree["rejected"])
    pending_path = project_tree["processing"] / pending_sheet.PENDING_FILENAME
    rows = pending_sheet.load_pending(pending_path)
    row = rows[0]
    _fill_required(row, category="Connectivity & Wildlife Movement")
    pending_sheet.save_pending(pending_path, [row])

    result = _approve(project_tree)

    assert result.promoted == 1
    library_target = (
        project_tree["library"] / "Connectivity_Wildlife_Movement" / "roads_2024.gpkg"
    )
    assert library_target.exists()
    inv = inventory_manager.load_inventory(project_tree["db"])
    assert inv[0]["source_format"] == "shapefile"
    assert inv[0]["source_crs"] == "EPSG:4326"
    assert inv[0]["library_crs"] == "ESRI:102008"  # reprojected
    assert inv[0]["library_format"] == "geopackage"
    # Inventory carries the display name, not the folder name
    assert inv[0]["category"] == "Connectivity & Wildlife Movement"


# --- skip & validation rejections --------------------------------------

def test_approve_skips_rows_that_are_not_ready(project_tree, valid_gpkg_factory) -> None:
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row)
    row["ready"] = False
    pending_sheet.save_pending(pending_path, [row])

    result = _approve(project_tree)

    assert result.promoted == 0
    assert result.skipped == 1
    # Source still in its per-dataset staging dir
    assert (project_tree["processing"] / row["dataset_id"] / "streams_2024.gpkg").exists()


def test_approve_fails_when_required_field_missing(project_tree, valid_gpkg_factory) -> None:
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row)
    row["acknowledgements"] = None
    pending_sheet.save_pending(pending_path, [row])

    result = _approve(project_tree)

    assert result.failed == 1
    rows_after = pending_sheet.load_pending(pending_path)
    err = rows_after[0]["_validation_error"] or ""
    assert "acknowledgements" in err


def test_approve_fails_on_invalid_category(project_tree, valid_gpkg_factory) -> None:
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row, category="Made_Up_Category")
    pending_sheet.save_pending(pending_path, [row])

    assert _approve(project_tree).failed == 1
    err = pending_sheet.load_pending(pending_path)[0]["_validation_error"]
    assert "category" in err


def test_approve_fails_when_agol_format_empty(project_tree, valid_gpkg_factory) -> None:
    """agol_format must be present at approve time. It's pre-filled
    by _build_row from the source format (vector → feature-layer,
    raster → imagery-layer), but a steward who clears the cell or
    types whitespace gets rejected."""
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row)
    row["agol_format"] = None
    pending_sheet.save_pending(pending_path, [row])

    assert _approve(project_tree).failed == 1
    err = pending_sheet.load_pending(pending_path)[0]["_validation_error"] or ""
    assert "agol_format" in err


def test_approve_fails_when_agol_format_invalid(project_tree, valid_gpkg_factory) -> None:
    """agol_format must be one of the three enum values
    (feature-layer / vector-tile-layer / imagery-layer). Anything
    else is rejected with an actionable error before any
    transformation runs."""
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row)
    row["agol_format"] = "not-a-real-target"
    pending_sheet.save_pending(pending_path, [row])

    assert _approve(project_tree).failed == 1
    err = pending_sheet.load_pending(pending_path)[0]["_validation_error"] or ""
    assert "agol_format" in err
    assert "not allowed" in err or "not-a-real-target" in err


def test_approve_fails_species_without_subcategory(project_tree, valid_gpkg_factory) -> None:
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row, category="Species", subcategory=None)
    pending_sheet.save_pending(pending_path, [row])

    assert _approve(project_tree).failed == 1
    err = pending_sheet.load_pending(pending_path)[0]["_validation_error"]
    assert "subcategory" in err


def test_approve_fails_subcategory_set_for_non_species(project_tree, valid_gpkg_factory) -> None:
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row, category="Water", subcategory="Streams")
    pending_sheet.save_pending(pending_path, [row])

    assert _approve(project_tree).failed == 1


def test_approve_fails_target_filename_naming_violation(project_tree, valid_gpkg_factory) -> None:
    """Steward overrode target_filename with an uppercase name → naming validator catches it."""
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row)
    row["target_filename"] = "Streams.gpkg"  # uppercase: invalid
    pending_sheet.save_pending(pending_path, [row])

    assert _approve(project_tree).failed == 1
    err = pending_sheet.load_pending(pending_path)[0]["_validation_error"]
    assert "target_filename" in err


def test_approve_detects_missing_source_file(project_tree, valid_gpkg_factory) -> None:
    """Steward edited source_filename to point at something that's not in processing/."""
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row)
    row["source_filename"] = "nonexistent.gpkg"
    pending_sheet.save_pending(pending_path, [row])

    assert _approve(project_tree).failed == 1
    err = pending_sheet.load_pending(pending_path)[0]["_validation_error"]
    assert "not found" in err


def test_approve_with_no_pending_sheet_is_a_noop(project_tree) -> None:
    result = _approve(project_tree)
    assert (result.promoted, result.failed, result.skipped) == (0, 0, 0)


def test_approve_promotes_paired_vtpk_to_library_vtpk(
    project_tree, valid_gpkg_factory,
) -> None:
    """When scan pairs a .vtpk with a .gpkg, approve promotes BOTH:
    the canonical .gpkg to library/spatial/<Category>/, and the
    .vtpk to library/vtpk/<target_stem>.vtpk with sidecar +
    ingest-vtpk changelog. No second `y2y ingest` call required."""
    # Drop the GPKG + matching VTPK in queue/incoming/ together.
    valid_gpkg_factory("streams_2024.gpkg", dest_dir=project_tree["incoming"])
    (project_tree["incoming"] / "streams_2024.vtpk").write_bytes(
        b"PK\x03\x04fake-vtpk-payload"
    )

    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    # scan auto-detected the pair → agol_format='vector-tile-layer'.
    assert row["agol_format"] == "vector-tile-layer"

    _fill_required(row)
    pending_sheet.save_pending(pending_path, [row])

    result = _approve(project_tree)
    assert result.promoted == 1

    # GPKG landed at library/spatial/<Category>/<target_filename>.gpkg.
    target_filename = row["target_filename"]
    target_stem = Path(target_filename).stem
    library_gpkg = project_tree["library"] / "Water" / target_filename
    assert library_gpkg.exists()

    # VTPK landed at library/vtpk/<target_stem>.vtpk (NOT the
    # source stem — uses the target_filename's stem so a renamed
    # target lands correctly).
    library_vtpk = project_tree["library"].parent / "vtpk" / f"{target_stem}.vtpk"
    assert library_vtpk.exists()
    # Sidecar written.
    assert library_vtpk.with_suffix(".vtpk.sha256").exists()

    # No VTPK reminder fires for this row — the VTPK is already in
    # place.
    assert len(result.vtpk_reminders) == 0

    # Changelog records the paired-VTPK ingest.
    log = inventory_manager.load_changelog(project_tree["db"])
    vtpk_entries = [
        r for r in log
        if r["dataset_id"] == row["dataset_id"]
        and r["field_changed"] == "vtpk"
    ]
    assert len(vtpk_entries) == 1
    assert "paired VTPK" in (vtpk_entries[0]["note"] or "")


def test_approve_paired_vtpk_uses_target_stem_when_renamed(
    project_tree, valid_gpkg_factory,
) -> None:
    """Steward renames target_filename in pending.xlsx → the VTPK
    lands at library/vtpk/<NEW_stem>.vtpk, matching what
    agol_vtpk.resolve_vtpk_path() expects from the catalogue row."""
    valid_gpkg_factory("source_name.gpkg", dest_dir=project_tree["incoming"])
    (project_tree["incoming"] / "source_name.vtpk").write_bytes(
        b"PK\x03\x04fake-vtpk-payload"
    )

    pending_path, row = _scan_then_load_row(
        project_tree, valid_gpkg_factory, filename="source_name.gpkg",
    )
    _fill_required(row)
    # Override the target filename — the canonical file in library/
    # will use this name.
    row["target_filename"] = "renamed_target.gpkg"
    pending_sheet.save_pending(pending_path, [row])

    result = _approve(project_tree)
    assert result.promoted == 1

    # VTPK at library/vtpk/renamed_target.vtpk (not source_name.vtpk).
    library_vtpk = (
        project_tree["library"].parent / "vtpk" / "renamed_target.vtpk"
    )
    assert library_vtpk.exists()
    assert not (
        project_tree["library"].parent / "vtpk" / "source_name.vtpk"
    ).exists()


# --- steward-typed fields: tags, authoritative, temporal, agol_item_id ---

def _approve_one(project_tree, valid_gpkg_factory, **overrides):
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row, **overrides)
    pending_sheet.save_pending(pending_path, [row])
    result = _approve(project_tree)
    return pending_path, result


def test_scan_prefills_authoritative_yes(project_tree, valid_gpkg_factory) -> None:
    _, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    assert row["authoritative"] == "yes"
    assert row["temporal_start"] is None and row["temporal_end"] is None
    assert row["agol_item_id"] is None


def test_approve_stores_authoritative_default_and_normalised_tags(
    project_tree, valid_gpkg_factory,
) -> None:
    _, result = _approve_one(
        project_tree, valid_gpkg_factory, tags="streams, test ; Streams;y2y",
    )
    assert result.promoted == 1
    promoted = inventory_manager.load_inventory(project_tree["db"])[0]
    assert promoted["authoritative"] == 1
    assert promoted["tags"] == "streams;test;y2y"
    assert promoted["temporal_start"] is None


def test_approve_accepts_na_for_no_tags(project_tree, valid_gpkg_factory) -> None:
    _, result = _approve_one(project_tree, valid_gpkg_factory, tags=" na ")
    assert result.promoted == 1
    promoted = inventory_manager.load_inventory(project_tree["db"])[0]
    assert promoted["tags"] == "NA"


def test_approve_rejects_empty_tags(project_tree, valid_gpkg_factory) -> None:
    pending_path, result = _approve_one(project_tree, valid_gpkg_factory, tags=None)
    assert result.failed == 1
    row = pending_sheet.load_pending(pending_path)[0]
    assert "enter NA" in row["_validation_error"]


def test_approve_rejects_na_mixed_with_tags(project_tree, valid_gpkg_factory) -> None:
    pending_path, result = _approve_one(project_tree, valid_gpkg_factory, tags="streams;NA")
    assert result.failed == 1
    assert "mixes" in pending_sheet.load_pending(pending_path)[0]["_validation_error"]


def test_approve_stores_authoritative_no(project_tree, valid_gpkg_factory) -> None:
    _, result = _approve_one(project_tree, valid_gpkg_factory, authoritative="No")
    assert result.promoted == 1
    assert inventory_manager.load_inventory(project_tree["db"])[0]["authoritative"] == 0


def test_approve_rejects_blank_or_invalid_authoritative(
    project_tree, valid_gpkg_factory,
) -> None:
    pending_path, result = _approve_one(
        project_tree, valid_gpkg_factory, authoritative="maybe",
    )
    assert result.failed == 1
    assert "authoritative" in pending_sheet.load_pending(pending_path)[0]["_validation_error"]


def test_approve_stores_temporal_coverage(project_tree, valid_gpkg_factory) -> None:
    _, result = _approve_one(
        project_tree, valid_gpkg_factory, temporal_start=2020, temporal_end="2021-06",
    )
    assert result.promoted == 1
    promoted = inventory_manager.load_inventory(project_tree["db"])[0]
    assert promoted["temporal_start"] == "2020-01-01T00:00:00Z"
    assert promoted["temporal_end"] == "2021-06-30T00:00:00Z"


def test_approve_rejects_bad_temporal_coverage(project_tree, valid_gpkg_factory) -> None:
    pending_path, result = _approve_one(
        project_tree, valid_gpkg_factory, temporal_start="2022", temporal_end="2020",
    )
    assert result.failed == 1
    assert "temporal" in pending_sheet.load_pending(pending_path)[0]["_validation_error"]


def test_approve_rejects_steward_typed_agol_item_id(
    project_tree, valid_gpkg_factory,
) -> None:
    pending_path, result = _approve_one(
        project_tree, valid_gpkg_factory, agol_item_id="abc123",
    )
    assert result.failed == 1
    assert "agol_item_id" in pending_sheet.load_pending(pending_path)[0]["_validation_error"]
    assert inventory_manager.load_inventory(project_tree["db"]) == []


def test_pending_sheet_has_role_colours_and_legend(
    project_tree, valid_gpkg_factory,
) -> None:
    from openpyxl import load_workbook

    from pipeline import sheet_style

    pending_path, _ = _scan_then_load_row(project_tree, valid_gpkg_factory)
    wb = load_workbook(pending_path)
    assert wb.sheetnames == ["pending", "legend"]

    ws = wb["pending"]
    colour = {c.value: c.fill.start_color.rgb[-6:] for c in ws[1]}
    hex_of = {role: v[0] for role, v in sheet_style.ROLES.items()}
    assert colour["ready"] == hex_of["control"]
    assert colour["tags"] == colour["title"] == colour["authoritative"] == hex_of["agol_required"]
    assert colour["subcategory"] == hex_of["agol_optional"]
    assert colour["data_steward"] == hex_of["local_required"]
    assert colour["notes"] == colour["temporal_start"] == hex_of["local_optional"]
    assert colour["dataset_id"] == hex_of["system"]
    assert colour["agol_item_id"] == hex_of["agol_state"]
    # The two columns that used to share green no longer share a colour.
    assert colour["agol_item_id"] != colour["notes"]
    # Every role has its own colour.
    assert len(set(hex_of.values())) == len(hex_of)

    legend_text = " ".join(
        str(c.value) for r in wb["legend"].iter_rows() for c in r if c.value
    )
    assert "NA" in legend_text and "ArcGIS Online" in legend_text


# --- leftover rows (an older copy of pending.xlsx came back) -------------

def test_approve_drops_row_already_in_catalogue(project_tree, valid_gpkg_factory) -> None:
    """A sync tool or Excel puts an older pending.xlsx back after approve."""
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row)
    pending_sheet.save_pending(pending_path, [row])
    stale_copy = pending_path.read_bytes()

    assert _approve(project_tree).promoted == 1
    assert not pending_path.exists()
    pending_path.write_bytes(stale_copy)

    result = _approve(project_tree)

    assert result.promoted == 0
    assert result.failed == 0
    assert result.already_in_catalogue == 1
    assert result.pending_deleted is True
    assert len(inventory_manager.load_inventory(project_tree["db"])) == 1


def test_approve_drops_leftover_row_even_when_not_ready(
    project_tree, valid_gpkg_factory,
) -> None:
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row)
    pending_sheet.save_pending(pending_path, [row])
    assert _approve(project_tree).promoted == 1
    row["ready"] = False
    pending_sheet.save_pending(pending_path, [row])

    result = _approve(project_tree)

    assert result.already_in_catalogue == 1
    assert result.skipped == 0
    assert result.pending_deleted is True


def test_approve_leftover_row_finishes_archiving_its_source(
    project_tree, valid_gpkg_factory,
) -> None:
    """Promotion was written but the move to archived/ was cut short."""
    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row)
    pending_sheet.save_pending(pending_path, [row])
    assert _approve(project_tree).promoted == 1
    archived = project_tree["root"] / "queue" / "archived" / row["dataset_id"]
    staging = project_tree["processing"] / row["dataset_id"]
    archived.rename(staging)
    pending_sheet.save_pending(pending_path, [row])

    result = _approve(project_tree)

    assert result.already_in_catalogue == 1
    assert not staging.exists()
    assert (archived / "streams_2024.gpkg").exists()


def test_approve_row_with_no_files_and_not_in_catalogue_says_leftover(
    project_tree, valid_gpkg_factory,
) -> None:
    """A row from another data root: no staging folder, not in the catalogue."""
    import shutil

    pending_path, row = _scan_then_load_row(project_tree, valid_gpkg_factory)
    _fill_required(row)
    pending_sheet.save_pending(pending_path, [row])
    shutil.rmtree(project_tree["processing"] / row["dataset_id"])

    result = _approve(project_tree)

    assert result.failed == 1
    remaining = pending_sheet.load_pending(pending_path)
    error = remaining[0][pending_sheet.ERROR_COLUMN]
    assert "leftover" in error and "Delete the row" in error


def test_approve_saves_sheet_after_each_promotion(
    project_tree, valid_gpkg_factory, monkeypatch,
) -> None:
    """A crash on a later row must not leave earlier approved rows behind."""
    import pytest

    for name in ("a_first.gpkg", "b_second.gpkg"):
        valid_gpkg_factory(name, dest_dir=project_tree["incoming"])
    ingest.scan(project_tree["incoming"], project_tree["processing"], project_tree["rejected"])
    pending_path = project_tree["processing"] / pending_sheet.PENDING_FILENAME
    rows = pending_sheet.load_pending(pending_path)
    assert [r["source_filename"] for r in rows] == ["a_first.gpkg", "b_second.gpkg"]
    for r in rows:
        _fill_required(r, title=f"Title {r['source_filename']}")
    pending_sheet.save_pending(pending_path, rows)

    real = ingest._run_transformation

    def crash_on_second(row, processing_dir):
        if row["source_filename"] == "b_second.gpkg":
            raise RuntimeError("simulated crash")
        return real(row, processing_dir)

    monkeypatch.setattr(ingest, "_run_transformation", crash_on_second)
    with pytest.raises(RuntimeError):
        _approve(project_tree)

    left = pending_sheet.load_pending(pending_path)
    assert [r["source_filename"] for r in left] == ["b_second.gpkg"]

    monkeypatch.setattr(ingest, "_run_transformation", real)
    result = _approve(project_tree)
    assert result.promoted == 1
    assert result.already_in_catalogue == 0
    assert result.pending_deleted is True
