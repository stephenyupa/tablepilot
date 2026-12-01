"""Natural-language entry point.

With ANTHROPIC_API_KEY set, the LLM chooses tools via structured tool calling.
Without it (or if the API call fails), the rule-based parser maps the request
to the same tools. Either way the response carries the structured
interpretation, the tool results the dashboard renders, and a plain message.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime

from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..models import CommandLog
from ..services.prefs import get_prefs
from ..services.restaurants import find_all_by_name, find_by_name, watchlist
from . import parser
from .tools import TOOL_SCHEMAS, TOOLS, ToolError

log = logging.getLogger("tablepilot.agent")


def _d(s: str) -> str:
    return date.fromisoformat(s).strftime("%a %b %-d")


def _t(s: str) -> str:
    return datetime.strptime(s, "%H:%M").strftime("%-I:%M %p")


# ---------- message composition for the rule-based path ----------

def compose(result: dict) -> str:
    kind = result.get("type")
    if kind == "check":
        r = result["restaurant"]
        lines = []
        for c in result["checks"]:
            av = c["availability"]
            if av["status"] == "checked":
                slots = ", ".join(_t(s["time"]) for s in av["slots"]) or "nothing in your window"
                tag = " (SIMULATED)" if av.get("is_simulated") else ""
                lines.append(f"{_d(c['date'])}: {slots}{tag}.")
            else:
                rel = ""
                if c["released"] is False:
                    rel = f" Tables for that date are not released yet: {c['release']}."
                elif c["released"] is True:
                    rel = " Tables for that date should already be released."
                elif c["release_status"] == "conflicting":
                    rel = " Release timing is uncertain (sources conflict)."
                lines.append(f"{_d(c['date'])}: {av['message']}{rel}")
        if not result["checks"]:
            lines.append(f"Give me a date and I'll pull the link and release timing for {r['name']}.")
        msg = f"{r['name']} ({r['platform_label']}), party of {result['party_size']}. " + " ".join(lines)
        if result["alternatives"]:
            msg += " Comparable options: " + ", ".join(a["name"] for a in result["alternatives"][:3]) + "."
        return msg
    if kind == "monitor":
        j = result["job"]
        head = "Already monitoring" if not result["created"] else "Monitoring"
        msg = (f"{head} {', '.join(j['restaurants'])} from {_d(j['start_date'])} to {_d(j['end_date'])}, party of "
               f"{j['party_size']}, {_t(j['time_start'])}–{_t(j['time_end'])}.")
        hows = {c["how"] for c in j["coverage"]}
        msg += " Coverage: " + "; ".join(sorted(hows)) + "."
        if any("Notify" in h for h in hows):
            msg += " Set a Resy Notify for these dates (links below) so Resy's own alerts reach you and TablePilot."
        if j.get("upcoming_reminders"):
            msg += f" {len(j['upcoming_reminders'])} release reminder(s) scheduled."
        return msg
    if kind == "search":
        res = result["results"]
        if not res:
            return "No restaurants in your database match that. Try widening the budget or area, or add a restaurant."
        intro = f"Top matches{' near ' + result['anchor'] if result.get('anchor') else ''}: "
        intro += ", ".join(f"{r['name']} (~${r['price_pp_estimate']}/pp est.)" if r.get("price_pp_estimate") else r["name"]
                           for r in res[:4]) + "."
        if result.get("notes"):
            intro += " " + " ".join(result["notes"])
        if result.get("dates") or result.get("date"):
            intro += " Links are pre-filled with date and party size; live availability is shown only where an authorized source exists."
        return intro
    if kind == "reservations":
        rs = result["reservations"]
        if not rs:
            return "No upcoming reservations."
        return "Upcoming: " + "; ".join(
            f"{r['restaurant']} {_d(r['date'])} {_t(r['time'])} ({r['status'].replace('_', ' ')})" for r in rs) + "."
    if kind == "preferences":
        return "Updated: " + ", ".join(k.replace("_", " ") for k in result["changed"]) + "."
    if kind == "watchlist":
        rs = result["restaurants"]
        return ("Watchlist: " + ", ".join(f"#{r['priority']} {r['name']}" for r in rs) + ".") if rs else "Your watchlist is empty."
    if kind == "booking_request":
        r = result["reservation"]
        return (f"Created a booking request for {r['restaurant']} on {_d(r['date'])} at {_t(r['time'])}. "
                "Nothing is booked until you approve it in Reservations.")
    return "Done."


INTENT_TO_TOOL = {
    "search": "search_restaurants", "check_restaurant": "check_restaurant", "create_monitor": "create_monitor",
    "list_reservations": "list_reservations", "update_preferences": "update_preferences",
}


def run_rules(session: Session, text: str) -> dict:
    prefs = get_prefs(session)
    p = parser.parse(text, clock.today(), prefs, lambda t: find_by_name(session, t),
                     lambda t: find_all_by_name(session, t))
    if p.intent in ("watchlist_add", "watchlist_remove", "show_watchlist"):
        action = {"watchlist_add": "add", "watchlist_remove": "remove", "show_watchlist": "show"}[p.intent]
        tool, args = "manage_watchlist", {"action": action, **p.args}
    else:
        tool, args = INTENT_TO_TOOL[p.intent], dict(p.args)
    try:
        result = TOOLS[tool](session, **args)
        message = compose(result)
        results = [result]
    except ToolError as exc:
        message, results = str(exc), []
    except ValueError as exc:
        message, results = f"I couldn't do that: {exc}", []
    return {"engine": "rules", "intent": p.intent, "tool": tool, "arguments": args,
            "interpretation": p.interpretation, "message": message, "results": results}


# ---------- LLM path ----------

SYSTEM = """You are TablePilot, a personal restaurant reservation concierge for one user.
Today is {today} ({weekday}). Timezone: {tz}. Default party size {party}. Dinner window {ws}-{we}.
Standard budget ${bmin}-{bmax}/person; special occasion ${smin}-{smax}/person (needs approval).
Favorite cuisines: {cuisines}. Primary market NYC, secondary DC. Saved places: {places}.
Watchlist (priority order): {watchlist}.

