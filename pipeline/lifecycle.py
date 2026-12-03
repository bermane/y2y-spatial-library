"""Post-ingest lifecycle operations on inventory rows.

Five operations:

- ``update()``    Change non-locked fields on an existing row.
- ``rename()``    Move a file within library/ and record the new path.
- ``tombstone()`` Mark a row removed (status='tombstoned') and delete the file.
- ``refresh()``   Re-stat a library file after an in-place edit and update
                  the inventory's intrinsic snapshot to match.
- ``snooze()``    Move a dataset's update reminder to a later date.

Each appends an entry to the changelog with the corresponding action
(``update`` / ``rename`` / ``remove`` / ``refresh``). The first three
never touch filesystem-derived locked columns (checksum, size, mtime,
crs, bbox); ``refresh`` is the *only* operation that updates them, and
only by recomputing them from the current file on disk — never from
arbitrary steward input.

Post-migration to SQLite (2026-04-29): all operations take a single
``db_path`` (the path to ``inventory.db``) instead of separate
``inventory_path`` and ``changelog_path``. Both tables are in the same
database. Lifecycle ops use row-level UPDATEs via
:func:`inventory_manager.update_dataset` rather than the old
load-mutate-save-all pattern.

See DESIGN.md §7 (column roles) and ``schema.sql`` (valid actions).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from . import (
    external, inventory_manager, steward_fields, taxonomy, update_tracking, utils,
)
from .validators import validate_all
from .validators.naming import validate_naming


# Fields permitted to change via update(). Anything outside this set
# either lives in the filesystem (locked) or requires a file move
# (which goes through rename()). Note ``notes`` was renamed to
# ``internal_notes`` in the SQLite schema.
UPDATABLE_FIELDS: frozenset[str] = frozenset({
    "title", "status",
    "classification",  # raster only; see DESIGN.md §11
    "data_steward",
    "summary", "description", "tags", "terms_of_use", "acknowledgements",
    "agol_item_id", "internal_notes",
    "authoritative",                   # yes / no
    "temporal_start", "temporal_end",  # optional time coverage
    # AGOL publish-target intent — steward changes their mind about
    # how a dataset should be published (e.g., promoting a large
    # vector from feature-layer to vector-tile-layer). See DESIGN.md
    # §15.
    "agol_format",
    # Update tracking (see pipeline/update_tracking.py).
    "update_frequency",
})

# Fields that never reach ArcGIS Online. A change to these alone does
# not mark the row for a push.
_CATALOGUE_ONLY_FIELDS: frozenset[str] = frozenset({
    "update_frequency", "next_update_due",
})

# An external reference layer (pipeline/external.py) has no library
# file, so nothing needs moving when its category changes and `rename`
# does not apply. These fields are updatable on external rows only.
EXTERNAL_UPDATABLE_FIELDS: frozenset[str] = frozenset({
    "category", "subcategory", "source_url",
})

# Status values reachable via update(). Tombstoning is its own command
# because it has filesystem side effects.
_UPDATE_STATUSES: frozenset[str] = frozenset({"active", "deprecated"})


class LifecycleError(Exception):
    """Raised for any lifecycle-operation precondition failure."""


# --- helpers ------------------------------------------------------------

def _require_row(db_path: Path, dataset_id: str) -> dict[str, Any]:
    row = inventory_manager.get_dataset(db_path, dataset_id)
    if row is None:
        raise LifecycleError(f"dataset_id {dataset_id!r} not found in inventory")
    return row


def _normalize_steward_fields(
    fields: dict[str, Any], target: dict[str, Any],
) -> dict[str, Any]:
    """Turn steward-typed values into their catalogue form.

    Same rules as the ingest sheet (see :mod:`pipeline.steward_fields`):
    tags are ``;``-joined or ``NA``, authoritative is 1/0, and the
    temporal columns are ISO-8601 UTC or NULL.
    """
    out = dict(fields)
    try:
        if "tags" in out:
            out["tags"] = steward_fields.normalize_tags(out["tags"])
        if "authoritative" in out:
            out["authoritative"] = steward_fields.parse_authoritative(
                out["authoritative"]
            )
        if "temporal_start" in out:
            out["temporal_start"] = steward_fields.parse_temporal(
                out["temporal_start"]
            )
        if "temporal_end" in out:
            out["temporal_end"] = steward_fields.parse_temporal(
                out["temporal_end"], end=True
            )
        if "temporal_start" in out or "temporal_end" in out:
            steward_fields.check_temporal_order(
                out.get("temporal_start", target.get("temporal_start")),
                out.get("temporal_end", target.get("temporal_end")),
            )
        if "update_frequency" in out:
            # A new frequency puts the dataset on that frequency's next
            # review date; NA clears the date.
            frequency = steward_fields.parse_update_frequency(
                out["update_frequency"]
            )
            out["update_frequency"] = frequency
            if frequency != target.get("update_frequency"):
                out["next_update_due"] = update_tracking.next_due(frequency)
    except ValueError as exc:
        raise LifecycleError(str(exc)) from None
    return out


def _normalize_external_fields(
    fields: dict[str, Any], target: dict[str, Any],
) -> dict[str, Any]:
    """Check the fields only an external layer may change via update()."""
    out = dict(fields)
    if "source_url" in out:
        try:
            out["source_url"] = external.normalize_url(str(out["source_url"] or ""))
            new_type = external.item_type_for(out["source_url"])
            old_type = external.item_type_for(str(target.get("source_url") or ""))
        except external.ExternalError as exc:
            raise LifecycleError(f"source_url: {exc}") from None
        if new_type != old_type:
            raise LifecycleError(
                f"the new source_url is a {new_type}, the current one is a "
                f"{old_type}. Deprecate this dataset and add the new "
                f"service as a new one: put its address in "
                f"queue/incoming/external_layers.txt and run `y2y ingest`."
            )
    if "category" in out or "subcategory" in out:
        category = out.get("category", target.get("category"))
        if category not in taxonomy.CATEGORIES:
            raise LifecycleError(
                f"category {category!r} is not one of the "
                f"{len(taxonomy.CATEGORIES)} canonical categories"
            )
        # A new category drops the old subcategory unless one is given.
        subcategory = out.get(
            "subcategory",
            target.get("subcategory") if "category" not in out else None,
        ) or None
        if not taxonomy.is_valid_subcategory(category, subcategory):
            raise LifecycleError(
                f"subcategory {subcategory!r} is not valid for category "
                f"{category!r}"
            )
        out["category"] = category
        out["subcategory"] = subcategory
    return out


# --- update -------------------------------------------------------------

def update(
    db_path: Path,
    *,
    dataset_id: str,
    fields: dict[str, Any],
    actor: str,
    library_root: Path | None = None,
    auto_push: bool = False,
) -> dict[str, Any]:
    """Update specified fields on an inventory row.

    Only fields in :data:`UPDATABLE_FIELDS` may be changed. Locked
    columns (checksum, size, mtime, etc.) and movement-bound columns
    (file_path, category, subcategory) are rejected with a clear error.

    On successful mutation, the row's ``sync_status`` is auto-marked
    ``pending_push`` if it was previously ``clean`` (see
    :func:`inventory_manager._maybe_mark_dirty`). When ``auto_push``
    is true and ``library_root`` is supplied, a best-effort AGOL push
    is attempted via :func:`agol_sync.try_auto_push` — failures are
    swallowed so the catalogue mutation always succeeds independent
    of AGOL state.

    Returns the updated row dict (re-read after the change).
    """
    if not fields:
        raise LifecycleError("no fields supplied to update")

    target = _require_row(db_path, dataset_id)
    is_external = external.is_external(target)
    allowed = (
        UPDATABLE_FIELDS | EXTERNAL_UPDATABLE_FIELDS if is_external
        else UPDATABLE_FIELDS
    )

    bad = set(fields) - allowed
    if bad:
        hint = (
            "" if is_external
            else "Use 'rename' to change file_path/category/subcategory; "
        )
        raise LifecycleError(
            f"cannot update these fields via 'update': {sorted(bad)}. "
            f"Allowed: {sorted(allowed)}. {hint}"
            f"locked columns are filesystem-derived and immutable."
        )

    if "status" in fields and fields["status"] not in _UPDATE_STATUSES:
        raise LifecycleError(
            f"status='{fields['status']}' not allowed via 'update' "
            f"(allowed: {sorted(_UPDATE_STATUSES)}). Use 'tombstone' to soft-delete."
        )

    if target.get("status") == "tombstoned":
        raise LifecycleError(f"dataset_id {dataset_id!r} is tombstoned; updates not allowed")

    # A dataset is an external layer or it is not: agol_format cannot
    # move a dataset across that line in either direction.
    if "agol_format" in fields and (
        (fields["agol_format"] == external.EXTERNAL_FORMAT) != is_external
    ):
        raise LifecycleError(
            f"agol_format cannot be changed to or from "
            f"'{external.EXTERNAL_FORMAT}'. An external layer has no library "
            f"file; add one by putting its address in "
            f"queue/incoming/external_layers.txt and running `y2y ingest`, "
            f"or ingest the data as a file."
        )
    if is_external:
        fields = _normalize_external_fields(fields, target)

    fields = _normalize_steward_fields(fields, target)

    # Compute the diff so we can produce a useful changelog entry and
    # silently no-op when nothing actually changed.
    changes: list[tuple[str, Any, Any]] = []
    actual_updates: dict[str, Any] = {}
    for k, v in fields.items():
        old = target.get(k)
        if old != v:
            changes.append((k, old, v))
            actual_updates[k] = v

    if not changes:
        return target  # no-op; nothing to log or write

    actual_updates["date_modified"] = utils.utc_now_iso()
    inventory_manager.update_dataset(db_path, dataset_id, actual_updates)

    detail = " | ".join(f"{k}: {old!r} → {new!r}" for k, old, new in changes)
    inventory_manager.append_changelog(
        db_path,
        timestamp=utils.utc_now_iso(),
        action="update",
        dataset_id=dataset_id,
        actor=actor,
        path=str(target.get("file_path") or "—"),
        detail=detail,
    )

    if set(actual_updates) - {"date_modified"} <= _CATALOGUE_ONLY_FIELDS:
        # Nothing that ArcGIS Online shows has changed.
        return _require_row(db_path, dataset_id)

    # AGOL auto-sync: mark dirty + best-effort push. Swallows AGOL
    # failures so the catalogue mutation never depends on AGOL state.
    inventory_manager._maybe_mark_dirty(
        db_path, dataset_id, actor=actor, trigger="update",
    )
    if auto_push and library_root is not None:
        from . import agol_sync
        agol_sync.try_auto_push(
            db_path, dataset_id,
            library_root=library_root, actor=actor, trigger="update",
        )

    return _require_row(db_path, dataset_id)


# --- rename -------------------------------------------------------------

def rename(
    db_path: Path,
    library_root: Path,
    *,
    dataset_id: str,
    new_path: str,
    actor: str,
    auto_push: bool = False,
) -> dict[str, Any]:
    """Move a file within library/ and update the inventory's ``file_path``.

    ``new_path`` is library-relative using folder-name conventions, e.g.
    ``"Water/streams_v2.gpkg"`` or ``"Species/Caribou/dens_2024.gpkg"``.
    Its filename must pass the naming validator. ``category`` (and
    ``subcategory`` when present) in the inventory are set to the
    *display* names corresponding to those folders.

    Handles three filesystem situations:

    - file at ``old_path``, nothing at ``new_path``: actively move the file.
    - file at ``new_path``, nothing at ``old_path``: record the rename
      that the steward already did manually (no filesystem action).
      This is the normal mode for ``y2y reconcile --fix-renames``.
    - file at both, or at neither: raise — operator must resolve.
    """
    # A path typed on Windows may use backslashes. The catalogue stores
    # forward slashes on every OS, so normalise before splitting or storing.
    new_path = new_path.replace("\\", "/")
    new_path_obj = Path(new_path)

    ok, reason = validate_naming(new_path_obj)
    if not ok:
        raise LifecycleError(f"new path {new_path!r} fails naming convention: {reason}")

    parts = new_path_obj.parts
    if len(parts) < 2:
        raise LifecycleError(
            f"new path {new_path!r} must include a category folder, "
            f"e.g. 'Water/streams_v2.gpkg'."
        )
    new_category_folder = parts[0]
    new_subcategory_folder = parts[1] if len(parts) >= 3 else None

    if new_category_folder not in taxonomy.FOLDER_TO_CATEGORY:
        raise LifecycleError(
            f"category folder {new_category_folder!r} (from new path) is not "
            f"one of the {len(taxonomy.CATEGORIES)} canonical category folders."
        )
    new_category_display = taxonomy.FOLDER_TO_CATEGORY[new_category_folder]

    new_subcategory_display: str | None = None
    if new_subcategory_folder is not None:
        sub_map = taxonomy.SUBCATEGORY_FROM_FOLDER.get(new_category_display, {})
        if new_subcategory_folder not in sub_map:
            allowed = taxonomy.SUBCATEGORY_FOLDERS.get(new_category_display)
            if allowed:
                raise LifecycleError(
                    f"subcategory folder {new_subcategory_folder!r} is not valid "
                    f"for category {new_category_display!r}; allowed: "
                    f"{sorted(allowed.values())}."
                )
            raise LifecycleError(
                f"category {new_category_display!r} admits no subcategory."
            )
        new_subcategory_display = sub_map[new_subcategory_folder]

    target = _require_row(db_path, dataset_id)
    if target.get("status") == "tombstoned":
        raise LifecycleError(f"dataset_id {dataset_id!r} is tombstoned; renames not allowed")
    if external.is_external(target) and not target.get("file_path"):
        raise LifecycleError(
            f"dataset_id {dataset_id!r} is an external layer with no library "
            f"file to move. Change its category with "
            f"`y2y update {dataset_id} --set category=...`."
        )

    old_path = str(target.get("file_path") or "")
    if old_path == new_path:
        raise LifecycleError(f"new path is identical to current path: {new_path!r}")

    old_full = library_root / old_path
    new_full = library_root / new_path
    old_exists = old_full.exists()
    new_exists = new_full.exists()

    if old_exists and new_exists:
        raise LifecycleError(
            f"both old ({old_path!r}) and new ({new_path!r}) exist on disk; "
            f"resolve manually before running rename."
        )
    if not old_exists and not new_exists:
        raise LifecycleError(
            f"neither old ({old_path!r}) nor new ({new_path!r}) exists on disk."
        )

    if old_exists:
        new_full.parent.mkdir(parents=True, exist_ok=True)
        old_full.rename(new_full)
        action_note = "moved file"
    else:
        action_note = "file already at new path; recording inventory only"

    inventory_manager.update_dataset(
        db_path,
        dataset_id,
        {
            "file_path": new_path,
            "category": new_category_display,
            "subcategory": new_subcategory_display,
            "date_modified": utils.utc_now_iso(),
        },
    )

    inventory_manager.append_changelog(
        db_path,
        timestamp=utils.utc_now_iso(),
        action="rename",
        dataset_id=dataset_id,
        actor=actor,
        path=new_path,
        detail=f"{action_note}: {old_path!r} → {new_path!r}",
        field_changed="file_path",
        old_value=old_path,
        new_value=new_path,
    )

    # AGOL auto-sync: mark dirty + best-effort push.
    inventory_manager._maybe_mark_dirty(
        db_path, dataset_id, actor=actor, trigger="rename",
    )
    if auto_push:
        from . import agol_sync
        agol_sync.try_auto_push(
            db_path, dataset_id,
            library_root=library_root, actor=actor, trigger="rename",
        )

    return _require_row(db_path, dataset_id)


# --- tombstone ----------------------------------------------------------

def tombstone(
    db_path: Path,
    library_root: Path,
    *,
    dataset_id: str,
    actor: str,
    reason: str | None = None,
    auto_push: bool = False,
) -> dict[str, Any]:
    """Mark a row tombstoned and delete the file from library/.

    The row stays in the inventory permanently as an audit record.
    ``dataset_id`` remains reserved. Reconcile expects the file to be
    absent and will flag a violation if it reappears.

    If the row is still linked to an AGOL item and ``auto_push`` is
    true, a best-effort removal of that item is attempted via
    :func:`agol_sync.try_auto_remove`. Failures are swallowed; the
    next ``y2y reconcile`` retries.

    If the file is already absent (manual deletion), the operation
    proceeds and notes that fact in the changelog.
    """
    target = _require_row(db_path, dataset_id)
    if target.get("status") == "tombstoned":
        raise LifecycleError(f"dataset_id {dataset_id!r} is already tombstoned")

    file_path = str(target.get("file_path") or "")
    full_path = (library_root / file_path) if file_path else None

    if full_path and full_path.exists():
        full_path.unlink()
        action_note = "deleted file from library/"
    else:
        action_note = "file already absent from library/"

    inventory_manager.update_dataset(
        db_path,
        dataset_id,
        {"status": "tombstoned", "date_modified": utils.utc_now_iso()},
    )

    detail = f"{action_note}; dataset_id retained for audit"
    if reason:
        detail = f"{detail}. reason: {reason}"

    inventory_manager.append_changelog(
        db_path,
        timestamp=utils.utc_now_iso(),
        action="remove",
        dataset_id=dataset_id,
        actor=actor,
        path=file_path or "—",
        detail=detail,
        field_changed="status",
        old_value=str(target.get("status") or ""),
        new_value="tombstoned",
    )

    if auto_push:
        from . import agol_sync
        agol_sync.try_auto_remove(
            db_path, dataset_id, actor=actor, trigger="tombstone",
        )

    return _require_row(db_path, dataset_id)


# --- refresh ------------------------------------------------------------

# Snapshot fields recomputed from disk. Other locked columns
# (dataset_id, file_path, source_*, date_added) are not touched.
_REFRESH_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "checksum_sha256", "size_bytes", "mtime", "library_crs", "geographic_extent_bbox",
)


def refresh(
    db_path: Path,
    library_root: Path,
    *,
    dataset_id: str,
    actor: str,
    auto_push: bool = False,
    advance_update_due: bool = False,
) -> dict[str, Any]:
    """Re-stat the canonical file in library/ and update the inventory snapshot.

    Use after editing a library file in place — adding a vector field,
    recomputing attribute values, regenerating overviews, etc. — to
    bring the inventory's intrinsic snapshot up to date with the file
    on disk. Logs a ``refresh`` entry with the per-field diff.

    The file must still pass canonical validators: ``refresh`` will not
    accept drift that breaks format/CRS/naming compliance.

    No-op when nothing has changed.

    ``advance_update_due`` is set when the steward runs ``y2y refresh``
    by hand: if the dataset was due for an update, the refresh counts as
    that update and ``next_update_due`` moves to the next review date.
    Reconcile's automatic refresh leaves it off, so a reminder is never
    cleared without the steward.
    """
    target = _require_row(db_path, dataset_id)
    if target.get("status") == "tombstoned":
        raise LifecycleError(
            f"dataset_id {dataset_id!r} is tombstoned; refresh not allowed"
        )

    file_path = str(target.get("file_path") or "")
    if not file_path and external.is_external(target):
        return _refresh_external(
            db_path, target, actor=actor, advance_update_due=advance_update_due,
        )
    if not file_path:
        raise LifecycleError(f"dataset_id {dataset_id!r} has no file_path")

    full_path = library_root / file_path
    if not full_path.exists():
        raise LifecycleError(
            f"file {file_path!r} not found in library/ — run `y2y reconcile` "
            f"to investigate the ghost before attempting refresh."
        )

    failures = validate_all(full_path)
    if failures:
        reasons = "; ".join(f"{check}: {reason}" for check, reason in failures)
        raise LifecycleError(
            f"file {file_path!r} fails canonical validators; refusing to "
            f"record bad state in the inventory. Fix the file first. "
            f"Failures: {reasons}"
        )

    new_size, new_mtime = utils.stat_signature(full_path)
    new_checksum = utils.sha256_file(full_path)
    if utils.is_vector(full_path):
        crs_obj = utils.read_vector_crs(full_path)
        bbox = utils.read_vector_bbox(full_path)
    else:
        crs_obj = utils.read_raster_crs(full_path)
        bbox = utils.read_raster_bbox(full_path)
    new_crs = utils.crs_to_authority_string(crs_obj) if crs_obj else None
    new_bbox = utils.bbox_to_string(bbox) if bbox else None

    new_snapshot = {
        "checksum_sha256": new_checksum,
        "size_bytes": new_size,
        "mtime": new_mtime,
        "library_crs": new_crs,
        "geographic_extent_bbox": new_bbox,
    }

    diffs: list[tuple[str, Any, Any]] = []
    for field in _REFRESH_SNAPSHOT_FIELDS:
        old = target.get(field)
        new = new_snapshot[field]
        if old != new:
            diffs.append((field, old, new))

    if not diffs:
        return target  # no-op

    update_payload = {field: new for field, _, new in diffs}
    update_payload["date_modified"] = utils.utc_now_iso()
    if advance_update_due and update_tracking.is_due(target):
        new_due = update_tracking.next_due(target.get("update_frequency"))
        update_payload["next_update_due"] = new_due
        diffs.append(("next_update_due", target.get("next_update_due"), new_due))
    inventory_manager.update_dataset(db_path, dataset_id, update_payload)

    detail = " | ".join(f"{f}: {old!r} → {new!r}" for f, old, new in diffs)
    inventory_manager.append_changelog(
        db_path,
        timestamp=utils.utc_now_iso(),
        action="refresh",
        dataset_id=dataset_id,
        actor=actor,
        path=file_path,
        detail=f"snapshot refreshed from disk: {detail}",
    )

    # AGOL auto-sync: mark dirty + best-effort push.
    inventory_manager._maybe_mark_dirty(
        db_path, dataset_id, actor=actor, trigger="refresh",
    )
    if auto_push:
        from . import agol_sync
        agol_sync.try_auto_push(
            db_path, dataset_id,
            library_root=library_root, actor=actor, trigger="refresh",
        )

    return _require_row(db_path, dataset_id)


def _refresh_external(
    db_path: Path,
    target: dict[str, Any],
    *,
    actor: str,
    advance_update_due: bool,
) -> dict[str, Any]:
    """``refresh`` for an external layer: there is no file to re-read.

    The steward runs it after checking the provider's layer. It confirms
    the service still answers and, when the layer was due for an update,
    moves ``next_update_due`` to the next review date, the same as for a
    file dataset. Nothing changes on ArcGIS Online, so nothing is pushed.
    """
    dataset_id = str(target["dataset_id"])
    source_url = str(target.get("source_url") or "")
    problem = external.check_alive(source_url)
    if problem is not None:
        raise LifecycleError(
            f"the provider's service for {dataset_id!r} did not answer "
            f"({problem}). Nothing was changed. Check {source_url} and try "
            f"again, or set a new address with "
            f"`y2y update {dataset_id} --set source_url=<url>`."
        )

    if not (advance_update_due and update_tracking.is_due(target)):
        return target  # no-op, as for a file that has not changed

    now = utils.utc_now_iso()
    old_due = target.get("next_update_due")
    new_due = update_tracking.next_due(target.get("update_frequency"))
    inventory_manager.update_dataset(
        db_path, dataset_id, {"next_update_due": new_due, "date_modified": now},
    )
    inventory_manager.append_changelog(
        db_path,
        timestamp=now,
        action="refresh",
        dataset_id=dataset_id,
        actor=actor,
        path=None,
        detail=(
            f"external layer reviewed; the provider's service answers. "
            f"next_update_due: {old_due!r} → {new_due!r}"
        ),
    )
    return _require_row(db_path, dataset_id)


# --- snooze -------------------------------------------------------------

def snooze(
    db_path: Path,
    *,
    dataset_id: str,
    actor: str,
    until: Any = None,
    reason: str | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Move a dataset's update reminder to a later date.

    For a dataset that came due but has nothing new to bring in yet.
    Without ``until`` the reminder moves to the dataset's next review
    date (see :data:`update_tracking.REVIEW_DATES`); with it, to that
    date, which must be in the future.

    Catalogue only: nothing is sent to ArcGIS Online and the row is not
    marked for a push. Logged as an ``update`` on ``next_update_due``.

    A deprecated dataset has no update reminders, but if its layer is
    being kept on AGOL (still in use, marked Deprecated) it has a
    removal review. Snoozing such a dataset moves that review to the
    next review date instead (``agol_removal_review_date``); ``until``
    is not accepted there.
    """
    target = _require_row(db_path, dataset_id)
    from . import agol_sync
    if agol_sync.is_kept_deprecated(target):
        if until is not None and str(until).strip():
            raise LifecycleError(
                "--until cannot be used for a deprecated layer kept on "
                "AGOL: its removal review always moves to the next review "
                "date (1 April or 1 October)"
            )
        agol_sync.snooze_removal_review(
            db_path, dataset_id, actor=actor, reason=reason, today=today,
        )
        return _require_row(db_path, dataset_id)
    if target.get("status") != "active":
        raise LifecycleError(
            f"dataset_id {dataset_id!r} is {target.get('status')}; only an "
            f"active dataset has update reminders, and it has no layer "
            f"kept on AGOL for a removal review"
        )
    frequency = target.get("update_frequency")
    if not update_tracking.has_schedule(frequency):
        raise LifecycleError(
            f"dataset_id {dataset_id!r} has no update schedule "
            f"(update_frequency is NA), so there is nothing to snooze. "
            f"Set one with `y2y update {dataset_id} --set update_frequency=annually`."
        )

    today = today or update_tracking.today_utc()
    if until is None or (isinstance(until, str) and not until.strip()):
        new_due = update_tracking.next_due(frequency, after=today)
    else:
        try:
            new_due = steward_fields.parse_due_date(until)
        except ValueError as exc:
            raise LifecycleError(str(exc)) from None
        if new_due is None or update_tracking.from_stored(new_due) <= today:
            raise LifecycleError(
                f"--until must be a date after today ({today.isoformat()})"
            )

    old_due = target.get("next_update_due")
    if old_due == new_due:
        return target

    now = utils.utc_now_iso()
    inventory_manager.update_dataset(
        db_path, dataset_id,
        {"next_update_due": new_due, "date_modified": now},
    )
    detail = (
        f"update reminder snoozed: next_update_due "
        f"{steward_fields.format_due_date(old_due)!r} → "
        f"{steward_fields.format_due_date(new_due)!r}"
    )
    if reason and reason.strip():
        detail += f"; reason: {reason.strip()}"
    inventory_manager.append_changelog(
        db_path,
        timestamp=now,
        action="update",
        dataset_id=dataset_id,
        actor=actor,
        path=str(target.get("file_path") or "—"),
        detail=detail,
        field_changed="next_update_due",
        old_value=old_due,
        new_value=new_due,
    )
    return _require_row(db_path, dataset_id)
