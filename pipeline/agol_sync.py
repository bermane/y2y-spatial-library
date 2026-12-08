"""AGOL integration: catalogue ↔ ArcGIS Online sync.

Phase A scope (this module's current state): foundation only.

This module owns the catalogue ↔ AGOL bridge described in
DESIGN.md §15:

* Authentication (named-user OAuth profile cached in
  ``~/.arcgis/profile_<name>``).
* Folder and category mapping (catalogue category → AGOL folder /
  AGOL item category).
* Item-property composition (catalogue row → AGOL item property
  dict).
* The eventual ``push()`` / ``pull()`` / ``adopt()`` / ``unpublish()``
  operations and the full ``sync_status`` state machine (Phase B+).

In Phase A the module ships:

* ``get_gis()`` to open an authenticated GIS connection.
* ``resolve_group_id()`` to look up the Conservation Atlas group on
  first contact (cached locally).
* ``ensure_org_categories()`` to create the 10-category typology in
  the AGOL org if missing.
* Pure helpers (``compute_target_folder``, ``compute_agol_category``,
  ``compute_item_properties``) for use in tests and future write
  paths.

Phase B adds ``push()`` + thumbnail generation + VTPK build.
Phase C adds ``adopt()`` + auto-sync hooks + ``reconcile_bidirectional()``.
Phase D adds ``pull()`` + conflict resolution.
Phase E adds ``unpublish()``.

The module never reaches the network at import time; an ``arcgis``
import failure surfaces only when the steward invokes an operation
that actually needs a GIS connection.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from . import inventory_manager, rich_text, steward_fields, taxonomy
from .agol_config import AgolConfig, cache_group_id
from .utils import utc_now_iso


# ----------------------------------------------------------------------------
# Exception types
# ----------------------------------------------------------------------------

class AgolError(Exception):
    """Base exception for AGOL-integration failures."""


class AgolAuthError(AgolError):
    """Authentication / profile-load failure.

    Raised when ``get_gis()`` can't establish a connection — usually
    because the steward hasn't run ``y2y agol-sync login`` yet, or
    the saved profile has expired tokens.
    """


class AgolToolingError(AgolError):
    """A required local tool isn't available.

    Reserved for future use. Rev 3 (2026-05-27) retired the arcpy
    auto-build path that previously raised this — the new manual-
    VTPK + ingest workflow runs without arcpy. Kept in the
    exception hierarchy in case a future capability (e.g., direct
    AGOL REST-call helpers requiring extra deps) needs a similar
    "local environment isn't ready" signal.
    """


class AgolGroupNotFoundError(AgolError):
    """The configured Conservation Atlas group doesn't exist in the org."""


# ----------------------------------------------------------------------------
# Result types
# ----------------------------------------------------------------------------

class SyncResult(NamedTuple):
    """Outcome of a single push / pull / adopt operation."""

    dataset_id: str
    action: str               # 'push' / 'pull' / 'adopt' / 'unpublish' /
                              # 'keep_deprecated'
    sync_status_before: str
    sync_status_after: str
    agol_item_id: str | None
    note: str
    error: str | None = None


class StatusReport(NamedTuple):
    """Result of ``y2y agol-sync status``."""

    total_active: int
    by_status: dict[str, int]
    pull_candidates: list[PullCandidate]   # populated in --deep mode only


class PullCandidate(NamedTuple):
    """A row whose AGOL ``modified`` timestamp is newer than ``last_synced_at``."""

    dataset_id: str
    agol_item_id: str
    title: str
    last_synced_at: str | None
    agol_modified_at: str


# ----------------------------------------------------------------------------
# Pure mapping helpers
# ----------------------------------------------------------------------------

def compute_target_folder(category: str) -> str:
    """Catalogue category → AGOL folder name.

    Returns the underscored category folder name (e.g. ``"Species"``,
    ``"Water"``, ``"Boundaries_Tenure_Governance"``) — matching the
    on-disk folder names under ``library/spatial/``.

    AGOL folders are a **flat namespace** — no nesting, no slashes in
    folder names. An earlier version of this function returned
    ``"Y2Y_Library/<category>"`` to imply a namespace, but AGOL
    treats the slash as a literal character: ``content.add()`` accepts
    it but stores the item under just the trailing segment, while
    ``Item.move()`` rejects the slash-named target so feature layers
    silently end up stranded in My Content root. Stripping the prefix
    makes both calls consistent.

    Raises ``AgolError`` if the category isn't in the typology.
    """
    if category not in taxonomy.CATEGORY_FOLDERS:
        raise AgolError(
            f"category {category!r} is not one of the {len(taxonomy.CATEGORIES)} "
            f"canonical typology categories — cannot map to an AGOL folder."
        )
    return taxonomy.CATEGORY_FOLDERS[category]


def compute_agol_category(category: str) -> str:
    """Catalogue category → AGOL item category.

    Identity by design: the AGOL "Content Categories" facet should
    carry the full display name verbatim (e.g.
    ``"Boundaries, Tenure & Governance"``), never the
    underscored folder form. See DESIGN.md §15.

    Raises ``AgolError`` if the category isn't in the typology.
    """
    if category not in taxonomy.CATEGORIES:
        raise AgolError(
            f"category {category!r} is not one of the {len(taxonomy.CATEGORIES)} "
            f"canonical typology categories — cannot map to an AGOL category."
        )
    return category


def compute_service_name(row: dict[str, Any]) -> str:
    """Catalogue row → AGOL-safe service name.

    AGOL service names allow only ``[A-Za-z0-9_]`` — no spaces, no
    punctuation. This function sanitises the steward-authored
    ``title`` into a name AGOL will accept while keeping it
    human-readable:

    * Spaces → underscores.
    * Anything outside ``[A-Za-z0-9_]`` is dropped.
    * Consecutive underscores collapse to one.
    * Leading/trailing underscores are stripped.
    * Empty result (e.g., title was all special chars) falls back to
      ``dataset_id``, which is ULID-shaped and AGOL-safe by
      construction.

    Examples:

        ``"Y2Y Land Cover (2020)"``  →  ``"Y2Y_Land_Cover_2020"``
        ``"Biomass Carbon Density 2022 (t/ha)"``  →  ``"Biomass_Carbon_Density_2022_t_ha"``
        ``"GB Habitat — Female Fall"``  →  ``"GB_Habitat_Female_Fall"``

    Notes:

    * The service name is what appears in the published service's
      URL (e.g. ``https://services.../rest/services/<name>/ImageServer``).
      The human-readable title is preserved separately via
      ``item.update(item_properties={'title': ...})`` after publish.
    * AGOL requires uniqueness per user/org. Two datasets whose
      titles collapse to the same sanitised form would conflict —
      ``publish_hosted_imagery_layer`` raises a clear "service by
      that name already exists" error in that case.
    """
    import re
    title = (row.get("title") or "").strip()
    # Replace any non-alphanumeric character (incl. spaces, parens,
    # slashes, em-dashes, accented letters, etc.) with an underscore.
    # This keeps readable separators where punctuation existed
    # ("t/ha" → "t_ha") rather than dropping the chars and gluing
    # neighbouring tokens together ("t/ha" → "tha").
    candidate = re.sub(r"[^A-Za-z0-9]", "_", title)
    # Collapse runs of underscores.
    candidate = re.sub(r"_+", "_", candidate)
    # Strip leading/trailing underscores.
    candidate = candidate.strip("_")
    return candidate or (row.get("dataset_id") or "")


def compute_item_properties(row: dict[str, Any]) -> dict[str, Any]:
    """Catalogue row → AGOL ``Item`` property dict.

    Maps the steward-authored extrinsic-metadata fields to the AGOL
    item property names. The mapping (DESIGN.md §7 → AGOL API):

    ===========================  ================
    Catalogue field              AGOL property
    ===========================  ================
    ``title``                    ``title``
    ``summary``                  ``snippet``
    ``description`` (marks)      ``description`` (HTML)
    ``tags`` (``;``-delimited)   ``tags`` (list; ``NA`` → empty)
    ``acknowledgements``         ``accessInformation``
    ``terms_of_use``             ``licenseInfo``
    ``category`` (+subcategory)  ``categories`` (1 absolute path)
    ===========================  ================

    ``authoritative`` is not an item property; push() applies it
    separately as the content status (:func:`_apply_content_status`).

    The ``categories`` value is always a single-element list holding
    an absolute ``/Categories/<Parent>[/<Sub>]`` path — see the
    single-category invariant note at the categories block below.

    Also stamps a stable ``typeKeywords`` list that lets future
    queries find Y2Y items (``Y2Y``, ``Y2Y:dataset_id:<id>``,
    ``Y2Y:category:<category>``).
    """
    # The catalogue's "no tags" marker (NA) becomes an empty list; it
    # is never published as a tag.
    tags = steward_fields.tags_for_agol(row.get("tags"))
    category = row.get("category")

    type_keywords = ["Y2Y"]
    if row.get("dataset_id"):
        type_keywords.append(f"Y2Y:dataset_id:{row['dataset_id']}")
    if category:
        type_keywords.append(f"Y2Y:category:{category}")

    properties: dict[str, Any] = {
        "title": row.get("title"),
        "snippet": row.get("summary"),
        # The catalogue holds the description as plain text with simple
        # formatting marks; AGOL shows HTML (pipeline/rich_text.py).
        "description": (
            rich_text.marks_to_html(row.get("description"))
            if row.get("description") else row.get("description")
        ),
        "tags": tags,
        "accessInformation": row.get("acknowledgements"),
        "licenseInfo": row.get("terms_of_use"),
        "typeKeywords": type_keywords,
    }

    # AGOL categories: a single absolute hierarchical path per item.
    #
    # Y2Y invariant: an item is assigned to exactly ONE top-level
    # category. When the catalogue row has a subcategory (Species
    # only at present), the assignment is the path 'Parent/Sub'
    # (e.g. 'Species/Caribou'), not two flat entries. Sending two
    # bare names would put the item in two top-level categories on
    # AGOL — explicitly disallowed.
    #
    # Format: the FULL absolute path prefixed with '/Categories/'
    # is required. This is verified live (2026-05-28) against the
    # production org + confirmed by Esri's `assign_to_items` docs
    # ("each with full hierarchical path prefixed with /"):
    #
    #   * AGOL stores categories VERBATIM — no server-side
    #     normalisation. Whatever string we send is what's stored.
    #   * Bare top-level ("Climate Change") resolves and
    #     displays correctly (legacy items were pushed this way).
    #   * BUT a relative nested path ("Species/Other") does NOT
    #     resolve — the item page shows only the leaf ("Other"),
    #     detached from the parent. Only the absolute form
    #     ("/Categories/Species/Other") renders the proper
    #     Species ▸ Other breadcrumb.
    #
    # So we emit absolute paths for everything (top-level included)
    # for one consistent, documented form. _normalise_category()
    # strips the '/Categories/' prefix on both sides for diff
    # comparison, so this does NOT churn against legacy bare-stored
    # items — push/pull stays round-trip-stable.
    if category:
        parts = [compute_agol_category(category)]
        sub = row.get("subcategory")
        if sub:
            parts.append(sub)
        properties["categories"] = ["/Categories/" + "/".join(parts)]

    return properties


# ----------------------------------------------------------------------------
# GIS connection
# ----------------------------------------------------------------------------

def get_gis(config: AgolConfig):
    """Open an authenticated GIS connection from the saved profile.

    Returns an ``arcgis.gis.GIS`` instance. Raises ``AgolAuthError``
    if the profile is missing or the auth handshake fails.

    Returns ``Any`` typed only because ``arcgis`` is a runtime-only
    import in this module — keeps Y2Y's static-analysis surface
    minimal even on installs that don't need AGOL.
    """
    try:
        from arcgis.gis import GIS
    except ImportError as exc:
        raise AgolAuthError(
            "The arcgis Python SDK is not installed. "
            "Add `arcgis>=2.3` to your environment "
            "(`pip install arcgis`) and retry."
        ) from exc

    try:
        gis = GIS(profile=config.profile_name)
    except Exception as exc:
        raise AgolAuthError(
            f"Could not open AGOL connection via profile "
            f"{config.profile_name!r}. Have you run `y2y agol-sync login` "
            f"yet? Underlying error: {exc}"
        ) from exc

    # The arcgis SDK is permissive: a nonexistent profile silently
    # falls through to an anonymous (unauthenticated) connection
    # instead of raising. Verify we actually got a named-user session
    # by checking `users.me` — anonymous returns None.
    me = getattr(getattr(gis, "users", None), "me", None)
    if me is None:
        raise AgolAuthError(
            f"AGOL profile {config.profile_name!r} did not authenticate "
            f"(connection fell through to anonymous). Run "
            f"`y2y agol-sync login` to (re-)create the profile."
        )
    return gis


def login_interactive(config: AgolConfig):
    """Perform the one-time OAuth-profile bootstrap.

    Walks the steward through the ArcGIS Online OAuth handshake in
    their default browser and caches the resulting credentials at
    ``~/.arcgis/profile_<profile_name>``. Subsequent ``get_gis()``
    calls then authenticate silently.

    Requires the ``client_id`` to be set on the config (typically via
    the ``Y2Y_AGOL_CLIENT_ID`` env var). Raises ``AgolAuthError`` on
    missing client_id or failed handshake.
    """
    if not config.client_id:
        raise AgolAuthError(
            "Cannot run interactive login without an OAuth client_id. "
            "Set Y2Y_AGOL_CLIENT_ID in your environment (it's the public "
            "client identifier from your Y2Y AGOL OAuth app registration), "
            "or add `client_id: ...` to ~/.y2y/agol_config.yaml."
        )

    try:
        from arcgis.gis import GIS
    except ImportError as exc:
        raise AgolAuthError(
            "The arcgis Python SDK is not installed."
        ) from exc

    try:
        # `set_profile_name` writes the credentials cache after a
        # successful OAuth dance. The steward sees a browser tab
        # open for the consent flow.
        return GIS(
            url=config.portal_url,
            client_id=config.client_id,
            profile=config.profile_name,
            set_profile_name=True,
        )
    except Exception as exc:
        raise AgolAuthError(
            f"OAuth login failed: {exc}"
        ) from exc


# ----------------------------------------------------------------------------
# Conservation Atlas group resolution + org category bootstrap
# ----------------------------------------------------------------------------

def resolve_group_id(gis, config: AgolConfig) -> str:
    """Return the Conservation Atlas group ID; cache on first lookup.

    Looks up the configured group by exact name. If the steward
    belongs to multiple orgs / multiple groups share the name, the
    first match wins (logged so the steward can disambiguate via
    config if needed).

    Cached in ``~/.y2y/agol_group_cache.json`` so subsequent runs
    skip the network call.
    """
    if config.conservation_atlas_group_id:
        return config.conservation_atlas_group_id

    name = config.conservation_atlas_group_name
    matches = gis.groups.search(query=f'title:"{name}"')
    if not matches:
        raise AgolGroupNotFoundError(
            f"AGOL group {name!r} not found in this org. "
            f"Create it on the AGOL web UI first, or override "
            f"`conservation_atlas_group_name` in ~/.y2y/agol_config.yaml."
        )

    # Prefer an exact title match; otherwise take the first result
    # and surface ambiguity in the cached note.
    exact = [g for g in matches if getattr(g, "title", None) == name]
    chosen = exact[0] if exact else matches[0]
    group_id = chosen.id

    cache_group_id(name, group_id)
    return group_id


class CategorySchemaDiff(NamedTuple):
    """Report from :func:`ensure_org_categories`."""

    will_add: list[str]
    will_orphan: list[str]
    unchanged: list[str]
    applied: bool


def build_canonical_schema() -> list[dict[str, Any]]:
    """Construct the canonical AGOL category schema from the catalogue typology.

    Single source of truth: ``pipeline.taxonomy.CATEGORIES`` (ordered)
    + ``SUBCATEGORIES`` (Species → 7 subs). Top-level categories in
    typology document order. Species gets its 7 subcategories nested
    using the catalogue's display-name casing (``Multi-Species``,
    not ``Multi-species``).

    Returns the AGOL-expected ``[{"title": "Categories", "categories":
    [...]}]`` shape.
    """
    children: list[dict[str, Any]] = []
    for cat in taxonomy.CATEGORIES:
        subs = taxonomy.SUBCATEGORIES.get(cat, ())
        children.append({
            "title": cat,
            "categories": [{"title": s, "categories": []} for s in subs],
        })
    return [{"title": "Categories", "categories": children}]


def ensure_org_categories(
    gis,
    config: AgolConfig,
    *,
    apply: bool = True,
) -> CategorySchemaDiff:
    """Bring the AGOL org's category schema into line with the catalogue typology.

    Reads the current AGOL Content Category schema, computes the diff
    against ``build_canonical_schema()``, and (if ``apply=True``)
    writes the canonical schema, replacing whatever was there.

    **This is a destructive write.** Any category in the org's schema
    that isn't in the catalogue typology is orphaned — items tagged
    with those categories lose their tags. The 2026 typology revision
    (see DESIGN.md §7 + migration 006) made this kind of rewrite
    inevitable; the steward consented in the AGOL-integration plan
    (.claude/plans/parallel-toasting-storm.md) to bringing AGOL into
    alignment.

    With ``apply=False``, returns the diff without writing — useful
    for a dry-run preview.

    Requires org-admin privileges on AGOL. Raises ``AgolError`` if
    the calling user can't write the schema.
    """
    try:
        schema_manager = gis.content.categories
    except AttributeError as exc:
        raise AgolError(
            "This installation of `arcgis` doesn't expose "
            "`gis.content.categories`. Upgrade arcgis to >=2.3."
        ) from exc

    try:
        existing_schema = schema_manager.schema or []
    except Exception as exc:
        raise AgolError(
            f"Failed to fetch existing AGOL category schema: {exc}"
        ) from exc

    canonical_schema = build_canonical_schema()

    existing_top = _top_level_titles(existing_schema)
    canonical_top = _top_level_titles(canonical_schema)

    will_add = sorted(canonical_top - existing_top)
    will_orphan = sorted(existing_top - canonical_top)
    unchanged = sorted(canonical_top & existing_top)

    if not apply:
        return CategorySchemaDiff(
            will_add=will_add,
            will_orphan=will_orphan,
            unchanged=unchanged,
            applied=False,
        )

    # No-op if everything matches at both the top level and the full
    # nested tree (catches the case where someone re-runs after a
    # successful apply).
    if (
        not will_add
        and not will_orphan
        and _walk_category_names(existing_schema)
        == _walk_category_names(canonical_schema)
    ):
        return CategorySchemaDiff(
            will_add=[],
            will_orphan=[],
            unchanged=sorted(canonical_top),
            applied=False,
        )

    try:
        schema_manager.schema = canonical_schema
    except Exception as exc:
        raise AgolError(
            f"Failed to write AGOL category schema (org-admin "
            f"privileges required): {exc}"
        ) from exc

    return CategorySchemaDiff(
        will_add=will_add,
        will_orphan=will_orphan,
        unchanged=unchanged,
        applied=True,
    )


def _walk_category_names(schema: Any) -> set[str]:
    """Flatten the AGOL category schema into a set of every title string.

    The AGOL Content-Category schema is a tree: a top-level list of
    nodes (typically one root node with title 'Categories'), each
    node a dict ``{"title": str, "categories": [...nested nodes...]}``.
    This helper recurses through any depth and collects every
    ``title``.

    Accepts dicts (single node) or lists (collection of nodes) at any
    level — older SDK versions return either shape depending on org
    config, so we're defensive about both.
    """
    names: set[str] = set()

    if isinstance(schema, list):
        for node in schema:
            names.update(_walk_category_names(node))
        return names

    if isinstance(schema, dict):
        title = schema.get("title")
        if title:
            names.add(title)
        children = schema.get("categories")
        if children:
            names.update(_walk_category_names(children))
        return names

    return names


def _top_level_titles(schema: Any) -> set[str]:
    """Titles of the immediate children of the schema's root.

    The 'root' is the wrapper node titled 'Categories' (singular) —
    every direct child of that root is a top-level category in the
    org's facet tree. If the schema has no such wrapper, the
    schema-itself's list members are treated as top-level.
    """
    if isinstance(schema, list):
        # Common shape: [{"title": "Categories", "categories": [...]}]
        # Skip the wrapper and report the inner categories' titles.
        # If multiple roots exist (unusual), union them.
        out: set[str] = set()
        for node in schema:
            if isinstance(node, dict):
                children = node.get("categories", []) or []
                for c in children:
                    if isinstance(c, dict) and c.get("title"):
                        out.add(c["title"])
        return out
    if isinstance(schema, dict):
        children = schema.get("categories", []) or []
        return {c["title"] for c in children if isinstance(c, dict) and c.get("title")}
    return set()


def _merge_category_schema(
    existing: Any,
    desired_titles: list[str],
) -> Any:
    """Append missing desired-title categories to the schema's top level.

    Preserves any pre-existing nodes (and their children) untouched.
    Returns a new structure matching the input shape; doesn't mutate
    the input.

    For the common ``[{"title": "Categories", "categories": [...]}]``
    shape, the new categories are appended inside that root node so
    they appear as siblings of the existing top-level categories.
    """
    if isinstance(existing, list) and existing and isinstance(existing[0], dict):
        # Wrapped-root form. Copy the root, append new categories
        # under its 'categories' key.
        root = dict(existing[0])
        root["categories"] = list(root.get("categories", []) or [])
        existing_titles = {
            c["title"] for c in root["categories"]
            if isinstance(c, dict) and c.get("title")
        }
        for title in desired_titles:
            if title not in existing_titles:
                root["categories"].append({"title": title, "categories": []})
        # Preserve any additional roots untouched (rare).
        return [root] + list(existing[1:])

    # Plain-dict form (older SDK) — preserve for back-compat.
    out = {
        "categories": list(
            (existing or {}).get("categories", []) or []
        ),
    }
    existing_top_titles = {
        c.get("title") for c in out["categories"] if isinstance(c, dict)
    }
    for title in desired_titles:
        if title not in existing_top_titles:
            out["categories"].append({"title": title, "categories": []})
    return out


