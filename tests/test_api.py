"""Integration tests through the HTTP API (FastAPI TestClient, real SQLite)."""
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(env):
    from app.main import app
    with TestClient(app) as c:
        yield c


def ids(client):
    return {r["slug"]: r["id"] for r in client.get("/api/restaurants").json()}


def test_dashboard_and_state(client):
    assert "TablePilot" in client.get("/").text
    st = client.get("/api/state").json()
    assert len(st["restaurants"]) >= 30
    assert [r["name"] for r in st["watchlist"]][0] == "Semma"
    assert any(r["name"] == "Semma" for r in st["needs_verification"])  # conflicting sources flagged
    assert st["releases"] == []  # nothing monitored yet (Lilia: 28 days ahead at 10 AM)
    client.post("/api/agent/command", json={"text": "Monitor Lilia from December 30 through January 1"})
    rels = client.get("/api/state").json()["releases"]
    assert [r["target_date"] for r in rels] == ["2026-12-30", "2026-12-31", "2027-01-01"]
    assert all(r["status"] in ("reported", "verified") and r["restaurant"] == "Lilia" for r in rels)
    resy = next(h for h in st["health"] if h["name"] == "resy")
    assert resy["status"] == "unsupported" and resy["automated_availability"] is False


def test_all_example_commands(client):
    examples = {
        "Find me a table for two at Semma next Friday.": "check_restaurant",
        "Monitor Semma from December 15 through December 22.": "create_monitor",
        "Find a romantic Thai restaurant in Brooklyn under $75 per person.": "search",
        "Notify me if a table opens at any of my top five restaurants.": "create_monitor",
        "Find an Indian restaurant near my girlfriend that isn't excessively expensive.": "search",
        "Show my upcoming reservations.": "list_reservations",
        "Find the best available date-night reservation this weekend.": "search",
    }
    for text, intent in examples.items():
        out = client.post("/api/agent/command", json={"text": text}).json()
        assert out["intent"] == intent, text
        assert out["message"]
    # Thai in Brooklyn under $75: every result fits
    out = client.post("/api/agent/command", json={"text": "Find a romantic Thai restaurant in Brooklyn under $75 per person."}).json()
    for r in out["results"][0]["results"]:
        assert "Thai" in r["cuisines"] and r["borough"] == "brooklyn" and r["price_pp_estimate"] <= 75
    # No availability is ever claimed for Resy without an authorized source
    out = client.post("/api/agent/command", json={"text": "Find me a table for two at Semma next Friday."}).json()
    assert out["results"][0]["checks"][0]["availability"]["status"] == "not_checkable"


def test_near_saved_place(client):
    client.post("/api/agent/command", json={"text": "My girlfriend lives in the West Village"})
    out = client.post("/api/agent/command", json={"text": "Find an Indian restaurant near my girlfriend that isn't excessively expensive."}).json()
    res = out["results"][0]
    assert res["anchor"].startswith("Girlfriend")
    assert all(r["price_pp_estimate"] <= 75 and r["distance_km"] is not None for r in res["results"])


def test_full_booking_flow(client):
    i = ids(client)
    mon = client.post("/api/monitors", json={"restaurant_ids": [i["semma"]], "start_date": "2026-12-15",
                                             "end_date": "2026-12-22"}).json()
    req = client.post("/api/reservations/request", json={"restaurant_id": i["semma"], "date": "2026-12-18", "time": "19:30"}).json()
    assert req["status"] == "pending_approval"
    assert client.post(f"/api/reservations/{req['id']}/approve", json={}).status_code == 428
    out = client.post(f"/api/reservations/{req['id']}/approve", json={"confirm": True}).json()
    assert out["status"] == "awaiting_manual_booking"
    dup = client.post("/api/reservations/request", json={"restaurant_id": i["semma"], "date": "2026-12-18", "time": "20:00"})
    assert dup.status_code == 409
    done = client.post(f"/api/reservations/{req['id']}/mark-booked", json={"confirm": True, "confirmation_code": "R123"}).json()
    assert done["status"] == "confirmed"
    jobs = client.get("/api/state").json()["monitors"]
    assert next(j for j in jobs if j["id"] == mon["job"]["id"])["status"] == "fulfilled"
    assert client.post(f"/api/reservations/{req['id']}/cancel", json={}).status_code == 428


def test_preferences_validation(client):
    assert client.put("/api/preferences", json={"dinner_window_start": "25:00"}).status_code == 422
    assert client.put("/api/preferences", json={"notification_channels": ["pigeon"]}).status_code == 422
    assert client.put("/api/preferences", json={"default_party_size": 4}).json()["default_party_size"] == 4


def test_add_restaurant_from_resy_url(client):
    r = client.post("/api/restaurants", json={"resy_url": "https://resy.com/cities/new-york-ny/venues/le-gratin", "on_watchlist": True}).json()
    assert r["platform"] == "resy" and r["booking_url"].endswith("/venues/le-gratin") and r["on_watchlist"]
    assert client.post("/api/restaurants", json={"resy_url": "https://resy.com/cities/new-york-ny/venues/le-gratin"}).status_code == 409


def test_verify_release_schedule(client):
    i = ids(client)
    r = client.patch(f"/api/restaurants/{i['semma']}", json={"release_days_ahead": 15, "release_time": "7:00",
                                                              "release_status": "verified"}).json()
    assert r["release"]["status"] == "verified" and r["release"]["time"] == "07:00"
    assert r["release"]["sources"][-1]["title"] == "Confirmed by you"
    assert client.patch(f"/api/restaurants/{i['semma']}", json={"id": 5}).status_code == 400


def test_dashboard_token(env):
    env.setenv("DASHBOARD_TOKEN", "letmein123")
    from app.config import reset_settings
    reset_settings()
    from app.main import app
    with TestClient(app) as c:
        assert c.get("/api/state").status_code == 401
        assert c.get("/api/state", headers={"X-TablePilot-Token": "letmein123"}).status_code == 200
        assert c.get("/api/ping").status_code == 200


def test_inbound_webhook(env):
    env.setenv("INBOUND_TOKEN", "tok123456")
    from app.config import reset_settings
    reset_settings()
    from app.main import app
    with TestClient(app) as c:
        body = {"message_id": "w1", "from": "notify@resy.com", "subject": "Notify: Lilia",
                "text": "Lilia has a table Sat, Dec 19 at 8:00 PM for 2"}
        assert c.post("/api/inbound/email", json=body).status_code == 401
        out = c.post("/api/inbound/email", json=body, headers={"X-Inbound-Token": "tok123456"}).json()
        assert out["kind"] == "notify" and out["parsed"]["restaurant_name"] == "Lilia"
        st = c.get("/api/state").json()
        assert st["matching"][0]["source"] == "official_notification" and st["matching"][0]["times"] == ["20:00"]


def test_simulation_end_to_end(env):
    env.setenv("SIMULATION_MODE", "true")
    from app.config import reset_settings
    from app.providers import reset_registry
    reset_settings(); reset_registry()
    from app.main import app
    with TestClient(app) as c:
        c.post("/api/agent/command", json={"text": "Monitor Dhamaka from December 15 through December 17"})
        out = c.post("/api/scheduler/run").json()
        assert out["alerts"] == 1
        st = c.get("/api/state").json()
        assert st["settings"]["simulation_mode"] is True
        assert st["matching"] and all(m["is_simulated"] for m in st["matching"])
        assert st["notifications"][0]["title"].startswith("[SIMULATED]")
