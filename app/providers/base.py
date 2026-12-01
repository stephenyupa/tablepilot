"""Provider interface.

A provider wraps one reservation platform. Each provider declares, honestly,
what it can do under that platform's terms. The rest of the app only ever asks
a provider for things its capabilities allow.
"""
from __future__ import annotations

import time
import threading
from dataclasses import dataclass, field
from datetime import datetime

from ..clock import utcnow_naive


class ProviderError(Exception):
    """Base provider error."""


class ProviderUnsupported(ProviderError):
    """The operation is not permitted or not available for this platform."""


class ProviderNotConfigured(ProviderError):
    """Credentials or partner approval are missing."""


class ProviderTransientError(ProviderError):
    """Network or 5xx error; safe to retry later."""


class RateLimited(ProviderError):
    """Our own limiter (or the platform) says wait."""


@dataclass
class Capabilities:
    automated_availability: bool = False
    automated_booking: bool = False
    deep_links: bool = True
    official_notify: bool = False  # platform offers a first-party waitlist/notify feature


@dataclass
class Slot:
    restaurant_id: int
    date: str
    time: str
    party_size: int
    provider: str
    source: str  # live_api | official_notification | simulated
    is_simulated: bool
    booking_url: str | None = None
    seating: str | None = None
    deposit_pp: float | None = None
    cancellation_terms: str | None = None
    observed_at: datetime = field(default_factory=utcnow_naive)
    token: str | None = None  # provider-specific booking token (never logged)


@dataclass
class BookingResult:
    confirmation_code: str
    is_simulated: bool
    cancellation_deadline: str | None = None
    detail: str | None = None


class RateLimiter:
    """Minimum interval between calls, per provider. Thread safe."""

    def __init__(self, min_interval_seconds: float):
        self.min_interval = float(min_interval_seconds)
        self._last = 0.0
        self._lock = threading.Lock()

    def acquire(self) -> None:
        with self._lock:
            now = time.monotonic()
            if self.min_interval and now - self._last < self.min_interval:
                raise RateLimited(f"rate limit: wait {self.min_interval - (now - self._last):.0f}s")
            self._last = now


class Provider:
    name: str = "base"
    label: str = "Base"
    capabilities: Capabilities = Capabilities()
    terms_summary: str = ""
    docs_url: str | None = None

    def is_configured(self) -> bool:
        return True

    def health(self) -> tuple[str, str]:
        """(status, detail). Status: ok | not_configured | unsupported | disabled."""
        return "ok", ""

    def booking_link(self, restaurant, date: str | None = None, party_size: int | None = None,
                     time_hhmm: str | None = None) -> str | None:
        return restaurant.booking_url

    def notify_setup_link(self, restaurant, date: str | None = None, party_size: int | None = None) -> str | None:
        return None

    def get_availability(self, restaurant, date: str, party_size: int) -> list[Slot]:
        raise ProviderUnsupported(f"{self.label}: automated availability checks are not supported. {self.terms_summary}")

    def book(self, restaurant, slot: Slot, party_size: int) -> BookingResult:
        raise ProviderUnsupported(f"{self.label}: automated booking is not supported. Use the booking link.")
