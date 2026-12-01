"""Calendar conflict checks.

Two read paths, in order of preference:
1. Google Calendar API (OAuth refresh token): freeBusy, and optional event
   creation when CALENDAR_WRITE_ENABLED=true.
2. A private iCal (ICS) URL (Google Calendar > Settings > "Secret address in
   iCal format"): read-only, no OAuth needed.

TablePilot's own confirmed reservations always count as busy time too.
"""
from __future__ import annotations

import logging
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..models import Reservation

log = logging.getLogger("tablepilot.calendar")

ACTIVE_RES_STATUSES = ("pending_approval", "awaiting_manual_booking", "confirmed")


@dataclass
class Busy:
    start: datetime  # aware
    end: datetime
    summary: str
    source: str  # google | ics | tablepilot


class CalendarError(Exception):
    pass


_cache: dict[str, tuple[float, list[Busy]]] = {}
_token_cache: dict[str, tuple[float, str]] = {}
CACHE_SECONDS = 600


def clear_cache() -> None:
    _cache.clear()
    _token_cache.clear()


def status() -> tuple[str, str]:
    s = get_settings()
    if s.google_api_configured:
        mode = "read + write" if s.calendar_write_enabled else "read-only"
        return "ok", f"Google Calendar API ({mode})"
    if s.google_calendar_ics_url:
        return "ok", "Private iCal feed (read-only)"
    return "not_configured", "No calendar connected; only TablePilot reservations are checked for conflicts."


def _google_token() -> str:
    s = get_settings()
    cached = _token_cache.get("google")
    if cached and cached[0] > _time.time():
        return cached[1]
    resp = httpx.post("https://oauth2.googleapis.com/token", data={
        "client_id": s.google_client_id, "client_secret": s.google_client_secret,
        "refresh_token": s.google_refresh_token, "grant_type": "refresh_token"}, timeout=15)
    if resp.status_code != 200:
        raise CalendarError(f"Google token refresh failed (HTTP {resp.status_code})")
    data = resp.json()
    _token_cache["google"] = (_time.time() + int(data.get("expires_in", 3600)) - 60, data["access_token"])
    return data["access_token"]


def _google_busy(start: datetime, end: datetime) -> list[Busy]:
    s = get_settings()
    token = _google_token()
    resp = httpx.post("https://www.googleapis.com/calendar/v3/freeBusy",
                      headers={"Authorization": f"Bearer {token}"},
                      json={"timeMin": start.isoformat(), "timeMax": end.isoformat(),
                            "items": [{"id": s.google_calendar_id}]}, timeout=15)
    if resp.status_code != 200:
        raise CalendarError(f"Google freeBusy failed (HTTP {resp.status_code})")
    cal = resp.json().get("calendars", {}).get(s.google_calendar_id, {})
    out = []
    for b in cal.get("busy", []):
        out.append(Busy(datetime.fromisoformat(b["start"].replace("Z", "+00:00")),
                        datetime.fromisoformat(b["end"].replace("Z", "+00:00")), "Busy (Google Calendar)", "google"))
    return out


def parse_ics(text: str, start: datetime, end: datetime) -> list[Busy]:
    import icalendar
    import recurring_ical_events

    cal = icalendar.Calendar.from_ical(text)
    out = []
    for ev in recurring_ical_events.of(cal).between(start, end):
        if str(ev.get("TRANSP", "OPAQUE")).upper() == "TRANSPARENT":
            continue
        ds, de = ev.get("DTSTART").dt, ev.get("DTEND").dt if ev.get("DTEND") else None
        if isinstance(ds, date) and not isinstance(ds, datetime):
            continue  # all-day events are not treated as dinner conflicts
        if de is None:
            de = ds + timedelta(hours=1)
        if ds.tzinfo is None:
            ds = ds.replace(tzinfo=clock.tz())
        if de.tzinfo is None:
            de = de.replace(tzinfo=clock.tz())
        out.append(Busy(ds, de, str(ev.get("SUMMARY", "Busy")), "ics"))
    return out