# ----------------------------------------------------------------------------
# push() — the catalogue → AGOL write path (Phase B)
# ----------------------------------------------------------------------------

# Sync statuses that allow a push attempt. 'pending_pull' and
# 'conflict' must be resolved first (Phase D — they indicate AGOL-side
# drift that the steward needs to triage). 'clean' rows are
# re-pushable: the push is idempotent (metadata + sharing + source
# reconcile all converge to the same end state) and the steward may
# want to force a re-sync for verification or after a manual AGOL-UI
# edit they want overwritten.
_PUSHABLE_STATUSES: frozenset[str] = frozenset({
    "unpublished", "pending_push", "error", "clean",
})

# Allowed (publish-target, source-format) pairs. Anything else surfaces
# as a clean validation error before any AGOL contact.
_VALID_TARGET_FORMAT: dict[str, set[str]] = {
    "feature-layer":      {"geopackage"},
    "vector-tile-layer":  {"geopackage"},
    "imagery-layer":      {"geotiff"},
}

# An external reference layer (pipeline/external.py) is a Y2Y-owned
# item that points at another organisation's service. It has no
# library file, so it is not in the table above and takes its own
# short path through push().
_EXTERNAL_TARGET = "external-layer"


def push(
    db_path: Path,
    dataset_id: str,
    gis,
    config: AgolConfig,
    *,
    library_root: Path,
    actor: str,
    target_override: str | None = None,
    dry_run: bool = False,
    cache_dir: Path | None = None,
    overwrite_agol_edits: bool = False,
) -> SyncResult:
    """Push a single catalogue row to AGOL.

    Resolves the publish target (CLI ``target_override`` wins, else
    ``row['agol_format']``), branches by target type, generates a
    thumbnail, sets sharing (org + Conservation Atlas group unless
    overridden), and updates the catalogue + changelog on success.

    Args:
        db_path: Path to inventory.db.
        dataset_id: The row's ``dataset_id`` (ULID).
        gis: A live ``arcgis.gis.GIS`` connection.
        config: Loaded AgolConfig (provides folder prefix, group
            name, etc.).
        library_root: Typed library root (``library/spatial``).
        actor: Recorded in the changelog as the sync's actor.
        target_override: If set, overrides the row's ``agol_format``
            for this single push. Recorded in the changelog so the
            ad-hoc choice is auditable.
        dry_run: If True, computes the planned payload + returns a
            SyncResult marked ``action='push (dry-run)'`` without
            touching AGOL or the catalogue.
        cache_dir: Override the thumbnail/VTPK cache root
            (``.y2y`` under the project root by default).
        overwrite_agol_edits: By default a push stops when the AGOL
            item was changed after the last sync, so an edit made on
            AGOL is never overwritten unseen: the row is flagged
            ``pending_pull`` and nothing is sent. ``pull --reject``
            passes True to overwrite on purpose.

    Returns:
        ``SyncResult`` describing the outcome and the new
        ``sync_status``.

    Raises:
        AgolError / AgolToolingError / AgolGroupNotFoundError:
            for unrecoverable failures. The caller (CLI or batch
            wrapper) decides how to surface these to the steward.
    """
    from . import inventory_manager
    from .utils import utc_now_iso

    cache_dir = cache_dir or (Path.home() / ".y2y")

    # ----- read + validate the row -------------------------------------
    row = inventory_manager.get_dataset(db_path, dataset_id)
    if row is None:
        raise AgolError(f"dataset_id {dataset_id!r} not in catalogue")

    if row.get("status") != "active":
        raise AgolError(
            f"refusing to push {dataset_id!r}: status is "
            f"{row.get('status')!r}, not 'active'"
        )

    sync_status_before = row.get("sync_status") or "unpublished"
    if sync_status_before not in _PUSHABLE_STATUSES:
        raise AgolError(
            f"refusing to push {dataset_id!r}: sync_status is "
            f"{sync_status_before!r}; resolve via pull or unpublish first."
        )

    # ----- guard: never overwrite an unseen edit made on AGOL ----------
    if not dry_run and not overwrite_agol_edits:
        stopped = _stop_push_for_agol_edit(
            db_path, row, gis, actor=actor,
            sync_status_before=sync_status_before,
        )
        if stopped is not None:
            return stopped

    target = target_override or row.get("agol_format")
    # A dataset is an external layer or it is not; --target cannot turn
    # one into the other.
    is_external = row.get("agol_format") == _EXTERNAL_TARGET
    if is_external != (target == _EXTERNAL_TARGET):
        raise AgolError(
            f"{dataset_id!r} is {'an' if is_external else 'not an'} external "
            f"layer; its publish target cannot be overridden to {target!r}."
        )
    if is_external:
        if not row.get("source_url"):
            raise AgolError(
                f"external layer {dataset_id!r} has no source_url"
            )
    else:
        if target not in _VALID_TARGET_FORMAT:
            raise AgolError(
                f"unknown agol_format {target!r} on {dataset_id!r}. "
                f"Expected one of: {sorted(_VALID_TARGET_FORMAT)}"
            )
        source_format = row.get("library_format")
        allowed_formats = _VALID_TARGET_FORMAT[target]
        if source_format not in allowed_formats:
            raise AgolError(
                f"agol_format {target!r} is not valid for format "
                f"{source_format!r} (allowed: {sorted(allowed_formats)})."
            )

    # ----- compute the AGOL-side payload -------------------------------
    properties = compute_item_properties(row)
    folder = compute_target_folder(row["category"])
    source_folder = compute_sources_folder()
    sharing_payload = _resolve_sharing(config, gis)

    # Pre-create the AGOL folder(s) we'll need so item.move()
    # succeeds. AGOL's Item.move() requires the target folder to
    # already exist (gis.content.add() auto-creates, but move()
    # doesn't). The _ensure_folder helper is idempotent
    # (exist_ok=True) and returns the live Folder instance — we
    # hand that instance (rather than the bare name) to _safe_move
    # so the SDK doesn't have to look the folder up by name (a path
    # that fails silently if AGOL hasn't yet indexed the
    # just-created folder).
    #
    # Imagery layers publish via arcgis.raster.publish_hosted_imagery_layer
    # in the no-source model (steward-confirmed 2026-05-22): no
    # separate source TIFF item ever exists, so we skip pre-creating
    # the _sources folder for imagery rows. Vectors + VTL still need
    # both folders.
    folder_obj: Any = folder
    source_folder_obj: Any = source_folder
    if not dry_run:
        folder_obj = _ensure_folder(gis, folder) or folder
        if target not in ("imagery-layer", _EXTERNAL_TARGET):
            source_folder_obj = _ensure_folder(gis, source_folder) or source_folder

    # ----- dry-run short-circuit ---------------------------------------
    if dry_run:
        note = _format_push_plan(
            target=target,
            folder=folder,
            properties=properties,
            sharing_payload=sharing_payload,
            row=row,
            target_override_used=bool(target_override),
        )
        return SyncResult(
            dataset_id=dataset_id,
            action="push (dry-run)",
            sync_status_before=sync_status_before,
            sync_status_after=sync_status_before,
            agol_item_id=row.get("agol_item_id"),
            note=note,
        )

    # ----- pre-flight: thumbnail (per target) --------------------------
    from . import agol_thumbnails

    try:
        # No library file to draw an external layer from; its item keeps
        # whatever thumbnail it has on AGOL.
        thumb_path = None if is_external else (
            agol_thumbnails.generate_thumbnail(row, library_root, cache_dir)
        )
    except agol_thumbnails.ThumbnailError as exc:
        # Continue without a thumbnail rather than failing the push;
        # AGOL handles missing thumbnails fine. Note this in the
        # changelog so the steward can investigate later.
        thumb_path = None
        _record_warning(properties, f"thumbnail generation failed: {exc}")

    # ----- target-switch detection --------------------------------------
    # If the catalogue's agol_item_id points to an AGOL item whose
    # type doesn't match the catalogue's current agol_format, the
    # steward has changed their mind about how this dataset should
    # be published (e.g., FL → VTL). Unpublish the old AGOL items
    # before proceeding with the create path for the new target.
    #
    # AGOL-missing-out-of-band is also handled here: if the item is
    # gone, we clear the catalogue link silently and create fresh.
    existing_item_id_before = row.get("agol_item_id")
    if existing_item_id_before and is_external:
        # An external layer never changes target, so only the
        # deleted-out-of-band case applies: clear the link and create
        # the item again.
        if gis.content.get(existing_item_id_before) is None:
            _record_warning(properties, (
                f"agol_item_id {existing_item_id_before!r} no longer exists "
                f"on AGOL (deleted out-of-band). Creating the item again."
            ))
            row = dict(row)
            row["agol_item_id"] = None
    elif existing_item_id_before:
        switch_result = _handle_target_switch(
            gis=gis,
            dataset_id=dataset_id,
            existing_item_id=existing_item_id_before,
            target=target,
            actor=actor,
            properties=properties,
        )
        if switch_result is not None:
            # A target switch (or missing-out-of-band) was handled.
            # Mutate the row dict's agol_item_id so the per-target
            # helper below takes the create path with no prior ID.
            row = dict(row)
            row["agol_item_id"] = None

    # ----- per-target publish path -------------------------------------
    source_path = (
        None if is_external else library_root / row["file_path"]
    )
    if source_path is not None and not source_path.exists():
        raise AgolError(
            f"source file missing for {dataset_id!r}: {source_path}"
        )

    if is_external:
        from . import external
        try:
            item = external.publish(
                gis=gis, row=row,
                item_properties=_strip_internal(properties),
                folder=folder, folder_obj=folder_obj,
                existing_item_id=row.get("agol_item_id"),
            )
        except external.ExternalError as exc:
            raise AgolError(
                f"could not publish external layer {dataset_id!r}: {exc}"
            ) from exc
    elif target == "feature-layer":
        item = _publish_feature_layer(
            gis=gis, source_path=source_path,
            properties=properties,
            folder=folder, source_folder=source_folder,
            folder_obj=folder_obj, source_folder_obj=source_folder_obj,
            dataset_id=dataset_id,
            existing_item_id=row.get("agol_item_id"),
            checksum_changed=_checksum_changed(row),
        )
    elif target == "vector-tile-layer":
        # Rev 3: VTPK is a manually-built artifact at the canonical
        # library/vtpk/ location. Push requires it to be present
        # (ingested via `y2y ingest scan`). If absent, error with
        # actionable guidance; the catalogue row stays unchanged
        # and the steward can retry after ingesting the VTPK.
        from . import agol_vtpk as _agol_vtpk
        vtpk_path = _agol_vtpk.resolve_vtpk_path(row, library_root)
        if not vtpk_path.exists():
            raise AgolError(
                f"No VTPK ingested for {dataset_id!r} (expected at "
                f"{vtpk_path.relative_to(library_root.parent)}). "
                f"Build the VTPK in ArcGIS Pro from {source_path}, "
                f"drop the resulting `.vtpk` in queue/incoming/, "
                f"then run `y2y ingest`. After that, re-run "
                f"this push."
            )
        item = _publish_vector_tile_layer(
            gis=gis, vtpk_path=vtpk_path,
            properties=properties,
            folder=folder, source_folder=source_folder,
            folder_obj=folder_obj, source_folder_obj=source_folder_obj,
            existing_item_id=row.get("agol_item_id"),
            dataset_id=dataset_id,
        )
    elif target == "imagery-layer":
        item = _publish_imagery_layer(
            gis=gis, source_path=source_path,
            properties=properties,
            folder=folder, source_folder=source_folder,
            folder_obj=folder_obj, source_folder_obj=source_folder_obj,
            dataset_id=dataset_id,
            service_name=compute_service_name(row),
            existing_item_id=row.get("agol_item_id"),
            checksum_changed=_checksum_changed(row),
        )
    else:
        # Should be unreachable given the validation above.
        raise AgolError(f"internal: unhandled target {target!r}")

    # ---- 5a. Default symbology, first publish only -------------------
    # A newly published layer gets the standard default style (see
    # agol_symbology). Later pushes never read or rewrite the style,
    # so anything customised by hand on AGOL sticks. Never raises.
    # An external layer keeps the provider's own style.
    if not row.get("agol_item_id") and not is_external:
        from . import agol_symbology
        agol_symbology.apply_default_style(
            item=item, row=row, target=target,
            source_path=source_path,
            vtpk_path=vtpk_path if target == "vector-tile-layer" else None,
            warn=lambda message: _record_warning(properties, message),
        )

    # ----- thumbnail attach (post-publish) -----------------------------
    if thumb_path is not None:
        try:
            item.update(thumbnail=str(thumb_path))
        except Exception as exc:  # pragma: no cover — best-effort
            # Don't fail the whole push if the thumbnail upload alone
            # bombs. Note in the changelog.
            _record_warning(
                properties,
                f"thumbnail upload failed post-publish: {exc}",
            )

    # ----- sharing -----------------------------------------------------
    for sharing_warning in _apply_sharing(item, sharing_payload):
        _record_warning(properties, sharing_warning)

    # ----- authoritative badge (best-effort) ---------------------------
    _apply_content_status(item, row, properties)

    # ----- catalogue update --------------------------------------------
    now = utc_now_iso()
    updates: dict[str, Any] = {
        "agol_item_id": item.id,
        "last_synced_at": now,
        "sync_status": "clean",
        # Only a deprecated dataset waits for a removal review; a row
        # being pushed is active again.
        "agol_removal_review_date": None,
    }
    if not row.get("agol_published_at"):
        updates["agol_published_at"] = now

    # Collect every [agol] warning recorded during this push so the
    # steward sees them all in one place rather than the last-write-
    # wins behaviour of the prior scalar-key model.
    annotation_parts: list[str] = [
        f"[agol] {w}" for w in properties.pop("_warnings", [])
    ]
    if annotation_parts:
        prior = row.get("internal_notes") or ""
        annotation = "\n".join(annotation_parts)
        updates["internal_notes"] = (
            f"{prior}\n{annotation}".strip() if prior else annotation
        )

    inventory_manager.update_dataset(db_path, dataset_id, updates)

    # ----- changelog ---------------------------------------------------
    note_parts = [
        f"pushed to AGOL as {target}",
        f"item_id={item.id}",
        f"folder={folder}",
    ]
    if target_override:
        note_parts.append(f"target overridden via CLI flag")
    if annotation_parts:
        note_parts.extend(annotation_parts)
    note = " | ".join(note_parts)

    inventory_manager.append_changelog(
        db_path,
        timestamp=now,
        action="metadata",
        dataset_id=dataset_id,
        actor=actor,
        path=row.get("file_path"),
        detail=note,
        field_changed="sync_status",
        old_value=sync_status_before,
        new_value="clean",
    )

    return SyncResult(
        dataset_id=dataset_id,
        action="push",
        sync_status_before=sync_status_before,
        sync_status_after="clean",
        agol_item_id=item.id,
        note=note,
    )


# --- per-target publish helpers ----------------------------------------
#
# AGOL's hosted-services model is two-item: each published service has
# a paired source item (the GPKG / GeoTIFF / VTPK file that was
# originally uploaded) and the service item (the Feature Service /
# Imagery Service / Vector Tile Service that users actually consume in
# maps).
#
# The catalogue's ``agol_item_id`` always points at the SERVICE item
# (the user-facing one). To do a data refresh, the integration finds
# the corresponding source via ``service_item.related_items('Service2Data',
# 'forward')`` and updates the data through the source. For
# feature-layer rows the modern arcgis SDK exposes a more direct path:
# ``FeatureLayerCollection.fromitem(service).manager.overwrite(...)``
# which replaces the service's underlying data without going through
# the source item.
#
# Why not just call ``service.publish(file_type=..., overwrite=True)``?
# Because that's the wrong shape for a service item — AGOL interprets
# it as "create a new service derived from this service", which
# produces a duplicate item with default sharing and no categories
# (the failure mode that test #1 surfaced before this fix landed).


# Source items (GPKGs / COGs / VTPKs that feed published services) are
# pipeline plumbing — not user-facing. They go to a dedicated folder
# (`<prefix>/_sources/`) so the category-mirroring folder tree stays
# clean, get the minimum metadata needed for steward findability +
# audit, and inherit AGOL's default private sharing (the integration
# never calls _apply_sharing on a source item). Steward-confirmed
# design 2026-05-22.
_SOURCES_FOLDER_NAME = "_sources"

# The hosted feature layer capability behind the AGOL setting "Allow
# others to export to different formats".
_EXPORT_CAPABILITY = "Extract"

_SOURCE_DESCRIPTION = (
    "Source data for the hosted service. Managed by Y2Y pipeline; "
    "do not edit directly. The user-facing item is the hosted "
    "service derived from this source."
)


def compute_sources_folder() -> str:
    """Return the AGOL folder for source items: ``_sources``.

    All source items (GPKG / COG / VTPK) land in this single flat
    folder regardless of catalogue category, keeping the
    category-mirroring folders (``Species/``, ``Water/``, …) clean of
    plumbing items.

    Returns the bare folder name because AGOL folders are a flat
    namespace — see :func:`compute_target_folder` for context.
    """
    return _SOURCES_FOLDER_NAME


def _ensure_folder(gis, folder_name: str) -> Any | None:
    """Idempotently ensure ``folder_name`` exists; return its Folder instance.

    AGOL's ``Item.move(folder=...)`` requires the target folder to
    already exist — unlike ``gis.content.add(folder=...)`` which
    auto-creates. We touch the folder explicitly before any move()
    call so the move succeeds even on a fresh org / first-ever push
    into a category.

    Returning the live ``Folder`` instance matters because
    ``Item.move()`` is more reliable when given the instance directly
    rather than the folder name. When given a string, the SDK does
    ``gis.content.folders.get(folder=name)._fid`` internally — if
    ``get()`` returns ``None`` (folder name with special characters,
    AGOL hasn't indexed a just-created folder yet, etc.), that
    crashes with AttributeError. Passing the Folder instance skips
    the lookup entirely.

    Idempotency: ``exist_ok=True`` makes ``Folders.create()`` return
    the existing Folder rather than raising ``FolderException``. SDK
    2.3+.

    Returns ``None`` if folder creation fails (e.g., legacy SDK
    without the folders manager). Callers fall back to passing the
    folder name string to ``Item.move()``, which will surface its
    own error via the success-flag check in ``_safe_move``.
    """
    try:
        return gis.content.folders.create(folder=folder_name, exist_ok=True)
    except Exception:
        return None


def _record_warning(properties: dict[str, Any], message: str) -> None:
    """Append a [agol] warning message to be surfaced in changelog + internal_notes.

    Stored as a list under ``properties['_warnings']`` so multiple
    independent warnings from a single push (thumbnail failure +
    move failure + source-reconcile failure, etc.) all reach the
    steward instead of overwriting each other.
    """
    properties.setdefault("_warnings", []).append(message)


def _safe_move(item: Any, folder: Any, properties: dict[str, Any]) -> None:
    """Move ``item`` to ``folder`` and record any failure visibly.

    AGOL's ``Item.move()`` doesn't raise on server-side failure — it
    returns a JSON dict ``{"success": true|false, "itemId": ..., ...}``
    and a ``success: false`` payload looks identical to a success
    from the caller's perspective. The previous implementation only
    caught Python exceptions, so an item that AGOL refused to move
    silently stayed in My Content root with no diagnostic. We now
    check the return value's ``success`` flag explicitly.

    ``folder`` is either a string folder name OR a ``Folder`` instance
    (as returned by ``_ensure_folder``). Prefer the instance —
    ``Item.move()`` resolves a string by calling
    ``gis.content.folders.get(folder=name)._fid`` internally, which
    crashes with AttributeError if AGOL's folder index hasn't caught
    up with a just-created folder.

    Failures are captured via ``_record_warning`` so they propagate
    to ``internal_notes`` and the changelog via push()'s annotation
    collection.
    """
    folder_label = getattr(folder, "name", None) or str(folder)
    try:
        result = item.move(folder=folder)
    except Exception as exc:
        _record_warning(properties, (
            f"AGOL item.move to folder {folder_label!r} failed; item "
            f"may be in My Content root. Move manually from the AGOL "
            f"UI or re-push. Underlying: {exc}"
        ))
        return
    # Defensive: explicit success-flag check. AGOL signals failure
    # via the payload, not via an exception.
    if isinstance(result, dict) and result.get("success") is False:
        _record_warning(properties, (
            f"AGOL item.move to folder {folder_label!r} returned "
            f"success=False; item is still in My Content root. AGOL "
            f"payload: {result!r}. Move manually from the AGOL UI or "
            f"re-push."
        ))
    elif result is None:
        # Item.move() returns None when it can't resolve the folder
        # arg (logs "Folder not found for given owner" to stdout and
        # bails). The item didn't move.
        _record_warning(properties, (
            f"AGOL item.move to folder {folder_label!r} returned "
            f"None — the SDK could not resolve the target folder. "
            f"Item is still in My Content root."
        ))


def _write_item_metadata(item: Any, item_props: dict[str, Any]) -> None:
    """Write the steward-authored metadata onto a published AGOL item.

    Two adjustments to a plain ``item.update``, both read from the item
    as it stands on AGOL:

    * ``typeKeywords``: an update replaces the whole list, so AGOL's own
      keywords (for example ``Tiled Imagery``) are sent back along with
      ours. Only the ``Y2Y`` ones are replaced.
    * ``tags``: an empty value is left out when the item has no tags to
      clear, because sending one can leave a single blank tag behind.
    """
    props = dict(item_props)

    existing_keywords = getattr(item, "typeKeywords", None)
    if "typeKeywords" in props and isinstance(existing_keywords, (list, tuple)):
        ours = list(props["typeKeywords"] or [])
        kept = [
            kw for kw in existing_keywords
            if isinstance(kw, str)
            and kw != "Y2Y" and not kw.startswith("Y2Y:")
            and kw not in ours
        ]
        props["typeKeywords"] = kept + ours

    if "tags" in props and not props["tags"]:
        existing_tags = getattr(item, "tags", None)
        if isinstance(existing_tags, (list, tuple)) and not any(
            str(tag).strip() for tag in existing_tags
        ):
            del props["tags"]

    item.update(item_properties=props)


