"""External reference layers: layers hosted by another organisation.

Some layers staff want in the Conservation Atlas live on someone else's
server (for example a provincial government map service). Y2Y cannot
edit another organisation's ArcGIS Online item, so it cannot give it our
title, tags, category or terms of use.

An external reference layer solves that without copying the data:

* The catalogue holds a normal row (ID, title, category, tags, summary,
  description, terms of use, changelog) with ``agol_format =
  'external-layer'`` and the provider's service address in
  ``source_url``. There is **no library file**: ``file_path`` and the
  intrinsic snapshot columns are NULL.
* On ArcGIS Online, push creates a small Y2Y-owned item that only points
  at ``source_url``. The data keeps streaming from the provider, so it
  uses no ArcGIS Online storage credits.

Flow, mirroring the file ingest (DESIGN.md section 8):

1. The steward saves the service address in
   ``queue/incoming/external_layers.txt`` and runs ``y2y ingest``, which
   reads the service's public description and appends a row to
   ``queue/processing/pending.xlsx``. The ingest folder is the only way
   in; there is no command that takes an address.
2. The steward fills the row and sets ``ready`` to TRUE.
3. ``y2y ingest --approve`` writes the catalogue row
   (:func:`validate_declarations`, :func:`promote`).

Only public HTTPS ArcGIS REST services are accepted. A service that
needs a login would mean storing a credential with the item; that is
out of scope.

A WMS or WFS link is accepted only as a pointer to a layer: for a
provider whose ArcGIS REST services can be looked up from it (British
Columbia), the scan converts it to the ArcGIS REST address and
says so in the row's ``notes``. A WMS layer itself is never published.

See DESIGN.md section 15, "External reference layers".
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlsplit, urlunsplit

from . import (
    inventory_manager,
    pending_sheet,
    steward_fields,
    taxonomy,
    update_tracking,
    utils,
)

# The agol_format value that marks a row as an external reference layer.
# Mirrors the CHECK constraint in pipeline/schema.sql.
EXTERNAL_FORMAT = "external-layer"

# Seconds to wait for the provider's server.
DEFAULT_TIMEOUT = 30

_USER_AGENT = "y2y-spatial-library"

# <...>/<Kind>Server[/<layer number>]
_SERVICE_RE = re.compile(
    r"/(FeatureServer|MapServer|ImageServer|VectorTileServer)(?:/(\d+))?$",
    re.IGNORECASE,
)

# ArcGIS Online item type for each kind of service address. A numbered
# layer of a map service is registered as a feature layer, which is how
# providers publish such layers themselves.
_ITEM_TYPE_BY_KIND: dict[tuple[str, bool], str] = {
    ("featureserver", False): "Feature Service",
    ("featureserver", True): "Feature Service",
    ("mapserver", False): "Map Service",
    ("mapserver", True): "Feature Service",
    ("imageserver", False): "Image Service",
    ("vectortileserver", False): "Vector Tile Service",
}


class ExternalError(Exception):
    """An external layer could not be read, added or checked."""


class ServiceInfo(NamedTuple):
    """What the provider's service says about itself."""

    url: str                   # normalised service address
    item_type: str             # ArcGIS Online item type to register it as
    name: str
    description: str | None
    credits: str | None        # the service's copyright text
    is_vector: bool
    crs: str | None            # e.g. "EPSG:3005"; None when not reported


class AddResult(NamedTuple):
    pending_path: Path
    dataset_id: str
    info: ServiceInfo
    # How the address was found when the steward gave a WMS or WFS link
    # instead (see :func:`resolve_ogc_link`); None for a plain address.
    note: str | None = None


class Resolved(NamedTuple):
    """An ArcGIS REST address worked out from a WMS or WFS link."""

    url: str                   # the ArcGIS REST layer address
    note: str                  # one sentence for the steward


def is_external(row: dict[str, Any]) -> bool:
    """True when a catalogue or pending row is an external reference layer."""
    return (row.get("agol_format") or "") == EXTERNAL_FORMAT


