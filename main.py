import asyncio
import logging
import os
import time
from datetime import datetime
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import func

import auth
import localtime
import migrate
import scheduler
from api_ingest import router as ingest_router
from api_calendar import router as calendar_router
from api_movies import router as movies_router
from database import Base, SessionLocal, engine
from models import CinemaSource, Theatre, SourceMovieListing, Screening
from scrapers import SCRAPERS

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)

# Port 8000 is deliberately left alone -- it is reserved for something else.
# In a container the host must be 0.0.0.0, or the process is unreachable from
# outside it; locally 127.0.0.1 keeps the dev server off the network.
API_HOST = os.getenv("API_HOST", "127.0.0.1")
API_PORT = int(os.getenv("API_PORT", 8010))
FRONTEND_PORT = int(os.getenv("FRONTEND_PORT", 5173))

# When the built React app is present, FastAPI serves it too. That means one
# deploy, one URL, and no CORS at all in production -- the app and the API are
# the same origin.
FRONTEND_DIST = Path(__file__).parent / "frontend" / "dist" 

# Handles to the background scrape loops, so shutdown can cancel them.
_tasks: list[asyncio.Task] = []


@asynccontextmanager
async def lifespan(app: FastAPI):
    # A fresh deploy starts with an empty volume, so the tables have to exist
    # before anything queries them. create_all only creates what is missing.
    Base.metadata.create_all(bind=engine)

    # ...and only whole tables: it will not add a column to a table that
    # already exists. Without this, adding a field to a model would leave the
    # deployed database a column short and every query touching it would fail.
    added = migrate.run()
    if added:
        logging.getLogger("scraper").info("schema: added %s missing column(s)", added)

    # Startup: begin scraping in the background. This returns immediately --
    # the first scrape runs concurrently, so the API is up right away.
    if os.getenv("RUN_SCHEDULER", "1") != "0":
        scheduler.start(_tasks)
    else:
        logging.getLogger("scraper").info("scheduler disabled via RUN_SCHEDULER=0")
    yield
    # Shutdown: stop the loops so uvicorn can exit cleanly instead of hanging
    # on a scrape that is mid-flight.
    await scheduler.stop(_tasks)


# The interactive docs and the schema behind them are OFF unless asked for.
#
# Nothing consumes them: the only client of this API is the React app served
# from this same process, and it is written against the endpoints rather than
# generated from the schema. What /openapi.json does do is hand a stranger a
# complete map of the write surface -- POST /api/ingest/{chain} and
# POST /scrape/{chain}, with all twenty request models spelled out field by
# field. Both are behind the shared token, so this is disclosure and not an
# open door, but it is the exact document someone would want in order to
# push forged screenings the moment that token leaked, and the ticket-link
# allowlist exists because forged screenings are the threat worth taking
# seriously here.
#
# Set ENABLE_API_DOCS=1 to get /docs, /redoc and /openapi.json back while
# developing. Off is the default so that a deploy is never accidentally the
# thing that publishes them.
DOCS_ENABLED = os.getenv("ENABLE_API_DOCS", "") == "1"

app = FastAPI(
    title="Movie Screenings Aggregator",
    lifespan=lifespan,
    docs_url="/docs" if DOCS_ENABLED else None,
    redoc_url="/redoc" if DOCS_ENABLED else None,
    openapi_url="/openapi.json" if DOCS_ENABLED else None,
)

# Only needed if the frontend ends up as a separate dev server on its own port
# (React/Vite and friends). A server-rendered frontend is same-origin and does
# not need this. Scoped to localhost only -- do not widen this to "*".
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        f"http://localhost:{FRONTEND_PORT}",
        f"http://127.0.0.1:{FRONTEND_PORT}",
    ],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------- rate limit
#
# /api/movies cannot be put behind the token and should not be: the browser
# calls it, so any secret the page needs is in the bundle and readable by
# anyone who opens devtools. The data is not secret either -- every field it
# returns is already drawn on screen.
#
# What IS worth defending is the cost. One /api/movies is ~0.45s of real work
# on a shared CPU with 512MB and a single machine: a DISTINCT join over every
# upcoming screening, the duplicate flagging over every pair of cards, and
# the canonical-id pass. Reading it is free for the caller and expensive for
# us, which is the asymmetry worth capping.
#
# Fixed window per client address, in memory, no dependency. In memory is
# right here precisely because there is one machine -- min_machines_running
# is 1 and auto_stop is off so the scraper keeps running -- so there is no
# second process whose counters would disagree.
RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", 120))

