"""FastAPI application: JSON API + dashboard."""
from __future__ import annotations

import logging
import pathlib
import secrets
from contextlib import asynccontextmanager
from datetime import date, timedelta

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import clock, scheduler
from .agent.agent import handle_command
from .config import get_settings
from .db import get_session, init_engine, session_scope
from .models import AvailabilitySnapshot, DiningHistory, MonitorJob, Notification, Reservation, Restaurant
from .seed import seed
from .services import health, inbound, monitor, releases, reservations
from .services import restaurants as rsvc
from .services.notify import notify
from .services.prefs import get_prefs, update_prefs
from .services.search import SearchQuery, search


class RedactFilter(logging.Filter):
    """Belt and braces: scrub secret values if anything ever tries to log them."""

    def filter(self, record):
        s = get_settings()
        msg = record.getMessage()
        for key in ("smtp_password", "telegram_bot_token", "twilio_auth_token", "anthropic_api_key",
                    "google_client_secret", "google_refresh_token", "imap_password", "inbound_token",
                    "opentable_client_secret", "dashboard_token", "google_calendar_ics_url"):
            val = getattr(s, key, "")
            if val and len(val) >= 6 and val in msg:
                record.msg, record.args = msg.replace(val, "[REDACTED]"), ()
        return True


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for h in logging.getLogger().handlers:
    h.addFilter(RedactFilter())
log = logging.getLogger("tablepilot")

STATIC = pathlib.Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_engine()
    with session_scope() as s:
        n = seed(s)
        if n:
            log.info("seeded %d restaurants", n)
    scheduler.start()
    yield
    scheduler.stop()


