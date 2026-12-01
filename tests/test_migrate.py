"""Automatic catalogue migration (pipeline/migrate.py and `y2y migrate`)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from click.testing import CliRunner

from pipeline import db as _db
from pipeline import inventory_manager, migrate
from pipeline.__main__ import cli

NEW_COLUMNS = ("update_frequency", "next_update_due", "agol_removal_review_date")


def _versions(db_path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}


def _columns(db_path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {r[1] for r in conn.execute("PRAGMA table_info(datasets)")}


def _make_0_9_0_catalogue(db_path: Path) -> None:
    """Turn a catalogue into what release 0.9.0 created.

    0.9.0 built catalogues from a schema.sql that already had the
    011 and 012 changes but recorded no migrations, and it had none of
    the 013 / 014 columns.
    """
    with closing(sqlite3.connect(db_path)) as conn:
        for column in NEW_COLUMNS:
            conn.execute(f"ALTER TABLE datasets DROP COLUMN {column}")
        conn.execute("DELETE FROM schema_migrations")
        conn.commit()


def _backups(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "bk").glob("inventory_*.db"))


def _invoke(root: Path, *args: str):
    return CliRunner().invoke(cli, ["--root", str(root), *args])


def test_known_migrations_are_ordered_and_start_after_the_baseline() -> None:
    versions = [m.version for m in migrate.known_migrations()]
    assert versions == sorted(versions)
    assert versions[0] == "011"
    assert {"013", "014"} <= set(versions)
    assert all(m.description for m in migrate.known_migrations())


def test_new_catalogue_is_stamped_and_has_nothing_pending(tmp_path) -> None:
    db_path = tmp_path / "inventory.db"
    _db.get_connection(db_path).close()

    found = migrate.status(db_path)
    assert found.is_catalogue
    assert found.pending == []
    assert found.unknown == []

    result = migrate.apply_pending(db_path, backup_dir=tmp_path / "bk")
    assert result.applied == []
    assert result.backup_path is None
    assert _backups(tmp_path) == []


def test_0_9_0_catalogue_is_brought_up_to_date_with_a_backup(
    project_tree, populate_dataset, tmp_path,
) -> None:
    dataset_id, _ = populate_dataset()
    db_path = project_tree["db"]
    _make_0_9_0_catalogue(db_path)
    assert [m.version for m in migrate.status(db_path).pending] == [
        m.version for m in migrate.known_migrations()
    ]

    result = migrate.apply_pending(db_path, backup_dir=tmp_path / "bk")

    assert [m.version for m in result.applied] == [
        m.version for m in migrate.known_migrations()
    ]
    assert set(NEW_COLUMNS) <= _columns(db_path)
    assert migrate.status(db_path).pending == []
    # The catalogue reads normally and the existing row took the defaults.
    row = inventory_manager.get_dataset(db_path, dataset_id)
    assert row["update_frequency"] == "NA"
    assert row["agol_removal_review_date"] is None
    # The backup is the catalogue as it was before: no new columns.
    assert _backups(tmp_path) == [result.backup_path]
    assert not set(NEW_COLUMNS) & _columns(result.backup_path)
    with closing(sqlite3.connect(result.backup_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM datasets").fetchone()[0] == 1

    # A second run does nothing and makes no second backup.
    again = migrate.apply_pending(db_path, backup_dir=tmp_path / "bk")
    assert again.applied == []
    assert len(_backups(tmp_path)) == 1


def test_only_the_missing_migrations_are_applied(tmp_path) -> None:
    db_path = tmp_path / "inventory.db"
    _db.get_connection(db_path).close()
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("ALTER TABLE datasets DROP COLUMN agol_removal_review_date")
        conn.execute("DELETE FROM schema_migrations WHERE version = '014'")
        conn.commit()

    result = migrate.apply_pending(db_path, backup_dir=tmp_path / "bk")

    assert [m.version for m in result.applied] == ["014"]
    assert "pre-migration_014-014" in result.backup_path.name


def test_catalogue_newer_than_the_code_is_refused(tmp_path) -> None:
    db_path = tmp_path / "inventory.db"
    _db.get_connection(db_path).close()
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO schema_migrations (version, description, applied_at) "
            "VALUES ('999', 'from the future', '2030-01-01T00:00:00Z')"
        )
        conn.execute("DELETE FROM schema_migrations WHERE version = '014'")
        conn.commit()

    assert migrate.status(db_path).unknown == ["999"]
    with pytest.raises(migrate.MigrationError, match="newer version"):
        migrate.apply_pending(db_path, backup_dir=tmp_path / "bk")
    assert "014" not in _versions(db_path)
    assert _backups(tmp_path) == []


def test_failed_migration_stops_and_names_the_backup(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "inventory.db"
    _db.get_connection(db_path).close()
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version IN ('013', '014')")
        conn.commit()
    import importlib
    m013 = importlib.import_module("pipeline.migrations.013_update_tracking_columns")

    def _boom(*, db_path):
        print("ERROR: disk on fire")
        return 1

    monkeypatch.setattr(m013, "run", _boom)

    with pytest.raises(migrate.MigrationError) as excinfo:
        migrate.apply_pending(db_path, backup_dir=tmp_path / "bk")

    message = str(excinfo.value)
    assert "migration 013 failed" in message
    assert "disk on fire" in message
    assert str(_backups(tmp_path)[0]) in message
    # It stopped: 014 was not attempted after 013 failed.
    assert "014" not in _versions(db_path)


def test_backup_failure_changes_nothing(tmp_path) -> None:
    db_path = tmp_path / "inventory.db"
    _db.get_connection(db_path).close()
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version = '014'")
        conn.commit()
    blocker = tmp_path / "not_a_folder"
    blocker.write_text("x")

    with pytest.raises(migrate.MigrationError, match="backup could not be made"):
        migrate.apply_pending(db_path, backup_dir=blocker)
    assert "014" not in _versions(db_path)


def test_missing_or_foreign_file_is_left_alone(tmp_path) -> None:
    assert migrate.apply_pending(tmp_path / "nope.db").applied == []
    assert not (tmp_path / "nope.db").exists()
    other = tmp_path / "other.db"
    with closing(sqlite3.connect(other)) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.commit()
    assert not migrate.status(other).is_catalogue
    assert migrate.apply_pending(other).applied == []


def test_backup_folder_follows_the_environment(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("Y2Y_BACKUP_DIR", str(tmp_path / "elsewhere"))
    assert migrate.default_backup_dir() == tmp_path / "elsewhere"
    monkeypatch.delenv("Y2Y_BACKUP_DIR")
    assert migrate.default_backup_dir() == migrate.SOFTWARE_ROOT / "backups"


# --- CLI ----------------------------------------------------------------


def test_any_command_updates_an_old_catalogue_first(
    project_tree, populate_dataset,
) -> None:
    populate_dataset()
    db_path = project_tree["db"]
    _make_0_9_0_catalogue(db_path)

    result = _invoke(project_tree["root"], "export-xlsx")

    assert result.exit_code == 0, result.output
    assert "catalogue updated" in result.output
    assert "013" in result.output and "014" in result.output
    assert "backup" in result.output
    assert set(NEW_COLUMNS) <= _columns(db_path)

    # The next command has nothing to do and says nothing about it.
    quiet = _invoke(project_tree["root"], "export-xlsx")
    assert quiet.exit_code == 0, quiet.output
    assert "catalogue updated" not in quiet.output


def test_help_never_migrates(project_tree, populate_dataset) -> None:
    populate_dataset()
    db_path = project_tree["db"]
    _make_0_9_0_catalogue(db_path)

    result = _invoke(project_tree["root"], "export-xlsx", "--help")

    assert result.exit_code == 0, result.output
    assert _versions(db_path) == set()


def test_command_is_refused_when_the_catalogue_is_newer(project_tree) -> None:
    db_path = project_tree["db"]
    _db.get_connection(db_path).close()
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO schema_migrations (version, description, applied_at) "
            "VALUES ('999', 'from the future', '2030-01-01T00:00:00Z')"
        )
        conn.commit()

    result = _invoke(project_tree["root"], "export-xlsx")

    assert result.exit_code != 0
    assert "newer version of y2y" in result.output


def test_migrate_command_applies_reports_and_is_idempotent(
    project_tree, populate_dataset,
) -> None:
    populate_dataset()
    db_path = project_tree["db"]
    _make_0_9_0_catalogue(db_path)

    status = _invoke(project_tree["root"], "migrate", "--status")
    assert status.exit_code == 0, status.output
    assert "pending" in status.output
    assert _versions(db_path) == set()          # --status changes nothing

    result = _invoke(project_tree["root"], "migrate")
    assert result.exit_code == 0, result.output
    assert "catalogue updated" in result.output
    assert set(NEW_COLUMNS) <= _columns(db_path)

    again = _invoke(project_tree["root"], "migrate")
    assert again.exit_code == 0, again.output
    assert "up to date" in again.output

    status = _invoke(project_tree["root"], "migrate", "--status")
    assert "up to date" in status.output


def test_migrate_command_without_a_catalogue(tmp_path) -> None:
    result = _invoke(tmp_path, "migrate")
    assert result.exit_code == 0, result.output
    assert "nothing to migrate" in result.output
    assert not (tmp_path / "inventory" / "inventory.db").exists()
