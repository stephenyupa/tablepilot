"""OpenTable, Tock, SevenRooms and direct-booking providers."""
from __future__ import annotations

from urllib.parse import urlencode

from ..config import get_settings
from .base import Capabilities, Provider, ProviderNotConfigured


class OpenTableProvider(Provider):
    """OpenTable.

    Assessment: OpenTable's Partner API (availability, slot locks, reservations)
    is restricted to approved integration partners under a signed agreement
    (dev.opentable.com). Without that agreement, TablePilot is link-only.

    The adapter refuses to run unless OPENTABLE_PARTNER_APPROVED=true and
    credentials are present. The request/response mapping must then be written
    against the partner documentation you receive; it is intentionally not
    guessed here.
    """

    name = "opentable"
    label = "OpenTable"
    terms_summary = ("OpenTable's API requires an approved partner agreement; TablePilot does not scrape "
                     "opentable.com.")
    docs_url = "https://dev.opentable.com"

    @property
    def capabilities(self):  # type: ignore[override]
        return Capabilities(automated_availability=self.is_configured(), automated_booking=False,
                            deep_links=True, official_notify=False)

    def is_configured(self) -> bool:
        s = get_settings()
        return bool(s.opentable_partner_approved and s.opentable_client_id and s.opentable_client_secret)

    def health(self):
        if not self.is_configured():
            return "not_configured", "Link-only. Live availability requires an approved OpenTable partner agreement."
        return "not_configured", ("Partner credentials found, but the availability mapping has not been "
                                  "implemented against your partner docs yet (see providers/others.py).")

    def booking_link(self, restaurant, date=None, party_size=None, time_hhmm=None):
        if not restaurant.booking_url:
            return f"https://www.opentable.com/s?{urlencode({'term': restaurant.name})}"
        params = {}
        if party_size:
            params["covers"] = party_size
        if date:
            params["dateTime"] = f"{date}T{time_hhmm or '19:00'}"
        base = restaurant.booking_url.split("?")[0]
        return f"{base}?{urlencode(params)}" if params else base

    def get_availability(self, restaurant, date, party_size):
        if not self.is_configured():
            raise ProviderNotConfigured(self.terms_summary)
        raise ProviderNotConfigured("OpenTable partner availability mapping not implemented yet.")


class TockProvider(Provider):
    """Tock: partner API is read-only data exports/webhooks for restaurants; no consumer API."""

    name = "tock"
    label = "Tock"
    capabilities = Capabilities(automated_availability=False, automated_booking=False, deep_links=True,
                                official_notify=True)
    terms_summary = ("Tock offers no consumer API; its partner API is restaurant-side and cannot create "
                     "reservations. Use Tock's own notify list.")
    docs_url = "https://www.exploretock.com/partners"

    def health(self):
        return "unsupported", "Link-only: no consumer API exists."

    def booking_link(self, restaurant, date=None, party_size=None, time_hhmm=None):
        if restaurant.booking_url:
            params = {}
            if date:
                params["date"] = date
            if party_size:
                params["size"] = party_size
            base = restaurant.booking_url.split("?")[0]
            return f"{base}?{urlencode(params)}" if params else base
        return f"https://www.exploretock.com/search?{urlencode({'query': restaurant.name})}"


class SevenRoomsProvider(Provider):
    name = "sevenrooms"
    label = "SevenRooms"
    capabilities = Capabilities(automated_availability=False, automated_booking=False, deep_links=True)
    terms_summary = "SevenRooms limits bots and automation in its terms; link-only."

    def health(self):
        return "unsupported", "Link-only."


class DirectProvider(Provider):
    """Restaurants that book by phone, email, or their own website."""

    name = "direct"
    label = "Direct / other"
    capabilities = Capabilities(automated_availability=False, automated_booking=False, deep_links=True)
    terms_summary = "Booked directly with the restaurant; link-only."

    def health(self):
        return "unsupported", "Link-only."

    def booking_link(self, restaurant, date=None, party_size=None, time_hhmm=None):
        if restaurant.booking_url:
            return restaurant.booking_url
        return f"https://www.google.com/search?{urlencode({'q': restaurant.name + ' reservations'})}"
