"""Database schema.

Conventions
- Timestamps (`*_at`) are naive UTC.
- Reservation dates/times are local wall-clock strings (YYYY-MM-DD / HH:MM)
  in the configured timezone, because that is how restaurants express them.
- Every fact that could be wrong carries a status: "verified" (confirmed by the
  user or an authorized source), "reported" (published by a third party, with a
  source), "estimate" (TablePilot's guess), "conflicting", or "unknown".
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .clock import utcnow_naive
from .db import Base


class Restaurant(Base):
    __tablename__ = "restaurants"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    slug: Mapped[str] = mapped_column(String(200), unique=True)
    city: Mapped[str] = mapped_column(String(10), default="nyc")  # nyc | dc
    neighborhood: Mapped[str | None] = mapped_column(String(100))
    borough: Mapped[str | None] = mapped_column(String(50))
    address: Mapped[str | None] = mapped_column(String(300))
    lat: Mapped[float | None] = mapped_column(Float)
    lng: Mapped[float | None] = mapped_column(Float)
    location_status: Mapped[str] = mapped_column(String(20), default="estimate")

    cuisines: Mapped[list] = mapped_column(JSON, default=list)
    vibe_tags: Mapped[list] = mapped_column(JSON, default=list)  # always estimates unless user edits

    price_pp_estimate: Mapped[int | None] = mapped_column(Integer)
    price_status: Mapped[str] = mapped_column(String(20), default="estimate")

    platform: Mapped[str] = mapped_column(String(20), default="unknown")
    platform_status: Mapped[str] = mapped_column(String(20), default="unknown")
    platform_venue_id: Mapped[str | None] = mapped_column(String(200))
    booking_url: Mapped[str | None] = mapped_column(String(500))
    booking_url_status: Mapped[str] = mapped_column(String(20), default="unverified")

    # Reservation release schedule
    release_status: Mapped[str] = mapped_column(String(20), default="unknown")
    release_pattern: Mapped[str | None] = mapped_column(String(20))  # rolling | monthly
    release_days_ahead: Mapped[int | None] = mapped_column(Integer)
    release_time: Mapped[str | None] = mapped_column(String(5))  # HH:MM local
    release_day_of_month: Mapped[int | None] = mapped_column(Integer)
    release_months_ahead: Mapped[int | None] = mapped_column(Integer)
    release_note: Mapped[str | None] = mapped_column(Text)
    release_sources: Mapped[list] = mapped_column(JSON, default=list)

    cancellation_policy: Mapped[str | None] = mapped_column(Text)
    cancellation_status: Mapped[str] = mapped_column(String(20), default="unknown")
    cancellation_fee_pp: Mapped[float | None] = mapped_column(Float)

    on_watchlist: Mapped[bool] = mapped_column(Boolean, default=False)
    priority: Mapped[int | None] = mapped_column(Integer)  # 1 = top
    notes: Mapped[str | None] = mapped_column(Text)
    profile_status: Mapped[str] = mapped_column(String(30), default="seeded_unverified")

    last_check_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_check_status: Mapped[str | None] = mapped_column(String(200))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)

    history: Mapped[list["DiningHistory"]] = relationship(back_populates="restaurant", cascade="all, delete-orphan")


class DiningHistory(Base):
    __tablename__ = "dining_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    restaurant_id: Mapped[int] = mapped_column(ForeignKey("restaurants.id", ondelete="CASCADE"))
    date: Mapped[str] = mapped_column(String(10))
    rating: Mapped[int | None] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)

    restaurant: Mapped[Restaurant] = relationship(back_populates="history")


class AvailabilitySnapshot(Base):
    """Availability observed through an authorized source. Never invented."""

    __tablename__ = "availability_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    restaurant_id: Mapped[int] = mapped_column(ForeignKey("restaurants.id", ondelete="CASCADE"), index=True)
    provider: Mapped[str] = mapped_column(String(20))
    source: Mapped[str] = mapped_column(String(30))  # live_api | official_notification | user_reported | simulated
    is_simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    date: Mapped[str] = mapped_column(String(10))
    time: Mapped[str | None] = mapped_column(String(5))
    party_size: Mapped[int | None] = mapped_column(Integer)
    seating: Mapped[str | None] = mapped_column(String(100))
    booking_url: Mapped[str | None] = mapped_column(String(500))
    observed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive, index=True)


class AlertedSlot(Base):
    """One row per slot already alerted, so the same table never alerts twice."""

    __tablename__ = "alerted_slots"

    id: Mapped[int] = mapped_column(primary_key=True)
    slot_key: Mapped[str] = mapped_column(String(200), unique=True)
    notification_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)


class MonitorJob(Base):
    __tablename__ = "monitor_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(300))
    restaurant_ids: Mapped[list] = mapped_column(JSON, default=list)
    start_date: Mapped[str] = mapped_column(String(10))
    end_date: Mapped[str] = mapped_column(String(10))
    party_size: Mapped[int] = mapped_column(Integer, default=2)
    time_start: Mapped[str] = mapped_column(String(5), default="18:30")
    time_end: Mapped[str] = mapped_column(String(5), default="21:00")
    weekdays: Mapped[list | None] = mapped_column(JSON)  # 0=Mon..6=Sun; None = all days
    occasion: Mapped[str | None] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)
    status_reason: Mapped[str | None] = mapped_column(String(300))
    check_interval_minutes: Mapped[int] = mapped_column(Integer, default=30)
    created_via: Mapped[str] = mapped_column(String(20), default="dashboard")
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_provider_check_at: Mapped[dict] = mapped_column(JSON, default=dict)  # {"rid": iso}
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (UniqueConstraint("dedup_key", name="uq_notification_dedup"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(30), index=True)
    dedup_key: Mapped[str] = mapped_column(String(300))
    title: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    restaurant_id: Mapped[int | None] = mapped_column(Integer)
    is_simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    channels_sent: Mapped[list] = mapped_column(JSON, default=list)
    channel_errors: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive, index=True)


class Reservation(Base):
    __tablename__ = "reservations"

    id: Mapped[int] = mapped_column(primary_key=True)
    restaurant_id: Mapped[int] = mapped_column(ForeignKey("restaurants.id"), index=True)
    date: Mapped[str] = mapped_column(String(10), index=True)
    time: Mapped[str] = mapped_column(String(5))
    party_size: Mapped[int] = mapped_column(Integer, default=2)
    occasion: Mapped[str | None] = mapped_column(String(50))
    # pending_approval -> awaiting_manual_booking -> confirmed -> completed | cancelled | declined
    status: Mapped[str] = mapped_column(String(30), index=True)
    source: Mapped[str] = mapped_column(String(30), default="manual")
    is_simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    confirmation_code: Mapped[str | None] = mapped_column(String(100))
    booking_url: Mapped[str | None] = mapped_column(String(500))
    est_cost_pp: Mapped[int | None] = mapped_column(Integer)
    deposit_pp: Mapped[float | None] = mapped_column(Float)
    cancellation_policy: Mapped[str | None] = mapped_column(Text)
    cancellation_deadline: Mapped[str | None] = mapped_column(String(16))  # local "YYYY-MM-DD HH:MM"
    over_standard_budget: Mapped[bool] = mapped_column(Boolean, default=False)
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    calendar_event_id: Mapped[str | None] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)

    restaurant: Mapped[Restaurant] = relationship()


class PreferencesRow(Base):
    __tablename__ = "preferences"

    id: Mapped[int] = mapped_column(primary_key=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)


class IntegrationHealth(Base):
    __tablename__ = "integration_health"

    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), default="unknown")
    detail: Mapped[str | None] = mapped_column(Text)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    backoff_until: Mapped[datetime | None] = mapped_column(DateTime)


class ProcessedInbound(Base):
    """Inbound emails already handled, so a re-delivered email never alerts twice."""

    __tablename__ = "processed_inbound"

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[str] = mapped_column(String(300), unique=True)
    classification: Mapped[str] = mapped_column(String(30))
    processed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)


class CommandLog(Base):
    __tablename__ = "command_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    engine: Mapped[str] = mapped_column(String(20))  # llm | rules
    intent: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)
