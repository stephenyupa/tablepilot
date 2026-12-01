"""LLM tool-calling path, with the Anthropic client mocked (no network)."""
from types import SimpleNamespace as NS

import anthropic
from sqlalchemy import select

from app.agent import agent
from app.config import reset_settings
from app.models import MonitorJob


class FakeMessages:
    def __init__(self, script):
        self.script, self.calls = script, []

    def create(self, **kw):
        self.calls.append(kw)
        return self.script.pop(0)


def fake_client(script):
    msgs = FakeMessages(script)
    return lambda **kw: NS(messages=msgs), msgs


def test_llm_tool_loop(session, env, monkeypatch):
    env.setenv("ANTHROPIC_API_KEY", "sk-test")
    reset_settings()
    script = [
        NS(content=[NS(type="tool_use", id="t1", name="create_monitor",
                       input={"restaurant_names": ["Semma"], "start_date": "2026-12-15", "end_date": "2026-12-22"})]),
        NS(content=[NS(type="text", text="Monitoring Semma Dec 15–22.")]),
    ]
    factory, msgs = fake_client(script)
    monkeypatch.setattr(anthropic, "Anthropic", factory)
    out = agent.handle_command(session, "keep an eye on semma the week before christmas")
    assert out["engine"] == "llm" and out["message"] == "Monitoring Semma Dec 15–22."
    assert out["results"][0]["type"] == "monitor"
    assert session.scalar(select(MonitorJob)).start_date == "2026-12-15"
    assert "2026-12-01" in msgs.calls[0]["system"]
    assert {t["name"] for t in msgs.calls[0]["tools"]} >= {"search_restaurants", "create_monitor", "request_booking"}


def test_llm_tool_error_is_returned_to_model(session, env, monkeypatch):
    env.setenv("ANTHROPIC_API_KEY", "sk-test")
    reset_settings()
    script = [
        NS(content=[NS(type="tool_use", id="t1", name="check_restaurant", input={"restaurant_name": "Nonexistent Place"})]),
        NS(content=[NS(type="text", text="I couldn't find that restaurant.")]),
    ]
    factory, msgs = fake_client(script)
    monkeypatch.setattr(anthropic, "Anthropic", factory)
    out = agent.handle_command(session, "check nonexistent place")
    # messages: [user, assistant(tool_use), user(tool_result), ...]; the list is shared, so index from the start
    tool_result = msgs.calls[1]["messages"][2]["content"][0]
    assert tool_result["is_error"] is True
    assert out["message"] == "I couldn't find that restaurant."


def test_llm_failure_falls_back_to_rules(session, env, monkeypatch):
    env.setenv("ANTHROPIC_API_KEY", "sk-test")
    reset_settings()
    def boom(**kw):
        raise anthropic.APIConnectionError(request=None)
    monkeypatch.setattr(anthropic, "Anthropic", boom)
    out = agent.handle_command(session, "Show my upcoming reservations")
    assert out["engine"] == "rules" and out["intent"] == "list_reservations"
