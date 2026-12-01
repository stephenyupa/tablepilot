"""Dining preferences: validated, editable from the dashboard or by natural language."""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from ..clock import utcnow_naive
from ..models import PreferencesRow


class SavedPlace(BaseModel):
    label: str
    neighborhood: str
    city: str = "nyc"


class Preferences(BaseModel):
    primary_market: str = "nyc"
    secondary_market: str = "dc"
    default_party_size: int = Field(2, ge=1, le=20)
    dinner_window_start: str = "18:30"
    dinner_window_end: str = "21:00"
    occasions: list[str] = ["date night", "special occasion", "dinner with friends"]
    budget_standard_min: int = 40
    budget_standard_max: int = 75
    budget_special_min: int = 100
    budget_special_max: int = 150
    special_budget_requires_approval: bool = True
    cuisines: list[str] = ["Indian", "Thai", "Italian", "Japanese", "French", "Contemporary American"]
    priorities: list[str] = ["excellent food", "atmosphere", "value", "convenient transportation"]
    avoid: list[str] = ["unnecessarily expensive restaurants", "tourist traps", "excessive cancellation fees"]
    max_cancellation_fee_pp: int = 25
    saved_places: dict[str, SavedPlace] = {}
    notification_channels: list[str] = ["email"]
    release_reminder_lead_minutes: int = 10
    unknown_release_time_reminder: str = "08:00"
    cancellation_reminder_hours: int = 24
    dining_duration_minutes: int = 120
    travel_buffer_minutes: int = 30
    llm_enabled: bool = True
    send_simulated_alerts: bool = False

    @field_validator("dinner_window_start", "dinner_window_end", "unknown_release_time_reminder")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        h, m = v.split(":")
        h_i, m_i = int(h), int(m)
        if not (0 <= h_i < 24 and 0 <= m_i < 60):
            raise ValueError("time must be HH:MM")
        return f"{h_i:02d}:{m_i:02d}"

    @field_validator("notification_channels")
    @classmethod
    def _channels(cls, v: list[str]) -> list[str]:
        allowed = {"email", "telegram", "sms", "push"}
        bad = [c for c in v if c not in allowed]
        if bad:
            raise ValueError(f"unknown channels: {bad}")
        return v


def get_prefs(session: Session) -> Preferences:
    row = session.get(PreferencesRow, 1)
    if row is None:
        prefs = Preferences()
        session.add(PreferencesRow(id=1, data=prefs.model_dump()))
        session.flush()
        return prefs
    return Preferences.model_validate(row.data or {})


def update_prefs(session: Session, changes: dict) -> Preferences:
    current = get_prefs(session).model_dump()
    current.update(changes)
    prefs = Preferences.model_validate(current)  # raises on invalid input
    row = session.get(PreferencesRow, 1)
    row.data = prefs.model_dump()
    row.updated_at = utcnow_naive()
    session.flush()
    return prefs
