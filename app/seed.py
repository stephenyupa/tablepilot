"""First-run seed: restaurant database and default watchlist."""
from __future__ import annotations

import json
import pathlib

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Restaurant
from .services.prefs import get_prefs

DATA = pathlib.Path(__file__).parent / "data" / "restaurants.json"
DEFAULT_WATCHLIST = ["semma", "dhamaka", "bangkok-supper-club", "lartusi", "don-angie", "kidilum", "lilia", "lutece"]


def seed(session: Session, watchlist: bool = True) -> int:
    get_prefs(session)  # creates the default preferences row
    if session.scalar(select(func.count(Restaurant.id))):
        return 0
    rows = json.loads(DATA.read_text())
    for d in rows:
        session.add(Restaurant(**{k: v for k, v in d.items() if hasattr(Restaurant, k)}))
    session.flush()
    if watchlist:
        for i, slug in enumerate(DEFAULT_WATCHLIST, start=1):
            r = session.scalar(select(Restaurant).where(Restaurant.slug == slug))
            if r:
                r.on_watchlist, r.priority = True, i
    return len(rows)