def _reconcile_source_item(
    source_item: Any,
    dataset_id: str,
    *,
    source_folder: str,
    source_folder_obj: Any = None,
    source_type: str,
    service_properties: dict[str, Any],
    properties: dict[str, Any],
    extra_type_keywords: tuple[str, ...] = (),
) -> None:
    """Enforce the minimal-source policy on an existing source item.

    Called on every push UPDATE path so source items stay in
    compliance regardless of what manual configuration or legacy
    state they were in. Steward-confirmed behaviour 2026-05-22:
    "check them with each push (all scenarios) and move the source
    files to the correct folder and make sure the source file
    metadata matches what it should."

    What this enforces:

    * **Folder**: ``_sources``. If the source sits in a
      category folder or anywhere else, ``_safe_move`` relocates it.
    * **Item properties**: title aligned with the service, description
      stub, typeKeywords set to ``['Y2Y', 'Y2Y:source',
      'Y2Y:dataset_id:<id>']``. Public-facing fields (``categories``,
      ``tags``, ``snippet``, ``accessInformation``, ``licenseInfo``)
      are explicitly cleared — those belong on the service item only.
    * **Sharing**: forced to private (owner-only). Sources are
      pipeline plumbing and shouldn't appear in any gallery search.

    Idempotent on a compliant source (re-runs are AGOL-side no-ops
    plus a couple of redundant API calls). Failures are recorded as
    ``_warnings`` entries but never abort the push — the service-side
    state is more important than perfect source hygiene.
    """
    # Build the minimal-policy properties dict, then explicitly clear
    # any public-facing fields that may exist from manual setup.
    target_props = _compute_source_item_properties(
        service_properties, dataset_id, source_type=source_type,
    )
    target_props.update({
        "categories": [],
        "tags": [],
        "snippet": "",
        "accessInformation": "",
        "licenseInfo": "",
    })
    # Rev 3: callers (e.g. the VTL update path) can attach extra
    # bookkeeping typeKeywords to the minimal-source policy props.
    # The VTL helper uses this to stamp/refresh ``Y2Y:vtpk_sha256:<hex>``
    # so subsequent pushes can detect VTPK changes without
    # re-downloading the package.
    if extra_type_keywords:
        existing = list(target_props.get("typeKeywords") or [])
        # Drop any prior values that share the same key prefix
        # (e.g. an old vtpk_sha256 from a stale push) so the new
        # one replaces them cleanly.
        prefixes = {kw.split(":")[0] + ":" + kw.split(":")[1] + ":"
                    for kw in extra_type_keywords if kw.count(":") >= 2}
        existing = [
            kw for kw in existing
            if not any(kw.startswith(p) for p in prefixes)
        ]
        existing.extend(extra_type_keywords)
        target_props["typeKeywords"] = existing

    # Move first (if needed) so subsequent property updates land on
    # the item at its new location. Prefer the Folder instance (more
    # reliable in the SDK), fall back to the string name.
    _safe_move(
        source_item, source_folder_obj or source_folder, properties,
    )

    # Apply the minimal-policy properties.
    try:
        source_item.update(item_properties=target_props)
    except Exception as exc:
        _record_warning(properties, (
            f"failed to reconcile source item {getattr(source_item, 'id', '?')!r} "
            f"metadata to minimal-source policy: {exc}"
        ))

    # Force private sharing — the source should never be gallery-visible.
    sharing = getattr(source_item, "sharing", None)
    if sharing is not None and hasattr(sharing, "sharing_level"):
        try:
            sharing.sharing_level = "PRIVATE"
        except Exception as exc:
            _record_warning(properties, (
                f"failed to set source item sharing to PRIVATE: {exc}"
            ))


def _compute_source_item_properties(
    service_properties: dict[str, Any],
    dataset_id: str,
    *,
    source_type: str,
) -> dict[str, Any]:
    """Minimal AGOL item property dict for a source (GPKG / COG / VTPK).

    Mirrors only what's needed:

    * ``type`` — AGOL item type ("GeoPackage" / "Image" / "Vector Tile
      Package") so AGOL knows what kind of binary this is.
    * ``title`` — same as the service so the steward can find the
      source pair in their content tree.
    * ``description`` — short stub flagging this as pipeline plumbing.
    * ``typeKeywords`` — ``Y2Y``, ``Y2Y:source``,
      ``Y2Y:dataset_id:<id>``. No ``Y2Y:category:<cat>`` keyword —
      sources don't carry catalogue category information.

    Deliberately omitted (kept on the service item only):

    * ``snippet`` (summary)
    * ``tags``
    * ``accessInformation`` (steward acknowledgements)
    * ``licenseInfo`` (terms of use)
    * ``categories`` (AGOL Content Categories — the typology facet)

    Sharing is not part of item properties — it's applied separately,
    and ``push()`` only applies sharing to the service item, never
    the source.
    """
    return {
        "type": source_type,
        "title": service_properties.get("title"),
        "description": _SOURCE_DESCRIPTION,
        "typeKeywords": [
            "Y2Y",
            "Y2Y:source",
            f"Y2Y:dataset_id:{dataset_id}",
        ],
    }


def _resolve_service_item(gis, agol_item_id: str) -> Any:
    """Fetch the service item by ID; raise a clear error if missing."""
    item = gis.content.get(agol_item_id)
    if item is None:
        raise AgolError(
            f"agol_item_id {agol_item_id!r} no longer exists on AGOL "
            f"(deleted out-of-band?). Use `y2y agol-sync unpublish` to "
            f"clear the catalogue link, then re-push."
        )
    return item


# AGOL item types corresponding to each agol_format. push()'s
# target-switch detection compares the catalogue's intent against
# the AGOL item's actual type to decide whether to unpublish + re-
# publish under the new target.
_TARGET_TO_AGOL_TYPE: dict[str, str] = {
    "feature-layer": "Feature Service",
    "vector-tile-layer": "Vector Tile Service",
    "imagery-layer": "Image Service",
}


def _handle_target_switch(
    *,
    gis,
    dataset_id: str,
    existing_item_id: str,
    target: str,
    actor: str,
    properties: dict[str, Any],
) -> str | None:
    """If the catalogue's agol_format no longer matches the AGOL item, unpublish.

    Steward-confirmed (2026-05-27): when an existing row's
    ``agol_format`` is changed (e.g. ``feature-layer`` →
    ``vector-tile-layer``), the next push should delete the old
    AGOL representation before publishing the new one. AGOL credit
    cost is one of the reasons the steward chose VTL — keeping the
    old FS around would defeat that.

    This function is called by ``push()`` before the per-target
    publish dispatch. It compares the catalogue's intended
    ``target`` against the actual AGOL item's ``.type`` and, on
    mismatch, deletes the service + any Service2Data-linked source
    items, then returns a short note (which the caller uses to
    update changelog metadata and to clear the catalogue's
    ``agol_item_id`` so the create path takes over).

    Also handles the case where the AGOL item is missing entirely
    (deleted out-of-band): returns a note about that and the
    caller clears the link the same way.

    Returns ``None`` when no switch is needed (the item exists and
    its type matches the target).
    """
    item = gis.content.get(existing_item_id)
    if item is None:
        msg = (
            f"agol_item_id {existing_item_id!r} no longer exists on "
            f"AGOL (deleted out-of-band). Clearing catalogue link; "
            f"create-path will fire."
        )
        _record_warning(properties, msg)
        return msg

    expected_type = _TARGET_TO_AGOL_TYPE.get(target)
    actual_type = getattr(item, "type", None)
    if expected_type is not None and actual_type == expected_type:
        return None  # No switch needed.

    # Target switch detected. Delete the old service + its linked
    # sources to free credits before publishing the new target.
    note = (
        f"agol_format switched (AGOL item is {actual_type!r}, "
        f"catalogue wants {expected_type!r}). Unpublishing the "
        f"existing AGOL items before publishing the new target."
    )
    _record_warning(properties, note)
    _unpublish_agol_items(
        gis=gis, service_item=item, dataset_id=dataset_id,
        properties=properties,
    )
    return note


def _clear_delete_protection(item: Any) -> str | None:
    """Turn off delete protection on ``item`` if it is on.

    AGOL turns delete protection on for an item marked Authoritative,
    and a protected item refuses ``delete()``. Returns ``None`` when
    the item is unprotected afterwards (or never was), otherwise a
    short description of why protection could not be turned off.
    """
    if getattr(item, "protected", False) is not True:
        return None
    try:
        result = item.protect(enable=False)
    except Exception as exc:
        return str(exc)
    if isinstance(result, dict) and result.get("success") is False:
        return "AGOL reported success=false"
    return None


def _unpublish_agol_items(
    *,
    gis,
    service_item: Any,
    dataset_id: str,
    properties: dict[str, Any],
) -> bool:
    """Delete a service item and any Service2Data-linked source items.

    Returns True when the service item itself was deleted, False when
    AGOL refused or the call failed (delete protection, a dependent
    hosted view, a network error). Callers that clear the catalogue
    link must check this so a still-live layer is never orphaned.

    Used by the target-switch path. Phase E's ``unpublish()``
    command will share this helper for the explicit
    ``y2y agol-sync unpublish`` workflow.

    ``permanent=True`` is critical here: without it, AGOL sends
    the item to the recycle bin and keeps the service name
    reservation alive. The next publish on the same service name
    then fails with "Service name '...' already exists for '<userid>'".
    For target-switch we want the name freed immediately so the
    new representation can be published.

    Failures are recorded as ``[agol]`` warnings rather than
    aborting — partial cleanup is better than leaving the catalogue
    in an inconsistent state with no remediation message. The
    catalogue's ``agol_item_id`` is cleared by the caller after
    this returns; subsequent reconcile / push runs will surface
    any orphans on the AGOL side.

    Delete protection on the service item is turned off first (AGOL
    turns it on for Authoritative layers). If that fails, nothing is
    deleted: removing the source while the layer stays live would
    leave a layer with no source.
    """
    problem = _clear_delete_protection(service_item)
    if problem is not None:
        _record_warning(properties, (
            f"could not turn off delete protection on service item "
            f"{getattr(service_item, 'id', '?')!r}, so nothing was "
            f"deleted: {problem}"
        ))
        return False

    # Find and delete linked source(s) first. Walking Service2Data
    # before deleting the service preserves the relationship while
    # we still have a valid handle.
    try:
        linked = service_item.related_items(
            rel_type="Service2Data", direction="forward",
        ) or []
    except Exception as exc:
        _record_warning(properties, (
            f"could not enumerate source items linked to "
            f"{getattr(service_item, 'id', '?')!r}: {exc}"
        ))
        linked = []

    for src in linked:
        _clear_delete_protection(src)
        try:
            src.delete(permanent=True)
        except TypeError:
            # SDK pre-2.4 didn't expose permanent= kwarg; fall back.
            try:
                src.delete()
            except Exception as exc:
                _record_warning(properties, (
                    f"failed to delete linked source item "
                    f"{getattr(src, 'id', '?')!r} during target "
                    f"switch: {exc}"
                ))
        except Exception as exc:
            _record_warning(properties, (
                f"failed to delete linked source item "
                f"{getattr(src, 'id', '?')!r} during target switch: {exc}"
            ))

    # Now delete the service itself, also permanently so the name
    # frees up for the new target's publish.
    try:
        try:
            outcome = service_item.delete(permanent=True)
        except TypeError:
            # SDK pre-2.4 didn't expose permanent= kwarg; fall back.
            outcome = service_item.delete()
    except Exception as exc:
        _record_warning(properties, (
            f"failed to delete service item "
            f"{getattr(service_item, 'id', '?')!r}: {exc}"
        ))
        return False
    if outcome is False:
        # Item.delete() reports a refused deletion by returning False
        # rather than raising.
        _record_warning(properties, (
            f"AGOL refused to delete service item "
            f"{getattr(service_item, 'id', '?')!r} (delete returned False)"
        ))
        return False
    return True


def _find_source_item(service_item: Any) -> Any | None:
    """Walk Service2Data forward to find the source item for a service.

    Returns ``None`` if the relationship isn't present (e.g., the
    service was created outside our integration via a manual upload
    workflow that didn't preserve the Service2Data link). Callers
    decide how to handle that case.
    """
    try:
        related = service_item.related_items(
            rel_type="Service2Data", direction="forward"
        ) or []
    except Exception:
        return None
    return related[0] if related else None


def _read_capabilities(service_item: Any) -> str | None:
    """Return a hosted feature layer's capabilities string, or ``None``.

    The string is comma-separated (for example ``"Query"`` or
    ``"Query,Extract"``). ``None`` means it could not be read; callers
    then leave the layer's settings alone.
    """
    try:
        from arcgis.features import FeatureLayerCollection
        flc = FeatureLayerCollection.fromitem(service_item)
        capabilities = flc.properties.capabilities
    except Exception:
        return None
    return capabilities if isinstance(capabilities, str) else None


def _write_capabilities(
    service_item: Any, capabilities: str, properties: dict[str, Any],
) -> None:
    """Set a hosted feature layer's capabilities; warn on failure."""
    try:
        from arcgis.features import FeatureLayerCollection
        flc = FeatureLayerCollection.fromitem(service_item)
        flc.manager.update_definition({"capabilities": capabilities})
    except Exception as exc:
        _record_warning(properties, (
            f"could not set feature layer capabilities to "
            f"{capabilities!r}; check 'Allow others to export to "
            f"different formats' on the item's Settings tab in AGOL. "
            f"Underlying: {exc}"
        ))


def _capabilities_with_export(capabilities: str | None) -> str:
    """Add ``Extract`` to a capabilities string, keeping what is there."""
    parts = [c.strip() for c in (capabilities or "").split(",") if c.strip()]
    if not parts:
        parts = ["Query"]
    if _EXPORT_CAPABILITY not in parts:
        parts.append(_EXPORT_CAPABILITY)
    return ",".join(parts)


def _enable_export(service_item: Any, properties: dict[str, Any]) -> None:
    """Turn on "Allow others to export to different formats".

    Library data is authoritative, so every newly published hosted
    feature layer lets organization members export it (maintainer
    decision 2026-11-25). Called on first publish only: a steward who
    later turns the setting off by hand on AGOL (for example for a
    third-party licence) is not overridden by later pushes. Never
    raises; a failure is recorded as an ``[agol]`` warning.
    """
    current = _read_capabilities(service_item)
    if current is None:
        _record_warning(properties, (
            "could not read feature layer capabilities, so export was "
            "not turned on; turn on 'Allow others to export to "
            "different formats' on the item's Settings tab in AGOL."
        ))
        return
    wanted = _capabilities_with_export(current)
    if wanted != current:
        _write_capabilities(service_item, wanted, properties)


def _publish_feature_layer(
    *,
    gis,
    source_path: Path,
    properties: dict[str, Any],
    folder: str,
    source_folder: str,
    folder_obj: Any = None,
    source_folder_obj: Any = None,
    dataset_id: str,
    existing_item_id: str | None,
    checksum_changed: bool,
) -> Any:
    """Publish (or update) a Hosted Feature Layer from a GPKG source.

    Returns the **service** item (Feature Service) — that's what the
    catalogue tracks as ``agol_item_id``.
    """
    item_props = _strip_internal(properties)

    if existing_item_id is None:
        # ----- create path -----
        # Source items get minimal metadata + the dedicated _sources
        # folder + AGOL's default private sharing (we never call
        # _apply_sharing on a source). The service item gets the full
        # steward-authored metadata + the category folder + the
        # configured sharing (applied by push() after this helper
        # returns).
        source_props = _compute_source_item_properties(
            item_props, dataset_id, source_type="GeoPackage",
        )
        # Use Folder.add() (new SDK API) rather than the deprecated
        # gis.content.add() to sidestep the arcgis 2.4.x lazy-loader
        # bug — same fix as the VTL path. See _add_item_to_folder.
        gpkg_item = _add_item_to_folder(
            gis=gis,
            source_props=source_props,
            file_path=source_path,
            source_folder=source_folder,
            source_folder_obj=source_folder_obj,
            properties=properties,
        )
        try:
            service_item = gpkg_item.publish(file_type="GeoPackage")
        except Exception as exc:
            _record_warning(properties, (
                f"feature-layer publish failed; item retained as "
                f"downloadable GeoPackage instead. Underlying: {exc}"
            ))
            # Fallback: the source IS now the user-facing item.
            # Upgrade it: move from _sources to the category folder,
            # apply the full steward-authored metadata. push() will
            # then apply sharing to it as if it were the service.
            _safe_move(gpkg_item, folder_obj or folder, properties)
            _write_item_metadata(gpkg_item, item_props)
            return gpkg_item
        # Normal path: hosted service was published. Move it to the
        # category folder (publish() places it in My Content root by
        # default) and apply the full metadata.
        _safe_move(service_item, folder_obj or folder, properties)
        _write_item_metadata(service_item, item_props)
        _enable_export(service_item, properties)
        return service_item

    # ----- update path -----
    service = _resolve_service_item(gis, existing_item_id)
    source = _find_source_item(service)

    # Remember the export setting before any data refresh so it can be
    # put back afterwards. The update path never turns export on by
    # itself: whatever the steward has set on AGOL stays.
    capabilities_before = (
        _read_capabilities(service) if checksum_changed else None
    )

    # Data refresh first (before metadata reapply), so any service-
    # metadata side effects of the publish are overridden by our
    # explicit update below. Two AGOL patterns for hosted feature
    # layers — pick the right SDK call based on whether the service
    # has a linked source item:
    #
    # * Linked FS (has Service2Data forward → source GPKG item):
    #   update source.data + source.publish(overwrite=True). AGOL
    #   tracks the source-service linkage and refreshes the existing
    #   service in place.
    #
    # * Self-hosted FS (no source item): FeatureLayerCollection
    #   .fromitem(service).manager.overwrite(<file>). AGOL accepts
    #   the file as the new backing data for the service directly.
    #
    # Using FLC.overwrite on a linked FS triggers AGOL Error 500
    # ("this data is already referring to another service") because
    # AGOL refuses to attach a separate data blob to a service that
    # already has a linked source.
    if checksum_changed:
        if source is not None:
            try:
                source.update(data=str(source_path))
                source.publish(
                    file_type="GeoPackage", overwrite=True,
                )
            except Exception as exc:
                _record_warning(properties, (
                    f"feature-layer source-publish refresh failed; "
                    f"metadata updated but service data may be stale. "
                    f"Underlying: {exc}"
                ))
        else:
            try:
                from arcgis.features import FeatureLayerCollection
                flc = FeatureLayerCollection.fromitem(service)
                flc.manager.overwrite(str(source_path))
            except Exception as exc:
                _record_warning(properties, (
                    f"FeatureLayerCollection.overwrite failed; metadata "
                    f"updated but the service's data may be stale. "
                    f"Underlying: {exc}"
                ))

    # If the refresh changed the capabilities (and with them the
    # export setting), restore what was there before.
    if capabilities_before is not None:
        capabilities_after = _read_capabilities(service)
        if (
            capabilities_after is not None
            and capabilities_after != capabilities_before
        ):
            _write_capabilities(service, capabilities_before, properties)

    # Apply / re-apply the full steward-authored metadata to the
    # service. Idempotent — running this on an already-correct
    # service is a no-op AGOL-side. Required *after* any data
    # refresh in case AGOL's publish() reset any service-level
    # properties.
    _write_item_metadata(service, item_props)

    # Enforce folder placement on every push, not just on create.
    # Services published in prior runs (or by hand in the AGOL UI)
    # may be sitting in My Content root or the wrong category folder.
    # Item.move() is idempotent server-side — if the service is
    # already in the target folder, AGOL returns success and nothing
    # changes. Without this, an item that started life in root stays
    # in root forever because the update path used to only refresh
    # data + metadata.
    _safe_move(service, folder_obj or folder, properties)

    # Reconcile the source item on every push (steward-confirmed
    # 2026-05-22): ensures it sits in _sources with minimal metadata
    # + private sharing regardless of any prior manual configuration.
    # Runs *after* any data refresh so the source's data is current
    # before we strip its metadata.
    if source is not None:
        _reconcile_source_item(
            source, dataset_id,
            source_folder=source_folder,
            source_folder_obj=source_folder_obj,
            source_type="GeoPackage",
            service_properties=item_props,
            properties=properties,
        )
    return service


@contextmanager
def _suppress_insecure_request_warnings():
    """Context manager that silences urllib3's InsecureRequestWarning.

    The arcgis SDK's hosted imagery publish flow polls AGOL's raster
    analysis service (``rasteranalysis*.arcgis.com``) repeatedly
    while the server processes the upload. Those internal SDK
    requests are made with ``verify=False``, so urllib3 emits an
    ``InsecureRequestWarning`` on every poll. For a multi-minute
    publish of a single raster, that's easily 1000+ warnings dumped
    to stderr — drowning out real signal.

    We can't fix the SDK's choice (it's Esri-internal traffic), and
    we don't want to disable the warning globally (it's a legitimate
    signal in other contexts), so we suppress it narrowly at the
    publish_hosted_imagery_layer call sites only.
    """
    import warnings
    from urllib3.exceptions import InsecureRequestWarning
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=InsecureRequestWarning)
        yield