# --- service address ---------------------------------------------------

def normalize_url(url: str) -> str:
    """Return the service address in its stored form, or raise.

    Drops the query string, fragment and trailing slash, so the same
    service always compares equal. Rejects anything that is not a
    public HTTPS ArcGIS REST service address.
    """
    raw = (url or "").strip()
    if not raw:
        raise ExternalError("no service address given")
    parts = urlsplit(raw)
    if parts.scheme.lower() != "https":
        raise ExternalError(
            f"service address must start with https:// (got {raw!r})"
        )
    if not parts.hostname:
        raise ExternalError(f"service address has no host: {raw!r}")
    if parts.username or parts.password:
        raise ExternalError("service address must not contain a login")
    if "token=" in parts.query.lower():
        raise ExternalError(
            "service address must not contain a token; only public "
            "services are supported"
        )
    path = parts.path.rstrip("/")
    if not _SERVICE_RE.search(path):
        raise ExternalError(
            "service address must end in FeatureServer, MapServer, "
            "ImageServer or VectorTileServer, optionally followed by a "
            f"layer number (got {raw!r})"
        )
    return urlunsplit(("https", parts.netloc, path, "", ""))


def item_type_for(url: str) -> str:
    """ArcGIS Online item type for a normalised service address."""
    match = _SERVICE_RE.search(url)
    if match is None:
        raise ExternalError(f"not a service address: {url!r}")
    kind = match.group(1).lower()
    has_layer = match.group(2) is not None
    item_type = _ITEM_TYPE_BY_KIND.get((kind, has_layer))
    if item_type is None:
        raise ExternalError(
            f"a layer number is not supported on a {match.group(1)} "
            f"address; use the service address without the number"
        )
    return item_type


# --- talking to the provider's server ----------------------------------