# Enough that real browsing never notices: a visit is a handful of calls, and
# a film page is one more. Set to 0 to switch the limit off.
_RATE_WINDOW = 60.0
# Bounds the memory a flood of distinct addresses can cost.
_RATE_MAX_CLIENTS = 20_000
_rate_counters: dict[str, tuple[float, int]] = {}


def _client_key(request: Request) -> str:
    """Who to count against.

    Fly-Client-IP only, never X-Forwarded-For. The proxy sets the former
    itself and overwrites whatever arrived, while the latter is a request
    header a caller writes -- trusting it would let anyone have a fresh
    quota per request by varying one string, which is worse than no limit
    because it would look like one.
    """
    return request.headers.get("Fly-Client-IP") or (
        request.client.host if request.client else "unknown"
    )


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    # Scoped to the product API. /health is Fly's own check and must never be
    # throttled, and the static bundle is cheap to serve.
    if RATE_LIMIT_PER_MINUTE <= 0 or not request.url.path.startswith("/api/"):
        return await call_next(request)

    now = time.monotonic()
    key = _client_key(request)
    window_start, count = _rate_counters.get(key, (now, 0))

    if now - window_start >= _RATE_WINDOW:
        window_start, count = now, 0

    if count >= RATE_LIMIT_PER_MINUTE:
        retry_after = max(1, int(_RATE_WINDOW - (now - window_start)))
        # main.py has no module-level logger; it uses named loggers inline.
        logging.getLogger("scraper").warning(
            "rate limited %s on %s", key, request.url.path)
        return JSONResponse(
            {"detail": "Too many requests."},
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )

    _rate_counters[key] = (window_start, count + 1)

    # Drop expired entries only when the table has actually grown, so the
    # common path stays a single dict lookup.
    if len(_rate_counters) > _RATE_MAX_CLIENTS:
        for stale in [k for k, (started, _) in _rate_counters.items()
                      if now - started >= _RATE_WINDOW]:
            del _rate_counters[stale]

    return await call_next(request)


# Product API (what's playing / showtimes) lives in its own module; this file
# stays the scraper control plane.
app.include_router(movies_router)
# Serves one screening as a calendar file. Registered with the product API
# rather than the ingest side: it is a public read, same as /api/movies.
app.include_router(calendar_router)

# Accepts pushes for chains this host cannot scrape itself (see api_ingest).
app.include_router(ingest_router)


# Response models. Without these FastAPI has no idea what a route returns -- it
# reads the return annotation, never the function body -- so /docs would show a
# meaningless "string" placeholder for every 200. Declaring them also makes
# FastAPI validate and serialise the response on the way out.

class RootResponse(BaseModel):
    status: str
    chains: list[str]


class ChainResult(BaseModel):
    theatres: int
    listings: int
    new_screenings: int
    skipped_unknown: int
    duplicates: int


class ChainStatus(BaseModel):
    state: str                      # pending | running | idle | error | cancelled
    last_run: str | None = None
    last_success: str | None = None
    last_error: str | None = None
    last_result: ChainResult | None = None
    runs: int
    failures: int


class ScrapeStatusResponse(BaseModel):
    window_days: int
    intervals_seconds: dict[str, int]
    chains: dict[str, ChainStatus]
    # The second freshness layer. Kept in its own block rather than merged into
    # `chains`, because a chain can be scraping happily while having no cheap
    # way to be validated -- Lev, for one -- and flattening the two would make
    # that look like a failure.
    validation_horizon_hours: int
    validation_intervals_seconds: dict[str, int]
    validation: dict[str, dict]
    # Not a chain and not keyed by one: a single Telegram channel giving one
    # digital release date per film. Its own block for the same reason
    # validation has one -- it fails independently of every scraper, and
    # folding it into `chains` would imply it has theatres and showtimes.
    digital_interval_seconds: int
    digital: dict


class ScrapeStartedResponse(BaseModel):
    started: str
    note: str


class SourceStats(BaseModel):
    key: str | None = None
    name: str | None = None
    theatres: int
    listings: int
    screenings: int


class StatsResponse(BaseModel):
    sources: list[SourceStats]
    total_screenings: int