def _publish_imagery_layer(
    *,
    gis,
    source_path: Path,
    properties: dict[str, Any],
    folder: str,
    source_folder: str,
    folder_obj: Any = None,
    source_folder_obj: Any = None,
    dataset_id: str,
    service_name: str,
    existing_item_id: str | None,
    checksum_changed: bool,
) -> Any:
    """Publish (or update) a Hosted Imagery Layer from a GeoTIFF source.

    **No-source model** (steward-confirmed 2026-05-22): rasters
    publish as a hosted imagery layer with **no separate source
    TIFF item** in the catalogue's My Content tree. The end state
    matches AGOL's web-UI "Create hosted imagery layer" flow:
    just one Imagery Layer item, no item in ``_sources/``.

    Implementation: ``arcgis.raster.publish_hosted_imagery_layer``
    uploads the local TIFF directly into AGOL's internal raster
    store (Azure blob backend) and creates a hosted imagery layer
    in one operation. The raster lives inside AGOL's managed
    infrastructure, not as a user-visible item in the steward's
    content browser.

    The layer is a **tiled** imagery layer (``tiles_only=True``), the
    same kind the AGOL web UI creates. Dynamic imagery layers
    (``tiles_only=False``) published this way did not open in Map
    Viewer in the 0.9.0 live test (2026-11-25): their service and
    tile requests failed about half the time. A tiled layer still
    takes the renderer and transparency saved in its item data.

    Data refresh: re-call the same function with ``output_name``
    set to the existing service item. AGOL replaces the underlying
    raster in place, preserving item ID, URL, sharing, categories.

    Source-related code paths (``_compute_source_item_properties``,
    ``_reconcile_source_item``, ``_find_source_item``) are
    deliberately not invoked for the imagery path — there's no
    source to reconcile.

    Returns the **service** item (Imagery Layer).
    """
    from arcgis.raster import publish_hosted_imagery_layer

    item_props = _strip_internal(properties)

    if existing_item_id is None:
        # ----- create path -----
        # publish_hosted_imagery_layer uploads the TIFF to AGOL's
        # raster store and creates the imagery service. Returns the
        # Imagery Layer Item directly. No intermediate source item.
        try:
            with _suppress_insecure_request_warnings():
                service_item = publish_hosted_imagery_layer(
                    input_data=[str(source_path)],
                    layer_configuration="ONE_IMAGE",
                    tiles_only=True,
                    # AGOL service names allow only [A-Za-z0-9_], so
                    # we pass the sanitised name (compute_service_name).
                    # The human-readable title is preserved via
                    # item.update(item_properties=...) below.
                    output_name=service_name,
                    gis=gis,
                )
        except Exception as exc:
            raise AgolError(
                f"hosted imagery publish failed for {dataset_id!r}: {exc}"
            ) from exc

        # Move to the category folder + apply the full
        # steward-authored metadata.
        _safe_move(service_item, folder_obj or folder, properties)
        _write_item_metadata(service_item, item_props)
        return service_item

    # ----- update path -----
    service = _resolve_service_item(gis, existing_item_id)

    # Data refresh: re-publish with output_name=<existing service>.
    # AGOL replaces the raster in place, preserves item ID + URL +
    # sharing + categories. Runs before metadata reapply so any
    # publish side effects on item properties are overridden by our
    # explicit update below.
    if checksum_changed:
        try:
            with _suppress_insecure_request_warnings():
                publish_hosted_imagery_layer(
                    input_data=[str(source_path)],
                    layer_configuration="ONE_IMAGE",
                    tiles_only=True,
                    output_name=service,  # existing Item → replace in place
                    gis=gis,
                )
        except Exception as exc:
            _record_warning(properties, (
                f"imagery data refresh failed; metadata updated but "
                f"service data may be stale. Underlying: {exc}"
            ))

    # Apply / re-apply full steward-authored metadata to the service.
    _write_item_metadata(service, item_props)

    # Enforce folder placement on every push (idempotent — same
    # rationale as in _publish_feature_layer's update path).
    _safe_move(service, folder_obj or folder, properties)

    return service


def _warn_if_saved_style_is_stale(
    service: Any, vtpk_path: Path, dataset_id: str,
    properties: dict[str, Any],
) -> None:
    """Warn when a rebuilt VTPK no longer matches the item's saved style.

    The style saved on a vector tile layer item (the default written
    on first publish, or a manual edit) is kept through a rebuild. If
    the rebuilt package names its layers differently, that saved style
    points at layers that no longer exist and the layer can draw
    blank. Push does not change the style; it only says so.
    """
    from . import agol_symbology
    try:
        saved = agol_symbology.read_item_vector_tile_style(service)
        if not saved:
            return
        package = agol_symbology.read_vtpk_style(vtpk_path)
        missing = (
            agol_symbology.vtpk_layer_names(saved)
            - agol_symbology.vtpk_layer_names(package)
        )
    except Exception:
        return
    if missing:
        _record_warning(properties, (
            f"the rebuilt VTPK no longer contains layer(s) "
            f"{sorted(missing)} that the style saved on the AGOL item "
            f"draws, so the layer may draw blank. Run `y2y agol-sync "
            f"restyle {dataset_id}` to reset the style, or fix it in "
            f"the Vector Tile Style Editor."
        ))


def _publish_vector_tile_layer(
    *,
    gis,
    vtpk_path: Path,
    properties: dict[str, Any],
    folder: str,
    source_folder: str,
    folder_obj: Any = None,
    source_folder_obj: Any = None,
    existing_item_id: str | None,
    dataset_id: str,
) -> Any:
    """Publish (or update) a Hosted Vector Tile Service from a pre-built VTPK.

    Rev 3 design (steward-confirmed 2026-05-27): the steward builds
    the ``.vtpk`` manually in ArcGIS Pro's UI ("Share As Vector Tile
    Package"), drops it in ``queue/incoming/``, and ``y2y ingest
    scan`` moves it to ``library/vtpk/<stem>.vtpk``. The push call
    then uploads that file to AGOL and publishes a Vector Tile
    Service from it. **No arcpy in the pipeline runtime, no
    intermediate Feature Service on AGOL.** End state: VTPK source
    item in ``_sources/`` + Vector Tile Service in ``<Category>/``.

    Push refresh detection compares the local VTPK's SHA-256 to a
    ``Y2Y:vtpk_sha256:<hex>`` typeKeyword written onto the AGOL
    source item at the previous push. If they differ (steward
    rebuilt the VTPK and re-ran ``ingest scan``), the source item's
    data is replaced via ``source.update(data=...) +
    source.publish(overwrite=True)``, then the typeKeyword is
    updated. AGOL preserves the VTS item ID through this refresh,
    so the service's URL is stable across source data changes.

    Args:
        gis: Active ``arcgis.gis.GIS`` connection.
        vtpk_path: Local path to the canonical VTPK at
            ``library/vtpk/<stem>.vtpk``. Caller (push()) is
            responsible for verifying the file exists and surfacing
            the actionable "no VTPK ingested" error if it doesn't.
        properties, folder, source_folder, folder_obj, source_folder_obj:
            Standard AGOL push plumbing — see _publish_feature_layer
            for the shared semantics.
        existing_item_id: Catalogue's recorded ``agol_item_id``, or
            ``None`` for a create.
        dataset_id: Used in changelog notes and source-item
            typeKeywords (``Y2Y:dataset_id:<id>``).

    Returns:
        The Vector Tile Service Item.
    """
    item_props = _strip_internal(properties)
    vtpk_sha = _read_vtpk_sidecar_or_compute(vtpk_path)

    if existing_item_id is None:
        # ----- create path -----
        # Source VTPK gets minimal-source-policy props plus a
        # checksum typeKeyword so future pushes can detect "VTPK
        # changed on disk" without re-downloading the package from
        # AGOL.
        source_props = _compute_source_item_properties(
            item_props, dataset_id, source_type="Vector Tile Package",
        )
        source_props.setdefault("typeKeywords", []).append(
            f"Y2Y:vtpk_sha256:{vtpk_sha}"
        )
        # Use Folder.add() rather than the deprecated gis.content.add()
        # to sidestep the arcgis 2.4.x lazy-loader bug that fires
        # 'AttributeError: module arcgis.features.geo has no attribute
        # _is_geoenabled' depending on import order. _ensure_folder
        # returns the live Folder instance; if it failed we fall back
        # to gis.content.add() with the string folder name (best-
        # effort under the same caveat).
        vtpk_item = _add_item_to_folder(
            gis=gis,
            source_props=source_props,
            file_path=vtpk_path,
            source_folder=source_folder,
            source_folder_obj=source_folder_obj,
            properties=properties,
        )
        try:
            service_item = vtpk_item.publish(file_type="Vector Tile Package")
        except Exception as exc:
            raise AgolError(
                f"hosted vector tile publish failed for "
                f"{dataset_id!r}: {exc}"
            ) from exc

        _safe_move(service_item, folder_obj or folder, properties)
        _write_item_metadata(service_item, item_props)
        return service_item

    # ----- update path -----
    service = _resolve_service_item(gis, existing_item_id)
    source = _find_source_item(service)

    if source is None:
        # No Service2Data link — the VTS was published outside our
        # integration, or the source item was deleted out-of-band.
        # We can't refresh tile data without the source; record a
        # warning and continue with metadata-only reconcile.
        _record_warning(properties, (
            "vector-tile data refresh skipped: no Service2Data link "
            "to a source VTPK. Existing tiles continue serving but "
            "won't reflect any recent VTPK changes. To re-link, "
            "unpublish this row and re-push."
        ))
    else:
        # Compare local VTPK SHA against the one stored on the AGOL
        # source item's typeKeywords. Mismatch → refresh.
        agol_sha = _extract_vtpk_sha_from_keywords(
            getattr(source, "typeKeywords", None) or []
        )
        if agol_sha != vtpk_sha:
            try:
                source.update(data=str(vtpk_path))
                source.publish(
                    file_type="Vector Tile Package", overwrite=True,
                )
            except Exception as exc:
                _record_warning(properties, (
                    f"VTPK re-publish failed; metadata updated but "
                    f"tile cache may be stale. Underlying: {exc}"
                ))
            else:
                _warn_if_saved_style_is_stale(
                    service, vtpk_path, dataset_id, properties,
                )

    # Apply / re-apply the full steward-authored metadata to the
    # service. Idempotent.
    _write_item_metadata(service, item_props)

    # Enforce folder placement on every push (idempotent — same
    # rationale as in _publish_feature_layer's update path).
    _safe_move(service, folder_obj or folder, properties)

    # Reconcile source on every push, refreshing the
    # Y2Y:vtpk_sha256 typeKeyword so future pushes see the current
    # disk checksum.
    if source is not None:
        _reconcile_source_item(
            source, dataset_id,
            source_folder=source_folder,
            source_folder_obj=source_folder_obj,
            source_type="Vector Tile Package",
            service_properties=item_props,
            properties=properties,
            extra_type_keywords=(f"Y2Y:vtpk_sha256:{vtpk_sha}",),
        )
    return service


def _add_item_to_folder(
    *,
    gis,
    source_props: dict[str, Any],
    file_path: Path,
    source_folder: str,
    source_folder_obj: Any,
    properties: dict[str, Any] | None = None,
) -> Any:
    """Add a file as a new item to a folder, preferring Folder.add().

    The legacy ``gis.content.add()`` is deprecated in arcgis 2.3+
    and exhibits a non-deterministic lazy-loader bug in 2.4.x where
    ``arcgis.features.geo._is_geoenabled`` raises AttributeError
    mid-call. The new ``Folder.add()`` API bypasses that path
    entirely.

    The new API takes ``ItemProperties`` (a dataclass) instead of a
    dict, and ``file=`` instead of ``data=``, and returns a ``Job``
    rather than an ``Item``. We translate our existing dict-based
    property shape into ItemProperties and wait on the Job for the
    Item.

    Falls back to the deprecated ``gis.content.add()`` if the
    ``source_folder_obj`` isn't a Folder instance (e.g., the
    ``_ensure_folder`` call earlier returned the string fallback
    because the SDK didn't expose a Folder for that name). The
    fallback may still hit the lazy-loader bug; report failure
    clearly.

    Filename-collision recovery: AGOL refuses uploads when an item
    with the same filename already exists for the user (CONT_0027,
    code 409). This commonly happens when a previous push left a
    source item behind (e.g., a target-switch's Service2Data walk
    missed the source, or a failed publish left an orphan). On
    that error we parse the conflicting item ID, delete it
    permanently, and retry once. ``properties`` is used to record
    a ``[agol]`` warning when this fires so the steward sees a
    note that a stale source was reclaimed.
    """
    from arcgis.gis import ItemProperties, ItemTypeEnum

    # Map our string ``type`` to ItemTypeEnum.
    _TYPE_MAP = {
        "Vector Tile Package": ItemTypeEnum.VECTOR_TILE_PACKAGE,
        "GeoPackage": ItemTypeEnum.GEOPACKAGE,
        "Image": ItemTypeEnum.IMAGE,
    }
    item_type = _TYPE_MAP.get(source_props.get("type", ""))
    if item_type is None:
        # Fallback — pass the string straight through; ItemTypeEnum
        # accepts strings too per its annotation.
        item_type = source_props.get("type") or ""

    ip = ItemProperties(
        title=source_props.get("title") or "",
        item_type=item_type,
        description=source_props.get("description"),
        type_keywords=source_props.get("typeKeywords") or None,
    )

    # Prefer the live Folder instance. If we only have a string,
    # try to resolve the folder via gis.content.folders.get().
    folder = source_folder_obj
    if not hasattr(folder, "add"):
        try:
            folder = gis.content.folders.get(folder=source_folder)
        except Exception:
            folder = None

    if folder is not None and hasattr(folder, "add"):
        try:
            job = folder.add(item_properties=ip, file=str(file_path))
            return job.result()
        except Exception as exc:
            # Detect filename-collision and self-heal by deleting
            # the conflicting item, then retry once.
            conflicting_id = _extract_filename_conflict_id(str(exc))
            if conflicting_id is None:
                raise
            cleaned = _cleanup_conflicting_item(
                gis, conflicting_id, properties,
            )
            if not cleaned:
                raise
            # Retry the upload once. If it fails again let the
            # exception propagate.
            job = folder.add(item_properties=ip, file=str(file_path))
            return job.result()

    # Last-resort fallback to the deprecated API (likely to hit the
    # lazy-loader bug, but we have nothing else).
    return gis.content.add(
        item_properties=source_props,
        data=str(file_path),
        folder=source_folder,
    )


def _extract_filename_conflict_id(message: str) -> str | None:
    """Parse an AGOL filename-collision error for the existing item ID.

    The arcgis SDK raises ``FolderException`` with a message like:

        The item could not be added: {'error': {'code': 409,
        'messageCode': 'CONT_0027', 'message': 'Item with this
        filename already exists. [itemId=11a45f8d0be94d0c98ad1ca9b967a9ed]',
        ...}}

    We don't have a structured payload to introspect, so we regex
    for the ``itemId=<hex>`` token. Returns ``None`` if the message
    isn't a filename-collision error (caller should propagate the
    original exception in that case).
    """
    import re
    if "already exists" not in message:
        return None
    match = re.search(r"itemId=([0-9a-fA-F]+)", message)
    return match.group(1) if match else None


def _cleanup_conflicting_item(
    gis,
    item_id: str,
    properties: dict[str, Any] | None,
) -> bool:
    """Permanently delete a conflicting AGOL item; return success.

    Used by ``_add_item_to_folder``'s filename-collision recovery
    path. Records a ``[agol]`` warning if ``properties`` is
    provided so the steward sees that a stale source was reclaimed
    during this push.

    Returns ``True`` if the item was successfully deleted (and the
    caller can safely retry the upload), ``False`` otherwise.
    """
    try:
        existing = gis.content.get(item_id)
    except Exception:
        return False
    if existing is None:
        # Already gone (maybe AGOL eventual consistency); treat as
        # success so the retry can proceed.
        return True
    try:
        try:
            existing.delete(permanent=True)
        except TypeError:
            existing.delete()
    except Exception as exc:
        if properties is not None:
            _record_warning(properties, (
                f"could not clean up conflicting item {item_id!r} "
                f"during upload: {exc}"
            ))
        return False
    if properties is not None:
        existing_title = getattr(existing, "title", "(unknown)")
        _record_warning(properties, (
            f"replaced stale AGOL item {item_id!r} (title="
            f"{existing_title!r}) that conflicted with the new "
            f"upload by filename. Previous item permanently deleted."
        ))
    return True


def _read_vtpk_sidecar_or_compute(vtpk_path: Path) -> str:
    """Wrapper around ``agol_vtpk.read_vtpk_checksum`` used only here.

    Kept as a local helper so the import stays lazy (agol_vtpk
    pulls in sqlite3 + inventory_manager); agol_sync.py itself
    doesn't need those at module load.
    """
    from . import agol_vtpk
    return agol_vtpk.read_vtpk_checksum(vtpk_path)


def _extract_vtpk_sha_from_keywords(keywords: list[str]) -> str | None:
    """Return the ``Y2Y:vtpk_sha256:<hex>`` value from typeKeywords."""
    prefix = "Y2Y:vtpk_sha256:"
    for kw in keywords:
        if isinstance(kw, str) and kw.startswith(prefix):
            return kw[len(prefix):]
    return None


# --- sharing -----------------------------------------------------------

def _resolve_sharing(config: AgolConfig, gis) -> dict[str, Any]:
    """Compute the sharing payload for ``item.sharing.shared_with``.

    Always org-visible + shared with the Y2Y Conservation Atlas group:
    the catalogue is the source of truth for the group, so a published
    dataset is never outside it. The group ID is resolved lazily
    (cached).

    The one exception is a test machine with ``Y2Y_AGOL_TEST_PRIVATE``
    set: everything it publishes is private to its owner and outside
    the group, so staff never see a test layer.
    """
    if config.test_private:
        return {"everyone": False, "org": False, "groups": []}
    group_id = resolve_group_id(gis, config)
    return {"everyone": False, "org": True, "groups": [group_id]}


# AGOL content-status values that show the "Authoritative" badge.
_AUTHORITATIVE_STATUSES: frozenset[str] = frozenset({
    "org_authoritative", "public_authoritative",
})
# What push() sets for an authoritative row. ``public_authoritative``
# needs a verified organisation, so the pipeline never sets it; if the
# steward has set it by hand, push leaves it alone.
_AUTHORITATIVE_STATUS = "org_authoritative"
# The content status behind AGOL's "Deprecated" badge. Set by the
# pipeline on a retired dataset's layer that is still in use.
DEPRECATED_STATUS = "deprecated"


def compute_content_status(row: dict[str, Any]) -> str | None:
    """Return the AGOL content status the catalogue row asks for.

    ``org_authoritative`` when the row's ``authoritative`` flag is set
    (or missing, since the column defaults to yes), ``None`` when the
    steward marked the dataset as not authoritative.
    """
    value = row.get("authoritative")
    if value is None:
        return _AUTHORITATIVE_STATUS
    return _AUTHORITATIVE_STATUS if steward_fields.parse_authoritative(value) else None


def _current_content_status(item: Any) -> str:
    value = getattr(item, "content_status", "")
    return value if isinstance(value, str) else ""


def _apply_content_status(
    item: Any, row: dict[str, Any], properties: dict[str, Any],
) -> None:
    """Make the item's "Authoritative" badge match the catalogue row.

    * ``authoritative`` yes → set ``org_authoritative``, unless the item
      already carries an authoritative status.
    * ``authoritative`` no → clear an authoritative status. Any other
      status (``deprecated``) is the steward's own and is left alone,
      unless the pipeline set it: a row with a removal review date was
      marked Deprecated when it was retired, and is active again now,
      so that badge is cleared too.

    Marking content authoritative needs an administrator, or a role
    with that privilege. AGOL is downstream, so a refusal must never
    fail the push: it is recorded with ``_record_warning`` and reaches
    ``internal_notes`` and the changelog. The SDK's setter does not
    raise when AGOL declines, so the status is read back to confirm.
    """
    try:
        wanted = compute_content_status(row)
        current = _current_content_status(item)
        pipeline_deprecated = (
            current == DEPRECATED_STATUS
            and bool(row.get("agol_removal_review_date"))
        )
        if wanted is None:
            if current not in _AUTHORITATIVE_STATUSES and not pipeline_deprecated:
                return
        elif current in _AUTHORITATIVE_STATUSES:
            return

        item.content_status = wanted
        after = _current_content_status(item)
        ok = (after in _AUTHORITATIVE_STATUSES) if wanted else (
            after not in _AUTHORITATIVE_STATUSES and after != DEPRECATED_STATUS
        )
        if not ok:
            raise AgolError("AGOL did not accept the change")
    except Exception as exc:
        action = (
            "mark the item Authoritative" if compute_content_status_safe(row)
            else "remove the item's Authoritative badge"
        )
        _record_warning(properties, (
            f"could not {action} on AGOL. The signed-in account needs to "
            f"be an administrator or have the privilege to mark content "
            f"as authoritative. Set it by hand on the item page, or fix "
            f"the role and re-push. Underlying: {exc}"
        ))


def compute_content_status_safe(row: dict[str, Any]) -> str | None:
    """:func:`compute_content_status`, treating an unreadable flag as yes."""
    try:
        return compute_content_status(row)
    except ValueError:
        return _AUTHORITATIVE_STATUS


