"""Rule-based natural-language parser.

Turns requests like "Monitor Semma from December 15 through December 22" into
a structured command. It runs with no API key and is the fallback when the
LLM is unavailable. Every interpretation is echoed back to you so a wrong
guess (for example which Friday "next Friday" means) is visible at once.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from dateutil import parser as dateparser

from ..data import neighborhoods

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
WD_SHORT = {"mon": 0, "tue": 1, "tues": 1, "wed": 2, "thu": 3, "thur": 3, "thurs": 3, "fri": 4, "sat": 5, "sun": 6}
NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
             "ten": 10, "eleven": 11, "twelve": 12}
CUISINES = {
    "indian": "Indian", "south indian": "Indian", "punjabi": "Indian", "thai": "Thai", "italian": "Italian",
    "pasta": "Italian", "pizza": "Italian", "japanese": "Japanese", "sushi": "Japanese", "omakase": "Japanese",
    "izakaya": "Japanese", "ramen": "Japanese", "french": "French", "bistro": "French",
    "contemporary american": "Contemporary American", "new american": "Contemporary American",
    "american": "Contemporary American", "mediterranean": "Mediterranean", "middle eastern": "Middle Eastern",
    "korean": "Korean", "chinese": "Chinese", "mexican": "Mexican", "vietnamese": "Vietnamese",
    "seafood": "Seafood", "steakhouse": "Steakhouse", "steak": "Steakhouse",
}
MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
MONTH_DAY = rf"{MONTHS}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?"


@dataclass
class Parsed:
    intent: str
    args: dict = field(default_factory=dict)
    interpretation: list[str] = field(default_factory=list)


def _num(token: str) -> int | None:
    token = token.lower()
    if token.isdigit():
        return int(token)
    return NUM_WORDS.get(token)


def _upcoming(today: date, wd: int, include_today: bool = True) -> date:
    delta = (wd - today.weekday()) % 7
    if delta == 0 and not include_today:
        delta = 7
    return today + timedelta(days=delta)


def _parse_month_day(text: str, today: date) -> date | None:
    try:
        d = dateparser.parse(text, default=datetime(today.year, 1, 1), fuzzy=True).date()
    except (ValueError, OverflowError):
        return None
    if not re.search(r"\d{4}", text) and d < today:
        d = d.replace(year=d.year + 1)
    return d


def parse_dates(text: str, today: date) -> tuple[date | None, date | None, str | None]:
    """Return (start, end, description). end == start for single days."""
    t = text.lower()
    # explicit ranges: "December 15 through December 22", "Dec 15-22", "from dec 15 to dec 22"
    m = re.search(rf"({MONTH_DAY})\s*(?:-|–|to|through|thru|until|till)\s*({MONTH_DAY}|\d{{1,2}}(?:st|nd|rd|th)?)\b", t)
    if m:
        start = _parse_month_day(m.group(1), today)
        end_txt = m.group(2)
        if re.fullmatch(r"\d{1,2}(?:st|nd|rd|th)?", end_txt) and start:
            end = start.replace(day=int(re.sub(r"\D", "", end_txt)))
        else:
            end = _parse_month_day(end_txt, today)
        if start and end:
            if end < start:
                end = end.replace(year=end.year + 1)
            return start, end, f"{start:%a %b %-d} to {end:%a %b %-d}"
    m = re.search(r"\b(\d{1,2})/(\d{1,2})\s*(?:-|to|through|until)\s*(\d{1,2})/(\d{1,2})\b", t)
    if m:
        try:
            s = date(today.year, int(m.group(1)), int(m.group(2)))
            e = date(today.year, int(m.group(3)), int(m.group(4)))
            if s < today:
                s, e = s.replace(year=s.year + 1), e.replace(year=e.year + 1)
            if e < s:
                e = e.replace(year=e.year + 1)
            return s, e, f"{s:%a %b %-d} to {e:%a %b %-d}"
        except ValueError:
            pass
    if re.search(r"\b(tonight|today)\b", t):
        return today, today, f"today ({today:%a %b %-d})"
    if "tomorrow" in t:
        d = today + timedelta(days=1)
        return d, d, f"tomorrow ({d:%a %b %-d})"
    m = re.search(r"\b(this|next)\s+weekend\b", t) or re.search(r"\bweekend\b", t)
    if m:
        fri = _upcoming(today, 4)
        if today.weekday() >= 5:  # already the weekend
            fri = today - timedelta(days=today.weekday() - 4)
        if m.groups() and m.group(1) == "next":
            fri += timedelta(days=7)
        start = max(fri, today)
        end = fri + timedelta(days=2)
        return start, end, f"the weekend ({start:%a %b %-d}–{end:%a %b %-d})"
    if re.search(r"\bnext week\b", t):
        mon = _upcoming(today, 0, include_today=False)
        return mon, mon + timedelta(days=6), f"next week ({mon:%b %-d}–{mon + timedelta(days=6):%b %-d})"
    if re.search(r"\bthis week\b", t):
        end = today + timedelta(days=6 - today.weekday())
        return today, end, f"this week (through {end:%a %b %-d})"
    m = re.search(rf"\b(next|this|on)?\s*({'|'.join(WEEKDAYS)}|{'|'.join(WD_SHORT)})\b", t)
    if m and not re.search(rf"{MONTH_DAY}", t):
        word = m.group(2)
        wd = WEEKDAYS.index(word) if word in WEEKDAYS else WD_SHORT[word]
        d = _upcoming(today, wd)
        note = ""
        if m.group(1) == "next":
            # "next Friday" = the Friday of next week, unless today is past it this week
            this_week_end = today + timedelta(days=6 - today.weekday())
            if d <= this_week_end:
                d += timedelta(days=7)
            note = " (read as the one in next week; say 'this Friday' for the sooner one)"
        return d, d, f"{d:%a %b %-d}{note}"
    m = re.search(MONTH_DAY, t)
    if m:
        d = _parse_month_day(m.group(0), today)
        if d:
            return d, d, f"{d:%a %b %-d}"
    m = re.search(r"\b(\d{1,2})/(\d{1,2})\b", t)
    if m:
        try:
            d = date(today.year, int(m.group(1)), int(m.group(2)))
            if d < today:
                d = d.replace(year=d.year + 1)
            return d, d, f"{d:%a %b %-d}"
        except ValueError:
            pass
    m = re.search(r"\b(?:next|in the next|over the next)\s+(\d{1,2}|two|three|four)\s+weeks?\b", t)
    if m:
        n = _num(m.group(1)) or 2
        return today, today + timedelta(days=7 * n), f"the next {n} weeks"
    return None, None, None


def _to_hhmm(h: int, m: int, ap: str | None) -> str:
    if ap:
        ap = ap.lower()[0]
        if ap == "p" and h != 12:
            h += 12
        if ap == "a" and h == 12:
            h = 0
    elif 1 <= h <= 11:
        h += 12  # dinner context: "at 7" means 7 PM
    return f"{h:02d}:{m:02d}"


def parse_times(text: str) -> tuple[str | None, str | None]:
    t = text.lower()
    tm = r"(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?"
    m = re.search(rf"\bbetween\s+{tm}\s+(?:and|-|to)\s+{tm}", t) or re.search(rf"\b{tm}\s*(?:-|–|to)\s*{tm}\b(?!\s*(?:people|guests))", t)
    if m and (m.group(3) or m.group(6) or "between" in m.group(0)):
        ap2 = m.group(6)
        start = _to_hhmm(int(m.group(1)), int(m.group(2) or 0), m.group(3) or ap2)
        end = _to_hhmm(int(m.group(4)), int(m.group(5) or 0), ap2)
        return start, end
    m = re.search(rf"\b(?:after|later than)\s+{tm}", t)
    if m:
        return _to_hhmm(int(m.group(1)), int(m.group(2) or 0), m.group(3)), "22:30"
    m = re.search(rf"\b(?:before|no later than|by)\s+{tm}", t)
    if m:
        return "17:00", _to_hhmm(int(m.group(1)), int(m.group(2) or 0), m.group(3))
    m = re.search(rf"\b(?:at|around|about|~)\s+{tm}", t) or re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", t)
    if m:
        center = _to_hhmm(int(m.group(1)), int(m.group(2) or 0), m.group(3))
        c = datetime.strptime(center, "%H:%M")
        return (c - timedelta(minutes=30)).strftime("%H:%M"), (c + timedelta(minutes=30)).strftime("%H:%M")
    return None, None


def parse_party(text: str) -> int | None:
    t = text.lower()
    m = re.search(r"\b(?:table for|party of|for|reservation for)\s+(\d{1,2}|" + "|".join(NUM_WORDS) + r")\b(?!\s*(?:am|pm|:|weeks?|days?|nights?))", t)
    if m:
        n = _num(m.group(1))
        if n and 1 <= n <= 20:
            return n
    m = re.search(r"\b(\d{1,2}|" + "|".join(NUM_WORDS) + r")\s+(?:people|guests|of us|persons|diners)\b", t)
    if m:
        return _num(m.group(1))
    if re.search(r"\b(?:just us two|the two of us|for us two)\b", t):
        return 2
    return None


def parse_budget(text: str, prefs) -> tuple[int | None, int | None, str | None]:
    t = text.lower().replace(",", "")
    m = re.search(r"\$?(\d{2,3})\s*(?:-|–|to)\s*\$?(\d{2,3})\s*(?:per person|pp|a head|/person|each)?", t)
    if m and "$" in t[max(0, m.start() - 1): m.end()]:
        return int(m.group(1)), int(m.group(2)), f"${m.group(1)}–${m.group(2)}/person"
    m = re.search(r"\b(?:under|below|less than|max|at most|no more than|up to)\s+\$?(\d{2,3})", t)
    if m:
        return None, int(m.group(1)), f"under ${m.group(1)}/person"
    if re.search(r"excessively expensive|too expensive|not (?:too )?expensive|affordable|reasonabl|cheap|budget[- ]friendly|good value|isn'?t expensive", t):
        return None, prefs.budget_standard_max, f"your standard budget (≤${prefs.budget_standard_max}/person)"
    return None, None, None


def parse_cuisines(text: str) -> list[str]:
    t = text.lower()
    found = []
    for key in sorted(CUISINES, key=len, reverse=True):
        if re.search(r"\b" + re.escape(key) + r"\b", t):
            val = CUISINES[key]
            if val not in found:
                found.append(val)
            t = t.replace(key, " ")
    return found


def parse_location(text: str) -> dict:
    t = text.lower().replace("’", "'")
    out: dict = {}
    if re.search(r"\b(d\.?c\.?|washington|dmv)\b", t):
        out["city"] = "dc"
    elif re.search(r"\b(nyc|new york|manhattan|brooklyn|queens)\b", t):
        out["city"] = "nyc"
    for b in ("brooklyn", "manhattan", "queens", "bronx"):
        if re.search(r"\b" + b + r"\b", t):
            out["borough"] = b
            out["city"] = "nyc"
    m = re.search(r"\bnear\s+(?:my\s+)?([a-z' ]+?)(?:\s+(?:that|which|who|under|for|on|this|next|tonight|tomorrow|at|with|and|isn't|is)\b|[,.?!]|$)", t)
    if m:
        place = m.group(1).strip()
        if place in ("me", "here", "home", "my place", "my apartment"):
            place = "home"
        out["near_place"] = place
    best = None
    for c, n in neighborhoods.all_names():
        if re.search(r"\b" + re.escape(n) + r"\b", t) and (best is None or len(n) > len(best[1])):
            if out.get("near_place") and n in out["near_place"]:
                continue
            best = (c, n)
    if best and "near_place" not in out:
        out["neighborhood"] = best[1]
        out["city"] = best[0]
    return out


def parse_occasion(text: str) -> tuple[str | None, list[str]]:
    t = text.lower()
    vibe = []
    if "romantic" in t:
        vibe.append("romantic")
    if re.search(r"anniversary|birthday|special occasion|celebrat|proposal|graduation", t):
        return "special occasion", vibe
    if re.search(r"date[- ]?night|\bdate\b|romantic", t):
        return "date night", vibe
    if re.search(r"friends|group|crew|squad|the guys|the girls", t):
        return "dinner with friends", vibe
    return None, vibe


def _top_n(text: str) -> int | None:
    m = re.search(r"\btop\s+(\d{1,2}|" + "|".join(NUM_WORDS) + r")\b", text.lower())
    return _num(m.group(1)) if m else None


PREF_PATTERNS = [
    (r"(?:default )?party size (?:to|=|is|of)\s*(\d{1,2}|" + "|".join(NUM_WORDS) + r")", "default_party_size"),
    (r"(?:standard |normal |regular )?budget (?:to|=|is|of)\s*\$?(\d{2,3})\s*(?:-|–|to)\s*\$?(\d{2,3})", "budget_standard"),
    (r"special[- ]occasion budget (?:to|=|is|of)\s*\$?(\d{2,3})\s*(?:-|–|to)\s*\$?(\d{2,3})", "budget_special"),
    (r"dinner window (?:to|=|is|of)?\s*(.+)$", "dinner_window"),
    (r"max(?:imum)? cancellation fee (?:to|=|is|of)\s*\$?(\d{1,3})", "max_cancellation_fee_pp"),
]


def parse_pref_update(text: str, prefs) -> dict | None:
    t = text.lower().strip().rstrip(".!")
    changes: dict = {}
    for pat, key in PREF_PATTERNS:
        m = re.search(pat, t)
        if not m:
            continue
        if key == "default_party_size":
            changes[key] = _num(m.group(1))
        elif key == "budget_standard" and "special" not in t:
            changes["budget_standard_min"], changes["budget_standard_max"] = int(m.group(1)), int(m.group(2))
        elif key == "budget_special":
            changes["budget_special_min"], changes["budget_special_max"] = int(m.group(1)), int(m.group(2))
        elif key == "dinner_window":
            s, e = parse_times(m.group(1))
            if s and e:
                changes["dinner_window_start"], changes["dinner_window_end"] = s, e
        elif key == "max_cancellation_fee_pp":
            changes[key] = int(m.group(1))
    m = re.search(r"\b(add|remove|drop)\s+([a-z ]+?)\s+(?:to|from)\s+(?:my\s+)?(?:favorite\s+|preferred\s+)?cuisines?\b", t)
    if m:
        cur = list(prefs.cuisines)
        name = CUISINES.get(m.group(2).strip(), m.group(2).strip().title())
        if m.group(1) == "add" and name not in cur:
            cur.append(name)
        elif m.group(1) in ("remove", "drop"):
            cur = [c for c in cur if c.lower() != name.lower()]
        changes["cuisines"] = cur
    m = re.search(r"\bmy\s+([a-z ]+?)\s+(?:lives|is|stays|works)\s+(?:in|on|near|at)\s+(?:the\s+)?([a-z' .-]+)$", t)
    if m and m.group(1) not in ("budget", "party size", "dinner window"):
        hit = neighborhoods.lookup(m.group(2).strip())
        if hit:
            places = {k: v.model_dump() for k, v in prefs.saved_places.items()}
            places[m.group(1).strip()] = {"label": m.group(1).strip().title(), "neighborhood": hit[1], "city": hit[0]}
            changes["saved_places"] = places
    for ch in ("email", "telegram", "sms", "push"):
        if re.search(rf"\b(?:enable|turn on|use)\s+{ch}\b", t):
            changes["notification_channels"] = sorted(set(prefs.notification_channels) | {ch})
        if re.search(rf"\b(?:disable|turn off|stop)\s+{ch}\b", t):
            changes["notification_channels"] = [c for c in prefs.notification_channels if c != ch]
    return changes or None


def parse(text: str, today: date, prefs, find_restaurant, find_all=None) -> Parsed:
    """find_restaurant(text) -> Restaurant|None (and optionally find_all(text) -> list)
    are injected to keep this module DB-free."""
    t = text.strip()
    low = t.lower()

    if re.search(r"\b(show|list|what are|what's|whats|view|see)\b.*\breservations?\b|\bupcoming reservations?\b|\bmy reservations?\b", low) \
            and not re.search(r"\b(find|book|get me)\b", low):
        return Parsed("list_reservations", {}, ["Listing your upcoming reservations"])

    if re.search(r"\b(set|change|update|make|add|remove|drop|enable|disable|turn on|turn off)\b", low) or \
            re.search(r"\bmy\s+\w+(?:\s\w+)?\s+(?:lives|stays|works)\s+in\b", low):
        if not re.search(r"watch ?list|monitor", low):
            changes = parse_pref_update(t, prefs)
            if changes:
                return Parsed("update_preferences", {"changes": changes}, ["Updating your preferences"])

    restaurant = find_restaurant(t)
    m = re.search(r"\b(add|put)\b.*\b(?:to|on)\s+(?:my\s+)?watch ?list\b", low)
    if m and restaurant:
        pr = re.search(r"\b(?:#|number |priority |rank )(\d{1,2})\b", low)
        return Parsed("watchlist_add", {"restaurant_id": restaurant.id, "priority": int(pr.group(1)) if pr else None},
                      [f"Adding {restaurant.name} to your watchlist"])
    if re.search(r"\b(remove|drop|take)\b.*\b(?:from|off)\s+(?:my\s+)?watch ?list\b", low) and restaurant:
        return Parsed("watchlist_remove", {"restaurant_id": restaurant.id}, [f"Removing {restaurant.name} from your watchlist"])
    if re.search(r"\b(show|list|what'?s on)\b.*\bwatch ?list\b", low):
        return Parsed("show_watchlist", {}, ["Showing your watchlist"])

    start, end, date_desc = parse_dates(t, today)
    t_start, t_end = parse_times(t)
    party = parse_party(t)
    occasion, vibe = parse_occasion(t)
    interp = []
    args: dict = {}
    if party:
        args["party_size"] = party
    if t_start:
        args["time_start"], args["time_end"] = t_start, t_end
    if occasion:
        args["occasion"] = occasion

    monitor = re.search(r"\b(monitor|watch|track|notify me|alert me|let me know|ping me|keep an eye|tell me)\b", low)
    if monitor:
        n = _top_n(t)
        if n:
            args["top_n"] = n
            interp.append(f"Your top {n} watchlist restaurants")
        elif re.search(r"\b(my|all)\s+(?:watch ?list|favorites|favourites)\b|\bany of my\b", low):
            args["top_n"] = 99
            interp.append("All watchlist restaurants")
        elif restaurant:
            many = find_all(t) if find_all else [restaurant]
            args["restaurant_ids"] = [r.id for r in many] or [restaurant.id]
            interp.append(", ".join(r.name for r in many) or restaurant.name)
        if start:
            args["start_date"], args["end_date"] = start.isoformat(), end.isoformat()
            interp.append(date_desc)
        if "restaurant_ids" in args or "top_n" in args:
            return Parsed("create_monitor", args, interp)

    if restaurant and re.search(r"\b(find|get|book|reserve|table|availability|available|open|any|check|can i|is there|spot)\b", low):
        args["restaurant_id"] = restaurant.id
        if start:
            args["date"] = start.isoformat()
            if end and end != start:
                args["end_date"] = end.isoformat()
            interp.append(date_desc)
        interp.insert(0, restaurant.name)
        return Parsed("check_restaurant", args, interp)

    # Generic search
    min_b, max_b, budget_desc = parse_budget(t, prefs)
    loc = parse_location(t)
    cuisines = parse_cuisines(t)
    args.update(loc)
    if cuisines:
        args["cuisines"] = cuisines
        interp.append(", ".join(cuisines))
    if max_b:
        args["max_price_pp"] = max_b
        if min_b:
            args["min_price_pp"] = min_b
        interp.append(budget_desc)
    if vibe:
        args["vibe"] = vibe
    if start:
        args["date"] = start.isoformat()
        if end and end != start:
            args["end_date"] = end.isoformat()
        interp.append(date_desc)
    if loc.get("near_place"):
        interp.append(f"near {loc['near_place']}")
    elif loc.get("neighborhood"):
        interp.append(loc["neighborhood"].title())
    elif loc.get("borough"):
        interp.append(loc["borough"].title())
    if occasion:
        interp.append(occasion)
    if re.search(r"\bbest\b", low):
        args["best"] = True
    if restaurant and not cuisines:
        args["similar_to"] = restaurant.id
        interp.append(f"similar to {restaurant.name}")
    return Parsed("search", args, interp or ["Searching with your default preferences"])
