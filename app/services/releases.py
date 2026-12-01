"""Reservation release schedules.

Only schedules with status "verified" or "reported" are used for reminders.
"conflicting" and "unknown" schedules never produce a release time: the
dashboard asks you to verify them instead. A known release day with no
published time produces a day-of reminder that says the time is unknown.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from dateutil.relativedelta import relativedelta

from .. import clock

USABLE = {"verified", "reported"}


@dataclass
class ReleaseInfo:
    restaurant_id: int
    target_date: date
    release_at_local: datetime | None  # None when unknown
    time_known: bool
    status: str
    note: str | None

    @property
    def label(self) -> str:
        if self.release_at_local is None:
            return "Release schedule unknown"
        when = self.release_at_local.strftime("%a %b %-d")
        if self.time_known:
            return f"{when} at {self.release_at_local.strftime('%-I:%M %p')}"
        return f"{when} (time not published)"


def release_for(restaurant, target: date, reminder_time_if_unknown: str = "08:00") -> ReleaseInfo:
    status = restaurant.release_status or "unknown"
    if status not in USABLE:
        return ReleaseInfo(restaurant.id, target, None, False, status, restaurant.release_note)

    release_day: date | None = None
    if restaurant.release_pattern in (None, "rolling") and restaurant.release_days_ahead is not None:
        release_day = target - timedelta(days=int(restaurant.release_days_ahead))
    elif restaurant.release_pattern == "monthly" and restaurant.release_day_of_month and restaurant.release_months_ahead is not None:
        first_of_target = target.replace(day=1)
        release_month = first_of_target - relativedelta(months=int(restaurant.release_months_ahead))
        release_day = release_month.replace(day=min(int(restaurant.release_day_of_month), 28))
    if release_day is None:
        return ReleaseInfo(restaurant.id, target, None, False, "unknown", restaurant.release_note)

    time_known = bool(restaurant.release_time)
    hhmm = restaurant.release_time or reminder_time_if_unknown
    h, m = (int(x) for x in hhmm.split(":"))
    local = datetime.combine(release_day, time(h, m), tzinfo=clock.tz())
    return ReleaseInfo(restaurant.id, target, local, time_known, status, restaurant.release_note)


def is_released(restaurant, target: date) -> bool | None:
    """True/False if we can tell from a usable schedule, None if unknown."""
    info = release_for(restaurant, target)
    if info.release_at_local is None:
        return None
    if not info.time_known:
        today, release_day = clock.localnow().date(), info.release_at_local.date()
        if today == release_day:
            return None  # released at some unpublished time today
        return today > release_day
    return clock.localnow() >= info.release_at_local


def booking_horizon(restaurant) -> date | None:
    """Furthest date currently bookable, per a usable rolling schedule."""
    if restaurant.release_status not in USABLE or restaurant.release_days_ahead is None:
        return None
    now = clock.localnow()
    horizon = now.date() + timedelta(days=int(restaurant.release_days_ahead))
    if restaurant.release_time:
        h, m = (int(x) for x in restaurant.release_time.split(":"))
        if now.time() < time(h, m):
            horizon -= timedelta(days=1)
    return horizon


def upcoming_releases(restaurants, days: int = 14, party_dates: dict | None = None) -> list[ReleaseInfo]:
    """Releases in the next `days` days for watchlisted restaurants.

    For each restaurant with a usable rolling schedule, the release happening on
    each of the next `days` days unlocks the date `release_days_ahead` later.
    """
    out = []
    now = clock.localnow()
    for r in restaurants:
        if r.release_status not in USABLE or r.release_days_ahead is None:
            continue
        for i in range(days):
            target = now.date() + timedelta(days=i + int(r.release_days_ahead))
            info = release_for(r, target)
            if info.release_at_local and info.release_at_local >= now - timedelta(minutes=1):
                out.append(info)
    out.sort(key=lambda x: x.release_at_local)
    return out


def monitored_releases(session, days_ahead: int = 60) -> list[ReleaseInfo]:
    """Releases that unlock a date you are actually monitoring (active jobs only).

    Every watchlisted restaurant releases a new date every day, so listing all of
    them is noise. This returns only the releases that matter to your monitors.
    """
    from sqlalchemy import select
    from ..models import MonitorJob, Restaurant

    now = clock.localnow()
    horizon = now + timedelta(days=days_ahead)
    seen, out = set(), []
    for job in session.scalars(select(MonitorJob).where(MonitorJob.status == "active")):
        d = max(date.fromisoformat(job.start_date), now.date())
        end = date.fromisoformat(job.end_date)
        while d <= end:
            if job.weekdays is None or d.weekday() in job.weekdays:
                for rid in job.restaurant_ids:
                    if (rid, d) in seen:
                        continue
                    r = session.get(Restaurant, rid)
                    if r is None:
                        continue
                    info = release_for(r, d)
                    if info.release_at_local and now - timedelta(minutes=1) <= info.release_at_local <= horizon:
                        seen.add((rid, d))
                        out.append(info)
            d += timedelta(days=1)
    out.sort(key=lambda x: x.release_at_local)
    return out
