"""Persistent scheduling.

Monitoring jobs, alerts and reminders are rows in the database, so nothing is
lost on restart. APScheduler only drives three recurring passes:
  - monitor tick (default every 60 s)
  - IMAP poll for Resy emails (if configured)
  - retry of notifications whose delivery failed
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler

from .config import get_settings
from .db import session_scope
from .services import inbound, monitor, notify

log = logging.getLogger("tablepilot.scheduler")
_lock = threading.Lock()
_scheduler: BackgroundScheduler | None = None
last_tick: dict = {}


def run_tick() -> dict:
    if not _lock.acquire(blocking=False):
        return {"skipped": "tick already running"}
    try:
        with session_scope() as s:
            out = monitor.tick(s)
        last_tick.clear()
        last_tick.update(out)
        from . import clock
        last_tick["at"] = clock.utcnow_naive().isoformat() + "Z"
        return out
    except Exception:
        log.exception("tick failed")
        return {"error": "tick failed"}
    finally:
        _lock.release()


def run_imap() -> None:
    try:
        with session_scope() as s:
            inbound.poll_imap(s)
    except Exception as exc:
        log.warning("IMAP poll failed: %s", type(exc).__name__)


def run_retry() -> None:
    try:
        with session_scope() as s:
            notify.retry_failed(s)
    except Exception:
        log.exception("notification retry failed")


def start() -> BackgroundScheduler | None:
    global _scheduler
    s = get_settings()
    if not s.scheduler_enabled or _scheduler is not None:
        return _scheduler
    sch = BackgroundScheduler(timezone=s.timezone, job_defaults={"coalesce": True, "max_instances": 1,
                                                                 "misfire_grace_time": 120})
    sch.add_job(run_tick, "interval", seconds=max(15, s.tick_seconds), id="tick",
                next_run_time=datetime.now(ZoneInfo(s.timezone)))
    if s.imap_configured:
        sch.add_job(run_imap, "interval", minutes=max(1, s.imap_poll_minutes), id="imap")
    sch.add_job(run_retry, "interval", minutes=10, id="retry")
    sch.start()
    _scheduler = sch
    log.info("scheduler started")
    return sch


def stop() -> None:
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None


def status() -> dict:
    return {"running": _scheduler is not None and _scheduler.running, "last_tick": dict(last_tick),
            "jobs": [{"id": j.id, "next_run": j.next_run_time.isoformat() if j.next_run_time else None}
                     for j in (_scheduler.get_jobs() if _scheduler else [])]}