# ---------------------------------------------------------------- freshness
#
# Whether the DATA is current, as opposed to whether the process is up.
# Deliberately a separate endpoint from /health, because the two failures are
# unrelated and want opposite responses: Fly restarts a machine whose /health
# fails, and restarting fixes nothing about a chain that has stopped arriving.
#
# This exists because a chain can go quiet without anything saying so. Cinema
# City's site was rebuilt and the scraper broke; the cdg host died; Movieland
# is pushed in from a PC at home that can be asleep. Every one of those was
# found by a person noticing, days later, that something looked wrong.
#
# Unauthenticated on purpose, and it says very little: a verdict and the names
# of any stale chains, which are already public on every film page. That is so
# a free uptime monitor can poll it and mail you, without a header it probably
# cannot send.
FRESHNESS_FLOOR_HOURS = int(os.getenv("FRESHNESS_FLOOR_HOURS", 8))


class FreshnessResponse(BaseModel):
    status: str                      # "ok" | "stale"
    stale: list[str]
    checked: dict[str, float | None]  # chain -> hours since last seen


def _hours_since_scrape(db) -> dict[str, float | None]:
    """Hours since each chain's screenings were last written, by chain key.

    Keys on screenings.last_verified_at, which a full scrape stamps and the
    ingest endpoint stamps the same way -- so a chain pushed from elsewhere is
    measured exactly like one scraped here, which is the point.
    """
    from models import CinemaSource, Screening, SourceMovieListing

    now = datetime.fromisoformat(localtime.now_iso())
    rows = (
        db.query(CinemaSource.key, func.max(Screening.last_verified_at))
        .join(SourceMovieListing, SourceMovieListing.cinema_source_id == CinemaSource.id)
        .join(Screening, Screening.source_movie_listing_id == SourceMovieListing.id)
        .group_by(CinemaSource.key)
        .all()
    )
    ages: dict[str, float | None] = {}
    for key, last_seen in rows:
        if not last_seen:
            ages[key] = None
            continue
        try:
            ages[key] = round(
                (now - datetime.fromisoformat(last_seen)).total_seconds() / 3600, 1)
        except ValueError:
            ages[key] = None
    return ages


def _stale_after(chain: str) -> float:
    """How old is too old for one chain, in hours.

    Twice its own interval, floored, so a chain polled every six hours is not
    called stale for missing one run while a two-hourly one still is. Chains
    this host does not scrape have no interval here and take the floor.
    """
    interval = scheduler.INTERVALS.get(chain)
    return max(FRESHNESS_FLOOR_HOURS, 2 * interval / 3600) if interval else FRESHNESS_FLOOR_HOURS


@app.get("/health/freshness", response_model=FreshnessResponse)
def freshness(response: Response) -> FreshnessResponse:
    """503 when any chain's data has stopped arriving. For an uptime monitor."""
    db = SessionLocal()
    try:
        ages = _hours_since_scrape(db)
    finally:
        db.close()

    stale = sorted(
        chain for chain, age in ages.items()
        if age is None or age > _stale_after(chain)
    )
    if stale:
        # 503 so a monitor treats it as down and tells somebody.
        response.status_code = 503
        logging.getLogger("scraper").warning("stale chains: %s", ", ".join(stale))
    return FreshnessResponse(status="stale" if stale else "ok",
                             stale=stale, checked=ages)


# The one operational endpoint that stays open, because Fly's health check
# calls it unauthenticated (see [checks.health] in fly.toml). It says only
# that the process is up and which chains it knows -- the same five names the
# app shows on every film page.
@app.get("/health")
def health() -> RootResponse:
    """Liveness check. Not on "/" -- that path belongs to the React app in
    production, and a JSON body there would shadow the whole frontend."""
    return {"status": "ok", "chains": list(SCRAPERS)}


# Behind the token, like the endpoints that write. Nothing in the app reads
# it -- the React frontend never asks for it -- so the only caller is whoever
# is operating this server, and it reports things an operator needs and a
# stranger has no business with: when each chain last succeeded, how often it
# is polled, and last_error, which is a raw exception string and therefore
# whatever that exception happened to contain.
#
# There is no way to stop somebody TYPING a url. There is only answering or
# not, and the answer to an unsigned caller should be no.
@app.get("/scrape/status", dependencies=[Depends(auth.require_token)])
def scrape_status() -> ScrapeStatusResponse:
    """What each background scraper is doing and when it last succeeded."""
    return {
        "window_days": scheduler.SCRAPE_DAYS,
        "intervals_seconds": scheduler.INTERVALS,
        "chains": scheduler.STATUS,
        "validation_horizon_hours": scheduler.VALIDATION_HORIZON_HOURS,
        "validation_intervals_seconds": {
            key: scheduler.VALIDATION_INTERVALS.get(
                key, scheduler.VALIDATION_INTERVAL_DEFAULT
            )
            for key in scheduler.VALIDATION_STATUS
        },
        "validation": scheduler.VALIDATION_STATUS,
        "digital_interval_seconds": scheduler.DIGITAL_INTERVAL,
        "digital": scheduler.DIGITAL_STATUS,
    }