def _apply_sharing(item: Any, payload: dict[str, Any]) -> list[str]:
    """Apply a sharing payload to an item.

    Uses the modern ``item.sharing.sharing_level`` + group-sharing
    API. Falls back to the legacy ``item.share(...)`` call on older
    SDK versions.

    Returns a list of warning messages, one per group the item could
    not be shared to. A failed group share never aborts the push (the
    org-level sharing still applied), but the caller records the
    warning so the steward sees it instead of it passing silently.
    """
    warnings: list[str] = []
    everyone = bool(payload.get("everyone"))
    org = bool(payload.get("org"))
    groups = list(payload.get("groups") or [])

    # Modern path: item.sharing manager.
    sharing = getattr(item, "sharing", None)
    if sharing is not None and hasattr(sharing, "sharing_level"):
        if everyone:
            sharing.sharing_level = "EVERYONE"
        elif org:
            sharing.sharing_level = "ORGANIZATION"
        else:
            sharing.sharing_level = "PRIVATE"
        # Group sharing via the sub-manager.
        groups_mgr = getattr(sharing, "groups", None)
        if groups_mgr is not None and groups:
            for gid in groups:
                try:
                    groups_mgr.add(group=gid)
                except Exception as exc:
                    # Some SDK versions take an item arg, some don't.
                    # Best-effort: continue if this particular call shape
                    # isn't supported; the org-level sharing still applied.
                    warnings.append(
                        f"could not share the item to group {gid}: "
                        f"{exc.__class__.__name__}: {exc}. Share it to "
                        f"the group by hand on AGOL."
                    )
        return warnings

    # Legacy path: item.share(everyone=..., org=..., groups=...).
    try:
        item.share(
            everyone=everyone,
            org=org,
            groups=groups or None,
        )
    except Exception as exc:  # pragma: no cover — defensive
        raise AgolError(
            f"could not apply sharing to item {item.id!r}: {exc}"
        ) from exc
    return warnings


# --- misc helpers ------------------------------------------------------

PUSH_STOPPED_PREFIX = "push stopped"


def _stop_push_for_agol_edit(
    db_path: Path,
    row: dict[str, Any],
    gis,
    *,
    actor: str,
    sync_status_before: str,
) -> SyncResult | None:
    """Stop a push that would overwrite an edit made on AGOL.

    Uses the same test as the weekly reconcile: the AGOL item's
    ``modified`` time is later than the row's ``last_synced_at``. When
    it is, the row is flagged ``pending_pull`` (the catalogue edit that
    led to this push is already saved and is kept), a changelog line is
    written, and a ``SyncResult`` whose note starts with
    :data:`PUSH_STOPPED_PREFIX` is returned. Returns ``None`` when the
    push may go ahead, including when AGOL cannot be asked: the push
    itself then reports any real connection problem.
    """
    from . import inventory_manager
    from .utils import utc_now_iso

    agol_item_id = row.get("agol_item_id")
    last_synced = row.get("last_synced_at")
    if not agol_item_id or not last_synced:
        return None
    try:
        item = gis.content.get(agol_item_id)
    except Exception:
        return None
    if item is None:
        return None
    modified_iso = _agol_modified_iso(item)
    if modified_iso is None or modified_iso <= last_synced:
        return None

    dataset_id = row["dataset_id"]
    note = (
        f"{PUSH_STOPPED_PREFIX}: the layer was edited on ArcGIS Online "
        f"after the last sync (AGOL changed {modified_iso}, last sync "
        f"{last_synced}). Nothing was sent. Review with `y2y agol-sync "
        f"pull {dataset_id}`, then `--accept` to keep the ArcGIS Online "
        f"edit or `--reject` to overwrite it with the catalogue."
    )
    inventory_manager.update_dataset(
        db_path, dataset_id, {"sync_status": "pending_pull"},
    )
    inventory_manager.append_changelog(
        db_path,
        timestamp=utc_now_iso(),
        action="metadata",
        dataset_id=dataset_id,
        actor=actor,
        path=row.get("file_path"),
        field_changed="sync_status",
        old_value=sync_status_before,
        new_value="pending_pull",
        detail=note,
    )
    return SyncResult(
        dataset_id=dataset_id,
        action="push",
        sync_status_before=sync_status_before,
        sync_status_after="pending_pull",
        agol_item_id=agol_item_id,
        note=note,
    )


def _strip_internal(properties: dict[str, Any]) -> dict[str, Any]:
    """Remove any ``_underscore``-prefixed bookkeeping keys before AGOL upload."""
    return {k: v for k, v in properties.items() if not k.startswith("_")}


def _checksum_changed(row: dict[str, Any]) -> bool:
    """True iff the file's checksum has changed since the last sync.

    The catalogue's ``checksum_sha256`` is updated whenever
    ``y2y refresh`` or ingest re-snapshots the file. If the most
    recent recorded checksum differs from what was on disk at the
    last successful push, the AGOL-side data needs replacing.

    For v1 this is approximated by checking whether ``last_synced_at``
    is older than ``date_modified``; we don't store a per-push
    checksum independently. A subtle precision-cost: a metadata-only
    edit (which bumps date_modified) flags as "checksum changed"
    too. That just means we re-upload the source — wasteful but
    safe. v2 could store the last-pushed checksum in a new column.
    """
    last_synced = row.get("last_synced_at")
    if not last_synced:
        return True  # never synced → must upload
    date_modified = row.get("date_modified") or ""
    return date_modified > last_synced


def _format_push_plan(
    *,
    target: str,
    folder: str,
    properties: dict[str, Any],
    sharing_payload: dict[str, Any],
    row: dict[str, Any],
    target_override_used: bool,
) -> str:
    """Render a human-readable dry-run summary."""
    lines = [
        f"target:    {target}{' (CLI override)' if target_override_used else ''}",
        f"folder:    {folder}",
        f"title:     {properties.get('title')}",
        f"category:  {properties.get('categories', [None])[0]}",
        f"tags:      {properties.get('tags')}",
        f"sharing:   org={sharing_payload.get('org')}, "
        f"everyone={sharing_payload.get('everyone')}, "
        f"groups={sharing_payload.get('groups')}",
        "authoritative: "
        + ("yes (AGOL badge set)" if compute_content_status_safe(row)
           else "no (AGOL badge cleared)"),
    ]
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# push_all_dirty — batch wrapper
# ----------------------------------------------------------------------------

def _push_batch(
    db_path: Path,
    gis,
    config: AgolConfig,
    *,
    statuses: frozenset[str],
    library_root: Path,
    actor: str,
    dry_run: bool = False,
) -> list[SyncResult]:
    """Push every active row whose ``sync_status`` is in ``statuses``.

    Shared engine behind :func:`push_all_dirty` (pending_push) and
    :func:`push_all_unpublished` (unpublished). Per-row failures mark
    that row's ``sync_status='error'`` (+ a structured changelog
    entry) but do not abort the batch — subsequent rows still get a
    chance. Returns one ``SyncResult`` per row attempted, in
    catalogue order.
    """
    from . import inventory_manager
    from .utils import utc_now_iso

    rows = [
        r for r in inventory_manager.load_inventory(db_path)
        if r.get("status") == "active"
        and (r.get("sync_status") or "unpublished") in statuses
    ]

    results: list[SyncResult] = []
    for row in rows:
        did = row["dataset_id"]
        status_before = row.get("sync_status") or "unpublished"
        try:
            result = push(
                db_path, did, gis, config,
                library_root=library_root, actor=actor,
                dry_run=dry_run,
            )
        except AgolError as exc:
            # Mark the row as 'error' and record a changelog entry,
            # then continue.
            if not dry_run:
                inventory_manager.update_dataset(
                    db_path, did, {"sync_status": "error"},
                )
                inventory_manager.append_changelog(
                    db_path,
                    timestamp=utc_now_iso(),
                    action="metadata",
                    dataset_id=did,
                    actor=actor,
                    path=row.get("file_path"),
                    detail=f"push failed: {exc}",
                    field_changed="sync_status",
                    old_value=status_before,
                    new_value="error",
                )
            results.append(SyncResult(
                dataset_id=did,
                action="push" if not dry_run else "push (dry-run)",
                sync_status_before=status_before,
                sync_status_after="error" if not dry_run else status_before,
                agol_item_id=row.get("agol_item_id"),
                note=str(exc),
                error=str(exc),
            ))
        else:
            results.append(result)
    return results


def push_all_dirty(
    db_path: Path,
    gis,
    config: AgolConfig,
    *,
    library_root: Path,
    actor: str,
    dry_run: bool = False,
) -> list[SyncResult]:
    """Push every active row whose ``sync_status='pending_push'``.

    Per-row failures mark that row ``error`` without aborting the
    batch. Returns one ``SyncResult`` per row attempted.
    """
    return _push_batch(
        db_path, gis, config,
        statuses=frozenset({"pending_push"}),
        library_root=library_root, actor=actor,
        dry_run=dry_run,
    )


def push_all_unpublished(
    db_path: Path,
    gis,
    config: AgolConfig,
    *,
    library_root: Path,
    actor: str,
    dry_run: bool = False,
) -> list[SyncResult]:
    """Push every active row whose ``sync_status='unpublished'``.

    The initial-publish counterpart to :func:`push_all_dirty` — used
    to publish the backlog of never-pushed rows in one auditable
    batch. Per-row failures mark that row ``error`` without aborting;
    VTL rows lacking a VTPK fail cleanly and are reported. Returns
    one ``SyncResult`` per row attempted.
    """
    return _push_batch(
        db_path, gis, config,
        statuses=frozenset({"unpublished"}),
        library_root=library_root, actor=actor,
        dry_run=dry_run,
    )


# ----------------------------------------------------------------------------
# Auto-sync hook (Phase C.2)
# ----------------------------------------------------------------------------

# sync_status values that the auto-push hook will actually attempt. Any
# other state means a previous push left the row in a non-pushable
# place (pending_pull / conflict / error) and the steward must
# intervene before auto-sync touches it again.
_AUTO_PUSHABLE_STATUSES: frozenset[str] = frozenset({
    "unpublished", "pending_push",
})


# Catalogue statuses that take a dataset off AGOL. A row in one of
# these states that still carries an ``agol_item_id`` is "due for
# removal": the auto-sync hook removes it right away and
# ``reconcile_bidirectional`` removes it as a safety net. No extra
# ``sync_status`` value is needed; the pair (status, agol_item_id)
# is the whole signal.
RETIRED_STATUSES: frozenset[str] = frozenset({"deprecated", "tombstoned"})

# A deprecated dataset whose layer is still in use stays on AGOL until
# the next removal review. Reviews fall on the biannual dates of the
# review calendar shared with update tracking (1 April and 1 October),
# which is defined once, in ``update_tracking.REVIEW_DATES``.
REMOVAL_REVIEW_FREQUENCY = "biannually"


def is_retired_on_agol(row: dict[str, Any]) -> bool:
    """True iff the row is retired but still linked to an AGOL item."""
    return (
        row.get("status") in RETIRED_STATUSES
        and bool(row.get("agol_item_id"))
    )


def is_kept_deprecated(row: dict[str, Any]) -> bool:
    """True iff a deprecated row's layer is being kept until a review.

    The layer was found to be in use when the dataset was deprecated,
    so it stays on AGOL with the Deprecated badge and the row carries
    the date of its next removal review. Tombstoned rows are never
    kept: their library file is gone.
    """
    return (
        row.get("status") == "deprecated"
        and bool(row.get("agol_item_id"))
        and bool(row.get("agol_removal_review_date"))
    )


def is_due_for_removal(row: dict[str, Any]) -> bool:
    """True iff the row's AGOL item still has to be dealt with.

    A retired row that is linked to an AGOL item and is not being kept
    for a review. For a tombstoned row that means deletion; for a
    deprecated row it means the use check, then deletion or keeping
    (:func:`retire_from_agol`).
    """
    return is_retired_on_agol(row) and not is_kept_deprecated(row)


def rows_due_for_removal(db_path: Path) -> list[dict[str, Any]]:
    """Retired rows (deprecated / tombstoned) still to be dealt with."""
    from . import inventory_manager

    return [
        r for r in inventory_manager.load_inventory(db_path)
        if is_due_for_removal(r)
    ]


def rows_kept_deprecated(db_path: Path) -> list[dict[str, Any]]:
    """Deprecated rows whose layer is kept on AGOL until a review."""
    from . import inventory_manager

    return [
        r for r in inventory_manager.load_inventory(db_path)
        if is_kept_deprecated(r)
    ]


def next_removal_review_date(after: Any = None) -> str:
    """The first removal review date strictly after ``after`` (ISO date).

    ``after`` is a ``datetime.date``; today when omitted.
    """
    from datetime import date

    from . import update_tracking

    start = after or date.today()
    return update_tracking.next_review_date(
        REMOVAL_REVIEW_FREQUENCY, start,
    ).isoformat()


def is_removal_review_due(row: dict[str, Any], today: Any = None) -> bool:
    """True iff a kept layer's review date has arrived."""
    from datetime import date

    if not is_kept_deprecated(row):
        return False
    try:
        review = date.fromisoformat(str(row["agol_removal_review_date"])[:10])
    except ValueError:
        return True  # unreadable date: put it in front of the steward
    return review <= (today or date.today())


def _set_deprecated_badge(item: Any) -> str | None:
    """Give ``item`` the AGOL Deprecated badge. Returns a problem or None.

    Replaces an Authoritative status: an item has one content status.
    The SDK's setter does not raise when AGOL declines, so the status
    is read back.
    """
    try:
        if _current_content_status(item) == DEPRECATED_STATUS:
            return None
        item.content_status = DEPRECATED_STATUS
        if _current_content_status(item) != DEPRECATED_STATUS:
            return "AGOL did not accept the change"
    except Exception as exc:
        return str(exc)
    return None


def retire_from_agol(
    db_path: Path,
    dataset_id: str,
    gis,
    config: AgolConfig,
    *,
    actor: str,
    today: Any = None,
) -> SyncResult:
    """Deal with the AGOL item of a row that has just been retired.

    * **Tombstoned** → delete the item (:func:`unpublish`). The library
      file is gone, so there is nothing to keep it for.
    * **Deprecated** → check whether the layer is still used
      (:mod:`pipeline.agol_usage`): in an organisation web map, or
      requested in the last six months.

      - Not used → delete the item, as for a tombstoned row.
      - Used, or the check could not be completed → keep the item, give
        it AGOL's Deprecated badge, and set
        ``agol_removal_review_date`` to the next removal review. From
        that date the reconcile report asks the steward to delete the
        layer (``y2y agol-sync unpublish``) or snooze the decision.

    Keeping changes nothing else: ``sync_status`` and the link stay as
    they were, and the row is never pushed while it is deprecated.
    """
    from . import agol_usage, inventory_manager

    row = inventory_manager.get_dataset(db_path, dataset_id)
    if row is None:
        raise AgolError(f"dataset_id {dataset_id!r} not in catalogue")
    if row.get("status") != "deprecated":
        return unpublish(db_path, dataset_id, gis, config, actor=actor)

    agol_item_id = row.get("agol_item_id")
    if not agol_item_id:
        raise AgolError(
            f"row {dataset_id!r} has no agol_item_id; nothing to retire"
        )
    item = gis.content.get(agol_item_id)
    if item is None:
        # Already gone from AGOL: unpublish clears the link.
        return unpublish(db_path, dataset_id, gis, config, actor=actor)

    usage = agol_usage.check_usage(gis, item)
    if not usage.in_use:
        result = unpublish(db_path, dataset_id, gis, config, actor=actor)
        return result._replace(note=f"not in use ({usage.summary()}); {result.note}")

    review_date = next_removal_review_date(today)
    badge_problem = _set_deprecated_badge(item)
    sync_status = row.get("sync_status") or "unpublished"
    note = (
        f"kept on AGOL, still in use ({usage.summary()}). "
        + (
            "Marked Deprecated."
            if badge_problem is None
            else f"Could NOT set the Deprecated badge ({badge_problem}); "
                 f"set it by hand on the item's Settings tab."
        )
        + f" Removal review on {review_date}."
    )
    updates: dict[str, Any] = {"agol_removal_review_date": review_date}
    if badge_problem is not None:
        updates["internal_notes"] = _append_note(
            row.get("internal_notes"),
            f"[agol] could not set the Deprecated badge: {badge_problem}",
        )
    inventory_manager.update_dataset(db_path, dataset_id, updates)
    inventory_manager.append_changelog(
        db_path,
        timestamp=utc_now_iso(),
        action="metadata",
        dataset_id=dataset_id,
        actor=actor,
        path=row.get("file_path"),
        field_changed="agol_removal_review_date",
        old_value=None,
        new_value=review_date,
        detail=note,
    )
    return SyncResult(
        dataset_id=dataset_id,
        action="keep_deprecated",
        sync_status_before=sync_status,
        sync_status_after=sync_status,
        agol_item_id=agol_item_id,
        note=note,
    )


def snooze_removal_review(
    db_path: Path,
    dataset_id: str,
    *,
    actor: str,
    reason: str | None = None,
    today: Any = None,
) -> str:
    """Move a kept layer's removal review to the next review date.

    The "snooze for another six months" half of the review. Catalogue
    only: AGOL is not contacted. Returns the new date. Raises
    :class:`AgolError` if the row is not a deprecated dataset whose
    layer is being kept.
    """
    from datetime import date

    from . import inventory_manager

    row = inventory_manager.get_dataset(db_path, dataset_id)
    if row is None:
        raise AgolError(f"dataset_id {dataset_id!r} not in catalogue")
    if not is_kept_deprecated(row):
        raise AgolError(
            f"dataset {dataset_id!r} is not a deprecated dataset with a "
            f"layer kept on AGOL; there is no removal review to snooze"
        )
    old = str(row["agol_removal_review_date"])
    start = today or date.today()
    try:
        start = max(start, date.fromisoformat(old[:10]))
    except ValueError:
        pass
    new = next_removal_review_date(start)
    inventory_manager.update_dataset(
        db_path, dataset_id, {"agol_removal_review_date": new},
    )
    inventory_manager.append_changelog(
        db_path,
        timestamp=utc_now_iso(),
        action="metadata",
        dataset_id=dataset_id,
        actor=actor,
        path=row.get("file_path"),
        field_changed="agol_removal_review_date",
        old_value=old,
        new_value=new,
        detail=(
            f"removal review snoozed to {new}"
            + (f": {reason}" if reason else "")
        ),
    )
    return new


def try_auto_remove(
    db_path: Path,
    dataset_id: str,
    *,
    actor: str,
    trigger: str,
) -> SyncResult | None:
    """Best-effort AGOL removal fired after a row is retired.

    The counterpart of :func:`try_auto_push` for rows whose ``status``
    became ``deprecated`` or ``tombstoned`` while still linked to an
    AGOL item. Same contract: a no-op when ``Y2Y_AGOL_AUTO_PUSH=false``,
    never raises, and any AGOL failure is swallowed and audited. On
    failure the row keeps its ``agol_item_id``, so the next
    ``y2y reconcile`` retries the removal.

    A deprecated dataset whose layer is still in use is not deleted:
    it is kept with the Deprecated badge until the next removal review
    (:func:`retire_from_agol`).

    Returns the ``SyncResult`` from :func:`retire_from_agol` (check
    its ``error``; ``action`` is ``'keep_deprecated'`` when the layer
    was kept), or ``None`` when nothing was attempted or AGOL could
    not be reached.
    """
    from . import agol_config, inventory_manager
    from .utils import utc_now_iso

    try:
        config = agol_config.load_config()
    except Exception:
        return None
    if not config.auto_push:
        return None

    row = inventory_manager.get_dataset(db_path, dataset_id)
    if row is None or not is_due_for_removal(row):
        return None

    def _audit(detail: str) -> None:
        try:
            inventory_manager.append_changelog(
                db_path,
                timestamp=utc_now_iso(),
                action="metadata",
                dataset_id=dataset_id,
                actor=actor,
                path=str(row.get("file_path") or "—"),
                detail=detail,
            )
        except Exception:
            pass

    try:
        gis = get_gis(config)
    except Exception as exc:
        _audit(
            f"AGOL removal deferred after {trigger}: AGOL connection "
            f"unavailable ({exc.__class__.__name__}). Row is "
            f"status={row.get('status')!r} and still linked to "
            f"{row.get('agol_item_id')!r}; next `y2y agol-sync "
            f"reconcile` will remove it."
        )
        return None

    try:
        return retire_from_agol(db_path, dataset_id, gis, config, actor=actor)
    except Exception as exc:
        _audit(
            f"AGOL removal attempt after {trigger} failed: {exc}. Row "
            f"is still linked to {row.get('agol_item_id')!r}; next "
            f"`y2y reconcile` will retry."
        )
        return None


