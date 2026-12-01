"""Tests for the single weekly ``y2y reconcile``.

Everything here runs against stub GIS objects and temp folders;
nothing contacts AGOL or touches a real data root.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from pipeline import agol_config, agol_sync, inventory_manager, weekly_reconcile
from pipeline.__main__ import cli
from tests.test_agol_group_audit import GROUP_ID, _gis, _insert, _item


@pytest.fixture
def _config() -> agol_config.AgolConfig:
    return agol_config.AgolConfig(conservation_atlas_group_id=GROUP_ID)


def _run(project_tree, tmp_path, **kwargs):
    kwargs.setdefault("backups_dir", tmp_path / "backups")
    kwargs.setdefault("agol", False)
    return weekly_reconcile.run(
        project_tree["library"], project_tree["db"],
        project_tree["root"] / "reports", actor="tester", **kwargs,
    )


def _only_report(project_tree) -> Path:
    reports = sorted((project_tree["root"] / "reports").glob("*.md"))
    assert len(reports) == 1, [r.name for r in reports]
    return reports[0]


# --- backup -------------------------------------------------------------

def test_backup_is_a_readable_copy_of_the_catalogue(
    project_tree, populate_dataset, tmp_path,
) -> None:
    dataset_id, _ = populate_dataset()
    result = weekly_reconcile.backup_catalogue(
        project_tree["db"], tmp_path / "backups",
    )
    assert not result.failed
    assert result.path is not None and result.path.is_file()
    assert result.path.name.startswith("inventory_")
    assert result.kept == 1
    conn = sqlite3.connect(result.path)
    try:
        ids = [r[0] for r in conn.execute("SELECT dataset_id FROM datasets")]
    finally:
        conn.close()
    assert ids == [dataset_id]


def test_backup_keeps_only_the_newest_copies(
    project_tree, populate_dataset, tmp_path,
) -> None:
    populate_dataset()
    backups = tmp_path / "backups"
    backups.mkdir()
    old = [
        backups / f"inventory_2026010{n}T000000Z_weekly.db" for n in range(1, 6)
    ]
    migration_copy = backups / "inventory_20250101T000000Z_pre-migration.db"
    migration_copy.write_bytes(b"keep me")
    for path in old:
        path.write_bytes(b"old")
    (backups / "notes.txt").write_text("not a backup")

    result = weekly_reconcile.backup_catalogue(
        project_tree["db"], backups, keep=3,
    )

    names = sorted(p.name for p in backups.glob("inventory_*_weekly*.db"))
    assert len(names) == 3 and result.kept == 3
    assert result.path.name in names
    assert old[0].name not in names and old[2].name not in names
    assert old[4].name in names
    assert (backups / "notes.txt").exists()
    # A copy made before a migration is never pruned by the weekly run.
    assert migration_copy.exists()


def test_backup_failure_is_reported_not_raised(
    project_tree, populate_dataset, tmp_path,
) -> None:
    populate_dataset()
    blocker = tmp_path / "a_file"
    blocker.write_text("x")
    result = weekly_reconcile.backup_catalogue(
        project_tree["db"], blocker / "backups",
    )
    assert result.failed and result.path is None and result.note


def test_default_backup_dir_is_in_the_software_folder(monkeypatch) -> None:
    monkeypatch.delenv("Y2Y_BACKUP_DIR", raising=False)
    import pipeline
    code_dir = Path(pipeline.__file__).resolve().parents[1]
    assert weekly_reconcile.default_backup_dir() == code_dir / "backups"


def test_default_backup_dir_honours_the_override(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("Y2Y_BACKUP_DIR", str(tmp_path / "elsewhere"))
    assert weekly_reconcile.default_backup_dir() == tmp_path / "elsewhere"


# --- one report ---------------------------------------------------------

def test_run_writes_one_report_with_every_part(
    project_tree, populate_dataset, tmp_path, _config,
) -> None:
    populate_dataset()
    gis = _gis([_item("item_hand", title="Hand layer")])

    result = _run(
        project_tree, tmp_path, agol=True, connect=lambda: (gis, _config),
    )

    assert result.report_path == _only_report(project_tree)
    text = result.report_path.read_text(encoding="utf-8")
    today = date.today()
    assert result.report_path.name == f"reconcile_{today.isoformat()}.md"
    assert f"# Weekly reconcile report: {today.day} {today:%B %Y}" in text
    again = _run(project_tree, tmp_path)
    assert again.report_path.name == f"reconcile_{today.isoformat()}_2.md"
    order = [
        "# Weekly reconcile report",
        "## Needs your attention",
        "## Files and catalogue: summary",
        "## ArcGIS Online sync: summary",
        "## Group audit: Y2Y Conservation Atlas",
        "## Checked, nothing to report",
        "## Catalogue backup",
    ]
    positions = [text.index(h) for h in order]
    assert positions == sorted(positions)
    assert "item_hand" in text
    # Sections that would only say "none" are left out.
    assert "_(none)_" not in text
    for absent in ("## Orphans", "## Updates due", "Clean rows confirmed"):
        assert absent not in text
    assert "- updates due" in text
    assert any("not in the catalogue" in a for a in result.attention)
    assert result.backup.path is not None
    assert str(result.backup.path) in text


def test_clean_run_says_nothing_needs_attention(project_tree, tmp_path) -> None:
    result = _run(project_tree, tmp_path)
    assert result.attention == []
    text = result.report_path.read_text(encoding="utf-8")
    assert "Nothing. Every check passed." in text


def test_agol_not_reachable_stops_before_anything_changes(
    project_tree, populate_dataset, tmp_path,
) -> None:
    populate_dataset()
    log_before = len(inventory_manager.load_changelog(project_tree["db"]))

    def _fail():
        raise agol_sync.AgolAuthError("not logged in")

    with pytest.raises(weekly_reconcile.AgolUnavailableError, match="not logged in"):
        _run(project_tree, tmp_path, agol=True, connect=_fail)

    assert not (tmp_path / "backups").exists()
    assert not list((project_tree["root"] / "reports").glob("*.md"))
    assert len(inventory_manager.load_changelog(project_tree["db"])) == log_before


def test_agol_step_crash_does_not_lose_the_report(
    project_tree, tmp_path, _config, monkeypatch,
) -> None:
    def _boom(*args, **kwargs):
        raise ConnectionError("network dropped")

    monkeypatch.setattr(agol_sync, "reconcile_bidirectional", _boom)
    result = _run(
        project_tree, tmp_path, agol=True,
        connect=lambda: (MagicMock(), _config),
    )
    assert result.agol.problem
    assert "network dropped" in result.report_path.read_text(encoding="utf-8")


def test_skip_by_choice_is_not_an_attention_item(project_tree, tmp_path) -> None:
    result = _run(
        project_tree, tmp_path, agol=False, agol_skip_reason="--local was given",
    )
    assert result.attention == []
    assert "_Skipped: --local was given._" in result.report_path.read_text(
        encoding="utf-8",
    )


def test_dry_run_changes_nothing(
    project_tree, populate_dataset, tmp_path, _config,
) -> None:
    db = project_tree["db"]
    populate_dataset()
    _insert(db, "ds_lost", agol_item_id="item_lost", sync_status="clean")
    lost = _item("item_lost")
    lost.sharing = MagicMock()
    gis = _gis([], other_items={"item_lost": lost})
    log_before = len(inventory_manager.load_changelog(db))

    result = _run(
        project_tree, tmp_path, agol=True, dry_run=True,
        connect=lambda: (gis, _config),
    )

    assert result.backup.path is None and not result.backup.failed
    assert not (tmp_path / "backups").exists()
    lost.sharing.groups.add.assert_not_called()
    assert len(inventory_manager.load_changelog(db)) == log_before
    text = result.report_path.read_text(encoding="utf-8")
    assert "Dry run: nothing was changed." in text
    assert "ds_lost" in text


# --- group: share what the catalogue says belongs there -----------------

def test_reconcile_shares_catalogue_dataset_missing_from_group(
    project_tree, _config,
) -> None:
    db = project_tree["db"]
    _insert(db, "ds_lost", agol_item_id="item_lost", sync_status="clean")
    lost = _item("item_lost", access="private")
    lost.sharing = MagicMock()
    gis = _gis([], other_items={"item_lost": lost})

    report = agol_sync.reconcile_bidirectional(
        db, gis, _config,
        library_root=project_tree["library"], actor="tester",
        reports_dir=project_tree["root"] / "reports", write_report=False,
    )

    lost.sharing.groups.add.assert_called_once_with(group=GROUP_ID)
    audit = report.group_audit
    assert audit.not_in_group == []
    assert [f.dataset_id for f in audit.shared_to_group] == ["ds_lost"]
    assert audit.findings_count == 0
    assert report.report_path is None
    assert not list((project_tree["root"] / "reports").glob("agol_reconcile_*"))
    text = "\n".join(report.report_lines)
    assert "### Shared to the group by this run" in text
    log = inventory_manager.load_changelog(db)
    assert any(
        r["dataset_id"] == "ds_lost" and "shared AGOL item item_lost" in
        (r.get("note") or "")
        for r in log
    )


def test_share_failure_stays_a_finding(project_tree, _config) -> None:
    db = project_tree["db"]
    _insert(db, "ds_lost", agol_item_id="item_lost", sync_status="clean")
    lost = _item("item_lost")
    lost.sharing = MagicMock()
    lost.sharing.groups.add.side_effect = RuntimeError("no permission")
    gis = _gis([], other_items={"item_lost": lost})

    report = agol_sync.reconcile_bidirectional(
        db, gis, _config,
        library_root=project_tree["library"], actor="tester",
        reports_dir=project_tree["root"] / "reports", write_report=False,
    )

    audit = report.group_audit
    assert [f.dataset_id for f in audit.not_in_group] == ["ds_lost"]
    assert "could not share it to the group" in audit.not_in_group[0].note
    assert list(audit.shared_to_group) == []


def test_web_maps_are_expected_and_other_layers_always_flagged(
    project_tree, _config,
) -> None:
    gis = _gis([
        _item("map1", title="Atlas template", item_type="Web Map", keywords=[]),
        _item("item_hand", title="Hand layer"),
    ])
    report = agol_sync.reconcile_bidirectional(
        project_tree["db"], gis, _config,
        library_root=project_tree["library"], actor="tester",
        reports_dir=project_tree["root"] / "reports", write_report=False,
    )
    audit = report.group_audit
    assert [m.item_id for m in audit.web_maps] == ["map1"]
    assert audit.findings_count == 1
    text = "\n".join(report.report_lines)
    # The expected web map is not a finding and is not listed.
    assert "map1" not in text and "Atlas template: " not in text
    assert "item_hand" in text
    assert "remove the layer from the group" in text


# --- CLI ----------------------------------------------------------------

def _cli(project_tree, *args: str):
    return CliRunner().invoke(
        cli, ["--root", str(project_tree["root"]), *args],
    )


def test_cli_skips_agol_when_auto_push_is_off(project_tree, monkeypatch) -> None:
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "false")
    get_gis = MagicMock()
    monkeypatch.setattr(agol_sync, "get_gis", get_gis)

    result = _cli(project_tree, "reconcile")

    assert result.exit_code == 0, result.output
    get_gis.assert_not_called()
    assert "ArcGIS Online steps skipped" in result.output
    assert "pass --agol" in _only_report(project_tree).read_text(encoding="utf-8")


def test_cli_agol_flag_overrides_auto_push_off(project_tree, monkeypatch) -> None:
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "false")
    get_gis = MagicMock(return_value=_gis([]))
    monkeypatch.setattr(agol_sync, "get_gis", get_gis)

    result = _cli(project_tree, "reconcile", "--agol")

    assert result.exit_code == 0, result.output
    get_gis.assert_called_once()
    assert "## Group audit" in _only_report(project_tree).read_text(
        encoding="utf-8",
    )


def test_cli_runs_agol_by_default_and_local_skips_it(
    project_tree, monkeypatch,
) -> None:
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "true")
    get_gis = MagicMock(return_value=_gis([]))
    monkeypatch.setattr(agol_sync, "get_gis", get_gis)

    assert _cli(project_tree, "reconcile", "--local").exit_code == 0
    get_gis.assert_not_called()
    assert _cli(project_tree, "reconcile").exit_code == 0
    get_gis.assert_called_once()


def test_cli_not_logged_in_stops_and_points_to_local(
    project_tree, monkeypatch,
) -> None:
    monkeypatch.setenv("Y2Y_AGOL_AUTO_PUSH", "true")

    def _fail(cfg):
        raise agol_sync.AgolAuthError("no saved profile")

    monkeypatch.setattr(agol_sync, "get_gis", _fail)
    result = _cli(project_tree, "reconcile")
    assert result.exit_code != 0
    assert "Could not connect to ArcGIS Online" in result.output
    assert "nothing was changed" in result.output
    assert "y2y reconcile --local" in result.output
    assert not list((project_tree["root"] / "reports").glob("*.md"))

    # The deliberate workaround still runs the local checks.
    result = _cli(project_tree, "reconcile", "--local")
    assert result.exit_code == 0, result.output
    assert len(list((project_tree["root"] / "reports").glob("*.md"))) == 1


def test_cli_rejects_conflicting_options(project_tree) -> None:
    assert _cli(project_tree, "reconcile", "--local", "--agol").exit_code != 0
    assert _cli(
        project_tree, "reconcile", "--fix-renames", "--dry-run",
    ).exit_code != 0


def test_agol_sync_reconcile_command_is_gone(project_tree) -> None:
    result = _cli(project_tree, "agol-sync", "reconcile")
    assert result.exit_code != 0
    assert "No such command" in result.output


def test_push_has_no_sharing_option(project_tree) -> None:
    result = _cli(project_tree, "agol-sync", "push", "ds_x", "--sharing", "private")
    assert result.exit_code != 0
    assert "No such option" in result.output


# --- test machines publish privately ------------------------------------

def test_test_private_setting_comes_from_the_environment() -> None:
    assert agol_config.load_config(env={}).test_private is False
    cfg = agol_config.load_config(env={"Y2Y_AGOL_TEST_PRIVATE": "true"})
    assert cfg.test_private is True


def test_test_private_publishes_outside_the_group() -> None:
    cfg = agol_config.AgolConfig(
        conservation_atlas_group_id=GROUP_ID, test_private=True,
    )
    gis = MagicMock()
    assert agol_sync._resolve_sharing(cfg, gis) == {
        "everyone": False, "org": False, "groups": [],
    }
    gis.groups.search.assert_not_called()


def test_test_private_reconcile_does_not_share_to_the_group(project_tree) -> None:
    db = project_tree["db"]
    cfg = agol_config.AgolConfig(
        conservation_atlas_group_id=GROUP_ID, test_private=True,
    )
    _insert(db, "ds_test", agol_item_id="item_test", sync_status="clean")
    item = _item("item_test", access="private")
    item.sharing = MagicMock()
    gis = _gis([], other_items={"item_test": item})

    report = agol_sync.reconcile_bidirectional(
        db, gis, cfg,
        library_root=project_tree["library"], actor="tester",
        reports_dir=project_tree["root"] / "reports", write_report=False,
    )

    item.sharing.groups.add.assert_not_called()
    assert list(report.group_audit.shared_to_group) == []
