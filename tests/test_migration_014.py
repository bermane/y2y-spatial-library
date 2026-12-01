"""Tests for migration 014 (add datasets.agol_removal_review_date)."""

from __future__ import annotations

import importlib
import sqlite3
from contextlib import closing

import pytest

from pipeline import db as _db
from pipeline import inventory_manager

m014 = importlib.import_module("pipeline.migrations.014_agol_removal_review_date")

COLUMN = "agol_removal_review_date"


@pytest.fixture(autouse=True)
def _catalogue_from_an_older_release(monkeypatch):
    """Create catalogues without the "already migrated" stamp.

    A catalogue made by this release is stamped with every migration
    (pipeline/migrate.py). These tests run the script on a catalogue
    made by an older release, which has no such stamp.
    """
    from pipeline import migrate
    monkeypatch.setattr(migrate, "stamp_fresh", lambda conn: None)


def _columns(db_path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {r[1] for r in conn.execute("PRAGMA table_info(datasets)")}


def _versions(db_path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}


def test_adds_column_to_pre_014_catalogue(project_tree, populate_dataset) -> None:
    dataset_id, _ = populate_dataset()
    db_path = project_tree["db"]

    # Put the catalogue back into its pre-014 shape.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(f"ALTER TABLE datasets DROP COLUMN {COLUMN}")
        conn.commit()
    assert COLUMN not in _columns(db_path)

    assert m014.run(db_path=db_path) == 0

    assert COLUMN in _columns(db_path)
    assert "014" in _versions(db_path)
    # Existing rows stay empty, and the catalogue reads normally again.
    assert inventory_manager.get_dataset(db_path, dataset_id)[COLUMN] is None


def test_fresh_catalogue_only_records_the_migration(tmp_path) -> None:
    db_path = tmp_path / "inventory.db"
    _db.get_connection(db_path).close()
    assert COLUMN in _columns(db_path)

    assert m014.run(db_path=db_path) == 0
    assert "014" in _versions(db_path)


def test_refuses_to_run_twice(tmp_path) -> None:
    db_path = tmp_path / "inventory.db"
    _db.get_connection(db_path).close()

    assert m014.run(db_path=db_path) == 0
    assert m014.run(db_path=db_path) == 1


def test_missing_catalogue_is_an_error(tmp_path) -> None:
    assert m014.run(db_path=tmp_path / "nope.db") == 1