app = FastAPI(title="TablePilot", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def auth(request: Request, call_next):
    token = get_settings().dashboard_token
    path = request.url.path
    if token and path.startswith("/api/") and path not in ("/api/inbound/email", "/api/ping"):
        supplied = request.headers.get("x-tablepilot-token") or request.cookies.get("tp_token") or ""
        if not secrets.compare_digest(supplied, token):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return await call_next(request)


def _err(exc: Exception, status: int = 400):
    code = getattr(exc, "code", "error")
    raise HTTPException(status_code=status, detail={"code": code, "message": str(exc)})


# ------------------------------------------------------------------ dashboard

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/ping")
def ping():
    return {"ok": True, "auth_required": bool(get_settings().dashboard_token)}


def _matching_availability(s: Session) -> list[dict]:
    """Recent openings inside active monitors' windows, grouped by restaurant/date.

    Built from availability snapshots (authorized checks, official Notify emails,
    or clearly flagged simulation), never from guesses.
    """
    prefs = get_prefs(s)
    jobs = list(s.scalars(select(MonitorJob).where(MonitorJob.status == "active")))
    since_live = clock.utcnow_naive() - timedelta(hours=3)
    since_official = clock.utcnow_naive() - timedelta(hours=48)
    rows = s.scalars(select(AvailabilitySnapshot).where(AvailabilitySnapshot.observed_at >= since_official,
                                                        AvailabilitySnapshot.date >= clock.today().isoformat())
                     .order_by(AvailabilitySnapshot.date, AvailabilitySnapshot.time))
    groups: dict = {}
    for a in rows:
        if a.source != "official_notification":
            if a.observed_at < since_live:
                continue
            ok = any(a.restaurant_id in j.restaurant_ids and j.start_date <= a.date <= j.end_date
                     and a.time and j.time_start <= a.time <= j.time_end and a.party_size == j.party_size for j in jobs)
            if not ok:
                continue
        key = (a.restaurant_id, a.date, a.party_size, a.source)
        g = groups.setdefault(key, {"times": set(), "a": a})
        if a.time:
            g["times"].add(a.time)
    out = []
    for (rid, d, party, source), g in groups.items():
        r = s.get(Restaurant, rid)
        times = sorted(g["times"])
        p = rsvc.provider_for(r)
        out.append({"id": f"{rid}-{d}-{party}-{source}", "restaurant": r.name, "restaurant_id": rid,
                    "neighborhood": r.neighborhood, "date": d, "times": times, "party_size": party or prefs.default_party_size,
                    "source": source, "is_simulated": g["a"].is_simulated,
                    "booking_link": g["a"].booking_url or p.booking_link(r, d, party),
                    "est_cost_pp": r.price_pp_estimate,
                    "cancellation_terms": r.cancellation_policy or ("SIMULATED terms" if g["a"].is_simulated else None),
                    "observed_at": g["a"].observed_at.isoformat() + "Z"})
    out.sort(key=lambda x: (x["date"], x["restaurant"]))
    return out[:40]


def _notif(n: Notification) -> dict:
    return {"id": n.id, "kind": n.kind, "title": n.title, "body": n.body, "is_simulated": n.is_simulated,
            "channels_sent": n.channels_sent, "channel_errors": n.channel_errors, "status": n.status, "read": n.read,
            "booking_link": (n.payload or {}).get("booking_link"), "created_at": n.created_at.isoformat() + "Z"}


@app.get("/api/state")
def state(s: Session = Depends(get_session)):
    prefs = get_prefs(s)
    wl = rsvc.watchlist(s)
    jobs = list(s.scalars(select(MonitorJob).order_by(MonitorJob.created_at.desc()).limit(50)))
    notifs = list(s.scalars(select(Notification).order_by(Notification.created_at.desc()).limit(60)))
    rels = releases.monitored_releases(s)
    return {
        "now": clock.localnow().isoformat(),
        "settings": {"simulation_mode": get_settings().simulation_mode, "timezone": get_settings().timezone},
        "preferences": prefs.model_dump(),
        "watchlist": [rsvc.serialize(r) for r in wl],
        "restaurants": [rsvc.serialize(r) for r in rsvc.all_restaurants(s)],
        "monitors": [monitor.serialize(s, j) for j in jobs],
        "reservations": [reservations.serialize(r) for r in s.scalars(
            select(Reservation).order_by(Reservation.date.desc(), Reservation.time).limit(100))],
        "releases": [{"restaurant_id": i.restaurant_id, "restaurant": s.get(Restaurant, i.restaurant_id).name,
                      "target_date": i.target_date.isoformat(), "release_at": i.release_at_local.isoformat(),
                      "label": i.label, "status": i.status, "time_known": i.time_known,
                      "booking_link": rsvc.provider_for(s.get(Restaurant, i.restaurant_id)).booking_link(
                          s.get(Restaurant, i.restaurant_id), i.target_date.isoformat(), prefs.default_party_size)}
                     for i in rels[:40]],
        "needs_verification": [{"id": r.id, "name": r.name, "release_status": r.release_status,
                                "note": r.release_note} for r in wl if r.release_status in ("conflicting", "unknown")],
        "matching": _matching_availability(s),
        "notifications": [_notif(n) for n in notifs],
        "spending": reservations.spending(s),
        "health": health.report(s),
        "scheduler": scheduler.status(),
    }


# ------------------------------------------------------------------ assistant

class Command(BaseModel):
    text: str = Field(..., max_length=2000)


@app.post("/api/agent/command")
def command(body: Command, s: Session = Depends(get_session)):
    return handle_command(s, body.text)


# ------------------------------------------------------------------ restaurants

class RestaurantIn(BaseModel):
    name: str | None = None
    resy_url: str | None = None
    booking_url: str | None = None
    platform: str = "unknown"
    city: str = "nyc"
    neighborhood: str | None = None
    cuisines: list[str] = []
    price_pp_estimate: int | None = None
    on_watchlist: bool = False
    notes: str | None = None


@app.get("/api/restaurants")
def list_restaurants(s: Session = Depends(get_session)):
    return [rsvc.serialize(r) for r in rsvc.all_restaurants(s)]


@app.post("/api/restaurants")
def create_restaurant(body: RestaurantIn, s: Session = Depends(get_session)):
    data = body.model_dump()
    if body.resy_url:
        try:
            info = rsvc.resolve_resy_url(body.resy_url)
        except ValueError as exc:
            _err(exc)
        data.update({"platform": "resy", "city": info["city"], "booking_url": info["booking_url"]})
        data["name"] = data["name"] or info["slug"].replace("-", " ").title()
        slug = info["slug"]
    else:
        if not body.name:
            _err(ValueError("name or resy_url is required"))
        slug = rsvc.slugify(body.name)
    if s.scalar(select(Restaurant).where(Restaurant.slug == slug)):
        _err(ValueError("That restaurant is already in your database."), 409)
    r = Restaurant(name=data["name"], slug=slug, city=data["city"], neighborhood=data["neighborhood"],
                   cuisines=data["cuisines"], price_pp_estimate=data["price_pp_estimate"], platform=data["platform"],
                   platform_status="verified" if body.resy_url else "unknown", booking_url=data["booking_url"],
                   booking_url_status="verified" if data["booking_url"] else "unverified",
                   notes=data["notes"], profile_status="user_added", release_sources=[], vibe_tags=[])
    s.add(r)
    s.flush()
    if body.on_watchlist:
        r.on_watchlist, r.priority = True, len(rsvc.watchlist(s))
    return rsvc.serialize(r)


@app.patch("/api/restaurants/{rid}")
def edit_restaurant(rid: int, changes: dict, s: Session = Depends(get_session)):
    r = s.get(Restaurant, rid)
    if not r:
        raise HTTPException(404)
    try:
        rsvc.apply_edit(r, changes)
    except ValueError as exc:
        _err(exc)
    if r.on_watchlist and r.priority is None:
        r.priority = len(rsvc.watchlist(s))
    if not r.on_watchlist:
        r.priority = None
    s.flush()
    return rsvc.serialize(r)


class HistoryIn(BaseModel):
    date: str
    rating: int | None = Field(None, ge=1, le=5)
    notes: str | None = None


@app.post("/api/restaurants/{rid}/history")
def add_history(rid: int, body: HistoryIn, s: Session = Depends(get_session)):
    r = s.get(Restaurant, rid)
    if not r:
        raise HTTPException(404)
    s.add(DiningHistory(restaurant_id=rid, date=body.date, rating=body.rating, notes=body.notes))
    s.flush()
    s.refresh(r)
    return rsvc.serialize(r)


@app.get("/api/restaurants/{rid}/availability-history")
def availability_history(rid: int, s: Session = Depends(get_session)):
    rows = s.scalars(select(AvailabilitySnapshot).where(AvailabilitySnapshot.restaurant_id == rid)
                     .order_by(AvailabilitySnapshot.observed_at.desc()).limit(200))
    return [{"date": a.date, "time": a.time, "party_size": a.party_size, "source": a.source,
             "is_simulated": a.is_simulated, "observed_at": a.observed_at.isoformat() + "Z"} for a in rows]


class OrderIn(BaseModel):
    ids: list[int]


@app.post("/api/watchlist/order")
def order_watchlist(body: OrderIn, s: Session = Depends(get_session)):
    rsvc.set_watchlist_order(s, body.ids)
    return [rsvc.serialize(r) for r in rsvc.watchlist(s)]


# ------------------------------------------------------------------ search

@app.post("/api/search")
def api_search(q: dict, s: Session = Depends(get_session)):
    allowed = SearchQuery.__dataclass_fields__.keys()
    return search(s, SearchQuery(**{k: v for k, v in q.items() if k in allowed}))


# ------------------------------------------------------------------ monitors

class MonitorIn(BaseModel):
    restaurant_ids: list[int]
    start_date: str
    end_date: str
    party_size: int | None = None
    time_start: str | None = None
    time_end: str | None = None
    occasion: str | None = None
    weekdays: list[int] | None = None
    check_interval_minutes: int = 30


@app.post("/api/monitors")
def create_monitor(body: MonitorIn, s: Session = Depends(get_session)):
    prefs = get_prefs(s)
    try:
        job, created = monitor.create_job(
            s, restaurant_ids=body.restaurant_ids, start_date=body.start_date, end_date=body.end_date,
            party_size=body.party_size or prefs.default_party_size, time_start=body.time_start or prefs.dinner_window_start,
            time_end=body.time_end or prefs.dinner_window_end, occasion=body.occasion, weekdays=body.weekdays,
            check_interval_minutes=body.check_interval_minutes)
    except ValueError as exc:
        _err(exc)
    return {"created": created, "job": monitor.serialize(s, job)}


class MonitorPatch(BaseModel):
    status: str


@app.patch("/api/monitors/{jid}")
def patch_monitor(jid: int, body: MonitorPatch, s: Session = Depends(get_session)):
    job = s.get(MonitorJob, jid)
    if not job:
        raise HTTPException(404)
    if body.status not in ("active", "paused", "cancelled"):
        _err(ValueError("status must be active, paused or cancelled"))
    job.status, job.status_reason = body.status, f"Set to {body.status} by you"
    return monitor.serialize(s, job)


# ------------------------------------------------------------------ reservations

class BookingIn(BaseModel):
    restaurant_id: int
    date: str
    time: str
    party_size: int | None = None
    occasion: str | None = None
    is_simulated: bool = False
    notes: str | None = None


class ConfirmIn(BaseModel):
    confirm: bool = False
    confirmation_code: str | None = None
    cancellation_deadline: str | None = None
    time: str | None = None


class ExistingIn(BaseModel):
    restaurant_id: int
    date: str
    time: str
    party_size: int = 2
    occasion: str | None = None
    confirmation_code: str | None = None
    cancellation_deadline: str | None = None
    notes: str | None = None


def _res_call(fn, *a, **k):
    try:
        return fn(*a, **k)
    except reservations.ConfirmationRequired as exc:
        _err(exc, 428)
    except (reservations.DuplicateReservation, reservations.ConflictingReservation) as exc:
        _err(exc, 409)
    except reservations.ReservationError as exc:
        _err(exc)


@app.post("/api/reservations/request")
def request_booking(body: BookingIn, s: Session = Depends(get_session)):
    res = _res_call(reservations.request_booking, s, restaurant_id=body.restaurant_id, day=body.date, hhmm=body.time,
                    party_size=body.party_size, occasion=body.occasion, is_simulated=body.is_simulated,
                    source="simulated" if body.is_simulated else "dashboard", notes=body.notes)
    return reservations.serialize(res)


@app.post("/api/reservations/{rid}/approve")
def approve(rid: int, body: ConfirmIn, s: Session = Depends(get_session)):
    out = _res_call(reservations.approve, s, rid, confirm=body.confirm)
    return {**out, "reservation": reservations.serialize(s.get(Reservation, rid))}


@app.post("/api/reservations/{rid}/mark-booked")
def mark_booked(rid: int, body: ConfirmIn, s: Session = Depends(get_session)):
    res = _res_call(reservations.mark_booked, s, rid, confirm=body.confirm, confirmation_code=body.confirmation_code,
                    cancellation_deadline=body.cancellation_deadline, hhmm=body.time)
    return reservations.serialize(res)


@app.post("/api/reservations/{rid}/decline")
def decline(rid: int, s: Session = Depends(get_session)):
    return reservations.serialize(_res_call(reservations.decline, s, rid))


@app.post("/api/reservations/{rid}/cancel")
def cancel(rid: int, body: ConfirmIn, s: Session = Depends(get_session)):
    out = _res_call(reservations.cancel, s, rid, confirm=body.confirm)
    return {**out, "reservation": reservations.serialize(s.get(Reservation, rid))}


@app.post("/api/reservations/existing")
def add_existing(body: ExistingIn, s: Session = Depends(get_session)):
    res = _res_call(reservations.add_existing, s, restaurant_id=body.restaurant_id, day=body.date, hhmm=body.time,
                    party_size=body.party_size, occasion=body.occasion, confirmation_code=body.confirmation_code,
                    cancellation_deadline=body.cancellation_deadline, notes=body.notes)
    return reservations.serialize(res)


# ------------------------------------------------------------------ preferences

@app.get("/api/preferences")
def get_preferences(s: Session = Depends(get_session)):
    return get_prefs(s).model_dump()


@app.put("/api/preferences")
def put_preferences(changes: dict, s: Session = Depends(get_session)):
    try:
        return update_prefs(s, changes).model_dump()
    except ValidationError as exc:
        raise HTTPException(422, detail={"code": "invalid", "message": str(exc.errors()[0].get("msg"))})


# ------------------------------------------------------------------ notifications

@app.get("/api/notifications")
def list_notifications(s: Session = Depends(get_session)):
    return [_notif(n) for n in s.scalars(select(Notification).order_by(Notification.created_at.desc()).limit(200))]


@app.post("/api/notifications/{nid}/read")
def read_notification(nid: int, s: Session = Depends(get_session)):
    n = s.get(Notification, nid)
    if n:
        n.read = True
    return {"ok": True}


@app.post("/api/notifications/test")
def test_notification(s: Session = Depends(get_session)):
    n = notify(s, kind="system", dedup_key=f"test:{clock.utcnow_naive().isoformat()}", title="TablePilot test alert",
               body="If you can read this, notifications work.")
    return _notif(n)


# ------------------------------------------------------------------ inbound official notifications

@app.post("/api/inbound/email")
async def inbound_email(request: Request):
    token = get_settings().inbound_token
    if not token:
        raise HTTPException(404, "inbound webhook disabled (set INBOUND_TOKEN)")
    supplied = request.headers.get("x-inbound-token") or request.query_params.get("token") or ""
    if not secrets.compare_digest(supplied, token):
        raise HTTPException(401, "bad token")
    ctype = request.headers.get("content-type", "")
    with session_scope() as s:
        if "json" in ctype:
            d = await request.json()
            return inbound.handle(s, message_id=str(d.get("message_id") or d.get("id") or hash(str(d))),
                                  from_addr=d.get("from", ""), subject=d.get("subject", ""), text=d.get("text", ""),
                                  html=d.get("html"))
        return inbound.handle_raw(s, await request.body())


# ------------------------------------------------------------------ ops

@app.post("/api/scheduler/run")
def run_now():
    return scheduler.run_tick()


@app.get("/api/health")
def api_health(s: Session = Depends(get_session)):
    return {"integrations": health.report(s), "scheduler": scheduler.status(),
            "settings": get_settings().public_view()}


@app.get("/api/calendar")
def calendar_view(month: str | None = None, s: Session = Depends(get_session)):
    """Month grid data: reservations + release reminders for watchlisted restaurants."""
    first = date.fromisoformat((month or clock.today().strftime("%Y-%m")) + "-01")
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    res = s.scalars(select(Reservation).where(Reservation.date >= first.isoformat(), Reservation.date < nxt.isoformat(),
                                              Reservation.status.in_(("confirmed", "completed", "pending_approval",
                                                                      "awaiting_manual_booking"))))
    rels = [r for r in releases.monitored_releases(s, days_ahead=75)
            if first <= r.release_at_local.date() < nxt]
    return {"month": first.strftime("%Y-%m"),
            "reservations": [reservations.serialize(r) for r in res],
            "releases": [{"date": r.release_at_local.date().isoformat(), "time": r.release_at_local.strftime("%H:%M"),
                          "time_known": r.time_known, "restaurant": s.get(Restaurant, r.restaurant_id).name,
                          "target_date": r.target_date.isoformat()} for r in rels]}
