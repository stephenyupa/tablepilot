from datetime import date, datetime, timezone

from app import clock
from app.models import Restaurant
from app.services import releases


def make(**kw):
    base = dict(id=1, name="X", release_status="reported", release_pattern="rolling", release_days_ahead=30,
                release_time="10:00", release_note=None)
    base.update(kw)
    return Restaurant(**base)


def test_rolling_release_time():
    info = releases.release_for(make(), date(2026, 12, 31))
    assert info.release_at_local.date() == date(2026, 12, 1)
    assert info.release_at_local.strftime("%H:%M") == "10:00"
    assert info.time_known


def test_conflicting_and_unknown_never_produce_times():
    assert releases.release_for(make(release_status="conflicting"), date(2026, 12, 31)).release_at_local is None
    assert releases.release_for(make(release_status="unknown"), date(2026, 12, 31)).release_at_local is None


def test_unknown_time_marks_time_not_known():
    info = releases.release_for(make(release_time=None), date(2026, 12, 31))
    assert not info.time_known
    assert "not published" in info.label


def test_is_released_boundaries():
    r = make()  # now is 9:00 AM ET on Dec 1
    assert releases.is_released(r, date(2026, 12, 31)) is False  # releases at 10:00 today
    clock.freeze(datetime(2026, 12, 1, 15, 1, tzinfo=timezone.utc))  # 10:01 AM ET
    assert releases.is_released(r, date(2026, 12, 31)) is True
    assert releases.is_released(make(release_status="unknown"), date(2026, 12, 31)) is None


def test_booking_horizon():
    assert releases.booking_horizon(make()) == date(2026, 12, 30)  # before 10:00 release
    assert releases.booking_horizon(make(release_status="conflicting")) is None


def test_monthly_pattern():
    r = make(release_pattern="monthly", release_day_of_month=1, release_months_ahead=1, release_time="12:00")
    info = releases.release_for(r, date(2027, 2, 14))
    assert info.release_at_local.date() == date(2027, 1, 1)


def test_upcoming_releases_sorted():
    rs = [make(id=1, release_days_ahead=14), make(id=2, release_days_ahead=7, release_time="09:30")]
    ups = releases.upcoming_releases(rs, days=3)
    assert ups == sorted(ups, key=lambda x: x.release_at_local)
    assert all(u.release_at_local >= clock.localnow() for u in ups)