def fetch_json(url: str, *, timeout: int = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """GET ``<url>?f=json`` and return the parsed reply.

    The single place this module touches the network; tests replace it.
    Raises :class:`ExternalError` on any failure.
    """
    request = urllib.request.Request(
        f"{url}?f=json", headers={"User-Agent": _USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            body = reply.read()
    except urllib.error.HTTPError as exc:
        raise ExternalError(f"server answered HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ExternalError(f"could not reach the server: {reason}") from exc
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise ExternalError("server did not answer with JSON") from exc
    if not isinstance(data, dict):
        raise ExternalError("server did not answer with a JSON object")
    return data


def _service_error(data: dict[str, Any]) -> str | None:
    """The error an ArcGIS REST reply carries, as text, or None."""
    error = data.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    message = str(error.get("message") or "error").strip()
    if code in (401, 403, 498, 499):
        return (
            f"the service needs a login ({code}: {message}); only public "
            f"services are supported"
        )
    return f"the service answered with an error ({code}: {message})"


def _crs_label(data: dict[str, Any]) -> str | None:
    for holder in (data, data.get("extent"), data.get("fullExtent")):
        if not isinstance(holder, dict):
            continue
        ref = holder.get("spatialReference")
        if isinstance(ref, dict):
            wkid = ref.get("latestWkid") or ref.get("wkid")
            if wkid:
                return f"EPSG:{wkid}"
    return None


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def inspect_service(url: str, *, timeout: int = DEFAULT_TIMEOUT) -> ServiceInfo:
    """Read the service's public description. Raises :class:`ExternalError`."""
    normalized = normalize_url(url)
    item_type = item_type_for(normalized)
    data = fetch_json(normalized, timeout=timeout)
    problem = _service_error(data)
    if problem:
        raise ExternalError(problem)

    has_layer = _SERVICE_RE.search(normalized).group(2) is not None  # type: ignore[union-attr]
    layer_type = _clean(data.get("type")) or ""
    if has_layer and layer_type and layer_type not in ("Feature Layer", "Table"):
        raise ExternalError(
            f"layer is a {layer_type!r}, not a feature layer; use the "
            f"service address without the layer number"
        )

    document = data.get("documentInfo")
    document_title = (
        _clean(document.get("Title")) if isinstance(document, dict) else None
    )
    name = (
        _clean(data.get("name"))
        or _clean(data.get("mapName"))
        or document_title
        or normalized.rsplit("/", 2)[-2]
    )
    return ServiceInfo(
        url=normalized,
        item_type=item_type,
        name=name,
        description=(
            _clean(data.get("description"))
            or _clean(data.get("serviceDescription"))
        ),
        credits=_clean(data.get("copyrightText")),
        is_vector=item_type == "Feature Service",
        crs=_crs_label(data),
    )


def check_alive(url: str, *, timeout: int = DEFAULT_TIMEOUT) -> str | None:
    """Return None when the service answers, else the reason it did not.

    One retry, so a single dropped connection is not reported.
    """
    reason: str | None = None
    for _attempt in range(2):
        try:
            data = fetch_json(url, timeout=timeout)
        except ExternalError as exc:
            reason = str(exc)
            continue
        return _service_error(data)
    return reason


# --- WMS and WFS links -------------------------------------------------
#
# Rule (DESIGN.md section 15): ArcGIS REST is the source that gets
# published. A WMS layer is never published. Some providers' catalogues
# only hand out WMS or WFS links, so for a provider whose ArcGIS REST
# services can be looked up from that link, the link is accepted as a
# pointer and converted. Today that is British Columbia only.

_OGC_PATH_RE = re.compile(r"/(ows|wms|wfs)$", re.IGNORECASE)

# BC's GeoServer (WMS and WFS) and its ArcGIS Server (REST).
_BC_OGC_HOST = "openmaps.gov.bc.ca"
_BC_REST_ROOT = "https://maps.gov.bc.ca/arcgis/rest/services/whse"

# A BC Geographic Warehouse object name: <SCHEMA>.<TABLE>.
_BC_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_$]*\.[A-Za-z][A-Za-z0-9_$]*$")
# .../geo/pub/<SCHEMA>.<TABLE>/ows
_BC_PATH_RE = re.compile(r"/geo/pub/([^/]+)/(?:ows|wms|wfs)$", re.IGNORECASE)
# Every layer of BC's REST services states its warehouse name this way.
_BC_DESCRIPTION_RE = re.compile(
    r"Feature class name is '([^']+)'", re.IGNORECASE,
)


def _query(url: str) -> dict[str, str]:
    """The link's query parameters, keys lower-cased, first value each."""
    pairs = parse_qs(urlsplit(url).query, keep_blank_values=False)
    return {key.lower(): values[0] for key, values in pairs.items()}


def ogc_kind(url: str) -> str | None:
    """"WMS" or "WFS" when ``url`` is such a link, else None.

    A link whose path ends in ``/ows`` without saying which of the two
    it is counts as "WMS/WFS".
    """
    raw = (url or "").strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    service = _query(raw).get("service", "").upper()
    if service in ("WMS", "WFS"):
        return service
    match = _OGC_PATH_RE.search(parts.path.rstrip("/"))
    if match is None:
        return None
    ending = match.group(1).upper()
    return ending if ending in ("WMS", "WFS") else "WMS/WFS"


def _bc_layer_name(url: str) -> str:
    """The warehouse name a BC WMS or WFS link points at, or raise."""
    parts = urlsplit(url)
    match = _BC_PATH_RE.search(parts.path.rstrip("/"))
    candidates = [match.group(1)] if match else []
    query = _query(url)
    for key in ("layers", "typenames", "typename"):
        if query.get(key):
            candidates.append(query[key])
    for candidate in candidates:
        name = candidate.split(":", 1)[-1].strip()
        if _BC_NAME_RE.match(name):
            return name.upper()
    raise ExternalError(
        "this BC link does not name one layer. Use the link from the "
        "dataset's own BC Data Catalogue page; it contains the layer "
        "name, for example .../geo/pub/WHSE_WILDLIFE_MANAGEMENT."
        "WCP_FISH_SENSITIVE_WS_POLY/ows?service=WMS&request=GetCapabilities"
    )


def _resolve_bc(url: str, kind: str, *, timeout: int) -> Resolved:
    """Find the ArcGIS REST layer for a BC WMS or WFS link.

    The warehouse schema names the REST service, and each layer of that
    service states its warehouse name in its description. Exactly one
    layer must match; nothing is guessed.
    """
    name = _bc_layer_name(url)
    schema = name.split(".", 1)[0].lower()
    service = f"{_BC_REST_ROOT}/bcgw_pub_{schema}/MapServer"
    not_found = (
        f"no ArcGIS REST address was found for BC layer {name}. A WMS "
        f"layer is not published, and WFS links are not supported yet, "
        f"so this layer cannot be added"
    )
    try:
        data = fetch_json(f"{service}/layers", timeout=timeout)
    except ExternalError as exc:
        raise ExternalError(
            f"could not look up the ArcGIS REST address for BC layer "
            f"{name} ({exc}); try again later"
        ) from exc
    error = data.get("error")
    if isinstance(error, dict):
        if error.get("code") == 404:
            raise ExternalError(not_found)
        raise ExternalError(
            f"could not look up the ArcGIS REST address for BC layer "
            f"{name} ({_service_error(data)}); try again later"
        )

    matches: list[int] = []
    layers = data.get("layers")
    for layer in layers if isinstance(layers, list) else []:
        if not isinstance(layer, dict):
            continue
        found = _BC_DESCRIPTION_RE.search(str(layer.get("description") or ""))
        layer_id = layer.get("id")
        if found and found.group(1).strip().upper() == name and isinstance(layer_id, int):
            matches.append(layer_id)
    if not matches:
        raise ExternalError(not_found)
    if len(matches) > 1:
        numbers = ", ".join(str(n) for n in sorted(matches))
        raise ExternalError(
            f"BC layer {name} appears more than once in {service} "
            f"(layers {numbers}). Add the one you want by its own "
            f"address, for example {service}/{min(matches)}"
        )
    return Resolved(
        url=f"{service}/{matches[0]}",
        note=(
            f"Added from a BC {kind} link ({name}). ArcGIS REST address "
            f"found and used."
        ),
    )


def resolve_ogc_link(url: str, *, timeout: int = DEFAULT_TIMEOUT) -> Resolved | None:
    """Turn a WMS or WFS link into an ArcGIS REST address.

    Returns None when ``url`` is not a WMS or WFS link, so the caller
    treats it as a plain service address. Raises :class:`ExternalError`
    when it is one but no ArcGIS REST address can be found for it.
    """
    kind = ogc_kind(url)
    if kind is None:
        return None
    raw = url.strip()
    parts = urlsplit(raw)
    if (parts.hostname or "").lower() == _BC_OGC_HOST:
        return _resolve_bc(raw, kind, timeout=timeout)
    raise ExternalError(
        f"this is a {kind} link. Only ArcGIS REST addresses are accepted "
        f"(ending in FeatureServer, MapServer, ImageServer or "
        f"VectorTileServer). WMS and WFS links are converted "
        f"automatically only for {_BC_OGC_HOST}; for another provider, "
        f"find the layer's ArcGIS REST address"
    )


# --- step 1: add to the review sheet -----------------------------------

def _build_row(
    info: ServiceInfo, *, dataset_id: str, note: str | None = None,
) -> dict[str, Any]:
    today = utils.utc_now_iso()
    category = taxonomy.guess_category(info.name)
    return {
        pending_sheet.READY_COLUMN: False,
        "dataset_id": dataset_id,
        "title": info.name,
        "category": category,
        "subcategory": taxonomy.guess_subcategory(category, info.name),
        "source_url": info.url,
        "agol_format": EXTERNAL_FORMAT,
        "classification": (
            taxonomy.VECTOR_CLASSIFICATION if info.is_vector else None
        ),
        "source_crs": info.crs,
        "status": "active",
        "date_added": today,
        "date_modified": today,
        # Pre-filled yes, like every other dataset: the provider's own
        # service is the authoritative copy. The steward can set no.
        "authoritative": "yes",
        # Same pre-fill as a file dataset: no update schedule until the
        # steward picks one.
        "update_frequency": steward_fields.NO_UPDATES_MARKER,
        # Starting points taken from the service; the steward edits them.
        "description": info.description,
        "acknowledgements": info.credits,
        # Says how the address was found when the steward gave a WMS or
        # WFS link. Kept as internal notes at approve; never published.
        "notes": note,
    }


def add_external(
    url: str,
    processing_dir: Path,
    db_path: Path,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    pending_path: Path | None = None,
) -> AddResult:
    """Read a service's description and add it to ``pending.xlsx``.

    Refuses an address that is already in the catalogue (unless that
    dataset is tombstoned) or already waiting in the review sheet.
    Nothing is written to the catalogue here.

    A WMS or WFS link is converted to the layer's ArcGIS REST address
    first (:func:`resolve_ogc_link`); the row's ``notes`` then says so.
    """
    resolved = resolve_ogc_link(url, timeout=timeout)
    note = resolved.note if resolved else None
    info = inspect_service(resolved.url if resolved else url, timeout=timeout)

    for row in inventory_manager.load_inventory(db_path):
        if row.get("source_url") == info.url and row.get("status") != "tombstoned":
            raise ExternalError(
                f"this service is already in the catalogue as "
                f"{row['dataset_id']} ({row.get('title')!r}, "
                f"{row.get('status')})"
            )

    processing_dir.mkdir(parents=True, exist_ok=True)
    if pending_path is None:
        pending_path = processing_dir / pending_sheet.PENDING_FILENAME
    for row in pending_sheet.load_pending(pending_path):
        if row.get("source_url") == info.url:
            raise ExternalError(
                "this service is already waiting in pending.xlsx "
                f"({row.get('dataset_id')})"
            )

    dataset_id = utils.new_dataset_id()
    pending_sheet.append_pending(
        pending_path, [_build_row(info, dataset_id=dataset_id, note=note)],
    )
    return AddResult(
        pending_path=pending_path, dataset_id=dataset_id, info=info, note=note,
    )


# --- the list of addresses in the ingestion folder ----------------------

# The steward saves this file in queue/incoming/ and runs `y2y ingest`.
URL_LIST_FILENAME = "external_layers.txt"


class UrlListResult(NamedTuple):
    added: tuple[AddResult, ...]
    # (address as typed, why it was not added)
    failed: tuple[tuple[str, str], ...]


def find_url_list(incoming_dir: Path) -> Path | None:
    """Return the address list in ``incoming_dir``, whatever its letter case."""
    if not incoming_dir.is_dir():
        return None
    for entry in sorted(incoming_dir.iterdir()):
        if entry.is_file() and entry.name.lower() == URL_LIST_FILENAME:
            return entry
    return None


def add_from_file(
    list_path: Path,
    processing_dir: Path,
    db_path: Path,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    pending_path: Path | None = None,
) -> UrlListResult:
    """Add every address in ``list_path`` to ``pending.xlsx``.

    One address per line; blank lines and lines starting with ``#`` are
    ignored. An address that was added is removed from the file, so the
    file ends up holding only the ones that still need attention. When
    no address is left the file is deleted, like any other source that
    leaves ``queue/incoming/`` once it is scanned.
    """
    # utf-8-sig: Notepad on Windows may write a byte-order mark.
    lines = list_path.read_text(encoding="utf-8-sig").splitlines()

    added: list[AddResult] = []
    failed: list[tuple[str, str]] = []
    kept: list[str] = []
    addresses_left = False
    for line in lines:
        address = line.strip()
        if not address or address.startswith("#"):
            kept.append(line)
            continue
        try:
            added.append(
                add_external(
                    address, processing_dir, db_path,
                    timeout=timeout, pending_path=pending_path,
                )
            )
        except ExternalError as exc:
            failed.append((address, str(exc)))
            kept.append(line)
            addresses_left = True

    if addresses_left:
        list_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    else:
        list_path.unlink()
    return UrlListResult(added=tuple(added), failed=tuple(failed))


# --- step 3: approve ---------------------------------------------------

_REQUIRED_NON_EMPTY = (
    "title", "category", "status", "data_steward",
    "summary", "description", "terms_of_use", "acknowledgements",
    "source_url",
)

# Columns that describe a library file. An external row has no file, so
# they must stay empty.
_FILE_ONLY_COLUMNS = (pending_sheet.TARGET_FILENAME_COLUMN,)


def validate_declarations(row: dict[str, Any]) -> list[str]:
    """Check a ready external row before it is written to the catalogue."""
    errors: list[str] = []

    did = row.get("dataset_id")
    if not (isinstance(did, str) and did.startswith("ds_") and len(did) >= 15):
        return ["dataset_id is malformed (locked column was edited or row is corrupt)"]

    for field in _REQUIRED_NON_EMPTY:
        value = row.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            errors.append(f"required field '{field}' is empty")

    source_url = row.get("source_url")
    if isinstance(source_url, str) and source_url.strip():
        try:
            if normalize_url(source_url) != source_url.strip():
                errors.append(
                    "source_url was edited; delete this row and add the "
                    "new address to queue/incoming/external_layers.txt "
                    "instead"
                )
        except ExternalError as exc:
            errors.append(f"source_url: {exc}")

    for field in _FILE_ONLY_COLUMNS:
        value = row.get(field)
        if value is not None and str(value).strip():
            errors.append(
                f"'{field}' must be empty for an external layer; it has "
                f"no library file"
            )

    try:
        steward_fields.parse_tags(row.get("tags"))
    except ValueError as exc:
        errors.append(str(exc))
    try:
        steward_fields.parse_authoritative(row.get("authoritative"))
    except ValueError as exc:
        errors.append(str(exc))
    try:
        steward_fields.check_temporal_order(
            steward_fields.parse_temporal(row.get("temporal_start")),
            steward_fields.parse_temporal(row.get("temporal_end"), end=True),
        )
    except ValueError as exc:
        errors.append(f"temporal coverage: {exc}")
    try:
        steward_fields.parse_update_frequency(row.get("update_frequency"))
    except ValueError as exc:
        errors.append(str(exc))

    item_id = row.get("agol_item_id")
    if item_id is not None and str(item_id).strip():
        errors.append(
            "agol_item_id must be left empty; it is filled in automatically "
            "when the dataset is published to ArcGIS Online"
        )

    category = row.get("category")
    if category and category not in taxonomy.CATEGORIES:
        errors.append(
            f"category '{category}' is not one of the "
            f"{len(taxonomy.CATEGORIES)} canonical categories"
        )
    subcategory = row.get("subcategory")
    if category in taxonomy.CATEGORIES and not taxonomy.is_valid_subcategory(
        category, subcategory if subcategory else None,
    ):
        allowed = taxonomy.SUBCATEGORIES.get(category)
        if allowed:
            errors.append(
                f"subcategory '{subcategory}' is not valid for category "
                f"'{category}'; allowed: {', '.join(allowed)}"
            )
        else:
            errors.append(f"subcategory must be empty for category '{category}'")

    status = row.get("status")
    if status and status not in taxonomy.INGEST_STATUSES:
        errors.append(
            f"status '{status}' is not allowed at ingest; use 'active' or 'deprecated'"
        )

    classification = row.get("classification")
    allowed_classes = (
        taxonomy.VECTOR_CLASSIFICATION, *taxonomy.RASTER_CLASSIFICATIONS,
    )
    if classification and classification not in allowed_classes:
        errors.append(
            f"classification must be empty or one of {allowed_classes} "
            f"(got {classification!r})"
        )

    return errors


def promote(row: dict[str, Any], db_path: Path, *, actor: str) -> None:
    """Write an approved external row to the catalogue and the changelog."""
    dataset_id = str(row["dataset_id"])
    now = utils.utc_now_iso()
    notes = row.get("notes")
    frequency = steward_fields.parse_update_frequency(row.get("update_frequency"))
    catalogue_row: dict[str, Any] = {
        "dataset_id": dataset_id,
        "dataset_type": "spatial",
        "title": row.get("title"),
        "category": row.get("category"),
        "subcategory": row.get("subcategory") or None,
        "summary": row.get("summary"),
        "description": row.get("description"),
        "tags": steward_fields.normalize_tags(row.get("tags")),
        "terms_of_use": row.get("terms_of_use"),
        "acknowledgements": row.get("acknowledgements"),
        "data_steward": row.get("data_steward"),
        "internal_notes": notes if notes else None,
        "authoritative": steward_fields.parse_authoritative(
            row.get("authoritative")
        ),
        "update_frequency": frequency,
        "next_update_due": update_tracking.first_due(
            frequency, added=update_tracking.today_utc(),
        ),
        "status": row.get("status") or "active",
        "date_added": row.get("date_added") or now,
        "date_modified": now,
        "sync_status": "unpublished",
        "agol_format": EXTERNAL_FORMAT,
        "classification": row.get("classification") or None,
        "temporal_start": steward_fields.parse_temporal(row.get("temporal_start")),
        "temporal_end": steward_fields.parse_temporal(
            row.get("temporal_end"), end=True,
        ),
        "source_crs": row.get("source_crs") or None,
        "source_url": str(row["source_url"]).strip(),
    }
    inventory_manager.insert_dataset(db_path, catalogue_row)
    inventory_manager.append_changelog(
        db_path,
        timestamp=now,
        action="add",
        dataset_id=dataset_id,
        actor=actor,
        path=None,
        detail=(
            f"Added external layer '{row.get('title', '')}'; "
            f"source: {catalogue_row['source_url']}."
        ),
    )


# --- ArcGIS Online -----------------------------------------------------

def publish(
    *,
    gis: Any,
    row: dict[str, Any],
    item_properties: dict[str, Any],
    folder: str,
    folder_obj: Any,
    existing_item_id: str | None,
) -> Any:
    """Create or update the Y2Y-owned item that points at ``source_url``.

    No data is uploaded. Returns the item; raises
    :class:`ExternalError` when the row has no usable address or the
    item cannot be found (push turns that into an AgolError).
    """
    source_url = normalize_url(str(row.get("source_url") or ""))
    item_type = item_type_for(source_url)

    if existing_item_id:
        item = gis.content.get(existing_item_id)
        if item is None:
            raise ExternalError(
                f"agol_item_id {existing_item_id!r} no longer exists on AGOL"
            )
        item.update(item_properties={**item_properties, "url": source_url})
        return item

    from arcgis.gis import ItemProperties

    properties = ItemProperties(
        title=item_properties.get("title") or "",
        item_type=item_type,
        tags=item_properties.get("tags") or None,
        snippet=item_properties.get("snippet"),
        description=item_properties.get("description"),
        type_keywords=item_properties.get("typeKeywords") or None,
        access_information=item_properties.get("accessInformation"),
        license_info=item_properties.get("licenseInfo"),
    )
    target = folder_obj
    if not hasattr(target, "add"):
        target = gis.content.folders.get(folder=folder)
    if target is None or not hasattr(target, "add"):
        raise ExternalError(f"AGOL folder {folder!r} is not available")
    item = target.add(item_properties=properties, url=source_url).result()
    # Categories (and anything ItemProperties dropped) go on with the
    # same update every other publish path uses.
    item.update(item_properties=item_properties)
    return item
