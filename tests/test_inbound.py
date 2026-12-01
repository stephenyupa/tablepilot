from sqlalchemy import select

from app.models import AvailabilitySnapshot, Notification, Reservation
from app.services import inbound

NOTIFY_TEXT = """Good news! A table you were waiting for is now available.
Semma
Friday, Dec 18 · 8:30 PM · 2 guests
Book now: https://resy.com/cities/new-york-ny/venues/semma?date=2026-12-18&seats=2
"""

CONFIRM_TEXT = """Your reservation at Lilia is confirmed.
Sat, Dec 19, 2026 at 7:15 PM for 2 people.
Manage: https://resy.com/cities/new-york-ny/venues/lilia
"""


def test_notify_email_becomes_alert(session):
    out = inbound.handle(session, message_id="<m1>", from_addr="Resy <notify@resy.com>",
                         subject="Your Notify: Semma has a table", text=NOTIFY_TEXT)
    assert out["kind"] == "notify"
    p = out["parsed"]
    assert (p["restaurant_name"], p["date"], p["time"], p["party_size"]) == ("Semma", "2026-12-18", "20:30", 2)
    snap = session.scalar(select(AvailabilitySnapshot))
    assert snap.source == "official_notification" and not snap.is_simulated
    n = session.scalar(select(Notification).where(Notification.kind == "availability"))
    assert "Resy Notify" in n.title and "resy.com" in n.body


def test_redelivered_email_is_ignored(session):
    for _ in range(2):
        last = inbound.handle(session, message_id="<m2>", from_addr="notify@resy.com", subject="Notify", text=NOTIFY_TEXT)
    assert last["status"] == "duplicate"


def test_confirmation_email_tracks_reservation(session):
    out = inbound.handle(session, message_id="<c1>", from_addr="no-reply@resy.com",
                         subject="You're booked at Lilia", text=CONFIRM_TEXT)
    assert out["kind"] == "confirmation" and out.get("reservation_id")
    r = session.get(Reservation, out["reservation_id"])
    assert (r.date, r.time, r.party_size, r.status, r.source) == ("2026-12-19", "19:15", 2, "confirmed", "email")


def test_unparseable_details_are_not_guessed(session):
    out = inbound.handle(session, message_id="<m3>", from_addr="notify@resy.com",
                         subject="A table opened up", text="Good news, a table opened up. Open the app to see it.")
    assert out["parsed"]["restaurant_id"] is None and out["parsed"]["time"] is None
    n = session.scalar(select(Notification))
    assert "see email" in n.body


def test_incomplete_confirmation_asks_user(session):
    out = inbound.handle(session, message_id="<c2>", from_addr="no-reply@resy.com",
                         subject="Your reservation is confirmed", text="See you soon!")
    assert "manually" in out["note"]


def test_non_resy_ignored(session):
    out = inbound.handle(session, message_id="<x>", from_addr="friend@example.com", subject="dinner?", text="hi")
    assert out["status"] == "ignored"


def test_raw_email(session):
    raw = (b"From: Resy <notify@resy.com>\r\nSubject: Notify: table available at Dhamaka\r\nMessage-ID: <raw1>\r\n"
           b"Content-Type: text/plain; charset=utf-8\r\n\r\nDhamaka - Thu, Dec 17 at 6:45 PM - party of 2\r\n")
    out = inbound.handle_raw(session, raw)
    assert out["parsed"]["restaurant_name"] == "Dhamaka" and out["parsed"]["time"] == "18:45"