def _ics_busy(start: datetime, end: datetime) -> list[Busy]:
    resp = httpx.get(get_settings().google_calendar_ics_url, timeout=20, follow_redirects=True)
    if resp.status_code != 200:
        raise CalendarError(f"ICS fetch failed (HTTP {resp.status_code})")
    return parse_ics(resp.text, start, end)


def external_busy(day: date) -> list[Busy]:
    s = get_settings()
    if not (s.google_api_configured or s.google_calendar_ics_url):
        return []
    key = day.isoformat()
    hit = _cache.get(key)
    if hit and hit[0] > _time.time():
        return hit[1]
    start = datetime.combine(day, datetime.min.time(), tzinfo=clock.tz())
    end = start + timedelta(days=1, hours=3)
    busy = _google_busy(start, end) if s.google_api_configured else _ics_busy(start, end)
    _cache[key] = (_time.time() + CACHE_SECONDS, busy)
    return busy


def _window(day: str, hhmm: str, duration_min: int, buffer_min: int) -> tuple[datetime, datetime]:
    h, m = (int(x) for x in hhmm.split(":"))
    start = datetime.fromisoformat(day).replace(hour=h, minute=m, tzinfo=clock.tz())
    return start - timedelta(minutes=buffer_min), start + timedelta(minutes=duration_min + buffer_min)


def conflicts(session: Session, day: str, hhmm: str, duration_min: int = 120, buffer_min: int = 30,
              exclude_reservation_id: int | None = None) -> dict:
    """Return {'conflicts': [...], 'calendar_checked': bool, 'error': str|None}."""
    ws, we = _window(day, hhmm, duration_min, buffer_min)
    found, error, checked = [], None, False
    try:
        for b in external_busy(date.fromisoformat(day)):
            checked = True
            if b.start < we and b.end > ws:
                found.append({"summary": b.summary, "start": b.start.astimezone(clock.tz()).strftime("%-I:%M %p"),
                              "end": b.end.astimezone(clock.tz()).strftime("%-I:%M %p"), "source": b.source})
        s = get_settings()
        checked = checked or bool(s.google_api_configured or s.google_calendar_ics_url)
    except Exception as exc:
        error = f"Calendar check failed: {type(exc).__name__}"
        log.warning("calendar check failed: %s", type(exc).__name__)
    q = select(Reservation).where(Reservation.date == day, Reservation.status.in_(ACTIVE_RES_STATUSES))
    for r in session.scalars(q):
        if exclude_reservation_id and r.id == exclude_reservation_id:
            continue
        rs, re_ = _window(r.date, r.time, duration_min, 0)
        if rs < we and re_ > ws:
            found.append({"summary": f"TablePilot reservation: {r.restaurant.name} at {r.time}",
                          "start": r.time, "end": None, "source": "tablepilot", "reservation_id": r.id})
    return {"conflicts": found, "calendar_checked": checked, "error": error}


def create_event(reservation, restaurant_name: str, address: str | None, duration_min: int = 120) -> str | None:
    """Create a Google Calendar event for a confirmed reservation (if write is enabled)."""
    s = get_settings()
    if not (s.google_api_configured and s.calendar_write_enabled):
        return None
    start, _ = _window(reservation.date, reservation.time, 0, 0)
    end = start + timedelta(minutes=duration_min)
    token = _google_token()
    body = {
        "summary": f"Dinner: {restaurant_name} ({reservation.party_size})",
        "location": address or restaurant_name,
        "description": f"Confirmation: {reservation.confirmation_code or 'n/a'}\nAdded by TablePilot",
        "start": {"dateTime": start.isoformat()}, "end": {"dateTime": end.isoformat()},
    }
    resp = httpx.post(f"https://www.googleapis.com/calendar/v3/calendars/{s.google_calendar_id}/events",
                      headers={"Authorization": f"Bearer {token}"}, json=body, timeout=15)
    if resp.status_code not in (200, 201):
        raise CalendarError(f"event create failed (HTTP {resp.status_code})")
    return resp.json().get("id")


def utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc)
