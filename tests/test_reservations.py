import pytest
from sqlalchemy import select

from app.models import MonitorJob, Notification
from app.services import monitor, reservations as rs
from conftest import rid


def test_request_is_pending_with_warnings(session):
    r = rs.request_booking(session, restaurant_id=rid(session, "torrisi"), day="2026-12-20", hhmm="19:00")
    assert r.status == "pending_approval"
    assert r.over_standard_budget
    assert any("standard budget" in w for w in r.warnings)
    assert any("Cancellation policy unknown" in w for w in r.warnings)


def test_approval_requires_confirm(session):
    r = rs.request_booking(session, restaurant_id=rid(session, "semma"), day="2026-12-20", hhmm="19:00")
    with pytest.raises(rs.ConfirmationRequired):
        rs.approve(session, r.id)


def test_resy_approval_hands_off_to_link(session):
    r = rs.request_booking(session, restaurant_id=rid(session, "semma"), day="2026-12-20", hhmm="19:00")
    out = rs.approve(session, r.id, confirm=True)
    assert out["status"] == "awaiting_manual_booking"
    assert "resy.com" in out["booking_link"] and "date=2026-12-20" in out["booking_link"]
    assert r.status == "awaiting_manual_booking"


def test_mark_booked_confirms_and_stops_monitors(session):
    sid = rid(session, "semma")
    job, _ = monitor.create_job(session, restaurant_ids=[sid], start_date="2026-12-15", end_date="2026-12-22",
                                party_size=2, time_start="18:30", time_end="21:00")
    r = rs.request_booking(session, restaurant_id=sid, day="2026-12-20", hhmm="19:00")
    rs.approve(session, r.id, confirm=True)
    with pytest.raises(rs.ConfirmationRequired):
        rs.mark_booked(session, r.id)
    rs.mark_booked(session, r.id, confirm=True, confirmation_code="ABC", cancellation_deadline="2026-12-19 19:00")
    assert r.status == "confirmed"
    assert job.status == "fulfilled"
    assert session.scalar(select(Notification).where(Notification.kind == "booking")) is not None


def test_duplicate_and_conflict_prevention(session):
    sid, lid = rid(session, "semma"), rid(session, "lilia")
    rs.request_booking(session, restaurant_id=sid, day="2026-12-20", hhmm="19:00")
    with pytest.raises(rs.DuplicateReservation):
        rs.request_booking(session, restaurant_id=sid, day="2026-12-20", hhmm="21:00")
    with pytest.raises(rs.ConflictingReservation):  # never hold two tables for one evening
        rs.request_booking(session, restaurant_id=lid, day="2026-12-20", hhmm="20:00")
    # a lunch far from dinner is fine
    rs.request_booking(session, restaurant_id=lid, day="2026-12-20", hhmm="12:00")


def test_declined_request_frees_the_slot(session):
    sid = rid(session, "semma")
    r = rs.request_booking(session, restaurant_id=sid, day="2026-12-20", hhmm="19:00")
    rs.decline(session, r.id)
    rs.request_booking(session, restaurant_id=sid, day="2026-12-20", hhmm="19:30")


def test_cancel_requires_confirm_and_explains(session):
    r = rs.add_existing(session, restaurant_id=rid(session, "lilia"), day="2026-12-20", hhmm="19:00", party_size=2,
                        occasion="date night", cancellation_deadline="2026-12-19 19:00")
    with pytest.raises(rs.ConfirmationRequired):
        rs.cancel(session, r.id)
    out = rs.cancel(session, r.id, confirm=True)
    assert "does not cancel it on Resy" in out["detail"]


def test_simulated_booking(session, sim):
    r = rs.request_booking(session, restaurant_id=rid(session, "dhamaka"), day="2026-12-20", hhmm="19:00",
                           is_simulated=True)
    assert r.warnings[0].startswith("SIMULATED")
    out = rs.approve(session, r.id, confirm=True)
    assert out["status"] == "confirmed" and out["confirmation_code"].startswith("SIM-") and out["is_simulated"]
    assert rs.spending(session)["upcoming_total"] == 0  # simulated bookings never count as spend


def test_past_dates_rejected(session):
    with pytest.raises(rs.ReservationError):
        rs.request_booking(session, restaurant_id=rid(session, "semma"), day="2026-11-30", hhmm="19:00")


def test_cancellation_deadline_reminder(session):
    from datetime import datetime, timezone
    from app import clock
    r = rs.add_existing(session, restaurant_id=rid(session, "lilia"), day="2026-12-03", hhmm="19:00", party_size=2,
                        occasion=None, cancellation_deadline="2026-12-02 08:00")
    assert rs.cancellation_reminders(session) == 1
    assert rs.cancellation_reminders(session) == 0  # dedup
    clock.freeze(datetime(2026, 12, 4, 14, tzinfo=timezone.utc))
    rs.complete_past(session)
    assert r.status == "completed"


def test_spending(session):
    rs.add_existing(session, restaurant_id=rid(session, "lilia"), day="2026-12-20", hhmm="19:00", party_size=2, occasion=None)
    sp = rs.spending(session)
    assert sp["upcoming_total"] == 160 and sp["by_month"]["2026-12"] == 160
