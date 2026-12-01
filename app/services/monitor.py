"""Monitoring engine.

`tick()` runs every minute (APScheduler). Monitoring jobs live in the
database, so they survive restarts; the scheduler only drives the tick.

Per active job, per restaurant, per date:
  1. Stop if the date range is over or a matching reservation is confirmed.
  2. Release reminders: when a verified/reported release time is near, alert
     with the direct booking link (dedup per restaurant/date/party).
  3. Availability checks, ONLY through providers that are authorized and
     configured (or the simulation provider when simulation mode is on).
     Checks run every `check_interval_minutes`, and every minute in the
     15 minutes around a release. Per-provider rate limits and failure
     backoff apply.
  4. New matching slots become ONE digest alert per job per pass; each slot
     is alerted once ever (alerted_slots table), so alerts never repeat.

Platforms without authorized access (Resy, Tock) are covered by official
notification emails, handled in services/inbound.py.
"""
from __future__ import annotations

import hashlib
import logging
import time as _time
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..models import AlertedSlot, AvailabilitySnapshot, MonitorJob, Reservation, Restaurant
from ..providers import (ProviderError, ProviderNotConfigured, ProviderTransientError, ProviderUnsupported,
                         RateLimited, Slot, availability_provider_for, provider_for)
from . import calendar as cal
from . import health, releases
from .notify import notify
from .prefs import get_prefs
from .reservations import complete_past, cancellation_reminders

log = logging.getLogger("tablepilot.monitor")

RELEASE_WINDOW_MINUTES = 15


def daterange(start: str, end: str, weekdays: list | None = None):
    d, e = date.fromisoformat(start), date.fromisoformat(end)
    while d <= e:
        if weekdays is None or d.weekday() in weekdays:
            yield d
        d += timedelta(days=1)


def create_job(session: Session, *, restaurant_ids: list[int], start_date: str, end_date: str, party_size: int,
               time_start: str, time_end: str, label: str | None = None, occasion: str | None = None,
               weekdays: list[int] | None = None, created_via: str = "dashboard",
               check_interval_minutes: int = 30) -> tuple[MonitorJob, bool]:
    """Create a job, or return the identical active one (dedup). Returns (job, created)."""
    if not restaurant_ids:
        raise ValueError("Pick at least one restaurant.")
    if end_date < start_date:
        start_date, end_date = end_date, start_date
    if date.fromisoformat(end_date) < clock.today():
        raise ValueError("That date range is already over.")
    ids = sorted(set(int(i) for i in restaurant_ids))
    for job in session.scalars(select(MonitorJob).where(MonitorJob.status == "active")):
        if (sorted(job.restaurant_ids) == ids and job.start_date == start_date and job.end_date == end_date
                and job.party_size == party_size and job.time_start == time_start and job.time_end == time_end):
            return job, False
    if not label:
        names = [session.get(Restaurant, i).name for i in ids[:3]]
        label = ", ".join(names) + (f" +{len(ids) - 3}" if len(ids) > 3 else "")
    job = MonitorJob(label=label, restaurant_ids=ids, start_date=start_date, end_date=end_date, party_size=party_size,
                     time_start=time_start, time_end=time_end, occasion=occasion, weekdays=weekdays,
                     created_via=created_via, check_interval_minutes=max(5, check_interval_minutes),
                     last_provider_check_at={})
    session.add(job)
    session.flush()
    return job, True


def in_window(hhmm: str, start: str, end: str) -> bool:
    return start <= hhmm <= end


def _fmt_date(d: str) -> str:
    return date.fromisoformat(d).strftime("%a %b %-d")


def _fmt_time(hhmm: str) -> str:
    return datetime.strptime(hhmm, "%H:%M").strftime("%-I:%M %p")


def slot_key(s: Slot) -> str:
    return f"{s.restaurant_id}:{s.date}:{s.time}:{s.party_size}:{s.source}"