def try_auto_push(
    db_path: Path,
    dataset_id: str,
    *,
    library_root: Path,
    actor: str,
    trigger: str,
) -> SyncResult | None:
    """Best-effort AGOL push fired after a catalogue mutation.

    The auto-sync contract (see DESIGN.md §15) is:

    * Catalogue mutations always succeed independent of AGOL state —
      the catalogue is the source of truth.
    * If ``Y2Y_AGOL_AUTO_PUSH=false`` (env-var, default ``true``), the
      hook is a no-op.
    * Otherwise, attempt to load the AGOL config + open a GIS
      connection + run ``push()``. Any failure (no profile yet,
      offline, AGOL 5xx, validation error) is **swallowed**. The
      catalogue stays in its post-mutation state (``sync_status``
      already marked ``pending_push`` by ``_maybe_mark_dirty`` if it
      was ``clean``); a follow-up ``y2y reconcile`` or
      ``push --all-dirty`` retries it.
    * On any non-trivial failure we append a structured ``metadata``
      changelog entry so the audit trail records *why* the auto-push
      didn't land.

    Returns the ``SyncResult`` on a successful push, or ``None`` for
    any of: auto-push disabled, row not pushable, AGOL contact failed.

    Never raises — the catalogue mutation that triggered this hook
    is already committed and must not be undone by an AGOL failure.
    """
    from . import agol_config, inventory_manager
    from .utils import utc_now_iso

    # --- check config + row state without touching AGOL --------------
    try:
        config = agol_config.load_config()
    except Exception:
        # Config malformed → silently skip auto-push. The steward will
        # hit the explicit `y2y agol-sync` command and get a real error.
        return None

    if not config.auto_push:
        return None

    row = inventory_manager.get_dataset(db_path, dataset_id)
    if row is None:
        return None
    if is_due_for_removal(row):
        # Retired (deprecated / tombstoned) but still on AGOL: the
        # sync action for this row is removal, not a push.
        return try_auto_remove(
            db_path, dataset_id, actor=actor, trigger=trigger,
        )
    if row.get("status") != "active":
        return None
    sync_status = row.get("sync_status") or "unpublished"
    if sync_status not in _AUTO_PUSHABLE_STATUSES:
        return None

    # If the row has no agol_format pinned yet, there's nothing
    # meaningful to publish; skip silently.
    if not row.get("agol_format"):
        return None

    # --- open GIS + attempt push (best-effort) -----------------------
    try:
        gis = get_gis(config)
    except Exception as exc:
        # No profile, expired tokens, offline — write a single
        # changelog note and return. We don't spam every mutation;
        # one note per attempt is enough.
        try:
            inventory_manager.append_changelog(
                db_path,
                timestamp=utc_now_iso(),
                action="metadata",
                dataset_id=dataset_id,
                actor=actor,
                path=str(row.get("file_path") or "—"),
                detail=(
                    f"auto-push deferred after {trigger}: AGOL connection "
                    f"unavailable ({exc.__class__.__name__}). Row stays "
                    f"sync_status={sync_status!r}; next "
                    f"`y2y reconcile` will retry."
                ),
            )
        except Exception:
            pass
        return None

    try:
        result = push(
            db_path, dataset_id, gis, config,
            library_root=library_root, actor=actor,
        )
        return result
    except Exception as exc:
        # Push failed mid-flight (AGOL 5xx, validation error, etc.).
        # The row's sync_status is whatever push() left it as; we
        # just write an audit note.
        try:
            inventory_manager.append_changelog(
                db_path,
                timestamp=utc_now_iso(),
                action="metadata",
                dataset_id=dataset_id,
                actor=actor,
                path=str(row.get("file_path") or "—"),
                detail=(
                    f"auto-push attempt after {trigger} failed: {exc}. "
                    f"Steward action: re-run `y2y agol-sync push "
                    f"{dataset_id}` to surface the error directly, or "
                    f"`y2y reconcile` to retry in a batch."
                ),
            )
        except Exception:
            pass
        return None


# ----------------------------------------------------------------------------
# Adoption (Phase C)
# ----------------------------------------------------------------------------

# Field-by-field comparison for adoption. Each tuple is
# (catalogue_field, agol_attribute, comparator) where comparator(cat, agol)
# returns True if the values match. Order matters only for the
# reported diff sequence (titles first, then snippet, etc.).
# ---- HTML semantic-equivalence helpers (Phase D.4) -------------------------
#
# Background: AGOL stores HTML in description / accessInformation /
# licenseInfo natively; the catalogue stores plain text. Pushing plain
# text → AGOL → AGOL's own save wraps it in <p>...</p> → next pull
# diffs it as drift. That false-positive shows up on every clean push
# the moment AGOL touches the item. These helpers normalise both
# sides for comparison so structural-only HTML wrapping is treated as
# semantically equivalent to bare text. See pipeline/schema.sql's
# "Future work: rich text vs plain text" block for the decision
# rationale (Track 1, 2026-05-28).

import re
from html import unescape
from html.parser import HTMLParser

# Tags whose presence is purely structural — stripping them and
# keeping the text content yields the same meaning. <span> is in
# here because the Map Viewer rich-text editor emits bare class-less
# <span>s as wrapping noise.
_STRUCTURAL_HTML_TAGS: frozenset[str] = frozenset({
    "p", "br", "div", "span",
})

_WHITESPACE_RUN_RE = re.compile(r"\s+")


