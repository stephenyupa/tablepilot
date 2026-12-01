"""Agent tools: the only actions the assistant (LLM or rule parser) can take.

None of these tools can spend money or commit you to anything. The strongest
action, request_booking, only creates a pending request that you approve in
the dashboard.
"""
from __future__ import annotations

from datetime import date, timedelta
from datetime import date as Date

from sqlalchemy.orm import Session

from .. import clock
from ..models import Restaurant
from ..providers import provider_for
from ..services import monitor as mon
from ..services import releases, reservations
from ..services.prefs import get_prefs, update_prefs
from ..services.restaurants import find_by_name, serialize, watchlist
from ..services.search import SearchQuery, availability_for, comparable, search


class ToolError(Exception):
    pass


def _resolve_restaurant(session: Session, restaurant_id=None, restaurant_name=None) -> Restaurant:
    r = session.get(Restaurant, int(restaurant_id)) if restaurant_id else None
    if r is None and restaurant_name:
        r = find_by_name(session, restaurant_name)
    if r is None:
        raise ToolError(f"I couldn't find '{restaurant_name or restaurant_id}' in your restaurant database. "
                        "Add it from the Restaurants tab (paste its Resy or OpenTable link).")
    return r


def _dates(start: str, end: str | None) -> list[str]:
    s = date.fromisoformat(start)
    e = date.fromisoformat(end) if end else s
    out = []
    while s <= e and len(out) < 14:
        out.append(s.isoformat())
        s += timedelta(days=1)
    return out


def tool_search_restaurants(session: Session, **a) -> dict:
    prefs = get_prefs(session)
    if a.get("similar_to"):
        r = _resolve_restaurant(session, a["similar_to"])
        return {"type": "search", "results": comparable(session, r, a.get("date"), a.get("party_size")),
                "notes": [f"Restaurants comparable to {r.name}"], "anchor": None, "date": a.get("date"),
                "party_size": a.get("party_size") or prefs.default_party_size}
    q = SearchQuery(
        city=a.get("city"), neighborhood=a.get("neighborhood"), borough=a.get("borough"),
        near_place=a.get("near_place"), cuisines=a.get("cuisines") or [], max_price_pp=a.get("max_price_pp"),
        min_price_pp=a.get("min_price_pp"), occasion=a.get("occasion"), vibe=a.get("vibe") or [],
        date=a.get("date"), time_start=a.get("time_start"), time_end=a.get("time_end"),
        party_size=a.get("party_size"), watchlist_only=bool(a.get("watchlist_only")), limit=int(a.get("limit") or 6))
    if not q.city and not q.near_place and not q.borough and not q.neighborhood:
        q.city = prefs.primary_market
    out = search(session, q)
    out["type"] = "search"
    dates = _dates(a["date"], a.get("end_date")) if a.get("date") else []
    if len(dates) > 1:
        for res in out["results"]:
            r = session.get(Restaurant, res["id"])
            res["per_date"] = []
            for d in dates:
                info = releases.release_for(r, date.fromisoformat(d))
                entry = {"date": d, "booking_link": provider_for(r).booking_link(r, d, out["party_size"]),
                         "release": info.label if info.release_at_local else None,
                         "released": releases.is_released(r, date.fromisoformat(d))}
                if a.get("best"):
                    entry["availability"] = availability_for(r, date.fromisoformat(d), out["party_size"],
                                                             q.time_start or prefs.dinner_window_start,
                                                             q.time_end or prefs.dinner_window_end)
                res["per_date"].append(entry)
        out["dates"] = dates
    return out


def tool_check_restaurant(session: Session, restaurant_id=None, restaurant_name=None, date=None, end_date=None,
                          party_size=None, time_start=None, time_end=None, **_) -> dict:
    prefs = get_prefs(session)
    r = _resolve_restaurant(session, restaurant_id, restaurant_name)
    party = int(party_size or prefs.default_party_size)
    ts, te = time_start or prefs.dinner_window_start, time_end or prefs.dinner_window_end
    days = _dates(date, end_date) if date else []
    target = days[0] if days else None
    card = serialize(r, Date.fromisoformat(target) if target else None, party)
    checks = []
    for d in days:
        dd = Date.fromisoformat(d)
        info = releases.release_for(r, dd)
        checks.append({"date": d, "booking_link": provider_for(r).booking_link(r, d, party),
                       "release": info.label if info.release_at_local else None, "release_status": info.status,
                       "released": releases.is_released(r, dd),
                       "availability": availability_for(r, dd, party, ts, te)})
    alts = comparable(session, r, target, party)
    return {"type": "check", "restaurant": card, "party_size": party, "time_window": [ts, te], "checks": checks,
            "alternatives": alts, "notify_link": provider_for(r).notify_setup_link(r, target, party)}


