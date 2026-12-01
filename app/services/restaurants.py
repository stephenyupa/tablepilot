"""Restaurant database helpers and serialization."""
from __future__ import annotations

import re
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..data import neighborhoods
from ..models import Restaurant
from ..providers import provider_for
from . import releases


def slugify(text: str) -> str:
    text = text.lower().replace("'", "").replace("’", "")
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or "restaurant"


def all_restaurants(session: Session) -> list[Restaurant]:
    return list(session.scalars(select(Restaurant).order_by(Restaurant.name)))


def watchlist(session: Session) -> list[Restaurant]:
    rows = session.scalars(select(Restaurant).where(Restaurant.on_watchlist.is_(True)))
    return sorted(rows, key=lambda r: (r.priority or 999, r.name))


def _name_variants(r: Restaurant) -> set[str]:
    names = {r.name.lower(), r.slug.replace("-", " "), r.name.lower().split(" by ")[0]}
    names.add(r.name.lower().replace("'", "").replace("’", "").replace("è", "e"))
    return {n for n in names if len(n) >= 3}


def find_all_by_name(session: Session, text: str) -> list[Restaurant]:
    """All restaurants mentioned in free text, in order of appearance (longest name wins overlaps)."""
    t = text.lower().replace("’", "'")
    hits = []
    for r in all_restaurants(session):
        best = None
        for n in _name_variants(r):
            m = re.search(r"(?<![a-z])" + re.escape(n) + r"(?![a-z])", t)
            if m and (best is None or len(n) > best[1] - best[0]):
                best = (m.start(), m.end())
        if best:
            hits.append((best[0], best[1], r))
    hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
    out, last_end = [], -1
    for start, end, r in hits:
        if start >= last_end:
            out.append(r)
            last_end = end
    return out


def find_by_name(session: Session, text: str) -> Restaurant | None:
    """Best (longest) match for a restaurant mentioned in free text."""
    hits = find_all_by_name(session, text)
    if not hits:
        return None
    return max(hits, key=lambda r: max(len(n) for n in _name_variants(r)))


def coords(r: Restaurant):
    if r.lat is not None and r.lng is not None:
        return r.lat, r.lng
    hit = neighborhoods.lookup(r.neighborhood, r.city)
    return hit[2] if hit else None


def resolve_resy_url(url: str) -> dict:
    """Extract city and slug from a Resy venue URL."""
    m = re.search(r"resy\.com/cities/([^/]+)/(?:venues/)?([^/?#]+)", url)
    if not m:
        raise ValueError("Not a Resy venue URL")
    city_path, slug = m.group(1), m.group(2)
    city = "dc" if city_path.startswith(("washington", "dc")) else "nyc"
    return {"city": city, "slug": slug, "booking_url": f"https://resy.com/cities/{city_path}/venues/{slug}"}


def serialize(r: Restaurant, target: date | None = None, party_size: int | None = None) -> dict:
    p = provider_for(r)
    d = {
        "id": r.id, "name": r.name, "slug": r.slug, "city": r.city, "neighborhood": r.neighborhood,
        "borough": r.borough, "address": r.address, "cuisines": r.cuisines or [], "vibe_tags": r.vibe_tags or [],
        "price_pp_estimate": r.price_pp_estimate, "price_status": r.price_status,
        "platform": r.platform, "platform_label": p.label, "platform_status": r.platform_status,
        "platform_venue_id": r.platform_venue_id,
        "booking_url": r.booking_url, "booking_url_status": r.booking_url_status,
        "release": {
            "status": r.release_status, "pattern": r.release_pattern, "days_ahead": r.release_days_ahead,
            "time": r.release_time, "day_of_month": r.release_day_of_month, "months_ahead": r.release_months_ahead,
            "note": r.release_note, "sources": r.release_sources or [],
        },
        "cancellation_policy": r.cancellation_policy, "cancellation_status": r.cancellation_status,
        "cancellation_fee_pp": r.cancellation_fee_pp,
        "on_watchlist": r.on_watchlist, "priority": r.priority, "notes": r.notes, "profile_status": r.profile_status,
        "last_check_at": r.last_check_at.isoformat() + "Z" if r.last_check_at else None,
        "last_check_status": r.last_check_status,
        "last_success_at": r.last_success_at.isoformat() + "Z" if r.last_success_at else None,
        "capabilities": {
            "automated_availability": p.capabilities.automated_availability and p.is_configured(),
            "automated_booking": p.capabilities.automated_booking and p.is_configured(),
            "official_notify": p.capabilities.official_notify,
        },
        "history": [{"date": h.date, "rating": h.rating, "notes": h.notes} for h in r.history],
    }
    horizon = releases.booking_horizon(r)
    d["booking_horizon"] = horizon.isoformat() if horizon else None
    if target:
        info = releases.release_for(r, target)
        d["booking_link"] = p.booking_link(r, target.isoformat(), party_size)
        d["release_for_date"] = {
            "label": info.label, "status": info.status, "time_known": info.time_known,
            "at": info.release_at_local.isoformat() if info.release_at_local else None,
            "released": releases.is_released(r, target),
        }
    else:
        d["booking_link"] = p.booking_link(r)
    return d


ALLOWED_EDIT_FIELDS = {
    "name", "neighborhood", "borough", "address", "city", "cuisines", "vibe_tags", "price_pp_estimate", "price_status",
    "platform", "platform_status", "platform_venue_id", "booking_url", "booking_url_status", "release_status",
    "release_pattern", "release_days_ahead", "release_time", "release_day_of_month", "release_months_ahead",
    "release_note", "release_sources", "cancellation_policy", "cancellation_status", "cancellation_fee_pp",
    "on_watchlist", "priority", "notes", "profile_status", "lat", "lng",
}


def apply_edit(r: Restaurant, changes: dict) -> None:
    for k, v in changes.items():
        if k not in ALLOWED_EDIT_FIELDS:
            raise ValueError(f"field not editable: {k}")
        if k == "release_time" and v:
            h, m = (int(x) for x in str(v).split(":"))
            v = f"{h:02d}:{m:02d}"
        setattr(r, k, v)
    if "release_status" in changes and changes["release_status"] == "verified":
        srcs = list(r.release_sources or [])
        srcs.append({"url": None, "title": "Confirmed by you", "date": clock.today().isoformat(),
                     "claim": f"{r.release_days_ahead} days ahead at {r.release_time or 'unpublished time'}"})
        r.release_sources = srcs


def set_watchlist_order(session: Session, ordered_ids: list[int]) -> None:
    for i, rid in enumerate(ordered_ids, start=1):
        r = session.get(Restaurant, rid)
        if r:
            r.on_watchlist = True
            r.priority = i
