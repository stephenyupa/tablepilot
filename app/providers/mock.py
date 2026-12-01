"""Simulated provider for tests and demos.

Every slot it produces is flagged is_simulated=True and source="simulated".
The dashboard labels these SIMULATED, alerts are prefixed [SIMULATED], and
they are not sent to real channels unless you opt in.
"""
from __future__ import annotations

import hashlib
from datetime import datetime

from ..clock import utcnow_naive
from ..config import get_settings
from .base import BookingResult, Capabilities, Provider, ProviderTransientError, RateLimiter, Slot


class MockProvider(Provider):
    name = "mock"
    label = "Simulation"
    capabilities = Capabilities(automated_availability=True, automated_booking=True, deep_links=False)
    terms_summary = "Simulated data for testing. Not real availability."

    def __init__(self, fail_times: int = 0, seed: str = "tablepilot"):
        self.fail_times = fail_times
        self.calls = 0
        self.seed = seed
        self.limiter = RateLimiter(get_settings().mock_min_interval_seconds)

    def is_configured(self) -> bool:
        return get_settings().simulation_mode

    def health(self):
        if self.is_configured():
            return "ok", "Simulation mode ON: simulated availability is labeled SIMULATED everywhere."
        return "disabled", "Simulation mode is off."

    def booking_link(self, restaurant, date=None, party_size=None, time_hhmm=None):
        return None

    def get_availability(self, restaurant, date: str, party_size: int) -> list[Slot]:
        self.limiter.acquire()
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ProviderTransientError("simulated network error")
        slots = []
        for hhmm in ["17:30", "18:00", "18:30", "19:00", "19:30", "20:00", "20:30", "21:00", "21:30"]:
            h = hashlib.sha256(f"{self.seed}|{restaurant.id}|{date}|{hhmm}|{party_size}".encode()).digest()
            if h[0] % 4 == 0:  # roughly a quarter of times "open"
                slots.append(Slot(restaurant_id=restaurant.id, date=date, time=hhmm, party_size=party_size,
                                  provider=self.name, source="simulated", is_simulated=True, booking_url=None,
                                  seating="Dining Room", observed_at=utcnow_naive(),
                                  cancellation_terms="SIMULATED: $25 pp fee within 24 hours"))
        return slots

    def book(self, restaurant, slot: Slot, party_size: int) -> BookingResult:
        code = "SIM-" + hashlib.sha1(f"{restaurant.id}{slot.date}{slot.time}{datetime.now()}".encode()).hexdigest()[:8].upper()
        return BookingResult(confirmation_code=code, is_simulated=True, detail="Simulated booking. No real table was reserved.")