Rules:
- Use the tools. Resolve relative dates yourself into YYYY-MM-DD and say which date you used.
- Never claim a table is available unless a tool result shows status "checked". Resy and Tock cannot be
  checked automatically (their terms forbid unapproved bots); say so briefly and give the link.
- Anything marked estimate is an estimate; say so when you cite prices or vibes.
- Never book. request_booking only creates a pending request the user approves in the dashboard.
- Be concise: 2-5 sentences, no markdown headers. The dashboard renders the tool results as cards.
"""


def run_llm(session: Session, text: str) -> dict:
    import anthropic

    s = get_settings()
    prefs = get_prefs(session)
    now = clock.localnow()
    system = SYSTEM.format(
        today=now.date().isoformat(), weekday=now.strftime("%A"), tz=s.timezone, party=prefs.default_party_size,
        ws=prefs.dinner_window_start, we=prefs.dinner_window_end, bmin=prefs.budget_standard_min,
        bmax=prefs.budget_standard_max, smin=prefs.budget_special_min, smax=prefs.budget_special_max,
        cuisines=", ".join(prefs.cuisines),
        places=", ".join(f"{k}: {v.neighborhood}" for k, v in prefs.saved_places.items()) or "none",
        watchlist=", ".join(r.name for r in watchlist(session)) or "empty")
    client = anthropic.Anthropic(api_key=s.anthropic_api_key, timeout=45, max_retries=2)
    messages = [{"role": "user", "content": text}]
    results, calls = [], []
    for _ in range(5):
        resp = client.messages.create(model=s.anthropic_model, max_tokens=1200, system=system, tools=TOOL_SCHEMAS,
                                      messages=messages)
        messages.append({"role": "assistant", "content": resp.content})
        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        if not tool_uses:
            final = "".join(b.text for b in resp.content if b.type == "text").strip()
            return {"engine": "llm", "intent": calls[0]["tool"] if calls else "chat", "tool": None,
                    "arguments": calls, "interpretation": [], "message": final, "results": results}
        tool_results = []
        for tu in tool_uses:
            calls.append({"tool": tu.name, "input": tu.input})
            fn = TOOLS.get(tu.name)
            try:
                if fn is None:
                    raise ToolError(f"unknown tool {tu.name}")
                out = fn(session, **(tu.input or {}))
                results.append(out)
                payload = json.dumps(out, default=str)[:12000]
                tool_results.append({"type": "tool_result", "tool_use_id": tu.id, "content": payload})
            except (ToolError, ValueError) as exc:
                tool_results.append({"type": "tool_result", "tool_use_id": tu.id, "content": str(exc), "is_error": True})
        messages.append({"role": "user", "content": tool_results})
    return {"engine": "llm", "intent": calls[0]["tool"] if calls else "chat", "tool": None, "arguments": calls,
            "interpretation": [], "message": "I ran out of steps; here is what I found.", "results": results}


def handle_command(session: Session, text: str) -> dict:
    text = (text or "").strip()
    if not text:
        return {"engine": "rules", "intent": "empty", "message": "Type a request, for example: "
                "\"Find me a table for two at Semma next Friday.\"", "results": [], "interpretation": []}
    s = get_settings()
    prefs = get_prefs(session)
    out = None
    if s.anthropic_api_key and prefs.llm_enabled:
        try:
            with session.begin_nested():
                out = run_llm(session, text)
        except Exception as exc:
            log.warning("LLM path failed (%s); using rule parser", type(exc).__name__)
            out = None
    if out is None:
        out = run_rules(session, text)
    session.add(CommandLog(text=text[:2000], engine=out["engine"], intent=out.get("intent")))
    return out
