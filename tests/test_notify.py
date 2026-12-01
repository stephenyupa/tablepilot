import logging

from sqlalchemy import func, select

from app.config import get_settings, reset_settings
from app.models import Notification
from app.services import notify as nt
from app.services.prefs import update_prefs


def test_dedup(session):
    a = nt.notify(session, kind="system", title="t", body="b", dedup_key="k1")
    b = nt.notify(session, kind="system", title="t", body="b", dedup_key="k1")
    assert a is not None and b is None
    assert session.scalar(select(func.count(Notification.id))) == 1


def test_unconfigured_channel_is_logged_not_raised(session):
    n = nt.notify(session, kind="system", title="t", body="b", dedup_key="k2")
    assert n.status == "logged" and n.channel_errors == {"email": "not configured"}


def test_channel_failure_does_not_break(session, monkeypatch):
    class Boom(nt.Channel):
        name = "email"
        def configured(self): return True
        def send(self, *a): raise ConnectionError("down")
    monkeypatch.setitem(nt.CHANNELS, "email", Boom())
    n = nt.notify(session, kind="system", title="t", body="b", dedup_key="k3")
    assert n.status == "logged" and "ConnectionError" in n.channel_errors["email"]


def test_multi_channel_send(session, monkeypatch):
    sent = []
    class Ok(nt.Channel):
        def __init__(self, name): self.name = name
        def configured(self): return True
        def send(self, title, body, link): sent.append((self.name, title, link))
    monkeypatch.setitem(nt.CHANNELS, "email", Ok("email"))
    monkeypatch.setitem(nt.CHANNELS, "telegram", Ok("telegram"))
    update_prefs(session, {"notification_channels": ["email", "telegram"]})
    n = nt.notify(session, kind="availability", title="Table", body="b", dedup_key="k4", link="https://x")
    assert n.status == "sent" and sorted(n.channels_sent) == ["email", "telegram"]
    assert sent[0][2] == "https://x"


def test_simulated_alerts_stay_in_dashboard(session, monkeypatch):
    called = []
    class Ok(nt.Channel):
        name = "email"
        def configured(self): return True
        def send(self, *a): called.append(a)
    monkeypatch.setitem(nt.CHANNELS, "email", Ok())
    n = nt.notify(session, kind="availability", title="Open", body="b", dedup_key="k5", is_simulated=True)
    assert n.title.startswith("[SIMULATED]") and n.status == "logged" and not called


def test_secrets_never_exposed(env):
    env.setenv("SMTP_PASSWORD", "hunter2-secret")
    env.setenv("ANTHROPIC_API_KEY", "sk-ant-xyz-secret")
    reset_settings()
    view = get_settings().public_view()
    assert view["smtp_password"] == "set" and view["anthropic_api_key"] == "set"
    assert "hunter2-secret" not in str(view)


def test_log_redaction(env, caplog):
    env.setenv("SMTP_PASSWORD", "hunter2-secret")
    reset_settings()
    from app.main import RedactFilter
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "login failed with %s", ("hunter2-secret",), None)
    RedactFilter().filter(rec)
    assert "hunter2-secret" not in rec.getMessage() and "[REDACTED]" in rec.getMessage()
