"""UTC timestamp helpers used as optimistic concurrency tokens for projects.

Projects already carry a ``date`` column (``timestamptz`` in PostgreSQL,
``DATETIME`` in SQLite tests). Normalizing it to microsecond UTC and advancing
it strictly monotonically on each write provides compare-and-swap conflict
detection without adding a schema migration.
"""
from datetime import datetime, timedelta, timezone
import re
from typing import Any, Optional

_ISO_FRACTION_RE = re.compile(
    r"^(?P<head>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<frac>\d+))?"
    r"(?P<tz>(?:[Zz]|[+-]\d{2}:\d{2})?)$"
)


def normalize_utc(value: datetime) -> datetime:
    """Return a timezone-aware UTC datetime for both aware and naive inputs."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_project_date(value: Optional[datetime]) -> Optional[str]:
    """Format a stored project timestamp as canonical microsecond ISO-8601 UTC."""
    if value is None:
        return None
    return normalize_utc(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_expected_date(raw: Any) -> datetime:
    """Parse a client-supplied ISO-8601 timestamp into a UTC datetime.

    Accepts ``Z``/``z``, explicit offsets, naive timestamps (treated as UTC),
    and arbitrary fractional second precision (compatible with Python 3.9).
    Raises ``ValueError`` for non-string, empty, or malformed values.
    """
    if not isinstance(raw, str):
        raise ValueError("expected_date must be an ISO-8601 string")
    text = raw.strip()
    if not text:
        raise ValueError("expected_date cannot be empty")

    match = _ISO_FRACTION_RE.match(text)
    if not match:
        raise ValueError("Invalid ISO-8601 timestamp")

    head = match.group("head").replace(" ", "T")
    frac = match.group("frac")
    tz = match.group("tz") or ""

    if frac is not None:
        frac_padded = (frac + "000000")[:6]
        normalized = f"{head}.{frac_padded}"
    else:
        normalized = head

    if tz in ("Z", "z"):
        normalized += "+00:00"
    elif tz:
        normalized += tz

    parsed = datetime.fromisoformat(normalized)
    return normalize_utc(parsed)


def db_dialect_name(db: Any) -> Optional[str]:
    """Return the SQLAlchemy dialect name for a session, or None when mocked."""
    bind = getattr(db, "bind", None)
    if bind is None:
        get_bind = getattr(db, "get_bind", None)
        if callable(get_bind):
            try:
                bind = get_bind()
            except Exception:
                bind = None
    dialect = getattr(bind, "dialect", None)
    return getattr(dialect, "name", None)


def next_project_date(
    current: Optional[datetime], dialect_name: Optional[str] = None
) -> datetime:
    """Return the next strictly monotonic UTC timestamp for a project row.

    Returns a timezone-aware UTC datetime for PostgreSQL (or when the existing
    value is already timezone-aware) and a naive UTC datetime for SQLite.
    """
    now_utc = datetime.now(timezone.utc)
    if current is not None:
        current_utc = normalize_utc(current)
        if now_utc <= current_utc:
            now_utc = current_utc + timedelta(microseconds=1)

    use_aware = dialect_name == "postgresql" or (
        current is not None and current.tzinfo is not None
    )
    return now_utc if use_aware else now_utc.replace(tzinfo=None)