class _StructuralStripper(HTMLParser):
    """HTML parser that strips structural tags and records whether
    any non-structural ("meaningful") tags were present.

    ``get_text()`` returns the concatenated text content with
    whitespace collapsed. ``has_meaningful_tags`` is True iff the
    input contained any tag NOT in ``_STRUCTURAL_HTML_TAGS`` — that
    signals rich content (links, lists, images, formatting) the
    plain-text catalogue can't faithfully represent.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self.has_meaningful_tags: bool = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _STRUCTURAL_HTML_TAGS:
            self.has_meaningful_tags = True
        # Always insert a whitespace boundary so adjacent
        # <p>X</p><p>Y</p> becomes "X Y" not "XY". The whitespace
        # collapse at the end folds runs of spaces.
        self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        self._parts.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # <br/>, <img/> etc.
        if tag not in _STRUCTURAL_HTML_TAGS:
            self.has_meaningful_tags = True
        self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def get_text(self) -> str:
        return _WHITESPACE_RUN_RE.sub(" ", "".join(self._parts)).strip()


def _normalise_and_classify(text: Any) -> tuple[str, bool]:
    """Return ``(normalised_text, has_meaningful_tags)`` for one side.

    Normalisation: HTML entities decoded (``&amp;`` → ``&``,
    ``&mdash;`` → ``—``), structural-only tags stripped, whitespace
    collapsed, trimmed. ``has_meaningful_tags`` is True if the input
    carried any tag outside ``_STRUCTURAL_HTML_TAGS`` — used by the
    diff to flag rich content drift even when normalised text matches.

    Tolerates ``None`` / empty string (→ ``("", False)``) and
    HTML-parser exceptions on malformed input (returns the raw
    stripped string with ``has_meaningful_tags=False`` so a parse
    failure errs on the side of "treat as plain text").
    """
    if text is None or text == "":
        return "", False
    raw = str(text)
    try:
        parser = _StructuralStripper()
        parser.feed(raw)
        parser.close()
        return parser.get_text(), parser.has_meaningful_tags
    except Exception:
        return _WHITESPACE_RUN_RE.sub(" ", unescape(raw)).strip(), False


def _texts_semantically_equal(catalogue: Any, agol: Any) -> bool:
    """Compare a rich-text field across catalogue ↔ AGOL.

    Equivalence rules (Track 1, schema.sql future-work block):

    * Both sides normalised: structural tags stripped, entities
      decoded, whitespace collapsed. If the normalised forms differ,
      the field has drifted.
    * If the normalised forms match BUT one side carries meaningful
      tags (``<a href>``, ``<ul>``, etc.) and the other doesn't,
      the steward can't faithfully represent the AGOL content in the
      plain catalogue → flag as drift.
    * If both sides carry meaningful tags AND the normalised text
      matches, fall back to entity-decoded whitespace-collapsed
      raw-string comparison so attribute differences (``<a href="x">``
      vs ``<a href="y">``) register as drift.
    """
    cat_norm, cat_rich = _normalise_and_classify(catalogue)
    agol_norm, agol_rich = _normalise_and_classify(agol)
    if cat_norm != agol_norm:
        return False
    if cat_rich != agol_rich:
        return False
    if cat_rich and agol_rich:
        # Both rich; compare raw forms (entity-decoded + whitespace-
        # collapsed) so attribute differences count.
        cat_raw = _WHITESPACE_RUN_RE.sub(" ", unescape(str(catalogue or ""))).strip()
        agol_raw = _WHITESPACE_RUN_RE.sub(" ", unescape(str(agol or ""))).strip()
        return cat_raw == agol_raw
    return True


def _normalise_category(cat: Any) -> str:
    """Strip AGOL's ``/Categories/`` path prefix for diff comparison.

    AGOL stores content categories as paths from the org's category-
    schema root, prefixed with ``/Categories/`` (the well-known root
    name the org uses). The pipeline sends bare display names via
    :func:`compute_item_properties`. Without normalisation, every
    just-pushed item appears to diff on next pull (prefixed-vs-bare).

    Esri's API docs reference both ``/Categories/`` and ``/categories/``
    casings; we strip case-insensitively. Hierarchical paths (e.g.
    ``/Categories/Region/Subregion``) keep their inner path so the
    set comparison still catches structurally different categories.
    Y2Y's typology is flat (no hierarchy on either side), so a bare
    leaf name is the canonical form for both sides.
    """
    s = (str(cat) if cat is not None else "").strip()
    if s.lower().startswith("/categories/"):
        return s[len("/categories/"):]
    return s.lstrip("/")


def _category_set(values: Any) -> set[str]:
    """Return a normalised set of category leaf names.

    Handles None, list, tuple, or single-value inputs. Empty
    strings (after normalisation) are dropped — a stray "" should
    never count as a category.
    """
    if values is None:
        return set()
    if isinstance(values, (str, bytes)):
        values = [values]
    out: set[str] = set()
    for v in values:
        norm = _normalise_category(v)
        if norm:
            out.add(norm)
    return out


def _tag_set(value: Any) -> set[str]:
    """Normalise a tags value to a set for set-equality comparison.

    Catalogue stores tags as a ``;``-delimited string. AGOL exposes
    ``item.tags`` as a list. Lowercase nothing — case matters for
    AGOL search. The catalogue's "no tags" marker (``NA``) counts as
    no tags, so it equals an AGOL item with an empty tag list.
    """
    return set(steward_fields.tags_for_agol(value))


def _diff_adoption_fields(
    row: dict[str, Any], item: Any,
) -> list[tuple[str, Any, Any]]:
    """Return per-field (field_name, agol_value, catalogue_value) diffs.

    Empty list means the AGOL item matches the catalogue's intended
    state field-for-field. A non-empty list means at least one field
    drifted — adoption marks the row 'conflict' and the steward
    resolves via Phase D pull.

    Diff semantics:

    * Strings: stripped, normalise None → '' so 'no value' on either
      side compares equal to '' on the other.
    * Tags: set-equality (order-independent, whitespace-trimmed).
    * Categories: list-equality after normalising AGOL's list to a
      single canonical display name.
    """
    diffs: list[tuple[str, Any, Any]] = []
    expected = compute_item_properties(row)

    def _str(v: Any) -> str:
        return (v or "").strip() if isinstance(v, (str, type(None))) else str(v).strip()

    # Title
    cat_title = _str(expected.get("title"))
    agol_title = _str(getattr(item, "title", None))
    if cat_title != agol_title:
        diffs.append(("title", agol_title, cat_title))

    # Snippet (summary)
    cat_snippet = _str(expected.get("snippet"))
    agol_snippet = _str(getattr(item, "snippet", None))
    if cat_snippet != agol_snippet:
        diffs.append(("snippet", agol_snippet, cat_snippet))

    # Description: the catalogue holds text with simple formatting
    # marks, AGOL holds HTML. AGOL's HTML is converted to marks before
    # comparing (pipeline/rich_text.py), so the many ways AGOL's editor
    # spells the same formatting are not drift. The AGOL side of the
    # diff is given in marks form: that is what `pull --accept` stores
    # and what the steward reads in the spreadsheet.
    cat_desc_raw = row.get("description")
    agol_desc_raw = getattr(item, "description", None)
    if not rich_text.matches_agol(cat_desc_raw, agol_desc_raw):
        diffs.append((
            "description",
            rich_text.html_to_marks(agol_desc_raw)[0],
            _str(cat_desc_raw),
        ))

    # Tags — set-equality.
    cat_tags = _tag_set(expected.get("tags"))
    agol_tags = _tag_set(getattr(item, "tags", None))
    if cat_tags != agol_tags:
        diffs.append(("tags", sorted(agol_tags), sorted(cat_tags)))

    # Access information (acknowledgements) — HTML-permitting on AGOL.
    cat_access_raw = expected.get("accessInformation")
    agol_access_raw = getattr(item, "accessInformation", None)
    if not _texts_semantically_equal(cat_access_raw, agol_access_raw):
        diffs.append((
            "accessInformation",
            _str(agol_access_raw),
            _str(cat_access_raw),
        ))

    # License info (terms_of_use) — HTML-permitting on AGOL.
    cat_license_raw = expected.get("licenseInfo")
    agol_license_raw = getattr(item, "licenseInfo", None)
    if not _texts_semantically_equal(cat_license_raw, agol_license_raw):
        diffs.append((
            "licenseInfo",
            _str(agol_license_raw),
            _str(cat_license_raw),
        ))

    # Categories — set-equality after stripping AGOL's '/Categories/'
    # path prefix on both sides. The pipeline sends bare display
    # names; AGOL stores '/Categories/<name>'. Without normalisation
    # every just-pushed item would diff on next pull. Raw values are
    # preserved in the diff output so the steward sees AGOL's actual
    # path form and can recognise stale-category drift (e.g. an
    # AGOL category that no longer exists in the org schema after
    # `init-categories` rewrote it).
    #
    # When AGOL has more than one categories entry (steward manually
    # added one in the Map Viewer UI), the diff label gets an
    # explicit "(multi-category on AGOL)" annotation so the steward
    # recognises that pull --reject will collapse AGOL back to the
    # single catalogue value (per the single-category invariant —
    # see schema.sql at `category`).
    cat_cats_raw = list(expected.get("categories") or [])
    agol_cats_raw = list(getattr(item, "categories", None) or [])
    if _category_set(cat_cats_raw) != _category_set(agol_cats_raw):
        field_label = "categories"
        if len(agol_cats_raw) > 1:
            field_label = "categories (multi-category on AGOL)"
        diffs.append((field_label, agol_cats_raw, cat_cats_raw))

    return diffs


def adopt_row(
    db_path: Path,
    dataset_id: str,
    gis,
    config: AgolConfig,
    *,
    actor: str,
) -> SyncResult:
    """Adopt one row under sync management.

    Pre-condition: the row has ``agol_item_id`` set and
    ``sync_status='unpublished'`` (a "pre-existing AGOL item" that
    was published manually before this integration existed). Post-
    adoption the row is either ``'clean'`` (no drift) or
    ``'conflict'`` (drift; Phase D pull resolves), and is now
    under bidirectional sync management.

    Adoption never mutates AGOL. It only reads the AGOL item and
    updates the catalogue's sync-state columns + writes a
    changelog entry. Steward decides direction at conflict
    resolution via ``y2y agol-sync pull <id>``.

    Raises ``AgolError`` if the row isn't in adoption-eligible
    state, or if the AGOL connection fails outright (Item-missing
    is handled in-band by marking sync_status='error').
    """
    row = inventory_manager.get_dataset(db_path, dataset_id)
    if row is None:
        raise AgolError(f"row {dataset_id!r} not in catalogue")
    sync_status_before = row.get("sync_status") or "unpublished"
    agol_item_id = row.get("agol_item_id")
    if not agol_item_id:
        raise AgolError(
            f"row {dataset_id!r} has no agol_item_id; nothing to adopt"
        )
    if sync_status_before != "unpublished":
        raise AgolError(
            f"row {dataset_id!r} sync_status is {sync_status_before!r}; "
            f"only 'unpublished' rows are eligible for adoption"
        )

    # Fetch the AGOL item. ``gis.content.get()`` returns ``None`` if
    # the item doesn't exist on AGOL.
    item = gis.content.get(agol_item_id)
    now = utc_now_iso()
    if item is None:
        # AGOL item is gone (deleted out-of-band). Mark error so the
        # steward can decide: re-push from catalogue or unpublish.
        msg = (
            f"AGOL item {agol_item_id!r} no longer exists "
            f"(deleted out-of-band?). Use `y2y agol-sync unpublish "
            f"{dataset_id}` to clear the catalogue link, or "
            f"`y2y agol-sync push {dataset_id}` to re-create."
        )
        inventory_manager.update_dataset(
            db_path, dataset_id,
            {"sync_status": "error",
             "internal_notes": _append_note(row.get("internal_notes"), f"[agol] adoption: {msg}")},
        )
        inventory_manager.append_changelog(
            db_path,
            timestamp=now,
            action="metadata",
            dataset_id=dataset_id,
            actor=actor,
            path=row.get("file_path"),
            field_changed="sync_status",
            old_value="unpublished",
            new_value="error",
            detail=f"adoption failed: {msg}",
        )
        return SyncResult(
            dataset_id=dataset_id,
            action="adopt",
            sync_status_before=sync_status_before,
            sync_status_after="error",
            agol_item_id=agol_item_id,
            note=msg,
            error=msg,
        )

    diffs = _diff_adoption_fields(row, item)
    # AGOL-side "created" timestamp gives us a reasonable
    # agol_published_at. Falls back to now if not exposed.
    agol_published_at = (
        getattr(item, "created", None) or now
    )
    # ``created`` on arcgis SDK Items is a Unix epoch millisecond
    # integer. Convert to ISO-8601 Z form if needed.
    if isinstance(agol_published_at, (int, float)):
        from datetime import datetime, timezone
        agol_published_at = datetime.fromtimestamp(
            agol_published_at / 1000, tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

    if not diffs:
        # Clean adoption — AGOL matches catalogue.
        inventory_manager.update_dataset(
            db_path, dataset_id,
            {
                "sync_status": "clean",
                "last_synced_at": now,
                # Only set agol_published_at if not already populated;
                # don't overwrite a prior value (e.g. from a past push).
                **({"agol_published_at": agol_published_at}
                   if not row.get("agol_published_at") else {}),
            },
        )
        inventory_manager.append_changelog(
            db_path,
            timestamp=now,
            action="metadata",
            dataset_id=dataset_id,
            actor=actor,
            path=row.get("file_path"),
            field_changed="sync_status",
            old_value="unpublished",
            new_value="clean",
            detail=(
                f"adopted: AGOL item {agol_item_id!r} matches catalogue "
                f"field-for-field. Now under sync management."
            ),
        )
        return SyncResult(
            dataset_id=dataset_id,
            action="adopt",
            sync_status_before=sync_status_before,
            sync_status_after="clean",
            agol_item_id=agol_item_id,
            note=f"adopted (no drift)",
        )

    # Conflict — AGOL drifted from catalogue. Steward resolves via
    # Phase D pull. Diff summary lands in changelog as a structured
    # multi-line note so the diff is recoverable.
    diff_lines = [
        f"  {field}: AGOL={agol_val!r}  catalogue={cat_val!r}"
        for field, agol_val, cat_val in diffs
    ]
    diff_summary = "\n".join(diff_lines)
    detail = (
        f"adopted with conflict: AGOL item {agol_item_id!r} has "
        f"{len(diffs)} field(s) that disagree with the catalogue. "
        f"Steward resolves via `y2y agol-sync pull {dataset_id}` "
        f"(Phase D). Diff:\n{diff_summary}"
    )
    inventory_manager.update_dataset(
        db_path, dataset_id,
        {
            "sync_status": "conflict",
            "last_synced_at": now,
            **({"agol_published_at": agol_published_at}
               if not row.get("agol_published_at") else {}),
        },
    )
    inventory_manager.append_changelog(
        db_path,
        timestamp=now,
        action="metadata",
        dataset_id=dataset_id,
        actor=actor,
        path=row.get("file_path"),
        field_changed="sync_status",
        old_value="unpublished",
        new_value="conflict",
        detail=detail,
    )
    return SyncResult(
        dataset_id=dataset_id,
        action="adopt",
        sync_status_before=sync_status_before,
        sync_status_after="conflict",
        agol_item_id=agol_item_id,
        note=f"adopted with conflict ({len(diffs)} field(s) drifted)",
    )


def _append_note(prior: str | None, addition: str) -> str:
    """Append ``addition`` to ``prior`` (or use ``addition`` if empty)."""
    prior = (prior or "").strip()
    if not prior:
        return addition
    return f"{prior}\n{addition}"


# ----------------------------------------------------------------------------
# Pull + conflict resolution (Phase D)
# ----------------------------------------------------------------------------

# sync_status values from which pull() is a meaningful operation.
# Pulling from 'unpublished' is nonsensical (no AGOL item to pull from)
# and from 'pending_push' / 'error' would clobber pending catalogue work
# the steward hasn't decided to discard.
_PULLABLE_STATUSES: frozenset[str] = frozenset({
    "clean", "pending_pull", "conflict",
})

# Map of AGOL-side field name → catalogue column. Used by pull --accept
# to absorb AGOL values into the catalogue. ``categories`` is
# intentionally absent — the catalogue's ``category`` column is
# filesystem-bound (folder location dictates it), and changing it
# requires `y2y rename`, not a metadata pull.
_AGOL_FIELD_TO_CATALOGUE_COLUMN: dict[str, str] = {
    "title": "title",
    "snippet": "summary",
    "description": "description",
    "tags": "tags",
    "accessInformation": "acknowledgements",
    "licenseInfo": "terms_of_use",
}


def detect_pull_candidates(
    db_path: Path, gis, config: AgolConfig,
) -> list[PullCandidate]:
    """Read-only scan for rows where AGOL has drifted from the catalogue.

    For every ``status='active'``, ``sync_status='clean'`` row with an
    ``agol_item_id``, queries AGOL's ``modified`` timestamp. Returns
    the rows where ``modified > last_synced_at`` — i.e. AGOL has been
    touched since the last sync, and a pull is warranted.

    Mirrors what :func:`reconcile_bidirectional` does as a side effect
    (flipping flagged rows to ``pending_pull``); this read-only
    variant just surfaces the list so callers can preview without
    mutating the catalogue.
    """
    from . import inventory_manager

    candidates: list[PullCandidate] = []
    rows = [
        r for r in inventory_manager.load_inventory(db_path)
        if r.get("status") == "active"
        and r.get("sync_status") == "clean"
        and r.get("agol_item_id")
    ]
    for row in rows:
        try:
            item = gis.content.get(row["agol_item_id"])
        except Exception:
            continue
        if item is None:
            continue
        modified_iso = _agol_modified_iso(item)
        last_synced = row.get("last_synced_at")
        if (
            modified_iso is not None
            and last_synced is not None
            and modified_iso > last_synced
        ):
            candidates.append(PullCandidate(
                dataset_id=row["dataset_id"],
                agol_item_id=row["agol_item_id"],
                title=row.get("title") or "",
                last_synced_at=last_synced,
                agol_modified_at=modified_iso,
            ))
    return candidates


def pull(
    db_path: Path,
    dataset_id: str,
    gis,
    config: AgolConfig,
    *,
    library_root: Path,
    actor: str,
    resolution: str | None = None,
) -> SyncResult:
    """Resolve catalogue ↔ AGOL drift for one row.

    Three modes, gated by ``resolution``:

    * ``None`` (default — *surface mode*): fetch the AGOL item, diff
      it against the catalogue, log the structured diff to the
      changelog, and mark ``sync_status='conflict'``. No fields are
      changed on either side. The steward reviews the diff and
      re-runs ``pull`` with an explicit resolution.
    * ``'accept_agol'``: absorb AGOL's values for the drifted text
      fields (title, summary, description, tags, acknowledgements,
      terms_of_use) into the catalogue. The ``categories`` diff is
      skipped with an internal_notes annotation — the catalogue's
      category is filesystem-bound. Marks ``sync_status='clean'``.
    * ``'reject_agol'``: re-push catalogue values to AGOL,
      overwriting whatever drifted there. Flips the row to
      ``sync_status='pending_push'`` first so ``push()`` accepts it,
      then delegates to ``push()`` which handles all the bookkeeping.

    Valid starting states: ``clean`` / ``pending_pull`` / ``conflict``.
    Any other state raises ``AgolError``.

    The "no-drift" case (catalogue ↔ AGOL already match) is treated
    as a successful pull regardless of resolution mode — marks the
    row clean and bumps ``last_synced_at`` so the steward gets a
    clear "nothing to do, sync state confirmed" outcome.
    """
    from . import inventory_manager
    from .utils import utc_now_iso

    row = inventory_manager.get_dataset(db_path, dataset_id)
    if row is None:
        raise AgolError(f"dataset_id {dataset_id!r} not in catalogue")
    if row.get("status") != "active":
        raise AgolError(
            f"refusing to pull {dataset_id!r}: status is "
            f"{row.get('status')!r}, not 'active'"
        )

    sync_status_before = row.get("sync_status") or "unpublished"
    if sync_status_before not in _PULLABLE_STATUSES:
        raise AgolError(
            f"refusing to pull {dataset_id!r}: sync_status is "
            f"{sync_status_before!r}; pull requires clean / pending_pull "
            f"/ conflict. (For 'pending_push' / 'error' use push first; "
            f"for 'unpublished' there's nothing on AGOL to pull from.)"
        )

    agol_item_id = row.get("agol_item_id")
    if not agol_item_id:
        raise AgolError(
            f"row {dataset_id!r} has no agol_item_id; nothing to pull"
        )

    if resolution not in (None, "accept_agol", "reject_agol"):
        raise AgolError(
            f"unknown pull resolution {resolution!r}. "
            f"Expected one of: None, 'accept_agol', 'reject_agol'."
        )

    # --- fetch AGOL item ---------------------------------------------
    item = gis.content.get(agol_item_id)
    now = utc_now_iso()
    if item is None:
        msg = (
            f"AGOL item {agol_item_id!r} no longer exists "
            f"(deleted out-of-band?). Use `y2y agol-sync unpublish "
            f"{dataset_id}` to clear the catalogue link, or "
            f"`y2y agol-sync push {dataset_id}` to re-create."
        )
        inventory_manager.update_dataset(
            db_path, dataset_id,
            {"sync_status": "error",
             "internal_notes": _append_note(
                 row.get("internal_notes"), f"[agol] pull: {msg}"
             )},
        )
        inventory_manager.append_changelog(
            db_path,
            timestamp=now,
            action="metadata",
            dataset_id=dataset_id,
            actor=actor,
            path=row.get("file_path"),
            field_changed="sync_status",
            old_value=sync_status_before,
            new_value="error",
            detail=f"pull failed: {msg}",
        )
        return SyncResult(
            dataset_id=dataset_id,
            action="pull",
            sync_status_before=sync_status_before,
            sync_status_after="error",
            agol_item_id=agol_item_id,
            note=msg,
            error=msg,
        )

    diffs = _diff_adoption_fields(row, item)

    # --- no-drift short-circuit --------------------------------------
    if not diffs:
        inventory_manager.update_dataset(
            db_path, dataset_id,
            {"sync_status": "clean", "last_synced_at": now},
        )
        inventory_manager.append_changelog(
            db_path,
            timestamp=now,
            action="metadata",
            dataset_id=dataset_id,
            actor=actor,
            path=row.get("file_path"),
            field_changed="sync_status",
            old_value=sync_status_before,
            new_value="clean",
            detail=(
                f"pull confirmed: AGOL item {agol_item_id!r} matches "
                f"catalogue field-for-field. No changes required."
            ),
        )
        return SyncResult(
            dataset_id=dataset_id,
            action="pull",
            sync_status_before=sync_status_before,
            sync_status_after="clean",
            agol_item_id=agol_item_id,
            note="no drift; sync state confirmed",
        )

    # --- surface mode (no resolution) → mark conflict ---------------
    diff_lines = [
        f"  {field}: AGOL={agol_val!r}  catalogue={cat_val!r}"
        for field, agol_val, cat_val in diffs
    ]
    diff_summary = "\n".join(diff_lines)

    if resolution is None:
        detail = (
            f"pull surfaced {len(diffs)} field diff(s) between AGOL item "
            f"{agol_item_id!r} and the catalogue. Steward resolves with "
            f"`y2y agol-sync pull {dataset_id} --accept` (catalogue "
            f"absorbs AGOL) or `--reject` (re-push catalogue to AGOL). "
            f"Diff:\n{diff_summary}"
        )
        inventory_manager.update_dataset(
            db_path, dataset_id, {"sync_status": "conflict"},
        )
        inventory_manager.append_changelog(
            db_path,
            timestamp=now,
            action="metadata",
            dataset_id=dataset_id,
            actor=actor,
            path=row.get("file_path"),
            field_changed="sync_status",
            old_value=sync_status_before,
            new_value="conflict",
            detail=detail,
        )
        return SyncResult(
            dataset_id=dataset_id,
            action="pull",
            sync_status_before=sync_status_before,
            sync_status_after="conflict",
            agol_item_id=agol_item_id,
            note=f"surfaced conflict ({len(diffs)} field(s) drifted)",
        )

    # --- reject_agol → re-push catalogue to AGOL ---------------------
    if resolution == "reject_agol":
        # push() refuses pending_pull / conflict status; flip to
        # pending_push so it accepts the row. The push itself sets
        # sync_status='clean' on success.
        inventory_manager.update_dataset(
            db_path, dataset_id, {"sync_status": "pending_push"},
        )
        inventory_manager.append_changelog(
            db_path,
            timestamp=now,
            action="metadata",
            dataset_id=dataset_id,
            actor=actor,
            path=row.get("file_path"),
            field_changed="sync_status",
            old_value=sync_status_before,
            new_value="pending_push",
            detail=(
                f"pull --reject: catalogue is authoritative; re-pushing "
                f"to overwrite AGOL drift. Diff being overwritten:\n"
                f"{diff_summary}"
            ),
        )
        try:
            return push(
                db_path, dataset_id, gis, config,
                library_root=library_root, actor=actor,
                overwrite_agol_edits=True,
            )
        except AgolError as exc:
            # Push failed — leave row at pending_push so retry/reconcile
            # picks it up. Re-raise so the steward sees the failure.
            raise AgolError(
                f"pull --reject for {dataset_id!r}: row flipped to "
                f"pending_push but push failed: {exc}. Row stays at "
                f"pending_push; retry with `y2y agol-sync push "
                f"{dataset_id}` or `y2y reconcile`."
            ) from exc

    # --- accept_agol → absorb AGOL values into the catalogue --------
    assert resolution == "accept_agol"  # caught above otherwise

    updates: dict[str, Any] = {"sync_status": "clean", "last_synced_at": now}
    absorbed: list[str] = []
    skipped: list[str] = []
    for field, agol_val, _cat_val in diffs:
        # The diff label for categories may carry a parenthetical
        # annotation (e.g. "categories (multi-category on AGOL)") —
        # match on the leading word so both forms are skipped.
        if field == "categories" or field.startswith("categories "):
            skipped.append(
                "categories (filesystem-bound — use `y2y rename` to "
                "move the file to a different category folder; "
                "pull --reject re-pushes to restore single-category "
                "invariant if AGOL has extras)"
            )
            continue
        column = _AGOL_FIELD_TO_CATALOGUE_COLUMN.get(field)
        if column is None:
            skipped.append(f"{field} (no catalogue column mapping)")
            continue
        if field == "tags":
            # AGOL exposes tags as a sorted list (from _diff_adoption_fields);
            # catalogue stores them as ';'-delimited strings.
            # An AGOL item with no tags is stored as the NA marker.
            agol_tags = steward_fields.tags_for_agol(agol_val)
            updates[column] = (
                steward_fields.normalize_tags(agol_tags) if agol_tags
                else steward_fields.NO_TAGS_MARKER
            )
        else:
            updates[column] = agol_val
        absorbed.append(f"{column} ← AGOL.{field}")

    if skipped:
        note_addition = (
            f"[agol pull --accept @ {now}] absorbed AGOL values for "
            f"{len(absorbed)} field(s); skipped {len(skipped)}: "
            f"{'; '.join(skipped)}"
        )
        updates["internal_notes"] = _append_note(
            row.get("internal_notes"), note_addition,
        )

    # The description comes back as text with formatting marks (the
    # diff already carries it in that form). AGOL may hold styling that
    # marks cannot keep, or spell the formatting its own way, so the
    # cleaned version is sent back: both sides then match exactly and
    # nothing disappears by surprise on a later push.
    dropped: list[str] = []
    resend_failed: str | None = None
    if "description" in updates:
        dropped = rich_text.html_to_marks(
            getattr(item, "description", None)
        )[1]
        try:
            item.update(item_properties={
                "description": rich_text.marks_to_html(updates["description"]),
            })
            updates["last_synced_at"] = utc_now_iso()
        except Exception as exc:
            # The catalogue write below still happens. The row waits as
            # pending_push and the next push sends the cleaned text.
            resend_failed = f"{exc.__class__.__name__}: {exc}"
            updates["sync_status"] = "pending_push"

    inventory_manager.update_dataset(db_path, dataset_id, updates)
    detail = (
        f"pull --accept: catalogue absorbed {len(absorbed)} drifted "
        f"field(s) from AGOL item {agol_item_id!r}"
        + (f"; skipped {len(skipped)} non-absorbable diff(s)" if skipped else "")
        + f". Per-field absorption: {'; '.join(absorbed) or '(none)'}.\n"
        + (
            "Description styling removed (the catalogue cannot hold it): "
            f"{', '.join(dropped)}.\n" if dropped else ""
        )
        + (
            "Could not send the cleaned description back to AGOL "
            f"({resend_failed}); row left pending_push.\n"
            if resend_failed else ""
        )
        + f"Original diff:\n{diff_summary}"
    )
    inventory_manager.append_changelog(
        db_path,
        timestamp=now,
        action="metadata",
        dataset_id=dataset_id,
        actor=actor,
        path=row.get("file_path"),
        field_changed="sync_status",
        old_value=sync_status_before,
        new_value=updates["sync_status"],
        detail=detail,
    )
    return SyncResult(
        dataset_id=dataset_id,
        action="pull",
        sync_status_before=sync_status_before,
        sync_status_after=updates["sync_status"],
        agol_item_id=agol_item_id,
        note=(
            f"absorbed {len(absorbed)} field(s) from AGOL"
            + (f"; skipped {len(skipped)}" if skipped else "")
            + (
                f"; description styling removed: {', '.join(dropped)}"
                if dropped else ""
            )
            + (
                "; the cleaned description could not be sent back to "
                "ArcGIS Online yet, the next push will send it"
                if resend_failed else ""
            )
        ),
    )


class AcceptPreview(NamedTuple):
    """What ``pull --accept`` would do to one row, before it does it."""

    dataset_id: str
    title: str
    fields: list[str]            # AGOL field names that differ
    dropped_styling: list[str]   # description styling that would be removed
    error: str | None = None


def preview_accept(
    db_path: Path, gis, dataset_ids: list[str] | None = None,
) -> list[AcceptPreview]:
    """Read-only look at what accepting AGOL's edits would change.

    With ``dataset_ids`` it covers those rows; without, every active
    row waiting on a pull (``pending_pull`` or ``conflict``). Nothing is
    written to the catalogue or to AGOL. The CLI shows the result, with
    the styling each description would lose, before asking the steward
    to confirm.
    """
    from . import inventory_manager

    if dataset_ids is None:
        rows = [
            r for r in inventory_manager.load_inventory(db_path)
            if r.get("status") == "active"
            and r.get("sync_status") in ("pending_pull", "conflict")
        ]
    else:
        rows = []
        for did in dataset_ids:
            row = inventory_manager.get_dataset(db_path, did)
            if row is None:
                raise AgolError(f"dataset_id {did!r} not in catalogue")
            rows.append(row)

    previews: list[AcceptPreview] = []
    for row in rows:
        did = row["dataset_id"]
        title = row.get("title") or did
        try:
            item = (
                gis.content.get(row["agol_item_id"])
                if row.get("agol_item_id") else None
            )
        except Exception as exc:
            previews.append(AcceptPreview(
                did, title, [], [],
                error=f"could not read the ArcGIS Online item: {exc}",
            ))
            continue
        if item is None:
            previews.append(AcceptPreview(
                did, title, [], [],
                error="the ArcGIS Online item no longer exists",
            ))
            continue
        diffs = _diff_adoption_fields(row, item)
        fields = [field for field, _agol, _cat in diffs]
        dropped: list[str] = []
        if "description" in fields:
            dropped = rich_text.html_to_marks(
                getattr(item, "description", None)
            )[1]
        previews.append(AcceptPreview(did, title, fields, dropped))
    return previews


def pull_all_pending(
    db_path: Path,
    gis,
    config: AgolConfig,
    *,
    library_root: Path,
    actor: str,
    resolution: str | None = None,
) -> list[SyncResult]:
    """Surface diffs for every ``pending_pull`` row.

    With ``resolution='accept_agol'`` it instead accepts AGOL's edits
    for every row waiting on a pull, ``conflict`` rows included (the
    CLI asks the steward to confirm first; see :func:`preview_accept`).

    Iterates all ``status='active'``, ``sync_status='pending_pull'``
    rows and calls ``pull()`` with no resolution, so each gets its
    diff logged + marked ``conflict``. Per-row failures are captured
    as error-flavoured ``SyncResult`` entries — the batch never
    aborts. The steward then runs ``y2y agol-sync pull <id> --accept``
    or ``--reject`` for each conflict surfaced.

    Returns the list of outcomes in catalogue order.
    """
    from . import inventory_manager

    rows = [
        r for r in inventory_manager.load_inventory(db_path)
        if r.get("status") == "active"
        and r.get("sync_status") in (
            ("pending_pull", "conflict") if resolution else ("pending_pull",)
        )
    ]
    results: list[SyncResult] = []
    for row in rows:
        did = row["dataset_id"]
        try:
            result = pull(
                db_path, did, gis, config,
                library_root=library_root, actor=actor,
                resolution=resolution,
            )
            results.append(result)
        except AgolError as exc:
            results.append(SyncResult(
                dataset_id=did,
                action="pull",
                sync_status_before=row.get("sync_status") or "pending_pull",
                sync_status_after=row.get("sync_status") or "pending_pull",
                agol_item_id=row.get("agol_item_id"),
                note=str(exc),
                error=str(exc),
            ))
    return results


# ----------------------------------------------------------------------------
# Unpublish (Phase E)
# ----------------------------------------------------------------------------

def unpublish(
    db_path: Path,
    dataset_id: str,
    gis,
    config: AgolConfig,
    *,
    actor: str,
) -> SyncResult:
    """Delete a row's AGOL item(s) and clear the catalogue link.

    Tears down the AGOL side of a published dataset:

    * Resolves the service item by ``agol_item_id``.
    * Deletes the service **and** any ``Service2Data``-linked source
      item (the source VTPK / GPKG in ``_sources/``), both with
      ``permanent=True`` so the service name reservation frees
      immediately (a soft-delete leaves the name reserved in the
      recycle bin, blocking a future re-push under the same name).
    * Clears ``agol_item_id`` / ``agol_published_at`` /
      ``last_synced_at`` and sets ``sync_status='unpublished'``.

    The catalogue row is **not** tombstoned — it stays in its current
    ``status`` (normally ``'active'``). Unpublish only removes the
    AGOL representation; the dataset remains in the library + catalogue
    and can be re-pushed at any time.

    Works from any ``sync_status`` as long as the row has an
    ``agol_item_id`` — clean / conflict / error / pending_* are all
    valid starting points (the whole point is to tear down the AGOL
    side regardless of sync state).

    If the AGOL item is already gone (deleted out-of-band), the
    operation still succeeds: it clears the catalogue link and notes
    that AGOL had nothing to delete.

    If AGOL refuses or fails to delete the **service** item (delete
    protection, a dependent hosted view, a network error), the
    catalogue link is **kept** and the row is set to
    ``sync_status='error'``. The layer is still live, so the catalogue
    must keep tracking it; the returned ``SyncResult`` carries
    ``error`` and the next reconcile retries. A failure to delete only
    a linked *source* item is recorded as an ``[agol]`` warning in
    ``internal_notes`` + the changelog and does not block the unlink.
    """
    from . import inventory_manager
    from .utils import utc_now_iso

    row = inventory_manager.get_dataset(db_path, dataset_id)
    if row is None:
        raise AgolError(f"dataset_id {dataset_id!r} not in catalogue")

    sync_status_before = row.get("sync_status") or "unpublished"
    agol_item_id = row.get("agol_item_id")
    if not agol_item_id:
        raise AgolError(
            f"row {dataset_id!r} has no agol_item_id; nothing to unpublish"
        )

    # Accumulator for _record_warning (reused from the push path).
    properties: dict[str, Any] = {}

    service_item = gis.content.get(agol_item_id)
    service_deleted = True
    if service_item is None:
        note = (
            f"AGOL item {agol_item_id!r} already absent (deleted "
            f"out-of-band); cleared catalogue link only."
        )
    else:
        service_deleted = _unpublish_agol_items(
            gis=gis,
            service_item=service_item,
            dataset_id=dataset_id,
            properties=properties,
        )
        note = (
            f"deleted AGOL item {agol_item_id!r} and any linked source "
            f"(permanent)."
        )

    warnings = properties.get("_warnings", [])

    if not service_deleted:
        # The layer is still live on AGOL. Keep the link so the
        # catalogue keeps tracking it, and surface the failure.
        problem = "; ".join(warnings) or "service item was not deleted"
        note = (
            f"AGOL item {agol_item_id!r} was NOT deleted and is still "
            f"live; catalogue link kept. {problem}"
        )
        inventory_manager.update_dataset(db_path, dataset_id, {
            "sync_status": "error",
            "internal_notes": _append_note(
                row.get("internal_notes"),
                "[agol] unpublish failed: " + problem,
            ),
        })
        inventory_manager.append_changelog(
            db_path,
            timestamp=utc_now_iso(),
            action="metadata",
            dataset_id=dataset_id,
            actor=actor,
            path=row.get("file_path"),
            field_changed="sync_status",
            old_value=sync_status_before,
            new_value="error",
            detail=f"unpublish failed: {note}",
        )
        return SyncResult(
            dataset_id=dataset_id,
            action="unpublish",
            sync_status_before=sync_status_before,
            sync_status_after="error",
            agol_item_id=agol_item_id,
            note=note,
            error=problem,
        )

    updates: dict[str, Any] = {
        "agol_item_id": None,
        "agol_published_at": None,
        "last_synced_at": None,
        "sync_status": "unpublished",
        "agol_removal_review_date": None,
    }
    if warnings:
        updates["internal_notes"] = _append_note(
            row.get("internal_notes"),
            "[agol] unpublish warnings: " + "; ".join(warnings),
        )

    inventory_manager.update_dataset(db_path, dataset_id, updates)
    detail = f"unpublished: {note}"
    if warnings:
        detail += " Warnings: " + "; ".join(warnings)
    inventory_manager.append_changelog(
        db_path,
        timestamp=utc_now_iso(),
        action="metadata",
        dataset_id=dataset_id,
        actor=actor,
        path=row.get("file_path"),
        field_changed="sync_status",
        old_value=sync_status_before,
        new_value="unpublished",
        detail=detail,
    )
    return SyncResult(
        dataset_id=dataset_id,
        action="unpublish",
        sync_status_before=sync_status_before,
        sync_status_after="unpublished",
        agol_item_id=None,
        note=note,
    )


# ----------------------------------------------------------------------------
# Bidirectional reconcile (Phase C.3)
# ----------------------------------------------------------------------------

class ReconcileOutcome(NamedTuple):
    """One row's outcome from ``reconcile_bidirectional``."""

    dataset_id: str
    title: str
    sync_status_before: str
    sync_status_after: str
    bucket: str           # 'pushed' / 'push_failed' / 'pulled_flag' /
                          # 'clean_confirmed' / 'error_retry_ok' /
                          # 'error_retry_failed' / 'skipped'
    note: str


class ExternalUnreachable(NamedTuple):
    """An active external layer whose provider service did not answer."""

    dataset_id: str
    title: str
    source_url: str
    reason: str


class ReconcileReport(NamedTuple):
    """Aggregate outcome of a single ``reconcile_bidirectional`` run."""

    timestamp_iso: str
    # None when the caller asked for no file (``write_report=False``),
    # as ``y2y reconcile`` does: it folds ``report_lines`` into its own
    # single report.
    report_path: Path | None
    outcomes: list[ReconcileOutcome]
    counts_by_bucket: dict[str, int]
    # Two-way check against the Conservation Atlas group.
    # A ``pipeline.agol_group_audit.GroupAudit``; see that module.
    group_audit: Any = None
    # The report body as markdown lines, without a document title.
    report_lines: tuple[str, ...] = ()
    # Active external layers whose provider service did not answer.
    external_unreachable: tuple[ExternalUnreachable, ...] = ()


