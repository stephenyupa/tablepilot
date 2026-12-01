from datetime import datetime, timezone

from sqlalchemy import func, select

from app import clock
from app.models import AlertedSlot, AvailabilitySnapshot, MonitorJob, Notification
from app.providers import MockProvider, ProviderTransientError, registry, reset_registry
from app.services import health, monitor, reservations
from conftest import rid


def count(session, model, *where):
    return session.scalar(select(func.count()).select_from(model).where(*where))


def new_job(session, slugs, start="2026-12-15", end="2026-12-17", **kw):
    ids = [rid(session, s) for s in slugs]
    job, _ = monitor.create_job(session, restaurant_ids=ids, start_date=start, end_date=end, party_size=2,
                                time_start="17:00", time_end="22:00", **kw)
    return job


def test_resy_is_never_checked_without_simulation(session):
    job = new_job(session, ["semma", "lilia"])
    stats = monitor.run_job(session, job)
    assert stats["checks"] == 0
    assert {s["reason"] for s in stats["skipped"]} == {"no authorized automated access"}
    assert count(session, AvailabilitySnapshot) == 0


def test_simulated_digest_and_dedup(session, sim):
    job = new_job(session, ["dhamaka", "lilia"])
    stats = monitor.run_job(session, job)
    assert stats["checks"] > 0
    assert stats["alerts"] == 1  # one digest per pass
    n = session.scalar(select(Notification).where(Notification.kind == "availability"))
    assert n.is_simulated and n.title.startswith("[SIMULATED]")
    assert n.status == "logged"  # simulated alerts are not sent to real channels by default
    for field in ("party of 2", "Estimated cost", "Cancellation terms", "Calendar"):
        assert field in n.body
    assert all(a.is_simulated for a in session.scalars(select(AvailabilitySnapshot)))
    first = count(session, AlertedSlot)
    # force a re-check: identical slots must not alert again
    job.last_provider_check_at = {}
    stats2 = monitor.run_job(session, job)
    assert stats2["alerts"] == 0
    assert count(session, AlertedSlot) == first


def test_duplicate_job_is_reused(session):
    a = new_job(session, ["semma"])
    b, created = monitor.create_job(session, restaurant_ids=[rid(session, "semma")], start_date="2026-12-15",
                                    end_date="2026-12-17", party_size=2, time_start="17:00", time_end="22:00")
    assert not created and a.id == b.id


def test_release_reminder_window_and_dedup(session):
    # Bangkok Supper Club: 28 days ahead at midnight (reported). Target Dec 30 -> releases Dec 2 00:00 ET.
    job = new_job(session, ["bangkok-supper-club"], start="2026-12-30", end="2026-12-30")
    assert monitor.run_job(session, job)["reminders"] == 0  # 9 AM Dec 1: too early
    clock.freeze(datetime(2026, 12, 2, 4, 55, tzinfo=timezone.utc))  # 11:55 PM ET Dec 1
    assert monitor.run_job(session, job)["reminders"] == 1
    assert monitor.run_job(session, job)["reminders"] == 0  # dedup
    n = session.scalar(select(Notification).where(Notification.kind == "release_reminder"))
    assert "12:00 AM" in n.title and "resy.com" in n.body


def test_conflicting_schedule_sends_no_reminder(session):
    job = new_job(session, ["semma"], start="2026-12-08", end="2026-12-20")
    for h in range(0, 48):
        clock.freeze(datetime(2026, 12, 1, 0, tzinfo=timezone.utc).replace(hour=h % 24, day=1 + h // 24))
        monitor.run_job(session, job)
    assert count(session, Notification, Notification.kind == "release_reminder") == 0


def test_job_expires(session):
    job = new_job(session, ["semma"], start="2026-12-02", end="2026-12-03")
    clock.freeze(datetime(2026, 12, 5, 14, tzinfo=timezone.utc))
    monitor.tick(session)
    assert job.status == "expired"


def test_job_stops_after_confirmed_reservation(session):
    job = new_job(session, ["semma"])
    reservations.add_existing(session, restaurant_id=rid(session, "semma"), day="2026-12-16", hhmm="19:00",
                              party_size=2, occasion=None)
    assert job.status == "fulfilled"


def test_transient_errors_retry_then_backoff(session, sim, monkeypatch):
    flaky = MockProvider(fail_times=2)
    reset_registry(mock=flaky)
    monkeypatch.setattr(monitor._time, "sleep", lambda s: None)
    job = new_job(session, ["dhamaka"], start="2026-12-15", end="2026-12-15")
    stats = monitor.run_job(session, job)
    assert stats["errors"] == 0 and stats["checks"] == 1  # recovered within retries

    always = MockProvider(fail_times=10_000)
    reset_registry(mock=always)
    job.last_provider_check_at = {}
    stats = monitor.run_job(session, job)
    assert stats["errors"] == 1
    assert health.in_backoff(session, "mock")
    job.last_provider_check_at = {}
    stats = monitor.run_job(session, job)
    assert any("backing off" in s["reason"] for s in stats["skipped"])


def test_tick_isolates_failures(session, monkeypatch):
    new_job(session, ["semma"])
    good = new_job(session, ["lilia"])
    calls = {"n": 0}
    real = monitor.run_job

    def boom(s, job, now=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return real(s, job, now)

    monkeypatch.setattr(monitor, "run_job", boom)
    out = monitor.tick(session)
    assert out["errors"] == 1 and out["jobs"] == 1
    assert good.last_run_at is not None
