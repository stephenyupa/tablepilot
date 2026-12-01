"""Runtime configuration, read from environment variables only.

No credential is ever hardcoded. Secrets are exposed through `Settings`
but are excluded from `Settings.public_view()` so they never reach logs or
the dashboard.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache


def _bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _str(name: str, default: str = "") -> str:
    return os.environ.get(name, default) or default


SECRET_FIELDS = {
    "smtp_password",
    "telegram_bot_token",
    "twilio_auth_token",
    "anthropic_api_key",
    "google_client_secret",
    "google_refresh_token",
    "google_calendar_ics_url",
    "imap_password",
    "inbound_token",
    "opentable_client_secret",
    "dashboard_token",
}


@dataclass
class Settings:
    # Core
    database_url: str = field(default_factory=lambda: _str("DATABASE_URL", "sqlite:///./data/tablepilot.db"))
    timezone: str = field(default_factory=lambda: _str("TZ_NAME", "America/New_York"))
    scheduler_enabled: bool = field(default_factory=lambda: _bool("SCHEDULER_ENABLED", True))
    tick_seconds: int = field(default_factory=lambda: _int("SCHEDULER_TICK_SECONDS", 60))
    dashboard_token: str = field(default_factory=lambda: _str("DASHBOARD_TOKEN"))
    base_url: str = field(default_factory=lambda: _str("PUBLIC_BASE_URL", "http://localhost:8000"))

    # Simulation (mock provider). Never on by default.
    simulation_mode: bool = field(default_factory=lambda: _bool("SIMULATION_MODE", False))

    # LLM
    anthropic_api_key: str = field(default_factory=lambda: _str("ANTHROPIC_API_KEY"))
    anthropic_model: str = field(default_factory=lambda: _str("ANTHROPIC_MODEL", "claude-sonnet-5-5"))

    # Email (SMTP) notifications
    smtp_host: str = field(default_factory=lambda: _str("SMTP_HOST"))
    smtp_port: int = field(default_factory=lambda: _int("SMTP_PORT", 587))
    smtp_user: str = field(default_factory=lambda: _str("SMTP_USER"))
    smtp_password: str = field(default_factory=lambda: _str("SMTP_PASSWORD"))
    smtp_from: str = field(default_factory=lambda: _str("SMTP_FROM"))
    notify_email_to: str = field(default_factory=lambda: _str("NOTIFY_EMAIL_TO"))

    # Telegram
    telegram_bot_token: str = field(default_factory=lambda: _str("TELEGRAM_BOT_TOKEN"))
    telegram_chat_id: str = field(default_factory=lambda: _str("TELEGRAM_CHAT_ID"))

    # SMS (Twilio)
    twilio_account_sid: str = field(default_factory=lambda: _str("TWILIO_ACCOUNT_SID"))
    twilio_auth_token: str = field(default_factory=lambda: _str("TWILIO_AUTH_TOKEN"))
    twilio_from: str = field(default_factory=lambda: _str("TWILIO_FROM"))
    sms_to: str = field(default_factory=lambda: _str("SMS_TO"))

    # Push (ntfy.sh or self-hosted ntfy)
    ntfy_topic_url: str = field(default_factory=lambda: _str("NTFY_TOPIC_URL"))

    # Calendar
    google_calendar_ics_url: str = field(default_factory=lambda: _str("GOOGLE_CALENDAR_ICS_URL"))
    google_client_id: str = field(default_factory=lambda: _str("GOOGLE_CLIENT_ID"))
    google_client_secret: str = field(default_factory=lambda: _str("GOOGLE_CLIENT_SECRET"))
    google_refresh_token: str = field(default_factory=lambda: _str("GOOGLE_REFRESH_TOKEN"))
    google_calendar_id: str = field(default_factory=lambda: _str("GOOGLE_CALENDAR_ID", "primary"))
    calendar_write_enabled: bool = field(default_factory=lambda: _bool("CALENDAR_WRITE_ENABLED", False))

    # Inbound official notifications (Resy Notify / confirmation emails)
    inbound_token: str = field(default_factory=lambda: _str("INBOUND_TOKEN"))
    imap_host: str = field(default_factory=lambda: _str("IMAP_HOST"))
    imap_user: str = field(default_factory=lambda: _str("IMAP_USER"))
    imap_password: str = field(default_factory=lambda: _str("IMAP_PASSWORD"))
    imap_folder: str = field(default_factory=lambda: _str("IMAP_FOLDER", "INBOX"))
    imap_poll_minutes: int = field(default_factory=lambda: _int("IMAP_POLL_MINUTES", 2))

    # OpenTable partner API (only usable with a signed partner agreement)
    opentable_partner_approved: bool = field(default_factory=lambda: _bool("OPENTABLE_PARTNER_APPROVED", False))
    opentable_client_id: str = field(default_factory=lambda: _str("OPENTABLE_CLIENT_ID"))
    opentable_client_secret: str = field(default_factory=lambda: _str("OPENTABLE_CLIENT_SECRET"))

    # Rate limits (seconds between calls per provider)
    mock_min_interval_seconds: int = field(default_factory=lambda: _int("MOCK_MIN_INTERVAL_SECONDS", 0))
    opentable_min_interval_seconds: int = field(default_factory=lambda: _int("OPENTABLE_MIN_INTERVAL_SECONDS", 60))

    def public_view(self) -> dict:
        """Settings safe to display: secrets are replaced by a set/unset flag."""
        out = {}
        for key, value in self.__dict__.items():
            if key in SECRET_FIELDS:
                out[key] = "set" if value else "unset"
            else:
                out[key] = value
        return out

    @property
    def email_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_from and self.notify_email_to)

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @property
    def sms_configured(self) -> bool:
        return bool(self.twilio_account_sid and self.twilio_auth_token and self.twilio_from and self.sms_to)

    @property
    def push_configured(self) -> bool:
        return bool(self.ntfy_topic_url)

    @property
    def google_api_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret and self.google_refresh_token)

    @property
    def imap_configured(self) -> bool:
        return bool(self.imap_host and self.imap_user and self.imap_password)


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings() -> None:
    get_settings.cache_clear()
