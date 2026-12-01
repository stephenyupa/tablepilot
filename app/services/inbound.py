"""Official notifications in: Resy Notify and confirmation emails.

Resy's own Notify feature emails you when a table opens. TablePilot reads
those emails (from a mailbox you connect over IMAP, or emails you forward to
the inbound webhook) and turns them into alerts and tracked reservations.

The parser is heuristic. Fields it cannot read are reported as "see email",
never guessed. It was tested against synthetic samples, not a corpus of real
Resy emails, so expect to tune the patterns once real emails arrive.
"""
from __future__ import annotations

import email
import imaplib
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email import policy

from dateutil import parser as dateparser
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..models import AvailabilitySnapshot, ProcessedInbound
from .notify import notify
from .prefs import get_prefs
from .reservations import DuplicateReservation, ConflictingReservation, add_existing
from .restaurants import find_by_name

log = logging.getLogger("tablepilot.inbound")

MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
DATE_RE = re.compile(rf"\b(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+)?{MONTHS}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?\b", re.I)
NUM_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
TIME_RE = re.compile(r"\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*([ap])\.?m\.?\b", re.I)
PARTY_RE = re.compile(r"\b(?:party of|table for|for)\s+(\d{1,2})\b|\b(\d{1,2})\s+(?:guests|people|persons|seats|diners)\b", re.I)
URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.I)


@dataclass
class ParsedEmail:
    kind: str  # notify | confirmation | cancellation | other
    restaurant_id: int | None
    restaurant_name: str | None
    date: str | None
    time: str | None
    party_size: int | None
    link: str | None


def _html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", html)
    text = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"[ \t]+", " ", text)


def _pick_date(text: str) -> str | None:
    today = clock.today()
    m = DATE_RE.search(text)
    if m:
        try:
            d = dateparser.parse(m.group(0), default=datetime(today.year, 1, 1), fuzzy=True).date()
            if not re.search(r"\d{4}", m.group(0)) and d < today - timedelta(days=1):
                d = d.replace(year=d.year + 1)
            return d.isoformat()
        except (ValueError, OverflowError):
            pass
    m = NUM_DATE_RE.search(text)
    if m:
        mo, dy, yr = int(m.group(1)), int(m.group(2)), m.group(3)
        try:
            year = int(yr) + (2000 if yr and len(yr) == 2 else 0) if yr else today.year
            d = date(year, mo, dy)
            if not yr and d < today - timedelta(days=1):
                d = d.replace(year=year + 1)
            return d.isoformat()
        except ValueError:
            return None
    return None


def _pick_time(text: str) -> str | None:
    m = TIME_RE.search(text)
    if not m:
        return None
    h, mins, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3).lower()
    if ap == "p" and h != 12:
        h += 12
    if ap == "a" and h == 12:
        h = 0
    return f"{h:02d}:{mins:02d}"


def classify(subject: str, text: str) -> str:
    s = (subject + "\n" + text[:2000]).lower()
    if re.search(r"\bcancel(l)?ed\b|\bcancellation confirmed\b|has been cancel", s):
        return "cancellation"
    if re.search(r"\bconfirmed\b|you'?re booked|you are booked|reservation is set|see you on", s):
        return "confirmation"
    if re.search(r"\bnotify\b|now available|table (?:is )?(?:now )?(?:open|available)|opened up|became available|good news", s):
        return "notify"
    return "other"


def parse(session: Session, from_addr: str, subject: str, text: str, html: str | None = None) -> ParsedEmail:
    body = text or ""
    if html and len(body.strip()) < 40:
        body = _html_to_text(html)
    blob = f"{subject}\n{body}"
    kind = classify(subject, body)
    r = find_by_name(session, blob)
    links = [u for u in URL_RE.findall(blob + " " + (html or "")) if "resy.com" in u.lower()]
    party = None
    pm = PARTY_RE.search(blob)
    if pm:
        party = int(pm.group(1) or pm.group(2))
        if not 1 <= party <= 20:
            party = None
    return ParsedEmail(kind=kind, restaurant_id=r.id if r else None, restaurant_name=r.name if r else None,
                       date=_pick_date(blob), time=_pick_time(blob), party_size=party,
                       link=links[0] if links else None)


def _looks_like_resy(from_addr: str, subject: str, text: str) -> bool:
    return "resy.com" in (from_addr or "").lower() or "resy" in (subject or "").lower() or "resy.com" in (text or "").lower()