def _agol_modified_iso(item: Any) -> str | None:
    """Convert AGOL ``Item.modified`` (Unix-ms epoch) to ISO-8601.

    Returns None if the attribute is missing or unparseable. Used to
    detect remote drift (catalogue's ``last_synced_at`` vs AGOL's
    ``modified``).
    """
    raw = getattr(item, "modified", None)
    if raw is None:
        return None
    try:
        from datetime import datetime, timezone
        # AGOL hands back milliseconds since epoch (int or float).
        ts = float(raw) / 1000.0
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


def reconcile_bidirectional(
    db_path: Path,
    gis,
    config: AgolConfig,
    *,
    library_root: Path,
    actor: str,
    reports_dir: Path,
    dry_run: bool = False,
    today: Any = None,
    write_report: bool = True,
) -> ReconcileReport:
    """Bidirectional AGOL ↔ catalogue reconciliation.

    This is the ArcGIS Online step of ``y2y reconcile``, which calls it
    with ``write_report=False`` and puts the returned ``report_lines``
    into the single weekly report.

    First deals with retired rows still on AGOL
    (:func:`retire_from_agol`). A ``tombstoned`` row's item is deleted.
    A ``deprecated`` row's item is deleted when nothing uses it,
    otherwise kept with the Deprecated badge until the next removal
    review. Outcome buckets: ``removed_retired``, ``kept_deprecated``,
    or ``remove_failed`` when AGOL refused a deletion (link kept,
    retried next run).

    Then lists the kept layers. One whose review date has arrived goes
    in ``removal_review_due`` with its current use, for the steward to
    delete (``y2y agol-sync unpublish``) or snooze; it is listed on
    every run until one of the two is done. The others go in
    ``kept_waiting``. Nothing is changed for either.

    Then iterates every ``status='active'`` row and handles it based
    on its current ``sync_status``:

    * ``pending_push`` → call :func:`push`. On success the row
      becomes ``clean``; on failure it becomes ``error`` and a
      ``metadata`` changelog entry records why. (Mirrors the
      semantics of ``push_all_dirty`` but folded into the unified
      report.)
    * ``clean`` → query AGOL's ``modified`` timestamp. If newer
      than the catalogue's ``last_synced_at``, mark the row
      ``pending_pull`` so the steward can resolve via Phase-D
      pull. Otherwise emit a ``clean_confirmed`` outcome (no
      mutation).
    * ``error`` → retry the push once. Outcome bucket records
      whether the retry succeeded.
    * Anything else (``unpublished``, ``pending_pull``,
      ``conflict``) → skipped with an explanatory note. These
      states encode steward intent or open conflicts and aren't
      reconcile's territory.

    The outcome is rendered as markdown (``report_lines``), one
    section per bucket. With ``write_report=True`` it is also written
    to ``reports/agol_reconcile_<timestamp>.md``.

    Args:
        db_path: SQLite catalogue path.
        gis: Live ``arcgis.gis.GIS`` connection.
        config: Loaded ``AgolConfig``.
        library_root: Typed library root (``library/spatial``).
        actor: Changelog actor (e.g. ``"reconcile-cron"``).
        reports_dir: Directory for the markdown report.
        dry_run: If True, computes outcomes without mutating the
            catalogue or contacting AGOL for push attempts; still
            writes a report capturing the planned actions.

    After the per-row pass, a **group audit** compares the
    Conservation Atlas group with the catalogue in both directions
    (:mod:`pipeline.agol_group_audit`) and its findings are appended
    to the same report. The catalogue is the source of truth for the
    group, so a catalogue dataset that is on AGOL but not shared to
    the group is shared to it here (:func:`share_missing_to_group`);
    everything else the audit finds is reported, not changed. The
    audit runs in dry-run mode too, when it changes nothing. If it
    cannot run (AGOL unreachable, group not found) the report says so
    and the reconcile still completes.

    Returns the ``ReconcileReport`` with per-row outcomes + bucket
    counts + the group audit. Row handling is catalogue-centric; the
    audit is the one place the group's own contents are listed, and
    it never looks beyond that group (see DESIGN.md §15).
    """
    from . import agol_group_audit, inventory_manager
    from .utils import utc_now_iso

    rows = [
        r for r in inventory_manager.load_inventory(db_path)
        if r.get("status") == "active"
    ]

    outcomes: list[ReconcileOutcome] = []
    buckets: dict[str, int] = {}

    def _record(outcome: ReconcileOutcome) -> None:
        outcomes.append(outcome)
        buckets[outcome.bucket] = buckets.get(outcome.bucket, 0) + 1

    # --- retired rows still on AGOL: remove them ---------------------
    just_kept: set[str] = set()
    for row in rows_due_for_removal(db_path):
        did = row["dataset_id"]
        title = row.get("title") or ""
        status = row.get("sync_status") or "unpublished"
        why = f"status={row.get('status')!r}"
        if dry_run:
            _record(ReconcileOutcome(
                dataset_id=did, title=title,
                sync_status_before=status, sync_status_after=status,
                bucket="would_remove",
                note=(
                    f"dry-run: would remove AGOL item "
                    f"{row.get('agol_item_id')!r} ({why})"
                    if row.get("status") == "tombstoned" else
                    f"dry-run: would check whether AGOL item "
                    f"{row.get('agol_item_id')!r} is still in use, then "
                    f"delete it or keep it marked Deprecated ({why})"
                ),
            ))
            continue
        try:
            result = retire_from_agol(
                db_path, did, gis, config, actor=actor, today=today,
            )
        except Exception as exc:
            # unpublish() failed before it could record anything
            # (e.g. AGOL unreachable). The link is untouched; the
            # next run retries.
            _record(ReconcileOutcome(
                dataset_id=did, title=title,
                sync_status_before=status, sync_status_after=status,
                bucket="remove_failed",
                note=f"{why}; {exc}",
            ))
            continue
        _record(ReconcileOutcome(
            dataset_id=did, title=title,
            sync_status_before=status,
            sync_status_after=result.sync_status_after,
            bucket=(
                "remove_failed" if result.error
                else "kept_deprecated" if result.action == "keep_deprecated"
                else "removed_retired"
            ),
            note=f"{why}; {result.note}",
        ))
        if result.action == "keep_deprecated":
            just_kept.add(did)

    # --- deprecated layers kept on AGOL: is a review due? ------------
    # Read-only, so it runs in dry-run mode too.
    for row in rows_kept_deprecated(db_path):
        did = row["dataset_id"]
        if did in just_kept:
            continue  # already reported above
        status = row.get("sync_status") or "unpublished"
        review_date = row.get("agol_removal_review_date")
        if not is_removal_review_due(row, today):
            _record(ReconcileOutcome(
                dataset_id=did, title=row.get("title") or "",
                sync_status_before=status, sync_status_after=status,
                bucket="kept_waiting",
                note=f"marked Deprecated; removal review on {review_date}",
            ))
            continue
        try:
            from . import agol_usage
            item = gis.content.get(row["agol_item_id"])
            use = (
                "the AGOL item no longer exists"
                if item is None
                else agol_usage.check_usage(gis, item).summary()
            )
        except Exception as exc:
            use = f"current use could not be checked ({exc})"
        _record(ReconcileOutcome(
            dataset_id=did, title=row.get("title") or "",
            sync_status_before=status, sync_status_after=status,
            bucket="removal_review_due",
            note=(
                f"review was due {review_date}. Now: {use}. Delete it with "
                f"`y2y agol-sync unpublish {did}`, or keep it until the "
                f"next review with `y2y snooze {did}`."
            ),
        ))

    for row in rows:
        did = row["dataset_id"]
        title = row.get("title") or ""
        status = row.get("sync_status") or "unpublished"

        if status == "pending_push":
            if dry_run:
                _record(ReconcileOutcome(
                    dataset_id=did, title=title,
                    sync_status_before=status, sync_status_after=status,
                    bucket="would_push",
                    note="dry-run: would push",
                ))
                continue
            try:
                result = push(
                    db_path, did, gis, config,
                    library_root=library_root, actor=actor,
                )
                _record(ReconcileOutcome(
                    dataset_id=did, title=title,
                    sync_status_before=status,
                    sync_status_after=result.sync_status_after,
                    # A push stopped to protect an edit made on AGOL
                    # is reported with the other layers to review.
                    bucket=(
                        "pulled_flag"
                        if result.sync_status_after == "pending_pull"
                        else "pushed"
                    ),
                    note=result.note,
                ))
            except AgolError as exc:
                inventory_manager.update_dataset(
                    db_path, did, {"sync_status": "error"},
                )
                inventory_manager.append_changelog(
                    db_path,
                    timestamp=utc_now_iso(),
                    action="metadata",
                    dataset_id=did,
                    actor=actor,
                    path=row.get("file_path"),
                    detail=f"reconcile push failed: {exc}",
                    field_changed="sync_status",
                    old_value=status,
                    new_value="error",
                )
                _record(ReconcileOutcome(
                    dataset_id=did, title=title,
                    sync_status_before=status, sync_status_after="error",
                    bucket="push_failed",
                    note=str(exc),
                ))
            continue

        if status == "clean":
            agol_item_id = row.get("agol_item_id")
            if not agol_item_id:
                _record(ReconcileOutcome(
                    dataset_id=did, title=title,
                    sync_status_before=status, sync_status_after=status,
                    bucket="skipped",
                    note="clean row without agol_item_id (state inconsistent)",
                ))
                continue
            try:
                item = gis.content.get(agol_item_id)
            except Exception as exc:
                _record(ReconcileOutcome(
                    dataset_id=did, title=title,
                    sync_status_before=status, sync_status_after=status,
                    bucket="skipped",
                    note=f"AGOL contact failed: {exc.__class__.__name__}",
                ))
                continue
            if item is None:
                _record(ReconcileOutcome(
                    dataset_id=did, title=title,
                    sync_status_before=status, sync_status_after=status,
                    bucket="skipped",
                    note="AGOL item missing — manual triage required",
                ))
                continue

            modified_iso = _agol_modified_iso(item)
            last_synced = row.get("last_synced_at")
            if (
                modified_iso is not None
                and last_synced is not None
                and modified_iso > last_synced
            ):
                if not dry_run:
                    inventory_manager.update_dataset(
                        db_path, did, {"sync_status": "pending_pull"},
                    )
                    inventory_manager.append_changelog(
                        db_path,
                        timestamp=utc_now_iso(),
                        action="metadata",
                        dataset_id=did,
                        actor=actor,
                        path=row.get("file_path"),
                        detail=(
                            f"reconcile flagged AGOL drift: AGOL.modified"
                            f"={modified_iso} > last_synced_at={last_synced}. "
                            f"Steward resolves via `y2y agol-sync pull "
                            f"{did}`."
                        ),
                        field_changed="sync_status",
                        old_value=status,
                        new_value="pending_pull",
                    )
                _record(ReconcileOutcome(
                    dataset_id=did, title=title,
                    sync_status_before=status,
                    sync_status_after="pending_pull" if not dry_run else status,
                    bucket="pulled_flag",
                    note=(
                        f"AGOL.modified={modified_iso} > "
                        f"last_synced_at={last_synced}"
                    ),
                ))
            else:
                _record(ReconcileOutcome(
                    dataset_id=did, title=title,
                    sync_status_before=status, sync_status_after=status,
                    bucket="clean_confirmed",
                    note=(
                        f"AGOL.modified={modified_iso!r}; "
                        f"last_synced_at={last_synced!r}"
                    ),
                ))
            continue

        if status == "error":
            if dry_run:
                _record(ReconcileOutcome(
                    dataset_id=did, title=title,
                    sync_status_before=status, sync_status_after=status,
                    bucket="would_push",
                    note="dry-run: would retry push",
                ))
                continue
            # Retry once. Push refuses 'error' status by default so
            # we flip it to 'pending_push' first; this also reflects
            # what the steward would have done manually.
            inventory_manager.update_dataset(
                db_path, did, {"sync_status": "pending_push"},
            )
            try:
                result = push(
                    db_path, did, gis, config,
                    library_root=library_root, actor=actor,
                )
                _record(ReconcileOutcome(
                    dataset_id=did, title=title,
                    sync_status_before=status,
                    sync_status_after=result.sync_status_after,
                    bucket=(
                        "pulled_flag"
                        if result.sync_status_after == "pending_pull"
                        else "error_retry_ok"
                    ),
                    note=result.note,
                ))
            except AgolError as exc:
                inventory_manager.update_dataset(
                    db_path, did, {"sync_status": "error"},
                )
                inventory_manager.append_changelog(
                    db_path,
                    timestamp=utc_now_iso(),
                    action="metadata",
                    dataset_id=did,
                    actor=actor,
                    path=row.get("file_path"),
                    detail=f"reconcile retry failed: {exc}",
                    field_changed="sync_status",
                    old_value="pending_push",
                    new_value="error",
                )
                _record(ReconcileOutcome(
                    dataset_id=did, title=title,
                    sync_status_before=status, sync_status_after="error",
                    bucket="error_retry_failed",
                    note=str(exc),
                ))
            continue

        # Anything else: skip with an audit-only outcome.
        _record(ReconcileOutcome(
            dataset_id=did, title=title,
            sync_status_before=status, sync_status_after=status,
            bucket="skipped",
            note=f"sync_status={status!r} not reconcile's territory",
        ))

    # --- external layers: is the provider's service still there? ------
    # Read-only and reported only: the reconcile never unpublishes or
    # repoints a layer because its provider went quiet.
    external_unreachable = _check_external_services(
        inventory_manager.load_inventory(db_path),
    )

    # --- group audit (read-only; never blocks the reconcile) ----------
    try:
        group_audit = agol_group_audit.audit_group(db_path, gis, config)
    except Exception as exc:  # defensive: audit_group already guards AGOL
        group_audit = agol_group_audit.failed_audit(
            config.conservation_atlas_group_name,
            f"{exc.__class__.__name__}: {exc}",
        )

    # The catalogue is the source of truth for the group: share any
    # catalogue dataset that is on AGOL but missing from it.
    # (Not on a test machine publishing privately: its layers are
    # outside the group on purpose.)
    if not dry_run and group_audit.error is None and not config.test_private:
        group_audit = share_missing_to_group(
            group_audit, db_path, gis, config, actor=actor,
        )

    # --- markdown report ---------------------------------------------
    timestamp_iso = utc_now_iso()
    report_lines = _render_agol_reconcile(
        outcomes=outcomes, buckets=buckets, group_audit=group_audit,
        external_unreachable=external_unreachable,
    )
    report_path: Path | None = None
    if write_report:
        reports_dir.mkdir(parents=True, exist_ok=True)
        from .utils import utc_now_compact
        report_path = reports_dir / f"agol_reconcile_{utc_now_compact()}.md"
        mode = "dry-run" if dry_run else "applied"
        title = f"# AGOL bidirectional reconcile — {timestamp_iso} ({mode})"
        report_path.write_text(
            "\n".join([title, "", *report_lines]) + "\n", encoding="utf-8",
        )

    return ReconcileReport(
        timestamp_iso=timestamp_iso,
        report_path=report_path,
        outcomes=outcomes,
        counts_by_bucket=buckets,
        group_audit=group_audit,
        report_lines=tuple(report_lines),
        external_unreachable=external_unreachable,
    )


def share_missing_to_group(
    audit: Any,
    db_path: Path,
    gis,
    config: AgolConfig,
    *,
    actor: str,
) -> Any:
    """Share catalogue datasets that are on AGOL but not in the group.

    Takes a ``GroupAudit`` and returns it with each dataset it could
    share moved from ``not_in_group`` to ``shared_to_group``. One that
    AGOL refused stays in ``not_in_group`` with the reason, and is
    tried again at the next reconcile. Logged as a ``metadata``
    changelog entry. Never raises.
    """
    from . import inventory_manager
    from .utils import utc_now_iso

    if not audit.not_in_group:
        return audit

    shared: list[Any] = []
    remaining: list[Any] = []
    for finding in audit.not_in_group:
        try:
            item = gis.content.get(finding.agol_item_id)
            if item is None:
                raise AgolError("the AGOL item no longer exists")
            warnings = _apply_sharing(item, _resolve_sharing(config, gis))
            if warnings:
                raise AgolError("; ".join(warnings))
        except Exception as exc:  # noqa: BLE001 - report it, keep going
            remaining.append(finding._replace(
                note=f"{finding.note}; could not share it to the group: {exc}",
            ))
            continue
        inventory_manager.append_changelog(
            db_path,
            timestamp=utc_now_iso(),
            action="metadata",
            dataset_id=finding.dataset_id,
            actor=actor,
            path=None,
            detail=(
                f"reconcile shared AGOL item {finding.agol_item_id} to the "
                f"{audit.group_name} group (it was on AGOL but not in the "
                f"group; {finding.note})"
            ),
        )
        shared.append(finding._replace(note=f"was: {finding.note}"))

    return audit._replace(
        not_in_group=remaining,
        shared_to_group=[*audit.shared_to_group, *shared],
    )


def _check_external_services(
    rows: list[dict[str, Any]],
) -> tuple[ExternalUnreachable, ...]:
    """Ask each active external layer's provider service if it is alive."""
    from . import external

    unreachable: list[ExternalUnreachable] = []
    for row in rows:
        if row.get("status") != "active" or not external.is_external(row):
            continue
        source_url = str(row.get("source_url") or "")
        try:
            reason = external.check_alive(source_url)
        except Exception as exc:  # noqa: BLE001 - a check must never raise
            reason = f"{exc.__class__.__name__}: {exc}"
        if reason:
            unreachable.append(ExternalUnreachable(
                dataset_id=str(row.get("dataset_id") or ""),
                title=str(row.get("title") or ""),
                source_url=source_url,
                reason=reason,
            ))
    return tuple(unreachable)


# Bucket ordering for the report (most-action-required first).
_RECONCILE_BUCKET_ORDER: tuple[str, ...] = (
    "remove_failed",
    "push_failed",
    "error_retry_failed",
    "removal_review_due",
    "pulled_flag",
    "removed_retired",
    "kept_deprecated",
    "pushed",
    "error_retry_ok",
    "would_remove",
    "would_push",
    "clean_confirmed",
    "kept_waiting",
    "skipped",
)

_RECONCILE_BUCKET_HEADINGS: dict[str, str] = {
    "remove_failed":
        "Removal from AGOL failed (deprecated / tombstoned, still live)",
    "removed_retired":
        "Removed from AGOL (deprecated / tombstoned)",
    "removal_review_due":
        "Deprecated layers still on AGOL: delete or snooze (review due)",
    "kept_deprecated":
        "Kept on AGOL marked Deprecated (still in use)",
    "kept_waiting":
        "Deprecated layers kept on AGOL until their removal review",
    "push_failed":
        "Push failed (pending_push → error)",
    "error_retry_failed":
        "Error retry failed (still error)",
    "pulled_flag":
        "AGOL drift detected (clean → pending_pull) — needs `pull`",
    "pushed":
        "Pushed successfully (pending_push → clean)",
    "error_retry_ok":
        "Error retry succeeded (error → clean)",
    "would_remove":
        "Dry run: would be removed from AGOL, or kept marked Deprecated "
        "if still in use",
    "would_push":
        "Dry run: would be pushed to AGOL",
    "clean_confirmed":
        "Clean rows confirmed unchanged on AGOL",
    "skipped":
        "Skipped (unpublished / pending_pull / conflict / state-inconsistent)",
}


# Buckets that are never shown in the report: nothing happened and
# nothing is needed.
_RECONCILE_QUIET_BUCKETS: frozenset[str] = frozenset({"clean_confirmed"})


def _render_agol_reconcile(
    *,
    outcomes: list[ReconcileOutcome],
    buckets: dict[str, int],
    group_audit: Any = None,
    external_unreachable: tuple[ExternalUnreachable, ...] = (),
) -> list[str]:
    """Render the bidirectional-reconcile outcome as markdown lines.

    Only what there is to report. Rows confirmed unchanged are left
    out, and so is every bucket with nothing in it; a run with nothing
    to report returns no sync lines at all.
    """
    lines: list[str] = []
    shown = [
        b for b in _RECONCILE_BUCKET_ORDER
        if b not in _RECONCILE_QUIET_BUCKETS and buckets.get(b, 0)
    ]
    if shown:
        lines.extend(["## ArcGIS Online sync: summary", ""])
        lines.extend(
            f"- {buckets[b]:3d}  {_RECONCILE_BUCKET_HEADINGS[b]}"
            for b in shown
        )
        lines.append("")

    by_bucket: dict[str, list[ReconcileOutcome]] = {}
    for o in outcomes:
        by_bucket.setdefault(o.bucket, []).append(o)

    for bucket in shown:
        items = by_bucket.get(bucket, [])
        if not items:
            continue
        lines.extend([
            f"## {_RECONCILE_BUCKET_HEADINGS[bucket]}",
            "",
        ])
        for o in items:
            lines.append(
                f"- `{o.dataset_id}` {o.title!r} — "
                f"{o.sync_status_before} → {o.sync_status_after}: {o.note}"
            )
        lines.append("")

    if external_unreachable:
        lines.extend([
            "## External services not responding",
            "",
            "These external layers point at another organisation's service "
            "that did not answer. The layer will not draw on ArcGIS Online "
            "while the service is down. Try the address in a browser. If "
            "the provider moved the service, set the new address with "
            "`y2y update <id> --set source_url=...`; if it is gone for "
            "good, deprecate the dataset.",
            "",
        ])
        for entry in external_unreachable:
            lines.append(
                f"- `{entry.dataset_id}` {entry.title!r} — "
                f"{entry.source_url} — {entry.reason}"
            )
        lines.append("")

    if group_audit is not None:
        from . import agol_group_audit
        lines.extend(agol_group_audit.render_markdown(group_audit))

    return lines