def slot_lines(session: Session, restaurant: Restaurant, s: Slot, source_label: str) -> tuple[str, dict]:
    """Every alert line carries restaurant, date, time, party, cost, cancellation terms and link."""
    prefs = get_prefs(session)
    link = s.booking_url or provider_for(restaurant).booking_link(restaurant, s.date, s.party_size, s.time)
    cost = (f"~${restaurant.price_pp_estimate}/person (~${restaurant.price_pp_estimate * s.party_size} total, estimate)"
            if restaurant.price_pp_estimate else "unknown")
    terms = s.cancellation_terms or restaurant.cancellation_policy or "unknown, check before booking"
    cc = cal.conflicts(session, s.date, s.time, prefs.dining_duration_minutes, prefs.travel_buffer_minutes)
    conflict = ("conflict: " + "; ".join(c["summary"] for c in cc["conflicts"]) if cc["conflicts"]
                else ("free" if cc["calendar_checked"] else "not connected"))
    text = "\n".join([
        f"{restaurant.name} ({restaurant.neighborhood or ''}) · {_fmt_date(s.date)} at {_fmt_time(s.time)} · party of {s.party_size}",
        f"  Estimated cost: {cost}",
        f"  Cancellation terms: {terms}",
        f"  Calendar: {conflict} · Source: {source_label}",
        (f"  Booking page (real; this slot is simulated): {link}" if s.is_simulated else f"  Book: {link}")
        if link else "  Book: open the restaurant's page",
    ])
    payload = {"restaurant": restaurant.name, "restaurant_id": restaurant.id, "date": s.date, "time": s.time,
               "party_size": s.party_size, "booking_link": link, "source": s.source,
               "est_cost_pp": restaurant.price_pp_estimate, "cancellation_terms": terms,
               "calendar_conflicts": cc["conflicts"], "is_simulated": s.is_simulated}
    return text, payload


def send_digest(session: Session, job: MonitorJob, found: list[tuple[Restaurant, Slot, str]]) -> object:
    """One notification per monitoring pass listing only slots never alerted before."""
    fresh = []
    for r, s, label in found:
        key = slot_key(s)
        if session.scalar(select(AlertedSlot.id).where(AlertedSlot.slot_key == key)) is None:
            fresh.append((r, s, label, key))
    if not fresh:
        return None
    fresh.sort(key=lambda x: (x[1].date, x[1].time))
    simulated = all(s.is_simulated for _, s, _, _ in fresh)
    shown = fresh[:15]
    blocks, items = [], []
    for r, s, label, _ in shown:
        text, payload = slot_lines(session, r, s, label)
        blocks.append(text)
        items.append(payload)
    if len(fresh) > len(shown):
        blocks.append(f"…and {len(fresh) - len(shown)} more in the dashboard.")
    first_r, first_s = fresh[0][0], fresh[0][1]
    names = sorted({r.name for r, _, _, _ in fresh})
    title = (f"Table open: {first_r.name}, {_fmt_date(first_s.date)} {_fmt_time(first_s.time)} for {first_s.party_size}"
             if len(fresh) == 1 else
             f"{len(fresh)} tables open: {', '.join(names[:3])}{' +' + str(len(names) - 3) if len(names) > 3 else ''}")
    keys = sorted(k for *_, k in fresh)
    n = notify(session, kind="availability", dedup_key=f"avail:{job.id}:{hashlib.sha1('|'.join(keys).encode()).hexdigest()[:16]}",
               title=title, body="\n\n".join(blocks), restaurant_id=first_r.id, is_simulated=simulated,
               link=items[0]["booking_link"],
               payload={**items[0], "slots": items, "job_id": job.id, "count": len(fresh)})
    for *_, key in fresh:
        session.add(AlertedSlot(slot_key=key, notification_id=n.id if n else None))
    session.flush()
    return n