def tool_create_monitor(session: Session, restaurant_ids=None, restaurant_names=None, top_n=None, start_date=None,
                        end_date=None, party_size=None, time_start=None, time_end=None, occasion=None, **_) -> dict:
    prefs = get_prefs(session)
    ids = list(restaurant_ids or [])
    for n in restaurant_names or []:
        ids.append(_resolve_restaurant(session, restaurant_name=n).id)
    if top_n:
        wl = watchlist(session)
        if not wl:
            raise ToolError("Your watchlist is empty. Add restaurants to it first.")
        ids.extend(r.id for r in wl[: int(top_n)])
    if not ids:
        raise ToolError("Which restaurants should I monitor?")
    today = clock.today()
    start = start_date or today.isoformat()
    end = end_date or (date.fromisoformat(start) + timedelta(days=13)).isoformat()
    job, created = mon.create_job(session, restaurant_ids=ids, start_date=start, end_date=end,
                                  party_size=int(party_size or prefs.default_party_size),
                                  time_start=time_start or prefs.dinner_window_start,
                                  time_end=time_end or prefs.dinner_window_end, occasion=occasion, created_via="assistant")
    data = mon.serialize(session, job)
    # Upcoming release reminders this job will send
    reminders = []
    for rid in job.restaurant_ids:
        r = session.get(Restaurant, rid)
        for d in mon.daterange(max(job.start_date, today.isoformat()), job.end_date):
            info = releases.release_for(r, d)
            if info.release_at_local and info.release_at_local >= clock.localnow():
                reminders.append({"restaurant": r.name, "date": d.isoformat(), "release": info.label,
                                  "status": info.status})
    data["upcoming_reminders"] = reminders[:20]
    return {"type": "monitor", "job": data, "created": created}


def tool_list_reservations(session: Session, **_) -> dict:
    return {"type": "reservations", "reservations": [reservations.serialize(r) for r in reservations.upcoming(session)]}


def tool_update_preferences(session: Session, changes: dict | None = None, **_) -> dict:
    if not changes:
        raise ToolError("No preference changes given.")
    prefs = update_prefs(session, changes)
    return {"type": "preferences", "changed": list(changes), "preferences": prefs.model_dump()}


def tool_watchlist(session: Session, action: str = "show", restaurant_id=None, restaurant_name=None, priority=None, **_) -> dict:
    if action in ("add", "remove"):
        r = _resolve_restaurant(session, restaurant_id, restaurant_name)
        wl = watchlist(session)
        if action == "add" and r.on_watchlist and not priority:
            pass  # already on the watchlist: keep its position
        elif action == "add":
            r.on_watchlist = True
            if priority:
                ordered = [x for x in wl if x.id != r.id]
                ordered.insert(max(0, int(priority) - 1), r)
            else:
                ordered = [x for x in wl if x.id != r.id] + [r]
            for i, x in enumerate(ordered, 1):
                x.priority = i
        else:
            r.on_watchlist, r.priority = False, None
            for i, x in enumerate([x for x in wl if x.id != r.id], 1):
                x.priority = i
        session.flush()
    return {"type": "watchlist", "restaurants": [serialize(x) for x in watchlist(session)]}


def tool_request_booking(session: Session, restaurant_id=None, restaurant_name=None, date=None, time=None,
                         party_size=None, occasion=None, **_) -> dict:
    """Creates a PENDING request only. You approve it in the dashboard."""
    r = _resolve_restaurant(session, restaurant_id, restaurant_name)
    if not date or not time:
        raise ToolError("A booking request needs a date and a time.")
    res = reservations.request_booking(session, restaurant_id=r.id, day=date, hhmm=time, party_size=party_size,
                                       occasion=occasion, source="assistant")
    return {"type": "booking_request", "reservation": reservations.serialize(res)}


