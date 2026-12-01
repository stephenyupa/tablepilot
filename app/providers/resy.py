"""Resy.

Assessment (December 2026):
- Resy has no public or partner API for diners or third-party consumer apps.
- Resy told Restaurant Business it "does not currently permit unapproved
  third-party bots or agents to independently access or interact with the Resy
  platform", and has deactivated accounts that used such agents.
- The undocumented api.resy.com endpoints used by the web app are therefore
  NOT used here, even though they are publicly reachable.

What TablePilot does instead (all compliant):
- Builds deep links to the venue page pre-filled with date and party size.
- Points you to Resy Notify (Resy's own waitlist) for each date you monitor.
- Ingests Resy Notify and confirmation emails that you forward or that land in
  a mailbox you connect (see services/inbound.py), so alerts arrive here too.
- Schedules reminders around published release times.
"""
from __future__ import annotations

from urllib.parse import urlencode

from .base import Capabilities, Provider

CITY_PATHS = {"nyc": "new-york-ny", "dc": "washington-dc"}


class ResyProvider(Provider):
    name = "resy"
    label = "Resy"
    capabilities = Capabilities(automated_availability=False, automated_booking=False, deep_links=True,
                                official_notify=True)
    terms_summary = ("Resy does not permit unapproved third-party bots or agents to access its platform, "
                     "so TablePilot never queries Resy automatically. Use Resy Notify; forwarded Notify emails "
                     "become TablePilot alerts.")
    docs_url = "https://www.restaurantbusinessonline.com/technology/ai-agents-can-help-diners-book-table-it-can-also-get-them-banned"

    def health(self):
        return "unsupported", ("Link-only by design: no authorized automated access exists. "
                               "Availability comes from Resy Notify emails you forward.")

    def _venue_url(self, restaurant) -> str | None:
        if restaurant.booking_url:
            return restaurant.booking_url.split("?")[0]
        return None

    def booking_link(self, restaurant, date=None, party_size=None, time_hhmm=None):
        base = self._venue_url(restaurant)
        if not base:
            city = CITY_PATHS.get(restaurant.city, "new-york-ny")
            return f"https://resy.com/cities/{city}?{urlencode({'query': restaurant.name})}"
        params = {}
        if date:
            params["date"] = date
        if party_size:
            params["seats"] = party_size
        return f"{base}?{urlencode(params)}" if params else base

    def notify_setup_link(self, restaurant, date=None, party_size=None):
        # Notify is set from the venue page ("Notify" button below the calendar).
        return self.booking_link(restaurant, date, party_size)
