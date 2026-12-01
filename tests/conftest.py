import os
from datetime import datetime, timezone

import pytest

ENV_KEYS = ["SIMULATION_MODE", "DASHBOARD_TOKEN", "INBOUND_TOKEN", "ANTHROPIC_API_KEY", "SMTP_HOST", "SMTP_FROM",
            "NOTIFY_EMAIL_TO", "GOOGLE_CALENDAR_ICS_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "OPENTABLE_PARTNER_APPROVED"]

# Tuesday Dec 1 2026, 9:00 AM Eastern
NOW = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    from app import clock
    from app.config import reset_settings
    from app.providers import reset_registry
    from app.services import calendar
    reset_settings()
    reset_registry()
    calendar.clear_cache()
    clock.freeze(NOW)
    yield monkeypatch
    clock.freeze(None)
    reset_settings()
    reset_registry()


@pytest.fixture
def session(env):
    from app.db import init_engine, session_scope
    from app.seed import seed
    init_engine()
    with session_scope() as s:
        seed(s)
        yield s


@pytest.fixture
def sim(env):
    """Turn simulation mode on (mock provider)."""
    env.setenv("SIMULATION_MODE", "true")
    from app.config import reset_settings
    from app.providers import reset_registry
    reset_settings()
    reset_registry()
    return env


def rid(session, slug):
    from sqlalchemy import select
    from app.models import Restaurant
    return session.scalar(select(Restaurant).where(Restaurant.slug == slug)).id
