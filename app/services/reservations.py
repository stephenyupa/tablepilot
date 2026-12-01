"""Reservation tracking, human-in-the-loop approval, duplicate and conflict prevention.

Lifecycle
  pending_approval        created by you or the agent; nothing has been booked
  awaiting_manual_booking approved, but the platform has no authorized booking
                          integration, so you finish on the platform's own page
  confirmed               booked (you confirmed it, or an authorized integration did)
  completed / cancelled / declined

The agent can only create pending_approval requests. Approving, confirming and
cancelling require an explicit confirm=True from the dashboard or API.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..models import MonitorJob, Reservation, Restaurant
from ..providers import Slot, provider_for, registry
from . import calendar as cal
from .notify import notify
from .prefs import get_prefs

ACTIVE = ("pending_approval", "awaiting_manual_booking", "confirmed")


class ReservationError(Exception):
    code = "reservation_error"


class DuplicateReservation(ReservationError):
    code = "duplicate"


class ConflictingReservation(ReservationError):
    code = "conflict"


class ConfirmationRequired(ReservationError):
    code = "confirmation_required"


def _overlaps(t1: str, t2: str, minutes: int) -> bool:
    a = datetime.strptime(t1, "%H:%M")
    b = datetime.strptime(t2, "%H:%M")
    return abs((a - b).total_seconds()) < minutes * 60


def check_duplicates(session: Session, restaurant_id: int, day: str, hhmm: str, exclude_id: int | None = None,
                     window_minutes: int = 180) -> None:
    rows = session.scalars(select(Reservation).where(Reservation.date == day, Reservation.status.in_(ACTIVE)))
    for r in rows:
        if exclude_id and r.id == exclude_id:
            continue
        if r.restaurant_id == restaurant_id:
            raise DuplicateReservation(
                f"You already have an active reservation at {r.restaurant.name} on {day} ({r.time}, status {r.status}).")
        if _overlaps(r.time, hhmm, window_minutes):
            raise ConflictingReservation(
                f"You already have {r.restaurant.name} at {r.time} on {day} ({r.status}). TablePilot does not hold "
                f"two tables for the same evening; cancel or decline that one first.")


def estimate(restaurant: Restaurant, party_size: int) -> dict:
    pp = restaurant.price_pp_estimate
    return {"per_person": pp, "total": pp * party_size if pp else None, "status": restaurant.price_status}


def request_booking(session: Session, *, restaurant_id: int, day: str, hhmm: str, party_size: int | None = None,
                    occasion: str | None = None, source: str = "manual", is_simulated: bool = False,
                    notes: str | None = None) -> Reservation:
    prefs = get_prefs(session)
    party_size = party_size or prefs.default_party_size
    r = session.get(Restaurant, restaurant_id)
    if r is None:
        raise ReservationError("Unknown restaurant")
    if date.fromisoformat(day) < clock.today():
        raise ReservationError("That date has passed.")
    check_duplicates(session, restaurant_id, day, hhmm)

    warnings = []
    cost = estimate(r, party_size)
    over = False
    if cost["per_person"]:
        if cost["per_person"] > prefs.budget_standard_max:
            over = True
            if cost["per_person"] > prefs.budget_special_max:
                warnings.append(f"Estimated ${cost['per_person']}/person is above even your special-occasion "
                                f"budget (${prefs.budget_special_max}).")
            else:
                warnings.append(f"Estimated ${cost['per_person']}/person is above your standard budget "
                                f"(${prefs.budget_standard_max}); this needs special-occasion approval.")
    if r.cancellation_fee_pp and r.cancellation_fee_pp > prefs.max_cancellation_fee_pp:
        warnings.append(f"Cancellation fee ${r.cancellation_fee_pp:.0f}/person exceeds your "
                        f"${prefs.max_cancellation_fee_pp} limit.")
    if r.cancellation_status == "unknown":
        warnings.append("Cancellation policy unknown: check the booking page before you commit.")
    cc = cal.conflicts(session, day, hhmm, prefs.dining_duration_minutes, prefs.travel_buffer_minutes)
    for c in cc["conflicts"]:
        warnings.append(f"Calendar conflict: {c['summary']} ({c['start']}{'–' + c['end'] if c.get('end') else ''}).")
    if cc["error"]:
        warnings.append(cc["error"])
    if is_simulated:
        warnings.insert(0, "SIMULATED: this slot came from the simulation provider, not a real platform.")

    res = Reservation(
        restaurant_id=r.id, date=day, time=hhmm, party_size=party_size, occasion=occasion, status="pending_approval",
        source=source, is_simulated=is_simulated, booking_url=provider_for(r).booking_link(r, day, party_size, hhmm),
        est_cost_pp=cost["per_person"], deposit_pp=None, cancellation_policy=r.cancellation_policy,
        over_standard_budget=over, warnings=warnings, notes=notes)
    session.add(res)
    session.flush()
    return res


def approve(session: Session, reservation_id: int, confirm: bool = False) -> dict:
    """Approve a pending request. Books only through an authorized integration."""
    if not confirm:
        raise ConfirmationRequired("Approval needs confirm=true after you have reviewed the details.")
    res = session.get(Reservation, reservation_id)
    if res is None or res.status != "pending_approval":
        raise ReservationError("No pending request with that id.")
    check_duplicates(session, res.restaurant_id, res.date, res.time, exclude_id=res.id)
    res.approved_at = clock.utcnow_naive()
    r = res.restaurant
    p = registry()["mock"] if res.is_simulated else provider_for(r)
    if p.capabilities.automated_booking and p.is_configured():
        slot = Slot(restaurant_id=r.id, date=res.date, time=res.time, party_size=res.party_size, provider=p.name,
                    source="simulated" if res.is_simulated else "live_api", is_simulated=res.is_simulated)
        result = p.book(r, slot, res.party_size)
        _confirm(session, res, result.confirmation_code, result.cancellation_deadline)
        return {"status": "confirmed", "confirmation_code": result.confirmation_code,
                "is_simulated": result.is_simulated, "detail": result.detail}
    res.status = "awaiting_manual_booking"
    return {"status": "awaiting_manual_booking", "booking_link": res.booking_url,
            "detail": f"{provider_for(r).label} has no authorized booking integration. Finish on the booking page, "
                      f"then tap 'I booked it' so TablePilot can track it and stop monitoring."}


def _confirm(session: Session, res: Reservation, code: str | None, deadline: str | None) -> None:
    res.status = "confirmed"
    res.confirmation_code = code
    res.cancellation_deadline = deadline
    res.confirmed_at = clock.utcnow_naive()
    stopped = fulfil_monitors(session, res)
    prefs = get_prefs(session)
    try:
        if not res.is_simulated:
            res.calendar_event_id = cal.create_event(res, res.restaurant.name, res.restaurant.address,
                                                     prefs.dining_duration_minutes)
    except Exception as exc:
        res.warnings = list(res.warnings or []) + [f"Calendar event not created: {type(exc).__name__}"]
    notify(session, kind="booking", dedup_key=f"confirmed:{res.id}",
           title=f"Confirmed: {res.restaurant.name}, {_pretty(res.date)} at {_pretty_time(res.time)}",
           body=_details_text(res) + (f"\nStopped {stopped} monitoring job(s)." if stopped else ""),
           restaurant_id=res.restaurant_id, is_simulated=res.is_simulated,
           payload={"reservation_id": res.id})


def mark_booked(session: Session, reservation_id: int, *, confirm: bool = False, confirmation_code: str | None = None,
                cancellation_deadline: str | None = None, hhmm: str | None = None) -> Reservation:
    if not confirm:
        raise ConfirmationRequired("Marking as booked needs confirm=true.")
    res = session.get(Reservation, reservation_id)
    if res is None or res.status not in ("pending_approval", "awaiting_manual_booking"):
        raise ReservationError("No open request with that id.")
    if hhmm:
        res.time = hhmm
    check_duplicates(session, res.restaurant_id, res.date, res.time, exclude_id=res.id)
    _confirm(session, res, confirmation_code, cancellation_deadline)
    return res


def add_existing(session: Session, *, restaurant_id: int, day: str, hhmm: str, party_size: int, occasion: str | None,
                 confirmation_code: str | None = None, cancellation_deadline: str | None = None,
                 source: str = "manual", notes: str | None = None) -> Reservation:
    """Track a reservation you already made elsewhere."""
    check_duplicates(session, restaurant_id, day, hhmm)
    r = session.get(Restaurant, restaurant_id)
    if r is None:
        raise ReservationError("Unknown restaurant")
    res = Reservation(restaurant_id=r.id, date=day, time=hhmm, party_size=party_size, occasion=occasion,
                      status="pending_approval", source=source, est_cost_pp=r.price_pp_estimate,
                      booking_url=provider_for(r).booking_link(r, day, party_size, hhmm),
                      cancellation_policy=r.cancellation_policy, warnings=[], notes=notes)
    session.add(res)
    session.flush()
    _confirm(session, res, confirmation_code, cancellation_deadline)
    return res


def decline(session: Session, reservation_id: int) -> Reservation:
    res = session.get(Reservation, reservation_id)
    if res is None or res.status not in ("pending_approval", "awaiting_manual_booking"):
        raise ReservationError("No open request with that id.")
    res.status = "declined"
    return res


def cancel(session: Session, reservation_id: int, confirm: bool = False) -> dict:
    if not confirm:
        raise ConfirmationRequired("Cancelling needs confirm=true.")
    res = session.get(Reservation, reservation_id)
    if res is None or res.status != "confirmed":
        raise ReservationError("No confirmed reservation with that id.")
    res.status = "cancelled"
    note = ("Removed from TablePilot. This does not cancel it on "
            f"{provider_for(res.restaurant).label}: cancel there too"
            + (f" before {res.cancellation_deadline} to avoid fees." if res.cancellation_deadline else "."))
    return {"status": "cancelled", "detail": note, "booking_link": res.booking_url}


def fulfil_monitors(session: Session, res: Reservation) -> int:
    count = 0
    for job in session.scalars(select(MonitorJob).where(MonitorJob.status == "active")):
        in_range = job.start_date <= res.date <= job.end_date
        same_restaurant = res.restaurant_id in (job.restaurant_ids or [])
        same_occasion = bool(job.occasion and job.occasion == res.occasion)
        if in_range and (same_restaurant or same_occasion):
            job.status = "fulfilled"
            job.status_reason = f"Reservation confirmed at {res.restaurant.name} on {res.date}"
            count += 1
    return count


def complete_past(session: Session) -> int:
    today = clock.today().isoformat()
    n = 0
    for res in session.scalars(select(Reservation).where(Reservation.status == "confirmed", Reservation.date < today)):
        res.status = "completed"
        n += 1
    for res in session.scalars(select(Reservation).where(
            Reservation.status.in_(("pending_approval", "awaiting_manual_booking")), Reservation.date < today)):
        res.status = "declined"
        n += 1
    return n


def cancellation_reminders(session: Session) -> int:
    prefs = get_prefs(session)
    now = clock.localnow()
    sent = 0
    for res in session.scalars(select(Reservation).where(Reservation.status == "confirmed",
                                                         Reservation.cancellation_deadline.is_not(None))):
        try:
            deadline = datetime.strptime(res.cancellation_deadline, "%Y-%m-%d %H:%M").replace(tzinfo=clock.tz())
        except ValueError:
            continue
        if now <= deadline <= now + timedelta(hours=prefs.cancellation_reminder_hours):
            n = notify(session, kind="cancellation_deadline", dedup_key=f"cxl-deadline:{res.id}:{res.cancellation_deadline}",
                       title=f"Cancellation deadline soon: {res.restaurant.name}",
                       body=f"Free cancellation ends {deadline.strftime('%a %b %-d, %-I:%M %p')}.\n" + _details_text(res),
                       restaurant_id=res.restaurant_id, is_simulated=res.is_simulated, link=res.booking_url,
                       payload={"reservation_id": res.id, "booking_link": res.booking_url})
            sent += 1 if n else 0
    return sent


def _pretty(day: str) -> str:
    return date.fromisoformat(day).strftime("%a %b %-d")


def _pretty_time(hhmm: str) -> str:
    return datetime.strptime(hhmm, "%H:%M").strftime("%-I:%M %p")


def _details_text(res: Reservation) -> str:
    lines = [f"{res.restaurant.name} · {_pretty(res.date)} at {_pretty_time(res.time)} · party of {res.party_size}"]
    if res.est_cost_pp:
        lines.append(f"Estimated cost: ~${res.est_cost_pp}/person (~${res.est_cost_pp * res.party_size} total, estimate)")
    lines.append(f"Cancellation terms: {res.cancellation_policy or 'unknown, check the booking page'}")
    if res.confirmation_code:
        lines.append(f"Confirmation: {res.confirmation_code}")
    return "\n".join(lines)


def serialize(res: Reservation) -> dict:
    return {
        "id": res.id, "restaurant_id": res.restaurant_id, "restaurant": res.restaurant.name,
        "neighborhood": res.restaurant.neighborhood, "city": res.restaurant.city, "platform": res.restaurant.platform,
        "date": res.date, "time": res.time, "party_size": res.party_size, "occasion": res.occasion,
        "status": res.status, "source": res.source, "is_simulated": res.is_simulated,
        "confirmation_code": res.confirmation_code, "booking_url": res.booking_url,
        "est_cost_pp": res.est_cost_pp, "est_total": res.est_cost_pp * res.party_size if res.est_cost_pp else None,
        "deposit_pp": res.deposit_pp, "cancellation_policy": res.cancellation_policy,
        "cancellation_deadline": res.cancellation_deadline, "over_standard_budget": res.over_standard_budget,
        "warnings": res.warnings or [], "notes": res.notes, "calendar_event_id": res.calendar_event_id,
    }


def upcoming(session: Session, include_pending: bool = True) -> list[Reservation]:
    statuses = ACTIVE if include_pending else ("confirmed",)
    q = (select(Reservation).where(Reservation.status.in_(statuses), Reservation.date >= clock.today().isoformat())
         .order_by(Reservation.date, Reservation.time))
    return list(session.scalars(q))


def spending(session: Session) -> dict:
    today = clock.today()
    month_start = today.replace(day=1).isoformat()
    q = select(Reservation).where(Reservation.status.in_(("confirmed", "completed")), Reservation.is_simulated.is_(False))
    by_month: dict[str, int] = {}
    upcoming_total = 0
    for res in session.scalars(q):
        total = (res.est_cost_pp or 0) * res.party_size
        by_month[res.date[:7]] = by_month.get(res.date[:7], 0) + total
        if res.status == "confirmed" and res.date >= today.isoformat():
            upcoming_total += total
    return {"upcoming_total": upcoming_total, "this_month": by_month.get(month_start[:7], 0),
            "by_month": dict(sorted(by_month.items())), "note": "Estimates from per-person price estimates."}