TOOLS = {
    "search_restaurants": tool_search_restaurants,
    "check_restaurant": tool_check_restaurant,
    "create_monitor": tool_create_monitor,
    "list_reservations": tool_list_reservations,
    "update_preferences": tool_update_preferences,
    "manage_watchlist": tool_watchlist,
    "request_booking": tool_request_booking,
}

_DATE = {"type": "string", "description": "YYYY-MM-DD"}
_TIME = {"type": "string", "description": "HH:MM, 24-hour"}

TOOL_SCHEMAS = [
    {"name": "search_restaurants",
     "description": "Search the user's restaurant database and rank by their preferences. Returns booking links, release "
                    "schedules, and availability only where an authorized source exists.",
     "input_schema": {"type": "object", "properties": {
         "city": {"type": "string", "enum": ["nyc", "dc"]}, "neighborhood": {"type": "string"},
         "borough": {"type": "string", "enum": ["manhattan", "brooklyn", "queens", "bronx"]},
         "near_place": {"type": "string", "description": "A saved place key (e.g. 'girlfriend', 'home') or a neighborhood"},
         "cuisines": {"type": "array", "items": {"type": "string"}},
         "max_price_pp": {"type": "integer"}, "min_price_pp": {"type": "integer"},
         "occasion": {"type": "string", "enum": ["date night", "special occasion", "dinner with friends"]},
         "vibe": {"type": "array", "items": {"type": "string"}}, "date": _DATE, "end_date": _DATE,
         "time_start": _TIME, "time_end": _TIME, "party_size": {"type": "integer"},
         "watchlist_only": {"type": "boolean"}, "best": {"type": "boolean"},
         "similar_to": {"type": "integer", "description": "restaurant id to find comparables for"}}}},
    {"name": "check_restaurant",
     "description": "Look up one restaurant for a date (or short range): booking link, release timing, availability "
                    "(only if authorized), Notify link, and comparable alternatives.",
     "input_schema": {"type": "object", "properties": {
         "restaurant_name": {"type": "string"}, "date": _DATE, "end_date": _DATE, "party_size": {"type": "integer"},
         "time_start": _TIME, "time_end": _TIME}, "required": ["restaurant_name"]}},
    {"name": "create_monitor",
     "description": "Create a persistent monitoring job (release reminders, authorized availability checks, Notify-email "
                    "alerts). Use top_n for 'my top N restaurants'.",
     "input_schema": {"type": "object", "properties": {
         "restaurant_names": {"type": "array", "items": {"type": "string"}}, "top_n": {"type": "integer"},
         "start_date": _DATE, "end_date": _DATE, "party_size": {"type": "integer"}, "time_start": _TIME,
         "time_end": _TIME, "occasion": {"type": "string"}}}},
    {"name": "list_reservations", "description": "List upcoming and pending reservations.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "update_preferences",
     "description": "Change dining preferences. Keys: default_party_size, dinner_window_start, dinner_window_end, "
                    "budget_standard_min, budget_standard_max, budget_special_min, budget_special_max, cuisines, "
                    "saved_places ({key: {label, neighborhood, city}}), notification_channels, max_cancellation_fee_pp.",
     "input_schema": {"type": "object", "properties": {"changes": {"type": "object"}}, "required": ["changes"]}},
    {"name": "manage_watchlist", "description": "Show, add to, or remove from the prioritized watchlist.",
     "input_schema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["show", "add", "remove"]}, "restaurant_name": {"type": "string"},
         "priority": {"type": "integer"}}, "required": ["action"]}},
    {"name": "request_booking",
     "description": "Create a PENDING booking request for the user to review and approve in the dashboard. This never "
                    "books or pays. Only call when the user explicitly asks to book a specific date and time.",
     "input_schema": {"type": "object", "properties": {
         "restaurant_name": {"type": "string"}, "date": _DATE, "time": _TIME, "party_size": {"type": "integer"},
         "occasion": {"type": "string"}}, "required": ["restaurant_name", "date", "time"]}},
]
