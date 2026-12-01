from datetime import date

import pytest

from app.agent import parser
from app.services.prefs import Preferences

TODAY = date(2026, 12, 1)  # Tuesday


class R:
    def __init__(self, id, name):
        self.id, self.name = id, name


SEMMA, LILIA, KIDILUM = R(1, "Semma"), R(2, "Lilia"), R(3, "Kidilum")


def find(text):
    t = text.lower()
    for r in (SEMMA, LILIA, KIDILUM):
        if r.name.lower() in t:
            return r
    return None


def find_all(text):
    t = text.lower()
    hits = [(t.find(r.name.lower()), r) for r in (SEMMA, LILIA, KIDILUM) if r.name.lower() in t]
    return [r for _, r in sorted(hits, key=lambda h: h[0])]


def p(text):
    return parser.parse(text, TODAY, Preferences(), find, find_all)


def test_table_at_semma_next_friday():
    out = p("Find me a table for two at Semma next Friday.")
    assert out.intent == "check_restaurant"
    assert out.args["restaurant_id"] == 1
    assert out.args["party_size"] == 2
    assert out.args["date"] == "2026-12-11"  # the Friday of next week
    assert any("next week" in i for i in out.interpretation)


def test_this_friday():
    assert p("table at Semma this Friday").args["date"] == "2026-12-04"


def test_monitor_range():
    out = p("Monitor Semma from December 15 through December 22.")
    assert out.intent == "create_monitor"
    assert out.args == {"restaurant_ids": [1], "start_date": "2026-12-15", "end_date": "2026-12-22"}


def test_monitor_short_range_and_two_restaurants():
    out = p("Watch Lilia and Kidilum Dec 18-20 for 4")
    assert out.intent == "create_monitor"
    assert out.args["restaurant_ids"] == [2, 3]
    assert (out.args["start_date"], out.args["end_date"]) == ("2026-12-18", "2026-12-20")
    assert out.args["party_size"] == 4


def test_romantic_thai_brooklyn():
    out = p("Find a romantic Thai restaurant in Brooklyn under $75 per person.")
    assert out.intent == "search"
    assert out.args["cuisines"] == ["Thai"]
    assert out.args["borough"] == "brooklyn"
    assert out.args["max_price_pp"] == 75
    assert out.args["occasion"] == "date night"


def test_top_five():
    out = p("Notify me if a table opens at any of my top five restaurants.")
    assert out.intent == "create_monitor"
    assert out.args["top_n"] == 5


def test_near_girlfriend_not_expensive():
    out = p("Find an Indian restaurant near my girlfriend that isn't excessively expensive.")
    assert out.intent == "search"
    assert out.args["near_place"] == "girlfriend"
    assert out.args["cuisines"] == ["Indian"]
    assert out.args["max_price_pp"] == 75


def test_show_reservations():
    assert p("Show my upcoming reservations.").intent == "list_reservations"


def test_best_date_night_weekend():
    out = p("Find the best available date-night reservation this weekend.")
    assert out.intent == "search"
    assert out.args["occasion"] == "date night"
    assert (out.args["date"], out.args["end_date"]) == ("2026-12-04", "2026-12-06")
    assert out.args["best"] is True


@pytest.mark.parametrize("text,expected", [
    ("tonight", ("2026-12-01", "2026-12-01")),
    ("tomorrow", ("2026-12-02", "2026-12-02")),
    ("12/24", ("2026-12-24", "2026-12-24")),
    ("Jan 3", ("2027-01-03", "2027-01-03")),  # past month rolls to next year
    ("next week", ("2026-12-07", "2026-12-13")),
])
def test_dates(text, expected):
    s, e, _ = parser.parse_dates(text, TODAY)
    assert (s.isoformat(), e.isoformat()) == expected


@pytest.mark.parametrize("text,expected", [
    ("at 7", ("18:30", "19:30")),
    ("around 8:30pm", ("20:00", "21:00")),
    ("between 6:30 and 9", ("18:30", "21:00")),
    ("after 8pm", ("20:00", "22:30")),
])
def test_times(text, expected):
    assert parser.parse_times(text) == expected


def test_party_not_confused_with_time():
    assert parser.parse_party("for 7pm") is None
    assert parser.parse_party("party of 6") == 6
    assert parser.parse_party("3 people") == 3


def test_pref_updates():
    prefs = Preferences()
    assert parser.parse_pref_update("set my default party size to 4", prefs) == {"default_party_size": 4}
    ch = parser.parse_pref_update("change my budget to $50-90", prefs)
    assert ch == {"budget_standard_min": 50, "budget_standard_max": 90}
    ch = parser.parse_pref_update("add Korean to my cuisines", prefs)
    assert "Korean" in ch["cuisines"]
    ch = parser.parse_pref_update("My girlfriend lives in the West Village", prefs)
    assert ch["saved_places"]["girlfriend"]["neighborhood"] == "west village"
