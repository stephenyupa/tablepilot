"""Single source of "now", so tests can freeze time."""
from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from .config import get_settings

_frozen_utc: datetime | None = None


def freeze(dt_utc: datetime | None) -> None:
    """Freeze the clock at a UTC datetime (tests only). Pass None to unfreeze."""
    global _frozen_utc
    if dt_utc is not None and dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    _frozen_utc = dt_utc


def tz() -> ZoneInfo:
    return ZoneInfo(get_settings().timezone)


def utcnow() -> datetime:
    """Aware UTC now."""
    return _frozen_utc or datetime.now(timezone.utc)


def utcnow_naive() -> datetime:
    """Naive UTC now, the format stored in the database."""
    return utcnow().replace(tzinfo=None)


def localnow() -> datetime:
    return utcnow().astimezone(tz())


def today() -> date:
    return localnow().date()


def to_utc_naive(local_dt: datetime) -> datetime:
    if local_dt.tzinfo is None:
        local_dt = local_dt.replace(tzinfo=tz())
    return local_dt.astimezone(timezone.utc).replace(tzinfo=None)


def utc_naive_to_local(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(tz())
