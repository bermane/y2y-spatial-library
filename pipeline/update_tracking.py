"""Update tracking: which datasets are due for an update review.

Reviews happen on fixed dates in the year, the same for every dataset,
so everything that needs a look comes up together instead of trickling
in by ingest date. :data:`REVIEW_DATES` is the one place those dates are
set. Other date-driven reminders (for example the biannual report on
deprecated layers still live on ArcGIS Online) should read them from
here, so the steward has one calendar.

Two catalogue columns drive this:

``update_frequency``
    Steward-declared: ``NA`` (no updates expected), ``quarterly``,
    ``biannually`` or ``annually``.
``next_update_due``
    Filled by the pipeline: the review date the dataset next comes up
    on. Set at approve, and moved to the following review date by
    ``y2y snooze`` or by a ``y2y refresh`` of a dataset that was due.
    It is what lets a dataset the steward has dealt with drop off the
    list until the next review date.

This module only reads. It works out which active datasets are due, or
come due soon, and renders that as markdown lines for a reconcile
report (the same shape as :mod:`pipeline.agol_group_audit`), so any
reconcile command can include the reminder. It never changes the
catalogue and never contacts ArcGIS Online.

Being due is a reminder for the steward, not a fault in the library, so
callers should not count it as a reconcile finding.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from . import inventory_manager

NO_SCHEDULE = "NA"

# (month, day) of each review date, by frequency. Quarterly reviews fall
# on the first day of each quarter; biannual reviews on the Q2 and Q4
# dates; annual reviews on the Q2 date.
REVIEW_DATES: dict[str, tuple[tuple[int, int], ...]] = {
    "quarterly": ((1, 1), (4, 1), (7, 1), (10, 1)),
    "biannually": ((4, 1), (10, 1)),
    "annually": ((4, 1),),
}

# A dataset added this close to a review date skips that date: it was
# current when it was ingested, so there is nothing to review yet.
NEW_DATASET_GRACE_DAYS = 30

# "Due soon" window for the report, in days.
UPCOMING_DAYS = 30


class UpdateItem(NamedTuple):
    dataset_id: str
    title: str
    file_path: str
    frequency: str
    due: date


class UpdateCheck(NamedTuple):
    today: date
    due: list[UpdateItem]        # review date is today or earlier
    upcoming: list[UpdateItem]   # review date within UPCOMING_DAYS
    tracked: int                 # active datasets with an update schedule


def today_utc() -> date:
    return datetime.now(UTC).date()


def has_schedule(frequency: Any) -> bool:
    return str(frequency or NO_SCHEDULE) in REVIEW_DATES


def next_review_date(frequency: str, after: date) -> date:
    """Return the first review date for ``frequency`` strictly after ``after``."""
    days = REVIEW_DATES[frequency]
    for year in (after.year, after.year + 1):
        for month, day in days:
            candidate = date(year, month, day)
            if candidate > after:
                return candidate
    raise AssertionError("unreachable: every frequency has a date each year")


def to_stored(day: date) -> str:
    """Return ``day`` in the catalogue's timestamp form."""
    return f"{day.isoformat()}T00:00:00Z"


def from_stored(value: Any) -> date | None:
    """Return the date in a stored timestamp, or ``None``."""
    if value is None or value == "":
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def next_due(
    frequency: Any, *, after: date | None = None, grace_days: int = 0,
) -> str | None:
    """Return the stored ``next_update_due`` for ``frequency``.

    The first review date after ``after`` (default today), or after
    ``after`` plus ``grace_days``. ``None`` when there is no schedule.
    """
    if not has_schedule(frequency):
        return None
    start = (after or today_utc()) + timedelta(days=grace_days)
    return to_stored(next_review_date(str(frequency), start))


def first_due(frequency: Any, *, added: date | None = None) -> str | None:
    """Return ``next_update_due`` for a dataset added on ``added``.

    A review date within :data:`NEW_DATASET_GRACE_DAYS` of that day is
    skipped.
    """
    return next_due(frequency, after=added, grace_days=NEW_DATASET_GRACE_DAYS)


def is_due(row: dict[str, Any], *, today: date | None = None) -> bool:
    """True if ``row`` has an update schedule and its review date has arrived."""
    if not has_schedule(row.get("update_frequency")):
        return False
    due = from_stored(row.get("next_update_due"))
    return due is not None and due <= (today or today_utc())


def check_rows(
    rows: list[dict[str, Any]], *, today: date | None = None,
) -> UpdateCheck:
    """Sort the active, scheduled datasets in ``rows`` into due and upcoming."""
    today = today or today_utc()
    horizon = today + timedelta(days=UPCOMING_DAYS)
    due: list[UpdateItem] = []
    upcoming: list[UpdateItem] = []
    tracked = 0
    for row in rows:
        # A deprecated or tombstoned dataset is never updated again.
        if row.get("status") != "active":
            continue
        frequency = str(row.get("update_frequency") or NO_SCHEDULE)
        if not has_schedule(frequency):
            continue
        tracked += 1
        when = from_stored(row.get("next_update_due"))
        if when is None:
            continue
        item = UpdateItem(
            dataset_id=str(row.get("dataset_id") or ""),
            title=str(row.get("title") or ""),
            file_path=str(row.get("file_path") or ""),
            frequency=frequency,
            due=when,
        )
        if when <= today:
            due.append(item)
        elif when <= horizon:
            upcoming.append(item)
    due.sort(key=lambda i: (i.due, i.title.casefold()))
    upcoming.sort(key=lambda i: (i.due, i.title.casefold()))
    return UpdateCheck(today=today, due=due, upcoming=upcoming, tracked=tracked)


def check(db_path: Path, *, today: date | None = None) -> UpdateCheck:
    """Run the update check against the catalogue at ``db_path``."""
    return check_rows(inventory_manager.load_inventory(db_path), today=today)


def _item_line(item: UpdateItem) -> str:
    return (
        f"- `{item.dataset_id}` {item.title} (`{item.file_path}`) — "
        f"updated {item.frequency}, review date {item.due.isoformat()}"
    )


def render_markdown(result: UpdateCheck) -> list[str]:
    """Render the check as markdown lines for a reconcile report.

    Only what there is to report: a section with nothing in it is left
    out, so no lines at all when nothing is due or coming up.
    """
    lines: list[str] = []
    if result.due:
        lines.extend(["## Updates due (reminder; not a library problem)", ""])
        lines.extend(_item_line(i) for i in result.due)
        lines.extend([
            "",
            ("For each dataset above, check whether the provider has released "
             "newer data, then do one of:"),
            "",
            ("- No newer data yet: `y2y snooze <dataset_id>` moves it to its "
             "next review date."),
            ("- A correction to the same dataset: edit the library file in "
             "place, then `y2y refresh <dataset_id>`. It moves to its next "
             "review date by itself."),
            ("- A new edition: ingest it as a new dataset, then "
             "`y2y update <old dataset_id> --set status=deprecated`."),
            ("- No more updates expected: "
             "`y2y update <dataset_id> --set update_frequency=NA`."),
        ])
        lines.append("")
    if result.upcoming:
        lines.append(f"## Updates due in the next {UPCOMING_DAYS} days (informational)")
        lines.append("")
        lines.extend(_item_line(i) for i in result.upcoming)
        lines.append("")
    return lines
