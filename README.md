# TablePilot

A personal restaurant reservation concierge for New York and Washington, DC. It keeps a prioritized watchlist, tracks reservation release schedules, runs persistent monitoring jobs, sends alerts with direct booking links, checks your calendar for conflicts, tracks confirmed reservations and cancellation deadlines, and understands plain-English requests.

It is built to stay within the reservation platforms' rules. That decision shapes everything below, so it comes first.

---

## 1. Platform assessment (December 2026)

| Platform | Authorized automated access for a personal app? | What TablePilot does |
|---|---|---|
| **Resy** | **No.** Resy told *Restaurant Business* it "does not currently permit unapproved third-party bots or agents to independently access or interact with the Resy platform," and it has deactivated accounts that used them. There is no public or partner API for consumer apps. The undocumented `api.resy.com` endpoints are publicly reachable but **not authorized**, so they are not used. | Deep links pre-filled with date and party size; reminders timed to published release schedules; one-tap links to set **Resy Notify** (Resy's own waitlist); and ingestion of Notify and confirmation **emails**, which become TablePilot alerts and tracked reservations. |
| **OpenTable** | Only through the **Partner API**, which requires an approved, signed partner agreement. | Deep links (`covers`, `dateTime`). An adapter exists but refuses to run unless `OPENTABLE_PARTNER_APPROVED=true` and credentials are set; the availability mapping must then be written against the partner docs you receive. |
| **Tock** | No consumer API. Its partner API is restaurant-side (data exports, webhooks) and cannot create reservations. | Links only. Use Tock's own notify list. |
| **SevenRooms** | Terms limit bots and automation. | Links only. |
| **Direct (phone/email/site)** | n/a | Links only. |

Sources: [Restaurant Business on Resy and AI agents](https://www.restaurantbusinessonline.com/technology/ai-agents-can-help-diners-book-table-it-can-also-get-them-banned) · [Resy Notify help](https://helpdesk.resy.com/what-is-notify-and-how-does-it-work-BJrJzPQLu) · [OpenTable partner docs](https://dev.opentable.com) · [Tock API profile](https://providers.apievangelist.com/providers/tock-reservations/)

**Consequences, stated plainly**

- TablePilot **cannot** see live Resy availability by itself. For Resy restaurants, the live signal is Resy Notify; TablePilot makes that signal show up in one place, adds the context (cost, cancellation terms, calendar conflicts, link), and stops monitoring once you book.
- TablePilot **never** books automatically on Resy, Tock, OpenTable or anywhere else, never bypasses CAPTCHAs, waiting rooms, sign-ins or rate limits, and never holds two tables for one evening.
- The only provider that performs automated checks and bookings today is the **simulation provider**, which is off by default and labels everything it produces `SIMULATED`.

---

## 2. Quick start (local)

Requirements: Python 3.11+.

```bash
cd tablepilot
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env          # fill in what you want; everything is optional
uvicorn app.main:app --reload --port 8000
```

Open http://localhost:8000. On first run the database is created at `data/tablepilot.db` and seeded with 31 NYC and DC restaurants and a default watchlist.

To see the full flow with fake data, start once with simulation on:

```bash
SIMULATION_MODE=true DATABASE_URL=sqlite:///./data/demo.db uvicorn app.main:app --port 8000
```

Every simulated slot, alert and booking is labeled `SIMULATED`, simulated alerts are not sent to your phone or inbox, and simulated bookings never count toward spending.

---

## 3. Turning on the useful parts

### Alerts
| Channel | Variables | Notes |
|---|---|---|
| Email | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `NOTIFY_EMAIL_TO` | Gmail: `smtp.gmail.com`, port 587, an App Password. |
| Push (free) | `NTFY_TOPIC_URL` | Install the ntfy app, subscribe to a long random topic. |
| Telegram | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Create a bot with @BotFather. |
| SMS (paid) | `TWILIO_*`, `SMS_TO` | Optional. |

Choose channels in Settings. **Settings → Send test alert** confirms delivery. Failed deliveries are retried every 10 minutes.

### Resy Notify → TablePilot (the main live signal for Resy)
1. For each date you care about, tap **Set Resy Notify** on a monitor card (it opens the Resy page for that date) and set a Notify there.
2. Let TablePilot see Resy's emails, either way:
   - **IMAP (simplest):** set `IMAP_HOST=imap.gmail.com`, `IMAP_USER`, `IMAP_PASSWORD` (App Password). TablePilot polls every 2 minutes, reads only mail from `resy.com`, and never marks anything as read.
   - **Webhook:** set `INBOUND_TOKEN`, then forward emails (via Cloudflare Email Routing, Mailgun, Zapier, etc.) to `POST /api/inbound/email` with header `X-Inbound-Token`. It accepts raw RFC 822 or JSON `{message_id, from, subject, text, html}`.
3. Notify emails become alerts and appear under **Matching availability**. Confirmation emails become tracked reservations, which stops matching monitors.

The email parser is heuristic and was tested on synthetic samples, not real Resy emails. Anything it cannot read is shown as "see email", never guessed. Expect to tune `app/services/inbound.py` once real emails arrive.

### Calendar
- **Read-only, no OAuth:** set `GOOGLE_CALENDAR_ICS_URL` to your calendar's *Secret address in iCal format*.
- **Read and write:** set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REFRESH_TOKEN` (scope `https://www.googleapis.com/auth/calendar`; the [OAuth Playground](https://developers.google.com/oauthplayground) can mint a refresh token for your own client), and `CALENDAR_WRITE_ENABLED=true` to add confirmed dinners as events.

TablePilot's own reservations always count as busy time. All-day and "free" events are ignored.

### Natural language
Without `ANTHROPIC_API_KEY`, a rule parser handles requests (all seven examples from the brief work). With a key, an LLM interprets requests through structured tool calling over the same tools, and the rule parser is the automatic fallback if the API fails. The model is set by `ANTHROPIC_MODEL`.

---

## 4. Using it

Type in the bar at the top, for example:

| You type | What happens |
|---|---|
| Find me a table for two at Semma next Friday | Restaurant card for that date: booking link, release timing and its sources, Notify link, "Monitor this date", and comparable restaurants. "Next Friday" is read as the Friday of next week and the interpretation is shown so you can correct it. |
| Monitor Semma from December 15 through December 22 | Persistent job with release reminders, Notify links, and authorized checks where they exist. |
| Find a romantic Thai restaurant in Brooklyn under $75 per person | Ranked search; results over budget are excluded. |
| Notify me if a table opens at any of my top five restaurants | Job over watchlist positions 1–5. |
| Find an Indian restaurant near my girlfriend that isn't excessively expensive | Uses a saved place. Add it once: "My girlfriend lives in the West Village", or in Settings → Saved places. |
| Show my upcoming reservations | List of pending and confirmed reservations. |
| Find the best available date-night reservation this weekend | Ranked picks with per-day links and release status for Fri–Sun. |

Also: "set my default party size to 4", "change my budget to $50-90", "add Korean to my cuisines", "add Lilia to my watchlist".

### Booking (human in the loop)
1. Tap a time (or ask the agent) to create a **pending request**. Nothing is booked.
2. **Review and approve** shows restaurant, date, time, party, estimated cost, deposit, cancellation terms, calendar conflicts and budget warnings, and needs a checkbox.
3. With no authorized booking integration (every real platform today), approval opens the booking page for you to finish. Then tap **I booked it** and add the confirmation number and free-cancellation deadline.
4. Confirmed reservations stop matching monitors, get a cancellation-deadline reminder, and (optionally) a calendar event. Cancelling in TablePilot reminds you to cancel on the platform too.

---

## 5. How it works

```
app/
  main.py            FastAPI app, JSON API, dashboard, auth, log redaction
  scheduler.py       APScheduler: monitor tick (60 s), IMAP poll, alert retry
  models.py          SQLAlchemy schema (SQLite by default, PostgreSQL ready)
  agent/             parser.py (rules), tools.py (the only actions), agent.py (LLM tool loop + fallback)
  providers/         base.py (interface, rate limiter), resy.py, others.py (OpenTable, Tock, SevenRooms, direct), mock.py
  services/          monitor, releases, search, reservations, notify, calendar, inbound, health, prefs, restaurants
  data/              restaurants.json (seed) + build_seed.py (with sources), neighborhoods.py (approximate centers)
  static/index.html  React dashboard (vendored React 18.3.1 + htm; no build step)
```

**Why no Node build:** the dashboard is React rendered with `htm` from vendored files, served by FastAPI. One process, one container, nothing to compile.

**Persistence.** Monitoring jobs, alerts, deduplication markers and reservations are database rows, so restarts lose nothing. APScheduler only drives the recurring passes. Run a single worker so the scheduler runs exactly once.

**Monitoring pass (every minute).** For each active job: expire it if the dates have passed; stop it if a matching reservation is confirmed; send release reminders when a verified or reported release time is near; run availability checks only through authorized providers (every 30 minutes by default, every minute within 15 minutes of a release), honoring per-provider rate limits and exponential backoff after errors; send one digest alert per job per pass containing only slots never alerted before.

**Every alert line includes** restaurant, date, time, party size, estimated cost, cancellation terms, calendar status, source, and booking link.

### Data honesty
Each fact carries a status, shown in the dashboard:

| Status | Meaning |
|---|---|
| `verified` | You confirmed it (Watchlist → Edit / verify). |
| `reported` | Published by a named source; the source, date and exact claim are stored and shown. |
| `estimate` | TablePilot's guess (all seeded prices and vibe tags). |
| `conflicting` | Sources disagree. No reminders until you verify. Semma is seeded this way: Resy (2023) says 15 days at 7:00 AM, Time Out (April 2026) says 7 days. |
| `unknown` | No source. No reminders. |

Seeded release schedules come mostly from Resy's own Nov 2026 "toughest reservations" guides for [NYC](https://blog.resy.com/the-one-who-keeps-the-book/toughest-restaurant-reservations-nyc/) and [DC](https://blog.resy.com/the-one-who-keeps-the-book/toughest-restaurant-reservations-dc/), plus [Time Out (Apr 2026)](https://www.timeout.com/newyork/news/these-are-the-most-impossible-restaurant-reservations-in-nyc-right-nowand-here-is-how-people-are-actually-getting-them-042326) and [Washingtonian (2023)](https://washingtonian.com/2023/09/21/when-to-book-dcs-hottest-restaurant-reservations). Seeded venue links follow Resy's URL pattern but are marked "link unverified" until you open them once and confirm.

### Main tables
`restaurants` (profile, platform, release schedule + sources + status, cancellation policy, priority, last check), `dining_history`, `availability_snapshots` (source: live_api / official_notification / simulated), `monitor_jobs`, `alerted_slots` (dedup), `notifications` (unique dedup key, channels sent, errors), `reservations` (lifecycle, cost, deadline, warnings), `preferences`, `integration_health` (status, failures, backoff), `processed_inbound`, `command_log`.

### API (selected)
`GET /api/state` · `POST /api/agent/command` · `GET|POST|PATCH /api/restaurants` · `POST /api/watchlist/order` · `POST /api/search` · `POST|PATCH /api/monitors` · `POST /api/reservations/request|{id}/approve|{id}/mark-booked|{id}/decline|{id}/cancel|existing` · `GET|PUT /api/preferences` · `GET /api/notifications` · `POST /api/inbound/email` · `POST /api/scheduler/run` · `GET /api/health` · `GET /api/calendar`. Interactive docs at `/docs`.

---

## 6. Security

- Credentials come only from environment variables; none are hardcoded. `.env` is git-ignored.
- `Settings.public_view()` replaces every secret with set/unset; a logging filter redacts any secret value that reaches a log line. Passwords, tokens and payment data are never logged, and TablePilot never handles payment data at all.
- Set `DASHBOARD_TOKEN` before exposing the dashboard; all `/api/*` routes then require it (the dashboard prompts once and stores it in the browser). The inbound webhook has its own `INBOUND_TOKEN`.
- Approving, marking booked and cancelling require an explicit `confirm: true` (HTTP 428 otherwise). The agent can only create pending requests.

---

## 7. Tests

```bash
pip install -r requirements-dev.txt
pytest
```

78 tests (unit + integration through the HTTP API with a real SQLite database): parser and date handling, release math, monitoring with and without simulation, alert dedup, retries and backoff, failure isolation, job expiry and fulfilment, release reminders (and none for conflicting schedules), approval flow and confirmation gates, duplicate and same-evening conflict prevention, budget and calendar warnings, cancellation reminders, spending, notification channels and failures, secret redaction, Resy email parsing (notify, confirmation, incomplete, duplicate, raw RFC 822), ICS parsing, dashboard token, inbound webhook token, and the LLM tool loop with a mocked client (including fallback). Last run: **78 passed**.

---

## 8. Deployment

TablePilot must run continuously for reminders and monitoring. Any always-on machine works: a small VPS, a home server or Raspberry Pi, or a container host with a persistent volume.

```bash
cp .env.example .env    # set DASHBOARD_TOKEN and your channels
docker compose up -d --build
```

- Data lives in the `tablepilot-data` volume (`/app/data`). Back it up; it is one SQLite file.
- Put HTTPS in front (Caddy or a Cloudflare Tunnel) if you open it to the internet, and keep `DASHBOARD_TOKEN` set.
- PostgreSQL: uncomment `psycopg` in `requirements.txt`, set `DATABASE_URL=postgresql+psycopg://…`, and `docker compose --profile postgres up -d`.
- Keep one worker (`--workers 1`, already set) so the scheduler runs once.

The Dockerfile was not built in the development environment (no Docker daemon there); the same pinned requirements were installed into a clean virtual environment and the full test suite passed.

---

## 9. What works and what does not

**Working**
- Searching your restaurant database by date, time, city, borough, neighborhood, saved place, cuisine, budget, occasion and party size, with ranking reasons and estimate labels
- Prioritized watchlist (reorder, add, remove, add by pasting a Resy link)
- Persistent monitoring jobs that survive restarts, with dedup, expiry, fulfilment on booking, pause/resume/stop
- Release-schedule tracking with sources and statuses, an upcoming-releases feed, and timed reminders
- Resy Notify and confirmation email ingestion (IMAP or webhook)
- Alerts by email, Telegram, ntfy push and Twilio SMS, with dedup, history, and retries
- Direct booking links for Resy, OpenTable and Tock, pre-filled with date and party size
- Comparable-restaurant recommendations
- Calendar conflict checks (ICS or Google API) and optional event creation
- Human-in-the-loop booking requests, approval, "I booked it" tracking, cancellation deadlines and reminders
- Duplicate and same-evening conflict prevention
- Spending estimates
- Editable preferences (dashboard and plain English); saved places
- Integration health panel; dashboard token; log redaction
- Natural language via the rule parser, or LLM tool calling when an API key is set
- Simulation provider for testing, clearly labeled

**Not supported (by design or by access)**
- Live Resy availability checks or automated Resy booking: not permitted for unapproved agents
- Automated booking on any real platform: no authorized integration exists for a personal app
- Live OpenTable availability: needs a partner agreement; the adapter is a guarded stub
- Tock and SevenRooms automation: no consumer API
- Finding restaurants outside your database (no authorized discovery API); add them by link or name
- Exact walking or transit times: distance uses approximate neighborhood centers
- Verified prices and cancellation policies for seeded restaurants: these start as estimates or unknown
- Real Resy email formats: the parser is untested on real emails
- Restaurants that release monthly on a specific day (for example Rose's Luxury): the model supports it, but no seeded restaurant has a sourced day

---

## 10. Assumptions

- Timezone is America/New_York for both markets.
- "Next Friday" means the Friday of next week; "this Friday" means the coming one. The interpretation is always shown.
- "At 7" in a dinner request means 7 PM; a single time becomes a window of ±30 minutes.
- "Isn't excessively expensive" maps to your standard budget ceiling.
- A dinner blocks 2 hours plus a 30-minute travel buffer for conflict checks; two tables within 3 hours on the same day count as hoarding.
- Release reminders fire 10 minutes before a release (adjustable). When only the release day is known, the reminder fires at 8:00 AM that day and says the time is unpublished.
- Seeded price estimates are approximate per-person dinner totals, not quotes.
