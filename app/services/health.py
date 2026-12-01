"""Integration health indicators, plus per-provider failure backoff."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..models import IntegrationHealth
from ..providers import registry
from . import calendar as cal
from .notify import channel_status


def _row(session: Session, name: str) -> IntegrationHealth:
    row = session.get(IntegrationHealth, name)
    if row is None:
        row = IntegrationHealth(name=name, status="unknown")
        session.add(row)
        session.flush()
    return row


def record_success(session: Session, name: str) -> None:
    row = _row(session, name)
    row.last_success_at = clock.utcnow_naive()
    row.consecutive_failures = 0
    row.backoff_until = None
    row.status = "ok"


def record_failure(session: Session, name: str, error: str) -> None:
    row = _row(session, name)
    row.last_error_at = clock.utcnow_naive()
    row.last_error = error[:500]
    row.consecutive_failures = (row.consecutive_failures or 0) + 1
    # exponential backoff: 1, 2, 4 ... capped at 60 minutes
    minutes = min(60, 2 ** (row.consecutive_failures - 1))
    row.backoff_until = clock.utcnow_naive() + timedelta(minutes=minutes)
    row.status = "down" if row.consecutive_failures >= 5 else "degraded"


def in_backoff(session: Session, name: str) -> bool:
    row = session.get(IntegrationHealth, name)
    return bool(row and row.backoff_until and row.backoff_until > clock.utcnow_naive())


def report(session: Session) -> list[dict]:
    s = get_settings()
    out = []
    for name, p in registry().items():
        status, detail = p.health()
        row = session.get(IntegrationHealth, name)
        if row and row.consecutive_failures and status == "ok":
            status = row.status
        out.append({
            "name": name, "label": p.label, "kind": "reservation platform", "status": status, "detail": detail,
            "automated_availability": bool(p.capabilities.automated_availability and p.is_configured()),
            "automated_booking": bool(p.capabilities.automated_booking and p.is_configured()),
            "terms": p.terms_summary, "docs_url": p.docs_url,
            "last_success_at": row.last_success_at.isoformat() + "Z" if row and row.last_success_at else None,
            "last_error": row.last_error if row else None,
        })
    for ch, st in channel_status().items():
        row = session.get(IntegrationHealth, f"notify:{ch}")
        out.append({"name": f"notify:{ch}", "label": {"email": "Email (SMTP)", "telegram": "Telegram", "sms": "SMS (Twilio)",
                                                     "push": "Push (ntfy)"}[ch],
                    "kind": "notification channel", "status": "ok" if st == "configured" else "not_configured",
                    "detail": "Configured" if st == "configured" else "Set the environment variables in .env",
                    "last_error": row.last_error if row else None})
    cstatus, cdetail = cal.status()
    out.append({"name": "calendar", "label": "Calendar", "kind": "calendar", "status": cstatus, "detail": cdetail})
    out.append({"name": "inbound", "label": "Inbound Resy emails", "kind": "official notifications",
                "status": "ok" if (s.imap_configured or s.inbound_token) else "not_configured",
                "detail": ("IMAP polling " if s.imap_configured else "") +
                          ("webhook enabled" if s.inbound_token else "") or
                          "Forward Resy Notify emails via IMAP or the inbound webhook to get alerts here."})
    out.append({"name": "llm", "label": "AI assistant (natural language)", "kind": "assistant",
                "status": "ok" if s.anthropic_api_key else "not_configured",
                "detail": f"Model {s.anthropic_model}" if s.anthropic_api_key else
                          "No API key: the built-in rule-based parser handles commands."})
    out.append({"name": "simulation", "label": "Simulation mode", "kind": "testing",
                "status": "on" if s.simulation_mode else "off",
                "detail": "Simulated availability is labeled SIMULATED." if s.simulation_mode else "Off (default)."})
    return out
