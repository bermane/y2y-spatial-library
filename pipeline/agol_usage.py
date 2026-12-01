"""Is a published layer still being used on ArcGIS Online?

Read-only. Two signals decide whether a deprecated dataset's layer can
be deleted straight away or has to stay, marked Deprecated, until the
next removal review (DESIGN.md §15, "Retired datasets leave AGOL"):

* **Web maps.** Every Web Map and Web Scene the signed-in account can
  see in the organisation is read and searched for the layer's item ID
  or service URL. An administrator sees every member's maps; any other
  role sees only what is shared with it, so the steward signs in as an
  administrator.
* **Requests.** The layer's own request count for the last six months,
  from the item's usage statistics. This catches use the map scan
  cannot see: maps owned outside the organisation, ArcGIS Pro, scripts.

Anything that cannot be determined counts as "in use". A layer is only
ever reported unused when both signals were read and both were empty.
"""

from __future__ import annotations

import json
from typing import Any, NamedTuple

# Usage window passed to ``Item.usage``. Six months, per the retire rule.
USAGE_DATE_RANGE = "6M"
USAGE_WINDOW_WORDS = "six months"

_MAP_TYPES: frozenset[str] = frozenset({"Web Map", "Web Scene"})
_MAP_QUERY = '(type:"Web Map" OR type:"Web Scene")'
_MAX_MAPS = 10000


class WebMapRef(NamedTuple):
    """One web map (or scene) that contains the layer."""

    item_id: str
    title: str
    owner: str


class UsageCheck(NamedTuple):
    """What the two signals said about one layer."""

    web_maps: list[WebMapRef]
    maps_scanned: int
    requests: int | None          # None: the count could not be read
    problems: list[str]           # why a signal is incomplete, if it is

    @property
    def in_use(self) -> bool:
        """True unless both signals were read in full and were empty."""
        return bool(self.web_maps or self.problems or self.requests != 0)

    def summary(self) -> str:
        """One line for the changelog, the report and the terminal."""
        if self.web_maps:
            shown = ", ".join(
                f"{m.title!r} ({m.owner})" for m in self.web_maps[:10]
            )
            extra = len(self.web_maps) - 10
            if extra > 0:
                shown += f" and {extra} more"
            maps = f"used in {len(self.web_maps)} web map(s): {shown}"
        else:
            maps = f"in no web map ({self.maps_scanned} scanned)"
        if self.requests is None:
            requests = f"requests in the last {USAGE_WINDOW_WORDS} unknown"
        else:
            requests = (
                f"{self.requests} request(s) in the last {USAGE_WINDOW_WORDS}"
            )
        text = f"{maps}; {requests}"
        if self.problems:
            text += ". Could not check fully: " + "; ".join(self.problems)
        return text


def _needles(item: Any) -> list[str]:
    """Lower-case strings whose presence in a map means it uses ``item``."""
    needles: list[str] = []
    item_id = getattr(item, "id", None)
    if isinstance(item_id, str) and item_id:
        needles.append(item_id.lower())
    url = getattr(item, "url", None)
    if isinstance(url, str) and url.strip():
        bare = url.strip().rstrip("/").lower()
        bare = bare.removeprefix("https://").removeprefix("http://")
        if bare:
            needles.append(bare)
    return needles


def find_web_maps(gis: Any, item: Any) -> tuple[list[WebMapRef], int, list[str]]:
    """Web maps and scenes in the organisation that contain ``item``.

    Returns ``(matches, maps_scanned, problems)``. ``problems`` is
    non-empty when the search failed or some maps could not be read,
    in which case an empty ``matches`` does not mean "unused".
    """
    needles = _needles(item)
    if not needles:
        return [], 0, ["the layer has no item ID or URL to search for"]

    try:
        candidates = gis.content.search(query=_MAP_QUERY, max_items=_MAX_MAPS) or []
    except Exception as exc:
        return [], 0, [f"web map search failed ({exc})"]

    matches: list[WebMapRef] = []
    scanned = 0
    unreadable = 0
    for candidate in candidates:
        if getattr(candidate, "type", None) not in _MAP_TYPES:
            continue
        try:
            text = json.dumps(candidate.get_data() or {}, default=str).lower()
        except Exception:
            unreadable += 1
            continue
        scanned += 1
        if any(n in text for n in needles):
            matches.append(WebMapRef(
                item_id=str(getattr(candidate, "id", "") or ""),
                title=str(getattr(candidate, "title", "") or "(untitled)"),
                owner=str(getattr(candidate, "owner", "") or "unknown owner"),
            ))

    problems: list[str] = []
    if unreadable:
        problems.append(f"{unreadable} web map(s) could not be read")
    if len(candidates) >= _MAX_MAPS:
        problems.append(
            f"the organisation has more than {_MAX_MAPS} web maps; "
            f"only the first {_MAX_MAPS} were scanned"
        )
    return matches, scanned, problems


def _sum_usage(raw: Any) -> int | None:
    """Total requests in whatever ``Item.usage`` returned, or None.

    The SDK returns a DataFrame with a ``Usage`` column by default, and
    with ``as_df=False`` the REST payload: a dict (or, for long ranges
    fetched in pieces, a list of dicts) whose ``data`` entries carry
    ``num`` as ``[[timestamp, count], ...]``. None means the shape was
    not recognised, which callers treat as "unknown", never as zero.
    """
    columns = getattr(raw, "columns", None)
    if columns is not None:
        try:
            if "Usage" not in list(columns):
                return None
            return int(raw["Usage"].sum())
        except Exception:
            return None

    recognised = False
    total = 0

    def _walk(node: Any) -> None:
        nonlocal recognised, total
        if isinstance(node, dict):
            if isinstance(node.get("data"), list):
                recognised = True
            num = node.get("num")
            if isinstance(num, list):
                recognised = True
                for pair in num:
                    try:
                        total += int(float(pair[1]))
                    except (TypeError, ValueError, IndexError):
                        continue
            for key, value in node.items():
                if key != "num":
                    _walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                _walk(value)

    _walk(raw)
    return total if recognised else None


def request_count(item: Any) -> tuple[int | None, list[str]]:
    """Requests to ``item`` in the last six months: ``(count, problems)``."""
    try:
        raw = item.usage(date_range=USAGE_DATE_RANGE, as_df=False)
    except Exception as exc:
        return None, [f"usage statistics could not be read ({exc})"]
    count = _sum_usage(raw)
    if count is None:
        return None, ["usage statistics came back in an unexpected form"]
    return count, []


def check_usage(gis: Any, item: Any) -> UsageCheck:
    """Run both signals for ``item``. Never raises."""
    web_maps, scanned, problems = find_web_maps(gis, item)
    requests, usage_problems = request_count(item)
    return UsageCheck(
        web_maps=web_maps,
        maps_scanned=scanned,
        requests=requests,
        problems=[*problems, *usage_problems],
    )