def _release_reminder(session: Session, job: MonitorJob, r: Restaurant, d: date, now: datetime) -> bool:
    prefs = get_prefs(session)
    info = releases.release_for(r, d, prefs.unknown_release_time_reminder)
    if info.release_at_local is None:
        return False
    lead = timedelta(minutes=prefs.release_reminder_lead_minutes)
    if not (info.release_at_local - lead <= now <= info.release_at_local + timedelta(minutes=5)):
        return False
    link = provider_for(r).booking_link(r, d.isoformat(), job.party_size)
    status_word = "verified" if info.status == "verified" else "reported, not yet verified by you"
    if info.time_known:
        title = f"{r.name} releases {_fmt_date(d.isoformat())} tables at {info.release_at_local.strftime('%-I:%M %p')}"
        timing = f"Release: {info.label} ({status_word})."
    else:
        title = f"{r.name} should release {_fmt_date(d.isoformat())} tables today"
        timing = f"Release day per a {status_word} schedule; the exact time is not published."
    body = "\n".join([
        timing,
        f"Party size: {job.party_size} · Window: {_fmt_time(job.time_start)}–{_fmt_time(job.time_end)}",
        f"Estimated cost: ~${r.price_pp_estimate}/person (estimate)" if r.price_pp_estimate else "Estimated cost: unknown",
        f"Cancellation terms: {r.cancellation_policy or 'unknown, check before booking'}",
        f"Book: {link}" if link else "",
        "TablePilot does not book on Resy automatically; open the link at release time.",
    ])
    n = notify(session, kind="release_reminder", dedup_key=f"release:{r.id}:{d.isoformat()}:{job.party_size}",
               title=title, body=body, restaurant_id=r.id, link=link,
               payload={"restaurant": r.name, "date": d.isoformat(), "booking_link": link, "job_id": job.id,
                        "release_at": info.release_at_local.isoformat(), "time_known": info.time_known,
                        "restaurant_id": r.id})
    return n is not None


def _near_release(r: Restaurant, d: date, now: datetime) -> bool:
    info = releases.release_for(r, d)
    if info.release_at_local is None or not info.time_known:
        return False
    return abs((now - info.release_at_local).total_seconds()) <= RELEASE_WINDOW_MINUTES * 60


def _check_due(job: MonitorJob, r: Restaurant, dates: list[date], now: datetime) -> bool:
    last_iso = (job.last_provider_check_at or {}).get(str(r.id))
    if not last_iso:
        return True
    last = datetime.fromisoformat(last_iso)
    interval = 1 if any(_near_release(r, d, now) for d in dates) else job.check_interval_minutes
    return clock.utcnow_naive() - last >= timedelta(minutes=interval) - timedelta(seconds=5)


def _get_with_retry(provider, r, d: str, party: int, attempts: int = 3, base_delay: float = 0.5):
    for i in range(attempts):
        try:
            return provider.get_availability(r, d, party)
        except ProviderTransientError:
            if i == attempts - 1:
                raise
            _time.sleep(base_delay * (2 ** i))


def run_job(session: Session, job: MonitorJob, now: datetime | None = None) -> dict:
    now = now or clock.localnow()
    stats = {"reminders": 0, "alerts": 0, "checks": 0, "errors": 0, "skipped": []}
    today = now.date()
    if date.fromisoformat(job.end_date) < today:
        job.status, job.status_reason = "expired", "Requested dates have passed"
        return stats

    dates = [d for d in daterange(max(job.start_date, today.isoformat()), job.end_date, job.weekdays)]
    found: list = []
    for rid in job.restaurant_ids:
        r = session.get(Restaurant, rid)
        if r is None:
            continue
        for d in dates:
            if _release_reminder(session, job, r, d, now):
                stats["reminders"] += 1

        provider = availability_provider_for(r)
        if provider is None:
            stats["skipped"].append({"restaurant": r.name, "reason": "no authorized automated access"})
            continue
        if health.in_backoff(session, provider.name):
            stats["skipped"].append({"restaurant": r.name, "reason": f"{provider.name} backing off after errors"})
            continue
        if not _check_due(job, r, dates, now):
            continue
        checked_any = False
        for d in dates:
            released = releases.is_released(r, d)
            if released is False:
                continue  # not bookable yet per a usable schedule: do not waste requests
            try:
                slots = _get_with_retry(provider, r, d.isoformat(), job.party_size)
            except RateLimited:
                stats["skipped"].append({"restaurant": r.name, "reason": "rate limited"})
                break
            except (ProviderUnsupported, ProviderNotConfigured) as exc:
                stats["skipped"].append({"restaurant": r.name, "reason": str(exc)[:120]})
                break
            except (ProviderTransientError, ProviderError, OSError) as exc:
                stats["errors"] += 1
                health.record_failure(session, provider.name, f"{type(exc).__name__}: {exc}")
                r.last_check_at, r.last_check_status = clock.utcnow_naive(), f"error: {type(exc).__name__}"
                break
            checked_any = True
            stats["checks"] += 1
            health.record_success(session, provider.name)
            r.last_check_at = r.last_success_at = clock.utcnow_naive()
            r.last_check_status = f"{len(slots)} slot(s)" + (" (simulated)" if provider.name == "mock" else "")
            for s in slots:
                session.add(AvailabilitySnapshot(restaurant_id=r.id, provider=s.provider, source=s.source,
                                                 is_simulated=s.is_simulated, date=s.date, time=s.time,
                                                 party_size=s.party_size, seating=s.seating,
                                                 booking_url=s.booking_url, observed_at=s.observed_at))
                if in_window(s.time, job.time_start, job.time_end):
                    label = "SIMULATED (not real availability)" if s.is_simulated else f"Live check via {provider.label}"
                    found.append((r, s, label))
        if checked_any:
            lp = dict(job.last_provider_check_at or {})
            lp[str(r.id)] = clock.utcnow_naive().isoformat()
            job.last_provider_check_at = lp
    if found and send_digest(session, job, found):
        stats["alerts"] += 1
    job.last_run_at = clock.utcnow_naive()
    return stats


