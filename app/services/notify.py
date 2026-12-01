"""Notifications: deduplicated, multi-channel, never logging secrets.

Dedup works in two layers: a lookup before insert, and a UNIQUE constraint on
dedup_key so a race between two workers still produces a single alert.
"""
from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import Notification
from .prefs import get_prefs

log = logging.getLogger("tablepilot.notify")


class Channel:
    name = "base"

    def configured(self) -> bool:
        return False

    def send(self, title: str, body: str, link: str | None) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class EmailChannel(Channel):
    name = "email"

    def configured(self):
        return get_settings().email_configured

    def send(self, title, body, link):
        s = get_settings()
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = s.smtp_from
        msg["To"] = s.notify_email_to
        msg.set_content(body + (f"\n\nBook: {link}" if link else ""))
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as smtp:
            smtp.starttls()
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)


class TelegramChannel(Channel):
    name = "telegram"

    def configured(self):
        return get_settings().telegram_configured

    def send(self, title, body, link):
        s = get_settings()
        text = f"*{title}*\n{body}" + (f"\n{link}" if link else "")
        resp = httpx.post(f"https://api.telegram.org/bot{s.telegram_bot_token}/sendMessage",
                          json={"chat_id": s.telegram_chat_id, "text": text, "parse_mode": "Markdown",
                                "disable_web_page_preview": True}, timeout=15)
        if resp.status_code >= 400:
            raise RuntimeError(f"telegram HTTP {resp.status_code}")


class SmsChannel(Channel):
    name = "sms"

    def configured(self):
        return get_settings().sms_configured

    def send(self, title, body, link):
        s = get_settings()
        text = f"{title}" + (f" {link}" if link else "")
        resp = httpx.post(f"https://api.twilio.com/2010-04-01/Accounts/{s.twilio_account_sid}/Messages.json",
                          data={"From": s.twilio_from, "To": s.sms_to, "Body": text[:1500]},
                          auth=(s.twilio_account_sid, s.twilio_auth_token), timeout=15)
        if resp.status_code >= 400:
            raise RuntimeError(f"twilio HTTP {resp.status_code}")


class PushChannel(Channel):
    """ntfy (https://ntfy.sh): free push to the ntfy phone app, no account needed."""

    name = "push"

    def configured(self):
        return get_settings().push_configured

    def send(self, title, body, link):
        headers = {"Title": title.encode("utf-8").decode("latin-1", "ignore"), "Priority": "high"}
        if link:
            headers["Click"] = link
        resp = httpx.post(get_settings().ntfy_topic_url, content=body.encode("utf-8"), headers=headers, timeout=15)
        if resp.status_code >= 400:
            raise RuntimeError(f"ntfy HTTP {resp.status_code}")


CHANNELS: dict[str, Channel] = {c.name: c for c in (EmailChannel(), TelegramChannel(), SmsChannel(), PushChannel())}


def channel_status() -> dict[str, str]:
    return {name: ("configured" if ch.configured() else "not_configured") for name, ch in CHANNELS.items()}


def already_sent(session: Session, dedup_key: str) -> bool:
    return session.scalar(select(Notification.id).where(Notification.dedup_key == dedup_key)) is not None


def notify(session: Session, *, kind: str, title: str, body: str, dedup_key: str, payload: dict | None = None,
           restaurant_id: int | None = None, is_simulated: bool = False, link: str | None = None) -> Notification | None:
    """Record and dispatch a notification. Returns None if it is a duplicate."""
    if already_sent(session, dedup_key):
        return None
    if is_simulated and not title.startswith("[SIMULATED]"):
        title = "[SIMULATED] " + title
    n = Notification(kind=kind, title=title, body=body, dedup_key=dedup_key, payload=payload or {},
                     restaurant_id=restaurant_id, is_simulated=is_simulated, status="pending")
    try:
        with session.begin_nested():
            session.add(n)
            session.flush()
    except IntegrityError:
        return None

    prefs = get_prefs(session)
    if is_simulated and not prefs.send_simulated_alerts:
        n.status = "logged"
        n.channel_errors = {"_": "simulated alerts are shown in the dashboard only"}
        return n

    sent, errors = [], {}
    for name in prefs.notification_channels:
        ch = CHANNELS.get(name)
        if not ch or not ch.configured():
            errors[name] = "not configured"
            continue
        try:
            ch.send(title, body, link)
            sent.append(name)
        except Exception as exc:  # network errors must not break monitoring
            errors[name] = type(exc).__name__ + ": " + str(exc)[:200]
            log.warning("notification channel %s failed: %s", name, type(exc).__name__)
    n.channels_sent = sent
    n.channel_errors = errors
    n.status = "sent" if sent else "logged"
    return n


def retry_failed(session: Session, limit: int = 20) -> int:
    """Retry delivery for recent notifications whose channels all failed (not for not-configured)."""
    rows = session.scalars(select(Notification).where(Notification.status == "logged")
                           .order_by(Notification.created_at.desc()).limit(limit))
    prefs = get_prefs(session)
    count = 0
    for n in rows:
        if n.is_simulated:
            continue
        errs = dict(n.channel_errors or {})
        retryable = [c for c, e in errs.items() if c in CHANNELS and e != "not configured" and CHANNELS[c].configured()
                     and c in prefs.notification_channels]
        for c in retryable:
            try:
                CHANNELS[c].send(n.title, n.body, (n.payload or {}).get("booking_link"))
                n.channels_sent = list(n.channels_sent or []) + [c]
                errs.pop(c, None)
                n.status = "sent"
                count += 1
            except Exception as exc:
                errs[c] = type(exc).__name__
        n.channel_errors = errs
    return count
