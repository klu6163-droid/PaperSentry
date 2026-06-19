"""Local time helpers for PaperSentry.

SQLite stores naive datetimes in this project. Treat those values as local
wall-clock time so daily reports and the dashboard use the same day boundary as
the user sees in the UI.
"""

from datetime import date, datetime, time, timedelta, timezone


def now_local_naive() -> datetime:
    """Return the current local time as a naive datetime."""
    return datetime.now().replace(tzinfo=None)


def parse_report_date(date_str: str | None = None) -> date:
    """Parse YYYY-MM-DD or return today's local date."""
    if date_str:
        return datetime.strptime(date_str, "%Y-%m-%d").date()
    return now_local_naive().date()


def day_bounds_local_naive(date_str: str | None = None) -> tuple[datetime, datetime]:
    """Return [start, end) bounds for a local calendar day."""
    target_date = parse_report_date(date_str)
    start = datetime.combine(target_date, time.min)
    return start, start + timedelta(days=1)


def to_local_naive(value: datetime | None) -> datetime | None:
    """Convert an aware datetime to local naive time; keep naive values as-is."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone().replace(tzinfo=None)


def legacy_utc_naive_to_local(value: datetime | None) -> datetime | None:
    """Convert legacy naive UTC values to naive local time.

    Older PaperSentry runs used datetime.utcnow() for created_at/updated_at.
    New code stores local time, but report queries include this conversion so
    existing rows generated around midnight remain visible on the expected day.
    """
    if value is None:
        return None
    if value.tzinfo is not None:
        return to_local_naive(value)
    return value.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