def _fulfilled_by_existing(session: Session, job: MonitorJob) -> Reservation | None:
    q = select(Reservation).where(Reservation.status == "confirmed", Reservation.date >= job.start_date,
                                  Reservation.date <= job.end_date)
    for res in session.scalars(q):
        if res.restaurant_id in job.restaurant_ids or (job.occasion and job.occasion == res.occasion):
            return res
    return None


def tick(session: Session) -> dict:
    """One scheduler pass. Every step is isolated so one failure never stops the rest."""
    summary = {"jobs": 0, "reminders": 0, "alerts": 0, "errors": 0}
    try:
        complete_past(session)
    except Exception:
        log.exception("complete_past failed")
    for job in list(session.scalars(select(MonitorJob).where(MonitorJob.status == "active"))):
        try:
            res = _fulfilled_by_existing(session, job)
            if res:
                job.status, job.status_reason = "fulfilled", f"Reservation confirmed at {res.restaurant.name} on {res.date}"
                continue
            with session.begin_nested():
                stats = run_job(session, job)
            summary["jobs"] += 1
            summary["reminders"] += stats["reminders"]
            summary["alerts"] += stats["alerts"]
            summary["errors"] += stats["errors"]
        except Exception:
            summary["errors"] += 1
            log.exception("monitor job %s failed", job.id)
    try:
        cancellation_reminders(session)
    except Exception:
        log.exception("cancellation reminders failed")
    return summary


def serialize(session: Session, job: MonitorJob) -> dict:
    names = []
    coverage = []
    for rid in job.restaurant_ids:
        r = session.get(Restaurant, rid)
        if not r:
            continue
        names.append(r.name)
        p = availability_provider_for(r)
        if p and p.name == "mock":
            how = "simulated checks"
        elif p:
            how = f"live checks via {p.label}"
        elif provider_for(r).capabilities.official_notify:
            how = f"{provider_for(r).label} Notify emails + release reminders"
        else:
            how = "release reminders + links"
        coverage.append({"restaurant_id": r.id, "restaurant": r.name, "how": how,
                         "notify_link": provider_for(r).notify_setup_link(r, job.start_date, job.party_size),
                         "release_status": r.release_status})
    return {
        "id": job.id, "label": job.label, "restaurant_ids": job.restaurant_ids, "restaurants": names,
        "start_date": job.start_date, "end_date": job.end_date, "party_size": job.party_size,
        "time_start": job.time_start, "time_end": job.time_end, "weekdays": job.weekdays, "occasion": job.occasion,
        "status": job.status, "status_reason": job.status_reason, "check_interval_minutes": job.check_interval_minutes,
        "last_run_at": job.last_run_at.isoformat() + "Z" if job.last_run_at else None,
        "coverage": coverage, "created_via": job.created_via,
    }