@app.post("/scrape/{chain}", dependencies=[Depends(auth.require_token)])
async def scrape_now(chain: str) -> ScrapeStartedResponse:
    """Force one chain to scrape immediately, without waiting for its interval.

    Behind the shared token. It was open, which let anyone start real scrapes on
    demand -- a Lev run takes about twelve minutes, so a handful of calls in a
    loop would keep the machine busy indefinitely at no cost to the caller.
    """
    if chain not in SCRAPERS:
        raise HTTPException(404, f"Unknown chain '{chain}'. Options: {', '.join(SCRAPERS)}")
    if scheduler.STATUS[chain]["state"] == "running":
        raise HTTPException(409, f"'{chain}' is already running")

    # Fire and forget: Lev takes ~12 minutes, far too long to hold a request open.
    asyncio.create_task(scheduler.trigger(chain), name=f"scrape:{chain}:manual")
    return {"started": chain, "note": "runs in the background; poll /scrape/status"}


# Same reasoning as /scrape/status: an operator's view of the database, read
# by nothing in the app.
@app.get("/stats", dependencies=[Depends(auth.require_token)])
def stats() -> StatsResponse:
    """Row counts per chain, straight from the database."""
    db = SessionLocal()
    try:
        out = []
        for source in db.query(CinemaSource).order_by(CinemaSource.id):
            theatres = db.query(func.count(Theatre.id)).filter_by(
                cinema_source_id=source.id).scalar()
            listings = db.query(func.count(SourceMovieListing.id)).filter_by(
                cinema_source_id=source.id).scalar()
            screenings = db.query(func.count(Screening.id)).join(
                Theatre, Theatre.id == Screening.theatre_id).filter(
                Theatre.cinema_source_id == source.id).scalar()
            out.append({
                "key": source.key,
                "name": source.name,
                "theatres": theatres,
                "listings": listings,
                "screenings": screenings,
            })
        return {"sources": out, "total_screenings": sum(s["screenings"] for s in out)}
    finally:
        db.close()


# ---------------------------------------------------------------- frontend
# Registered after every API route: matching is sequential, so /api/... and
# /docs resolve to their handlers and only genuine app paths fall through here.
if FRONTEND_DIST.is_dir():
    app.mount(
        "/assets",
        StaticFiles(directory=FRONTEND_DIST / "assets"),
        name="assets",
    )

    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_spa(full_path: str):
        """Hand every unmatched path to the React app.

        React Router owns routes like /movie/m17, which exist only in the
        browser -- there is no such file on disk, so without this a refresh or
        a shared link would 404.

        The resolve-and-contain check is not optional. Joining a request path
        onto a directory is path traversal (CWE-22) on its own: FastAPI hands
        this parameter over percent-DECODED, so a request for
        /..%2f..%2f..%2fetc/passwd arrives here as the literal string
        "../../../etc/passwd" -- the proxy and the router both see an opaque
        segment and normalise nothing. Against the deployed app that served
        /etc/passwd and the application's own source, verbatim.

        resolve() collapses the .. segments and follows symlinks, so the
        containment test sees the real target rather than the path as written;
        is_relative_to then refuses anything that landed outside the build
        directory. Checked BEFORE is_file, so a path outside is rejected on
        shape alone and the existence of a file there is never probed -- a 404
        that varies by whether the file exists is itself a disclosure.

        /assets is mounted separately on StaticFiles, which has always done
        this check itself; only this hand-written fallback was missing it.
        """
        root = FRONTEND_DIST.resolve()
        candidate = (root / full_path).resolve()
        inside = candidate == root or candidate.is_relative_to(root)
        if full_path and inside and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(root / "index.html")

else:
    @app.get("/", include_in_schema=False)
    def no_frontend():
        """Backend running without a built frontend -- the normal dev setup,
        where Vite serves the app separately on port 5173."""
        return {
            "status": "ok",
            "note": "API only; no built frontend here. Run the Vite dev server, "
                    "or `npm run build` in frontend/ to have this serve it.",
            # Only worth pointing at when it is actually being served.
            "docs": "/docs" if DOCS_ENABLED else "set ENABLE_API_DOCS=1 to enable",
        }


if __name__ == "__main__":
    # Entry point so `python main.py` binds the project's port instead of
    # uvicorn's CLI default of 8000, which is reserved for something else.
    import uvicorn

    uvicorn.run("main:app", host=API_HOST, port=API_PORT, reload=True)
