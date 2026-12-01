"""Tests for migration 015 (external reference layers)."""

from __future__ import annotations

import importlib
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from pipeline import inventory_manager

m015 = importlib.import_module("pipeline.migrations.015_external_layers")

# The schema on main just before this migration (after 013 and 014).
OLD_SCHEMA = Path(__file__).parent / "fixtures" / "schema_before_015.sql"

_OLD_ROW = {
    "dataset_id": "ds_01OLDROW0000000000000000001",
    "dataset_type": "spatial",
    "title": "Streams",
    "category": "Water",
    "file_path": "Water/streams.gpkg",
    "library_format": "geopackage",
    "summary": "s", "description": "d", "tags": "NA",
    "terms_of_use": "t", "acknowledgements": "a", "data_steward": "Tester",
    "status": "active",
    "date_added": "2026-11-26T00:00:00Z",
    "date_modified": "2026-11-26T00:00:00Z",
    "sync_status": "clean",
    "agol_item_id": "abc123",
    "agol_format": "feature-layer",
    "checksum_sha256": "a" * 64,
    "size_bytes": 1024,
    "mtime": "2026-11-26T00:00:00Z",
    "library_crs": "ESRI:102008",
    "classification": "vector",
}


def _old_catalogue(db_path: Path) -> None:
    """Create a catalogue in the pre-015 shape holding one dataset."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(OLD_SCHEMA.read_text(encoding="utf-8"))
        columns = ", ".join(_OLD_ROW)
        marks = ", ".join("?" for _ in _OLD_ROW)
        conn.execute(
            f"INSERT INTO datasets ({columns}) VALUES ({marks})",
            tuple(_OLD_ROW.values()),
        )
        conn.execute(
            "INSERT INTO changelog (id, timestamp, dataset_id, action, note, actor) "
            "VALUES ('cl_1', '2026-11-26T00:00:00Z', ?, 'add', 'Ingested', 't')",
            (_OLD_ROW["dataset_id"],),
        )
        conn.commit()


def _columns(db_path: Path) -> list[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return [r[1] for r in conn.execute("PRAGMA table_info(datasets)")]


def _indexes(db_path: Path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = 'datasets' AND sql IS NOT NULL"
            )
        }


def _external_row(dataset_id: str = "ds_01EXTERNAL0000000000000001") -> dict:
    return {
        "dataset_id": dataset_id,
        "dataset_type": "spatial",
        "title": "Grizzly Bear Population Units",
        "category": "Species",
        "summary": "s", "description": "d", "tags": "NA",
        "terms_of_use": "t", "acknowledgements": "a", "data_steward": "Tester",
        "status": "active",
        "date_added": "2026-12-01T00:00:00Z",
        "date_modified": "2026-12-01T00:00:00Z",
        "sync_status": "unpublished",
        "agol_format": "external-layer",
        "source_url": "https://example.org/arcgis/rest/services/a/MapServer/8",
    }


def test_old_schema_fixture_is_the_pre_migration_shape(tmp_path) -> None:
    db_path = tmp_path / "inventory.db"
    _old_catalogue(db_path)
    assert "source_url" not in _columns(db_path)


def test_rebuilds_the_table_and_keeps_every_row(tmp_path) -> None:
    db_path = tmp_path / "inventory.db"
    _old_catalogue(db_path)
    columns_before = _columns(db_path)
    indexes_before = _indexes(db_path)

    assert m015.run(db_path=db_path) == 0

    assert _columns(db_path) == [*columns_before, "source_url"]
    assert _indexes(db_path) == indexes_before
    row = inventory_manager.get_dataset(db_path, _OLD_ROW["dataset_id"])
    assert row is not None
    for key, value in _OLD_ROW.items():
        assert row[key] == value
    assert row["source_url"] is None
    assert row["authoritative"] == 1
    assert len(inventory_manager.load_changelog(db_path)) == 1

    with closing(sqlite3.connect(db_path)) as conn:
        versions = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert "015" in versions
    assert "datasets_new" not in tables


def test_new_shape_accepts_external_rows_and_guards_file_rows(tmp_path) -> None:
    db_path = tmp_path / "inventory.db"
    _old_catalogue(db_path)
    assert m015.run(db_path=db_path) == 0

    inventory_manager.insert_dataset(db_path, _external_row())
    row = inventory_manager.get_dataset(db_path, "ds_01EXTERNAL0000000000000001")
    assert row["file_path"] is None and row["source_url"]

    # The changelog still points at the rebuilt table.
    inventory_manager.append_changelog(
        db_path, timestamp="2026-12-01T00:00:00Z", action="add",
        dataset_id="ds_01EXTERNAL0000000000000001", actor="t", path=None,
        detail="added",
    )
    with pytest.raises(ValueError):
        inventory_manager.append_changelog(
            db_path, timestamp="2026-12-01T00:00:00Z", action="add",
            dataset_id="ds_missing", actor="t", path=None, detail="x",
        )

    with closing(sqlite3.connect(db_path)) as conn:
        # A file-based row still needs its file columns ...
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE datasets SET file_path = NULL WHERE dataset_id = ?",
                (_OLD_ROW["dataset_id"],),
            )
        # ... and cannot carry a source_url.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE datasets SET source_url = 'https://x' WHERE dataset_id = ?",
                (_OLD_ROW["dataset_id"],),
            )
        # An external row needs its source_url.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE datasets SET source_url = NULL "
                "WHERE agol_format = 'external-layer'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE datasets SET agol_format = 'nonsense'")


def test_keeps_columns_added_or_renamed_by_other_migrations(tmp_path) -> None:
    """SQLite rewrites the stored definition on RENAME / ADD COLUMN."""
    db_path = tmp_path / "inventory.db"
    _old_catalogue(db_path)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("ALTER TABLE datasets RENAME COLUMN library_format TO fmt")
        conn.execute("ALTER TABLE datasets RENAME COLUMN fmt TO library_format")
        conn.execute("ALTER TABLE datasets RENAME COLUMN mtime TO m")
        conn.execute("ALTER TABLE datasets RENAME COLUMN m TO mtime")
        conn.execute(
            "ALTER TABLE datasets ADD COLUMN review_cycle TEXT NOT NULL "
            "DEFAULT 'NA' CHECK (review_cycle IN ('NA', 'annually'))"
        )
        conn.execute("ALTER TABLE datasets ADD COLUMN review_due TEXT")
        conn.execute("UPDATE datasets SET review_cycle = 'annually'")
        conn.commit()

    assert m015.run(db_path=db_path) == 0

    columns = _columns(db_path)
    assert columns[-3:] == ["review_cycle", "review_due", "source_url"]
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute(
            "SELECT review_cycle, file_path, library_format FROM datasets"
        ).fetchone() == ("annually", "Water/streams.gpkg", "geopackage")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE datasets SET review_cycle = 'weekly'")


def test_applied_automatically_with_the_other_pending_migrations(tmp_path) -> None:
    """pipeline/migrate.py picks 015 up like any other migration."""
    from pipeline import migrate

    db_path = tmp_path / "inventory.db"
    _old_catalogue(db_path)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executemany(
            "INSERT INTO schema_migrations (version, description, applied_at) "
            "VALUES (?, 'earlier', '2026-11-26T00:00:00Z')",
            [(m.version,) for m in migrate.known_migrations() if m.version < "015"],
        )
        conn.commit()
    assert [m.version for m in migrate.status(db_path).pending] == ["015"]

    result = migrate.apply_pending(db_path, backup_dir=tmp_path / "backups")

    assert [m.version for m in result.applied] == ["015"]
    assert result.backup_path is not None and result.backup_path.exists()
    assert "source_url" in _columns(db_path)
    assert migrate.status(db_path).pending == []


def test_fresh_catalogue_only_records_the_migration(project_tree, monkeypatch) -> None:
    # A catalogue made by an older build that already had the column but
    # no "already migrated" stamp (see pipeline/migrate.stamp_fresh).
    from pipeline import migrate
    monkeypatch.setattr(migrate, "stamp_fresh", lambda conn: None)
    db_path = project_tree["db"]
    from pipeline import db as _db
    with _db.connect(db_path):
        pass  # creates the catalogue from the current schema.sql
    columns_before = _columns(db_path)
    assert "source_url" in columns_before

    assert m015.run(db_path=db_path) == 0
    assert _columns(db_path) == columns_before
    inventory_manager.insert_dataset(db_path, _external_row())


def test_refuses_to_run_twice(tmp_path, capsys) -> None:
    db_path = tmp_path / "inventory.db"
    _old_catalogue(db_path)
    assert m015.run(db_path=db_path) == 0
    assert m015.run(db_path=db_path) == 1
    assert "already applied" in capsys.readouterr().err


def test_unexpected_definition_changes_nothing(tmp_path, capsys) -> None:
    db_path = tmp_path / "inventory.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            "CREATE TABLE datasets (dataset_id TEXT PRIMARY KEY, file_path TEXT NOT NULL) STRICT;"
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, "
            "applied_at TEXT NOT NULL, description TEXT NOT NULL) STRICT;"
            "INSERT INTO datasets VALUES ('ds_1', 'Water/a.gpkg');"
        )
    assert m015.run(db_path=db_path) == 1
    assert "Nothing was changed" in capsys.readouterr().err
    assert _columns(db_path) == ["dataset_id", "file_path"]
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 0


def test_missing_catalogue(tmp_path) -> None:
    assert m015.run(db_path=tmp_path / "nope.db") == 1
