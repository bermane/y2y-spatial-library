"""Tests for the read-only inventory.xlsx export."""

from __future__ import annotations

from openpyxl import load_workbook

from pipeline import export_xlsx, inventory_manager, lifecycle, sheet_style


def test_export_colours_legend_and_authoritative(project_tree, populate_dataset) -> None:
    yes_id, _ = populate_dataset(filename="streams_a.gpkg")
    no_id, _ = populate_dataset(filename="streams_b.gpkg")
    lifecycle.update(
        project_tree["db"], dataset_id=no_id,
        fields={"authoritative": "no", "tags": "NA"}, actor="t",
    )

    out = project_tree["root"] / "inventory" / "inventory.xlsx"
    n_datasets, _ = export_xlsx.export(project_tree["db"], out)
    assert n_datasets == 2

    wb = load_workbook(out)
    assert wb.sheetnames == ["inventory", "changelog", "legend", "_exported"]

    ws = wb["inventory"]
    headers = [c.value for c in ws[1]]
    # Every catalogue column is rendered.
    assert set(headers) == set(inventory_manager.DATASETS_COLUMNS)

    colour = {c.value: c.fill.start_color.rgb[-6:] for c in ws[1]}
    hex_of = {role: v[0] for role, v in sheet_style.ROLES.items()}
    assert colour["title"] == colour["tags"] == colour["authoritative"] == hex_of["agol_required"]
    assert colour["internal_notes"] == colour["temporal_end"] == hex_of["local_optional"]
    assert colour["dataset_id"] == colour["checksum_sha256"] == hex_of["system"]
    assert colour["agol_item_id"] == colour["sync_status"] == hex_of["agol_state"]
    assert colour["agol_item_id"] != colour["internal_notes"]

    rows = {
        r[headers.index("dataset_id")]: dict(zip(headers, r))
        for r in ws.iter_rows(min_row=2, values_only=True)
    }
    assert rows[yes_id]["authoritative"] == "yes"
    assert rows[no_id]["authoritative"] == "no"
    assert rows[no_id]["tags"] == "NA"


def _colour_blocks(layout: list[tuple[str, str]]) -> list[str]:
    """Collapse a layout to its run of colour groups, shades merged."""
    group = {
        "control": "control", "error": "error",
        "agol_required": "blue", "agol_optional": "blue",
        "local_required": "orange", "local_optional": "orange",
        "system": "grey", "agol_state": "mauve",
    }
    blocks: list[str] = []
    for _, role in layout:
        if not blocks or blocks[-1] != group[role]:
            blocks.append(group[role])
    return blocks


def test_columns_are_ordered_by_colour() -> None:
    from pipeline import pending_sheet

    assert _colour_blocks(pending_sheet.COLUMNS) == [
        "control", "error", "blue", "orange", "grey", "mauve",
    ]
    assert pending_sheet.COLUMN_NAMES[:2] == ["ready", "_validation_error"]
    assert _colour_blocks(export_xlsx._INVENTORY_LAYOUT) == [
        "blue", "orange", "grey", "mauve",
    ]


def test_grey_block_order() -> None:
    from pipeline import pending_sheet

    for layout in (pending_sheet.COLUMNS, export_xlsx._INVENTORY_LAYOUT):
        grey = [name for name, role in layout if role == "system"]
        # source_size_mb is review-only: it sits with the other source_*
        # columns in pending.xlsx and is absent from inventory.xlsx.
        if layout is pending_sheet.COLUMNS:
            assert grey.index("source_size_mb") == grey.index("source_layer") + 1
            grey.remove("source_size_mb")
        else:
            assert "source_size_mb" not in grey
        # source_url (external layers) closes the source_* block.
        assert grey[:10] == [
            "date_added", "date_modified",
            "source_filename", "source_format", "source_crs", "source_layer",
            "source_url",
            "file_path", "library_format", "library_crs",
        ]
        tail = grey[10:]
        assert tail.index("checksum_sha256") < tail.index("size_bytes") < tail.index("mtime")