def handle(session: Session, *, message_id: str, from_addr: str, subject: str, text: str,
           html: str | None = None) -> dict:
    """Process one inbound email. Idempotent on message_id."""
    if session.query(ProcessedInbound).filter_by(message_id=message_id).first():
        return {"status": "duplicate"}
    if not _looks_like_resy(from_addr, subject, text):
        session.add(ProcessedInbound(message_id=message_id, classification="ignored"))
        return {"status": "ignored", "reason": "not a Resy email"}

    p = parse(session, from_addr, subject, text, html)
    prefs = get_prefs(session)
    result: dict = {"status": "processed", "kind": p.kind, "parsed": p.__dict__}
    unknown = "see email"

    if p.kind == "notify":
        if p.restaurant_id and p.date:
            session.add(AvailabilitySnapshot(restaurant_id=p.restaurant_id, provider="resy",
                                             source="official_notification", is_simulated=False, date=p.date,
                                             time=p.time, party_size=p.party_size, booking_url=p.link))
        from ..models import Restaurant
        r = session.get(Restaurant, p.restaurant_id) if p.restaurant_id else None
        est = (f"~${r.price_pp_estimate}/person (estimate)" if r and r.price_pp_estimate else "unknown")
        body = "\n".join([
            f"Restaurant: {p.restaurant_name or unknown}",
            f"Date: {date.fromisoformat(p.date).strftime('%a %b %-d') if p.date else unknown}",
            f"Time: {datetime.strptime(p.time, '%H:%M').strftime('%-I:%M %p') if p.time else unknown}",
            f"Party size: {p.party_size or unknown}",
            f"Estimated cost: {est}",
            f"Cancellation terms: {(r.cancellation_policy if r and r.cancellation_policy else 'check the Resy page')}",
            "Source: Resy Notify email (official). Notify tables go fast; claim it on Resy.",
            f"Book: {p.link}" if p.link else "Book: open the link in the Resy email",
        ])
        n = notify(session, kind="availability", dedup_key=f"inbound:{message_id}",
                   title=f"Resy Notify: {p.restaurant_name or subject[:80]}"
                         + (f", {date.fromisoformat(p.date).strftime('%a %b %-d')}" if p.date else ""),
                   body=body, restaurant_id=p.restaurant_id, link=p.link,
                   payload={"source": "official_notification", "booking_link": p.link, **p.__dict__})
        result["notification_id"] = n.id if n else None

    elif p.kind == "confirmation":
        if p.restaurant_id and p.date and p.time:
            try:
                res = add_existing(session, restaurant_id=p.restaurant_id, day=p.date, hhmm=p.time,
                                   party_size=p.party_size or prefs.default_party_size, occasion=None,
                                   source="email", notes=f"Imported from email: {subject[:120]}")
                result["reservation_id"] = res.id
            except (DuplicateReservation, ConflictingReservation) as exc:
                result["note"] = str(exc)
        else:
            notify(session, kind="system", dedup_key=f"inbound:{message_id}",
                   title="Resy confirmation received: please add the details",
                   body=f"TablePilot could not read every detail from: \"{subject[:120]}\". "
                        f"Add it under Reservations so conflicts and deadlines are tracked.",
                   payload=p.__dict__)
            result["note"] = "incomplete parse; asked you to add it manually"

    elif p.kind == "cancellation":
        notify(session, kind="system", dedup_key=f"inbound:{message_id}",
               title=f"Resy cancellation email: {p.restaurant_name or subject[:80]}",
               body="If this was a TablePilot-tracked reservation, mark it cancelled in Reservations.",
               payload=p.__dict__)

    session.add(ProcessedInbound(message_id=message_id, classification=p.kind))
    return result


def handle_raw(session: Session, raw: bytes) -> dict:
    msg = email.message_from_bytes(raw, policy=policy.default)
    text_part = msg.get_body(preferencelist=("plain",))
    html_part = msg.get_body(preferencelist=("html",))
    text = text_part.get_content() if text_part else ""
    html = html_part.get_content() if html_part else None
    mid = msg.get("Message-ID") or f"no-id:{hash((msg.get('Subject'), msg.get('Date')))}"
    return handle(session, message_id=str(mid), from_addr=str(msg.get("From", "")), subject=str(msg.get("Subject", "")),
                  text=text, html=html)


def poll_imap(session: Session) -> dict:
    """Read recent Resy emails without marking them read (BODY.PEEK)."""
    s = get_settings()
    if not s.imap_configured:
        return {"status": "not_configured"}
    since = (clock.today() - timedelta(days=3)).strftime("%d-%b-%Y")
    count = 0
    with imaplib.IMAP4_SSL(s.imap_host) as imap:
        imap.login(s.imap_user, s.imap_password)
        imap.select(s.imap_folder, readonly=True)
        typ, data = imap.search(None, f'(SINCE {since} FROM "resy.com")')
        if typ != "OK":
            return {"status": "error"}
        for num in data[0].split()[-50:]:
            typ, msg_data = imap.fetch(num, "(BODY.PEEK[])")
            if typ != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            res = handle_raw(session, msg_data[0][1])
            if res.get("status") == "processed":
                count += 1
    return {"status": "ok", "processed": count}
