"""Restaurant search, ranking, and comparable recommendations.

Ranking uses only stored data, and says which inputs are estimates. Live
availability is attached only where an authorized provider can supply it.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy.orm import Session

from ..data import neighborhoods
from ..models import Restaurant
from ..providers import (ProviderError, RateLimited, availability_provider_for, provider_for)
from . import releases
from .prefs import Preferences, get_prefs
from .restaurants import all_restaurants, coords, serialize

ROMANTIC_TAGS = {"romantic", "date night", "cozy"}
SPECIAL_TAGS = {"special occasion", "classic"}
GROUP_TAGS = {"groups", "lively", "casual"}


@dataclass
class SearchQuery:
    city: str | None = None
    neighborhood: str | None = None
    borough: str | None = None
    near_place: str | None = None  # key in prefs.saved_places or a neighborhood name
    cuisines: list[str] = field(default_factory=list)
    max_price_pp: int | None = None
    min_price_pp: int | None = None
    occasion: str | None = None
    vibe: list[str] = field(default_factory=list)
    date: str | None = None
    time_start: str | None = None
    time_end: str | None = None
    party_size: int | None = None
    restaurant_ids: list[int] | None = None
    watchlist_only: bool = False
    limit: int = 8
    check_availability: bool = True


def haversine_km(a, b) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def resolve_place(prefs: Preferences, place: str | None):
    """Saved place ('girlfriend', 'home') or neighborhood name -> (label, city, coords) or None."""
    if not place:
        return None
    key = place.strip().lower()
    for name, sp in prefs.saved_places.items():
        if key in (name.lower(), sp.label.lower()):
            hit = neighborhoods.lookup(sp.neighborhood, sp.city)
            if hit:
                return f"{sp.label} ({sp.neighborhood.title()})", hit[0], hit[2]
            return None
    hit = neighborhoods.lookup(key)
    if hit:
        return hit[1].title(), hit[0], hit[2]
    return None


def _cuisine_match(r: Restaurant, wanted: list[str]) -> bool:
    have = {c.lower() for c in (r.cuisines or [])}
    return any(w.lower() in have or any(w.lower() in h for h in have) for w in wanted)


def score(r: Restaurant, q: SearchQuery, prefs: Preferences, anchor=None) -> tuple[float, list[str], dict]:
    s, reasons, meta = 0.0, [], {}
    occasion = (q.occasion or "").lower()
    special = occasion in ("special occasion", "anniversary", "birthday", "celebration")
    budget_max = q.max_price_pp or (prefs.budget_special_max if special else prefs.budget_standard_max)
    pp = r.price_pp_estimate
    if pp is not None:
        if pp <= budget_max:
            s += 3
            reasons.append(f"~${pp}/person fits ${budget_max} budget (estimate)")
            if not special and prefs.budget_standard_min <= pp <= prefs.budget_standard_max:
                s += 1
        else:
            over = pp - budget_max
            s -= 2 + over / 10
            reasons.append(f"~${pp}/person is over your ${budget_max} budget (estimate)")
    if _cuisine_match(r, prefs.cuisines):
        s += 1.5
    if q.cuisines and _cuisine_match(r, q.cuisines):
        s += 4
        reasons.append("cuisine match")
    tags = {t.lower() for t in (r.vibe_tags or [])}
    if occasion in ("date night", "romantic") or "romantic" in q.vibe:
        hit = tags & ROMANTIC_TAGS
        if hit:
            s += 2.5
            reasons.append(f"{'/'.join(sorted(hit))} vibe (estimate)")
    if special and tags & SPECIAL_TAGS:
        s += 2
        reasons.append("special-occasion pick (estimate)")
    if occasion in ("dinner with friends", "friends", "group") and tags & GROUP_TAGS:
        s += 2
        reasons.append("good for groups (estimate)")
    if r.on_watchlist:
        s += 2 + (max(0, 10 - (r.priority or 10)) * 0.2)
        reasons.append(f"on your watchlist (#{r.priority})" if r.priority else "on your watchlist")
    if r.cancellation_fee_pp and r.cancellation_fee_pp > prefs.max_cancellation_fee_pp:
        s -= 2
        reasons.append(f"cancellation fee ${r.cancellation_fee_pp:.0f}/person")
    if anchor:
        c = coords(r)
        if c:
            km = haversine_km(anchor, c)
            meta["distance_km"] = round(km, 1)
            meta["distance_note"] = "approximate (neighborhood centers)"
            s += max(0, 4 - km)  # within ~4 km gets a bonus
            reasons.append(f"~{km:.1f} km away (approx.)")
    return s, reasons, meta


def search(session: Session, q: SearchQuery) -> dict:
    prefs = get_prefs(session)
    anchor_info = resolve_place(prefs, q.near_place) if q.near_place else None
    anchor = anchor_info[2] if anchor_info else None
    notes = []
    if q.near_place and not anchor_info:
        notes.append(f"I don't know where '{q.near_place}' is. Add it under Preferences > Saved places "
                     f"(for example: girlfriend → West Village).")
    city = q.city or (anchor_info[1] if anchor_info else None)
    if q.near_place and not anchor_info and not city:
        city = prefs.primary_market
    rows = all_restaurants(session)
    out = []
    for r in rows:
        if q.restaurant_ids is not None and r.id not in q.restaurant_ids:
            continue
        if q.watchlist_only and not r.on_watchlist:
            continue
        if city and r.city != city:
            continue
        if q.borough and (r.borough or "").lower() != q.borough.lower():
            continue
        if q.neighborhood and (r.neighborhood or "").lower() != q.neighborhood.lower():
            continue
        if q.cuisines and not _cuisine_match(r, q.cuisines):
            continue
        if q.max_price_pp and r.price_pp_estimate and r.price_pp_estimate > q.max_price_pp:
            continue
        if q.min_price_pp and r.price_pp_estimate and r.price_pp_estimate < q.min_price_pp:
            continue
        sc, reasons, meta = score(r, q, prefs, anchor)
        if anchor and meta.get("distance_km") is not None and meta["distance_km"] > 8:
            continue
        out.append((sc, r, reasons, meta))
    out.sort(key=lambda x: -x[0])
    target = date.fromisoformat(q.date) if q.date else None
    party = q.party_size or prefs.default_party_size
    results = []
    for sc, r, reasons, meta in out[: q.limit]:
        d = serialize(r, target, party)
        d.update({"score": round(sc, 2), "reasons": reasons, **meta})
        if target:
            d["availability"] = availability_for(r, target, party, q.time_start or prefs.dinner_window_start,
                                                 q.time_end or prefs.dinner_window_end) if q.check_availability else None
        results.append(d)
    return {"results": results, "anchor": anchor_info[0] if anchor_info else None, "notes": notes,
            "party_size": party, "date": q.date}


def availability_for(r: Restaurant, target: date, party: int, t_start: str, t_end: str) -> dict:
    """Availability ONLY from an authorized provider (or clearly labeled simulation)."""
    p = availability_provider_for(r)
    plat = provider_for(r)
    if p is None:
        released = releases.is_released(r, target)
        return {"status": "not_checkable", "is_simulated": False,
                "message": f"{plat.label} availability cannot be checked automatically. Open the link"
                           + (" or set a Notify." if plat.capabilities.official_notify else "."),
                "released": released}
    try:
        slots = p.get_availability(r, target.isoformat(), party)
    except RateLimited:
        return {"status": "rate_limited", "message": "Rate limit reached; try again shortly.", "is_simulated": False}
    except ProviderError as exc:
        return {"status": "error", "message": str(exc)[:200], "is_simulated": False}
    matching = [s for s in slots if t_start <= s.time <= t_end]
    return {"status": "checked", "is_simulated": p.name == "mock", "provider": p.label,
            "slots": [{"time": s.time, "seating": s.seating, "booking_url": s.booking_url,
                       "is_simulated": s.is_simulated} for s in matching],
            "other_times": [s.time for s in slots if s not in matching]}


def comparable(session: Session, r: Restaurant, target: str | None = None, party: int | None = None,
               limit: int = 4) -> list[dict]:
    """Similar restaurants: same city, overlapping cuisine, similar price, ranked by preference score."""
    prefs = get_prefs(session)
    q = SearchQuery(city=r.city, cuisines=r.cuisines or [], date=target, party_size=party, limit=50,
                    check_availability=False)
    scored = []
    anchor = coords(r)
    for other in all_restaurants(session):
        if other.id == r.id or other.city != r.city:
            continue
        sc, reasons, meta = score(other, q, prefs, anchor)
        if _cuisine_match(other, r.cuisines or []):
            sc += 3
        else:
            sc -= 2
        if r.price_pp_estimate and other.price_pp_estimate:
            sc -= abs(r.price_pp_estimate - other.price_pp_estimate) / 25
        scored.append((sc, other, reasons, meta))
    scored.sort(key=lambda x: -x[0])
    out = []
    t = date.fromisoformat(target) if target else None
    for sc, other, reasons, meta in scored[:limit]:
        d = serialize(other, t, party or prefs.default_party_size)
        d.update({"score": round(sc, 2), "reasons": reasons, **meta})
        out.append(d)
    return out
