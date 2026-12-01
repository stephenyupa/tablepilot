from datetime import datetime, timedelta

from app import clock
from app.services import calendar as cal
from app.services import reservations as rs
from conftest import rid

ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:1
DTSTART;TZID=America/New_York:20261215T190000
DTEND;TZID=America/New_York:20261215T200000
SUMMARY:Chimes rehearsal
END:VEVENT
BEGIN:VEVENT
UID:2
DTSTART;VALUE=DATE:20261215
DTEND;VALUE=DATE:20261216
SUMMARY:All-day thing
END:VEVENT
BEGIN:VEVENT
UID:3
DTSTART;TZID=America/New_York:20261215T120000
DTEND;TZID=America/New_York:20261215T130000
SUMMARY:Lunch
TRANSP:TRANSPARENT
END:VEVENT
END:VCALENDAR"""


def test_parse_ics_skips_all_day_and_free():
    start = datetime(2026, 12, 15, tzinfo=clock.tz())
    busy = cal.parse_ics(ICS, start, start + timedelta(days=1))
    assert [b.summary for b in busy] == ["Chimes rehearsal"]


def test_conflicts_from_ics(session, env, monkeypatch):
    env.setenv("GOOGLE_CALENDAR_ICS_URL", "https://example.invalid/cal.ics")
    from app.config import reset_settings
    reset_settings()
    monkeypatch.setattr(cal, "_ics_busy", lambda s, e: cal.parse_ics(ICS, s, e))
    out = cal.conflicts(session, "2026-12-15", "18:30")
    assert out["calendar_checked"] and out["conflicts"][0]["summary"] == "Chimes rehearsal"
    assert cal.conflicts(session, "2026-12-15", "21:30")["conflicts"] == []
    r = rs.request_booking(session, restaurant_id=rid(session, "lilia"), day="2026-12-15", hhmm="19:00")
    assert any("Calendar conflict" in w for w in r.warnings)


def test_calendar_failure_is_reported_not_raised(session, env, monkeypatch):
    env.setenv("GOOGLE_CALENDAR_ICS_URL", "https://example.invalid/cal.ics")
    from app.config import reset_settings
    reset_settings()
    def boom(s, e): raise ConnectionError("offline")
    monkeypatch.setattr(cal, "_ics_busy", boom)
    out = cal.conflicts(session, "2026-12-15", "19:00")
    assert out["error"] and out["conflicts"] == []


def test_tablepilot_reservations_count_as_busy(session):
    rs.add_existing(session, restaurant_id=rid(session, "lilia"), day="2026-12-15", hhmm="19:00", party_size=2, occasion=None)
    out = cal.conflicts(session, "2026-12-15", "20:00")
    assert out["conflicts"][0]["source"] == "tablepilot"
