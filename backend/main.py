import asyncio
import hashlib
import html
import logging
import os
import re
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import requests
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

load_dotenv()

from . import agent, auth, billing, db, league_index, telegram_bot, tools, traffic  # noqa: E402  (must load env before importing agent)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

logger = logging.getLogger("fantasycoach")

@asynccontextmanager
async def _lifespan(app: FastAPI):
    # Keeps the AI-written picks pages generated ahead of visitors - see
    # _keep_picks_warm. A daemon thread, so it never holds up shutdown.
    threading.Thread(target=_keep_picks_warm, daemon=True, name="picks-warmer").start()
    # Daily copy of the Lebanon league for "find your team by name".
    threading.Thread(target=league_index.keep_fresh, daemon=True, name="league-index").start()
    yield


app = FastAPI(title="FPL Assistant", lifespan=_lifespan)

_secret_key = os.environ.get("SECRET_KEY")
if not _secret_key:
    _secret_key = secrets.token_hex(32)
    print(
        "WARNING: SECRET_KEY not set in .env - using a random one-off key. "
        "Sessions will not survive a server restart. Set SECRET_KEY in .env for real use."
    )
app.add_middleware(SessionMiddleware, secret_key=_secret_key, https_only=True, same_site="lax")

# In-memory, not persisted on purpose - toggled on right before a deploy so an
# in-flight AI/credit-spending request gets a friendly message instead of a
# raw connection error, and it self-clears the moment the new process starts
# (a deploy always replaces this process), so there's nothing to remember to
# turn back off.
_maintenance_mode = False


def _require_not_in_maintenance() -> None:
    if _maintenance_mode:
        raise HTTPException(503, "Fantasy Coach is being updated - please try again in a moment.")

_TRACKED_PAGE_PATHS = {"/", "/pricing", "/rate-my-team", "/captain-picks", "/differentials"}


def _visit_beacon_script(path: str) -> str:
    """The /api/visit beacon for the server-rendered pages - same as the one
    inline in index/pricing/rate: only a page that actually runs JS counts,
    and it reports the link's tag + referrer for the traffic-source stats."""
    return (
        "<script>\n"
        "  (function () {\n"
        "    var q = new URLSearchParams(location.search);\n"
        "    fetch(\"/api/visit\", {\n"
        "      method: \"POST\",\n"
        "      headers: { \"Content-Type\": \"application/json\" },\n"
        f"      body: JSON.stringify({{ path: \"{path}\", ref: q.get(\"src\") || q.get(\"ref\") || q.get(\"utm_source\"), referrer: document.referrer }}),\n"
        "      keepalive: true,\n"
        "    }).catch(function () {});\n"
        "  })();\n"
        "</script>"
    )


def _get_client_ip(request) -> str | None:
    fly_ip = request.headers.get("fly-client-ip")
    if fly_ip:
        return fly_ip
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else None


def _lookup_country(ip: str | None) -> str | None:
    """Best-effort IP -> country via geojs.io's free, no-key endpoint - never
    raises; a timeout, rate limit, or private/local IP just means no country
    gets recorded for that visit rather than blocking the page load."""
    if not ip:
        return None
    try:
        resp = requests.get(f"https://get.geojs.io/v1/ip/country/{ip}.json", timeout=2)
        if resp.status_code != 200:
            return None
        name = resp.json().get("name")
        return name or None
    except (requests.RequestException, ValueError):
        return None


def _record_visit(visitor_id: str, path: str, ip: str | None, is_new_visitor: bool, source: str | None) -> None:
    country = _lookup_country(ip) if is_new_visitor else db.get_last_country(visitor_id)
    db.log_page_visit(visitor_id, path, country, source)


# Search engine crawlers, uptime monitors, and scraping tools hit "/" and
# "/pricing" just like real visitors, and previously got counted as ordinary
# traffic in the admin visitor stats with no way to tell them apart from
# humans - inflating "visitors" while never actually converting. A missing
# User-Agent is treated as a bot too, since every real browser sends one.
_BOT_USER_AGENT_RE = re.compile(
    r"bot|crawl|spider|slurp|preview|monitor|uptimerobot|pingdom|statuscake|"
    r"facebookexternalhit|headlesschrome|phantomjs|python-requests|scrapy|"
    r"wget|curl|go-http-client|libwww|httpclient|okhttp|axios|node-fetch",
    re.IGNORECASE,
)


def _is_bot_request(request) -> bool:
    user_agent = request.headers.get("user-agent", "")
    return not user_agent or bool(_BOT_USER_AGENT_RE.search(user_agent))


@app.middleware("http")
async def _issue_visitor_cookie(request, call_next):
    """Issues the anonymous visitor_id cookie (separate from the login
    session) on tracked pages - but does NOT log a visit here. The actual
    visit is only recorded by the /api/visit beacon below, called from
    client-side JS once the page has actually loaded and run: a plain
    server-side GET / hit is trivially produced by any script or scraper
    that fetches the raw HTML with a spoofed browser User-Agent (common
    among scrapers specifically to slip past _is_bot_request) and never
    executes JavaScript at all, which was silently inflating "visitors" with
    non-human traffic that could never have signed up. Requiring the page to
    actually run before a visit counts filters that out."""
    response = await call_next(request)
    is_admin_session = False
    try:
        user_id = request.session.get("user_id")
        user = db.get_user(user_id) if user_id else None
        is_admin_session = bool(user and user["is_admin"])
    except Exception:
        pass
    if (
        not is_admin_session
        and request.method == "GET"
        and request.url.path in _TRACKED_PAGE_PATHS
        and not request.cookies.get("visitor_id")
    ):
        response.set_cookie(
            "visitor_id", uuid.uuid4().hex, max_age=365 * 24 * 3600,
            httponly=True, secure=True, samesite="lax",
        )
    return response


# No Content-Security-Policy yet - the pages rely on inline scripts/styles,
# so a useful CSP needs those moved out first.
_SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}


@app.middleware("http")
async def _add_security_headers(request, call_next):
    response = await call_next(request)
    for name, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


@app.middleware("http")
async def _cache_static_files(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/") and response.status_code == 200:
        # _render_page stamps ?v=<content hash> on the assets it links, so a
        # versioned URL never changes content - safe to cache for a year.
        # Anything fetched without one gets an hour.
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if "v" in request.query_params else "public, max-age=3600"
        )
    return response


@app.middleware("http")
async def _redirect_www(request, call_next):
    # www.fantasycoach.org otherwise serves a full duplicate of the site, which
    # search engines treat as duplicate content - send it to the bare domain.
    host = request.headers.get("host", "")
    if host.startswith("www."):
        return RedirectResponse(str(request.url.replace(scheme="https", netloc=host[4:])), status_code=301)
    return await call_next(request)


@app.middleware("http")
async def _answer_head_as_get(request, call_next):
    # FastAPI's GET-only routes answer HEAD with a 405, which uptime monitors
    # and some link-preview crawlers send - run it as the GET and drop the body
    # (the server itself never sends a body for HEAD).
    if request.method != "HEAD":
        return await call_next(request)
    request.scope["method"] = "GET"
    response = await call_next(request)
    async for _ in response.body_iterator:
        pass
    head_response = Response(status_code=response.status_code)
    head_response.raw_headers = response.raw_headers
    return head_response


@app.exception_handler(StarletteHTTPException)
async def _not_found_page(request, exc):
    # A missing page gets a real page with links back into the site instead of
    # FastAPI's bare {"detail": "Not Found"} - API callers keep the JSON.
    if exc.status_code == 404 and not request.url.path.startswith("/api/"):
        response = _render_page("404.html", "style.css", "logo.jpg", "favicon.png")
        response.status_code = 404
        return response
    return await http_exception_handler(request, exc)


class VisitBeacon(BaseModel):
    path: str
    # Both read by the page's JS: `ref` is the link's ?utm_source= / ?src= /
    # ?ref= tag, `referrer` is document.referrer. See traffic.classify_source.
    ref: str | None = None
    referrer: str | None = None


@app.post("/api/visit")
def record_visit(req: VisitBeacon, request: Request) -> dict:
    if req.path not in _TRACKED_PAGE_PATHS:
        raise HTTPException(400, "Unknown path.")
    try:
        user_id = request.session.get("user_id")
        user = db.get_user(user_id) if user_id else None
        if user and user["is_admin"]:
            return {"ok": False}
    except Exception:
        pass
    visitor_id = request.cookies.get("visitor_id")
    if not visitor_id or _is_bot_request(request):
        return {"ok": False}
    is_new_visitor = db.get_last_country(visitor_id) is None
    ip = _get_client_ip(request)
    # A plain sync def, unlike the old middleware - FastAPI already runs it in
    # a worker thread, so the blocking DB write + geolocation call don't need
    # (and, called from a thread with no running loop, can't use) asyncio.
    source = traffic.classify_source(
        (req.ref or "")[:100], (req.referrer or "")[:500], request.headers.get("user-agent")
    )
    _record_visit(visitor_id, req.path, ip, is_new_visitor, source)
    return {"ok": True}


class FunnelEvent(BaseModel):
    event: str
    detail: str | None = None


# Funnel steps that happen in the browser - signup_success and team_linked
# are logged server-side (see auth.py) so they're exact even if this beacon
# gets blocked.
_CLIENT_FUNNEL_EVENTS = db.FUNNEL_EVENT_NAMES - {"signup_success", "team_linked"}


@app.post("/api/event")
def record_funnel_event(req: FunnelEvent, request: Request) -> dict:
    if req.event not in _CLIENT_FUNNEL_EVENTS:
        raise HTTPException(400, "Unknown event.")
    visitor_id = request.cookies.get("visitor_id")
    if not visitor_id or _is_bot_request(request) or _is_admin_session(request):
        return {"ok": False}
    detail = (req.detail or "").strip()[:160] or None
    db.log_funnel_event(visitor_id, req.event, detail)
    return {"ok": True}


def _is_admin_session(request: Request) -> bool:
    # Same rule as the visit beacon: the admin's own testing stays out of stats.
    try:
        user_id = request.session.get("user_id")
        user = db.get_user(user_id) if user_id else None
        return bool(user and user["is_admin"])
    except Exception:
        return False


db.init_db()
league_index.init()

# One-off admin account bootstrap/password reset, no self-serve account
# management flow exists yet. Set ADMIN_PASSWORD_RESET="email:newpassword" as
# a secret to trigger it on the next restart (creates the account if it
# doesn't exist, otherwise resets its password), then unset it - remove this
# block once a real account-management flow exists.
_reset_spec = os.environ.get("ADMIN_PASSWORD_RESET")
if _reset_spec and ":" in _reset_spec:
    _reset_email, _reset_password = _reset_spec.split(":", 1)
    if _reset_email.lower().strip() in db.list_all_emails():
        db.reset_password(_reset_email, _reset_password)
    else:
        db.create_user(_reset_email, _reset_password, team_id=None)

app.include_router(auth.router)
app.include_router(billing.router)
app.include_router(telegram_bot.router)
telegram_bot.register_webhook()

FREE_CHAT_MESSAGES_PER_GAMEWEEK = 3
FREE_ADVICE_USES_PER_GAMEWEEK = 1
ADVICE_CREDIT_COST = 2
# A purchase gives premium SIA on every message (free weekly ones included)
# for this many days; after that only credit-paid messages get premium.
PREMIUM_DAYS_AFTER_PURCHASE = 30

# Golden members get a bigger free weekly allowance instead of a discount on
# credit-priced actions - cost is capped and predictable (a few extra free
# calls per gameweek, not a bottomless perk), so it can't threaten margin the
# way discounting per-credit-cost actions would.
# Golden Pass ($3.99 / 30 days, billing.py): ~30 premium messages a month at
# 7 per gameweek (+ ~9 advice verdicts) - the "fair use" cap that keeps a
# maxed-out member at roughly $2.70-3.90 of Claude cost, under the price.
# Was 10 at launch, which could cost up to ~$5 for a member using it all.
GOLDEN_FREE_CHAT_MESSAGES_PER_GAMEWEEK = 7
GOLDEN_FREE_ADVICE_USES_PER_GAMEWEEK = 2


def _current_gameweek() -> int:
    next_deadline = tools.get_next_deadline()
    if "error" in next_deadline:
        raise HTTPException(404, next_deadline["error"])
    return next_deadline["id"]


def require_admin(user: dict = Depends(auth.get_current_user)) -> dict:
    if not user.get("is_admin"):
        raise HTTPException(403, "Admin access required.")
    return user


def _require_own_team(user: dict, team_id: str) -> None:
    """Every account is tied to exactly one FPL team at signup (enforced by a
    unique index on users.team_id) - non-admin users may only look up their
    own team, not browse anyone else's by changing the team_id in a request."""
    if user.get("is_admin"):
        return
    if user.get("team_id") != team_id:
        raise HTTPException(403, "You can only look up your own FPL team.")


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    history: list[ChatMessage]
    team_id: str | None = None


class ChatResponse(BaseModel):
    reply: str
    is_advice: bool
    credits: int


@app.post("/api/chat", response_model=ChatResponse)
def chat(req: ChatRequest, user: dict = Depends(auth.get_current_user)) -> ChatResponse:
    _require_not_in_maintenance()
    if req.team_id is not None:
        _require_own_team(user, req.team_id)

    is_admin = user.get("is_admin")
    gameweek = None
    is_golden = False
    free_chat_limit = free_advice_limit = 0
    chat_used = advice_used = 0
    if not is_admin:
        gameweek = _current_gameweek()
        is_golden = db.user_is_golden(user["id"])
        free_chat_limit = GOLDEN_FREE_CHAT_MESSAGES_PER_GAMEWEEK if is_golden else FREE_CHAT_MESSAGES_PER_GAMEWEEK
        free_advice_limit = GOLDEN_FREE_ADVICE_USES_PER_GAMEWEEK if is_golden else FREE_ADVICE_USES_PER_GAMEWEEK
        chat_used = db.get_chat_count(user["id"], gameweek)
        advice_used = db.get_advice_usage_count(user["id"], gameweek)
        # Gate up front only on "nothing at all left" - which tier this turn
        # actually gets billed at (plain chat vs. advice) isn't known until
        # after the reply comes back, since that depends on whether it gives
        # an explicit buy/sell/captain verdict.
        if chat_used >= free_chat_limit and advice_used >= free_advice_limit and db.get_credits(user["id"]) < 1:
            raise HTTPException(
                402,
                f"You've used this week's free messages (GW{gameweek}). Buy credits above for more - "
                f"any purchase also unlocks SIA's premium AI for {PREMIUM_DAYS_AFTER_PURCHASE} days.",
            )

    # Who gets the premium model (agent.MODEL) this turn - everyone else,
    # signup bonus credits included, gets agent.FREE_MODEL:
    # - admins and active Golden members, every turn;
    # - anyone who paid in the last PREMIUM_DAYS_AFTER_PURCHASE days, every turn
    #   including their free weekly messages;
    # - any past buyer whose free chat slots are used up, so this turn is paid
    #   for with credits - paid messages always get premium.
    # Until 2026-12-16 any purchase gave premium on the free weekly messages
    # for good: ~$1.55/month of Opus per active past buyer with no further
    # revenue, so a one-time $1.19 Starter cost more than it paid in a month.
    # Decided up front: the exact billing tier isn't known until the reply is
    # back (see below), so "free chat slots used" stands in for "paid turn".
    premium = bool(
        is_admin
        or is_golden
        or db.has_purchased_since(user["id"], PREMIUM_DAYS_AFTER_PURCHASE)
        or (chat_used >= free_chat_limit and db.has_purchased(user["id"]))
    )
    history = [m.model_dump() for m in req.history]
    try:
        reply = agent.chat(history, team_id=req.team_id, user_id=user["id"], premium=premium)
    except Exception:
        # An unhandled error here (Claude API rate limit, timeout, network
        # blip) would otherwise bubble up as a bare 500 with a plain-text body -
        # the frontend's response.json() call then throws its own confusing
        # "Failed to execute 'json' on 'Response'" instead of a real message.
        logger.exception("agent.chat() failed for user_id=%s", user["id"])
        raise HTTPException(503, "SIA is temporarily unavailable - please try again in a moment.")
    is_advice = agent.reply_has_advice_tag(reply)

    if not is_admin:
        # Every reply must use up a free slot or at least one credit - the
        # up-front gate only guarantees one of those exists, not the one
        # matching this reply's tier. Charging min(cost, credits) alone let a
        # 0-credit user with the *other* tier's free slot unused chat forever,
        # each reply billed 0. So: the matching free slot first, then the full
        # credit price, then the other tier's free slot, then whatever credit
        # is left - total free replies can never exceed the weekly allowance.
        credits = db.get_credits(user["id"])
        if is_advice:
            if advice_used < free_advice_limit:
                db.increment_advice_usage(user["id"], gameweek)
                paid = "free advice"
            elif credits >= ADVICE_CREDIT_COST:
                db.spend_credits(user["id"], ADVICE_CREDIT_COST)
                paid = f"advice, {ADVICE_CREDIT_COST} credits"
            elif chat_used < free_chat_limit:
                db.increment_chat_count(user["id"], gameweek)
                paid = "free"
            else:
                # Gate guarantees >= 1 credit here; a user down to their last
                # credit pays that, which then blocks further turns.
                db.spend_credits(user["id"], credits)
                paid = f"advice, {credits} credit"
        else:
            if chat_used < free_chat_limit:
                db.increment_chat_count(user["id"], gameweek)
                paid = "free"
            elif credits >= 1:
                db.spend_credits(user["id"], 1)
                paid = "1 credit"
            else:
                # Gate guarantees the free advice slot is still unused here.
                db.increment_advice_usage(user["id"], gameweek)
                paid = "free"
        db.log_action("chat", f"{paid} · {'premium' if premium else 'standard'} AI", user_id=user["id"])

    return ChatResponse(reply=reply, is_advice=is_advice, credits=db.get_credits(user["id"]))


# The landing page's old anonymous "try SIA" box. Asking SIA now needs an
# account (owner's call, 2026-12-18): the box hands the question to sign-up
# and the chat pre-fills it after login. This route stays only so an old
# cached page gets a clear answer instead of a 404.
@app.post("/api/try")
def try_sia() -> dict:
    raise HTTPException(401, "Sign up free (or log in) to ask SIA - your question will be waiting in the chat.")


# Public "Rate My Team" tool - no account needed, so it's a top-of-funnel hook
# that anyone can share. A squad comes either from an FPL Team ID or from 15
# players picked by hand (most phone visitors can't find their Team ID - the
# FPL app never shows it). Ratings are cached per squad and gameweek, so a
# shared link (/rate-my-team?team=123 or ?players=1,2,...) is served from
# cache and never costs another model call - only fresh ratings count
# against these limits.
RATE_PER_IP_PER_DAY = 3
RATE_GLOBAL_PER_DAY = 300
_RATE_CACHE_MAX = 5000
_rating_cache: dict[tuple, dict] = {}

# One free rating per person, ever (see db.claim_free_rating). After that:
# Golden members rate free, logged-in users pay this many credits, and
# visitors are asked to sign up (the signup bonus covers several ratings).
# The daily per-IP / global caps above now only guard the free ratings.
RATE_CREDIT_COST = 1


class RateTeamRequest(BaseModel):
    team_id: str
    # Set by the page when it opens a shared link: show the saved rating if
    # there is one, but never spend the viewer's free rating or credits on
    # someone else's squad.
    cached_only: bool = False


class RatePlayersRequest(BaseModel):
    players: list[int]
    cached_only: bool = False


class RateTeamResponse(BaseModel):
    team_id: int | None = None
    players: list[int] | None = None
    team_name: str | None
    gameweek: int
    score: int
    headline: str
    strengths: list[str]
    weaknesses: list[str]
    transfer_tip: str
    captain_pick: str
    # How this rating was paid for: "free" (the one free rating), "credit",
    # "golden", "admin", or "cached" (already rated - cost nothing).
    charged: str | None = None
    credits_left: int | None = None


def _rate_squad_expired() -> HTTPException:
    return HTTPException(
        404,
        {"code": "expired", "message": "That shared rating has expired - rate your own team below."},
    )


def _optional_user(request: Request) -> dict | None:
    try:
        user_id = request.session.get("user_id")
        return db.get_user(user_id) if user_id else None
    except Exception:
        return None


def _rate_team_summary(squad_data: dict) -> str:
    stats = tools.get_players_stats([p["element"] for p in squad_data["squad"]])
    manual = squad_data.get("picked_manually")
    lines = [
        f"Gameweek {squad_data['gameweek']} squad"
        + (
            " (picked by hand on the site, not from FPL - starting XI, captain, bank and free "
            "transfers aren't known, so judge the 15 as a whole and assume £0.0m in the bank):"
            if manual else ":"
        )
    ]
    for p in squad_data["squad"]:
        s = stats.get(p["element"], {})
        role = " (C)" if p["is_captain"] else " (VC)" if p["is_vice_captain"] else ""
        slot = "BENCH " if p["multiplier"] == 0 else ""
        xgi = (float(s.get("expected_goals") or 0) + float(s.get("expected_assists") or 0))
        line = (
            f"- {slot}{p['name']}{role} ({p['position']}, {p['team_short']}) £{p['price_m']}m | "
            f"form {s.get('form')}, {s.get('total_points')} pts, xGI {xgi:.2f}, "
            f"owned {s.get('selected_by_percent')}% | next: {p.get('next_fixture') or 'no fixture'}"
        )
        if p.get("status") != "a":
            line += f" | {p.get('news') or 'not fully fit'}"
        lines.append(line)
    if not manual:
        chips_left = [c["name"] for c in squad_data.get("chips", []) if not c["used"]]
        lines.append(f"Bank: £{squad_data['bank_m']}m | Free transfers: {squad_data.get('free_transfers')}")
        lines.append(f"Chips still available: {', '.join(chips_left) or 'none'}")
        lines.append(f"Overall rank: {squad_data.get('overall_rank')}")

    transfers = tools.get_transfer_candidates(squad_data["squad"], squad_data["bank_m"], squad_data["gameweek"])
    lines.append(
        "\nTransfer candidates - in form, fully fit, not owned, and affordable by selling the most "
        "expensive owned player in that position plus the bank (clubs already at 3 players excluded):"
    )
    for position in ("GKP", "DEF", "MID", "FWD"):
        for c in transfers["candidates"].get(position, []):
            xgi = float(c.get("expected_goals") or 0) + float(c.get("expected_assists") or 0)
            lines.append(
                f"- {c['web_name']} ({position}, {c['team_short']}) £{c['price_m']}m | form {c['form']}, "
                f"{c['total_points']} pts, xGI {xgi:.2f}, owned {c['selected_by_percent']}% | "
                f"next: {c.get('next_fixture') or 'no fixture'}"
            )
    return "\n".join(lines)


@app.post("/api/rate-team", response_model=RateTeamResponse)
def rate_team(req: RateTeamRequest, request: Request) -> RateTeamResponse:
    _require_not_in_maintenance()
    team_id_str = req.team_id.strip()
    if not team_id_str.isdigit() or len(team_id_str) > 10:
        raise HTTPException(400, "Enter your numeric FPL team ID.")
    if _is_bot_request(request):
        raise HTTPException(403, "Not available.")
    team_id = int(team_id_str)
    gameweek = _current_gameweek()

    cache_key = ("team", team_id, gameweek)
    cached = _rating_cache.get(cache_key)
    if cached:
        return RateTeamResponse(**cached, charged="cached")
    if req.cached_only:
        raise _rate_squad_expired()

    squad_data = tools.get_next_gameweek_squad(team_id)
    if "error" in squad_data:
        raise HTTPException(404, "Couldn't find that FPL team - check the team ID and try again.")
    return _rate_squad(squad_data, cache_key, {"team_id": team_id}, request)


# Screenshot upload for Rate My Team: phone visitors (most of the Instagram
# traffic) can't find their FPL Team ID - the app never shows it - and rarely
# finish picking 15 players by hand (~2% rated a team, 2026-12-17). A
# screenshot of the FPL app's pitch view is read by Claude, matched to real
# players and dropped into the picker to check, fix and rate. Reading is free
# (well under a cent); the rating itself is charged as usual.
SCREENSHOT_PER_IP_PER_DAY = 6
SCREENSHOT_GLOBAL_PER_DAY = 400
SCREENSHOT_MAX_BYTES = 5 * 1024 * 1024
_SCREENSHOT_TYPES = {"image/jpeg", "image/png", "image/webp"}


class ScreenshotRequest(BaseModel):
    image: str  # data URL: data:image/jpeg;base64,...


@app.post("/api/rate-team/screenshot")
def read_team_screenshot(req: ScreenshotRequest, request: Request) -> dict:
    _require_not_in_maintenance()
    if _is_bot_request(request):
        raise HTTPException(403, "Not available.")
    match = re.fullmatch(r"data:(image/[a-z]+);base64,([A-Za-z0-9+/=]+)", req.image.strip())
    if not match or match.group(1) not in _SCREENSHOT_TYPES:
        raise HTTPException(400, "Upload a screenshot image (JPG or PNG).")
    media_type, b64 = match.group(1), match.group(2)
    if len(b64) * 3 // 4 > SCREENSHOT_MAX_BYTES:
        raise HTTPException(400, "That image is too big - try a normal phone screenshot.")

    day = time.strftime("%Y-%m-%d", time.gmtime())
    shot_day = f"shot:{day}"
    ip_hash = hashlib.sha256(f"{day}:{_get_client_ip(request) or 'unknown'}".encode()).hexdigest()
    outcome = db.try_reserve(shot_day, ip_hash, SCREENSHOT_PER_IP_PER_DAY, SCREENSHOT_GLOBAL_PER_DAY)
    if outcome != "ok":
        raise HTTPException(429, "Too many screenshots today - pick your players below instead.")

    try:
        read = agent.read_squad_screenshot(b64, media_type)
    except Exception:
        db.try_release(shot_day, ip_hash)
        logger.exception("agent.read_squad_screenshot() failed")
        raise HTTPException(503, "Couldn't read the screenshot right now - pick your players below instead.")

    if not read.get("is_fpl_team") or not read.get("players"):
        raise HTTPException(
            422,
            "That doesn't look like an FPL team. Open the FPL app on Pick Team or Points, "
            "take a screenshot of the pitch, and upload that.",
        )
    result = tools.match_screenshot_players(read["players"])
    user = _optional_user(request)
    if not (user and user.get("is_admin")):
        db.log_action(
            "screenshot",
            f"{len(result['players'])}/15 players read",
            user_id=user["id"] if user else None,
            visitor_id=None if user else request.cookies.get("visitor_id"),
        )
    return result


@app.post("/api/rate-team/players", response_model=RateTeamResponse)
def rate_picked_players(req: RatePlayersRequest, request: Request) -> RateTeamResponse:
    _require_not_in_maintenance()
    if _is_bot_request(request):
        raise HTTPException(403, "Not available.")
    gameweek = _current_gameweek()
    players = sorted(set(req.players))

    cache_key = ("players", tuple(players), gameweek)
    cached = _rating_cache.get(cache_key)
    if cached:
        return RateTeamResponse(**cached, charged="cached")
    if req.cached_only:
        raise _rate_squad_expired()

    squad_data = tools.build_picked_squad(req.players)
    if "error" in squad_data:
        raise HTTPException(400, squad_data["error"])
    return _rate_squad(squad_data, cache_key, {"players": players}, request)


@app.get("/api/public/find-team")
def public_find_team(q: str = "") -> dict:
    """Rate My Team's "type your team or your name" search over the Lebanon
    league copy (see league_index) - read-only, local, no account needed."""
    return {"teams": league_index.search(q), "ready": league_index.is_ready()}


@app.get("/api/public/find-team/available")
def public_find_team_available(request: Request) -> dict:
    """Whether to show "Find your team by name" to this visitor: only if
    their country's league is copied (see league_index). Uses the country
    the visit beacon already saved for this visitor, looking the IP up only
    when there's none yet."""
    visitor_id = request.cookies.get("visitor_id")
    country = db.get_last_country(visitor_id) if visitor_id else None
    if country is None:
        country = _lookup_country(_get_client_ip(request))
    return {"available": league_index.covers_country(country), "country": country}


@app.get("/api/public/players")
def public_players(q: str = "", position: str | None = None) -> dict:
    # Read-only FPL player data from the shared bootstrap cache, for the
    # Rate My Team picker - no account needed.
    if position is not None and position not in tools.SQUAD_SHAPE:
        raise HTTPException(400, "Unknown position.")
    return {"players": tools.browse_players(q[:40], position)}


def _rate_squad(squad_data: dict, cache_key: tuple, identity: dict, request: Request) -> RateTeamResponse:
    """Charges for, rates and caches one squad - shared by the Team ID and
    picked-players endpoints. `identity` is what the response (and its share
    link) identifies the squad by. Payment is settled before the model call
    and refunded if it fails: admin and Golden rate free, otherwise the one
    free rating, otherwise RATE_CREDIT_COST credits (logged in) or a 402
    asking the visitor to sign up / buy credits."""
    user = _optional_user(request)
    visitor_id = request.cookies.get("visitor_id")
    free_subjects: list[str] = []
    rate_day = ip_hash = None

    if user and user.get("is_admin"):
        charged = "admin"
    elif user and db.user_is_golden(user["id"]):
        charged = "golden"
    else:
        free_subjects = ([f"u:{user['id']}"] if user else []) + ([f"v:{visitor_id}"] if visitor_id else [])
        if db.claim_free_rating(free_subjects):
            charged = "free"
            # The old daily caps now only guard free ratings - a cleared
            # cookie per rating shouldn't be a way to get unlimited free ones.
            day = time.strftime("%Y-%m-%d", time.gmtime())
            rate_day = f"rate:{day}"
            ip_hash = hashlib.sha256(f"{day}:{_get_client_ip(request) or 'unknown'}".encode()).hexdigest()
            if db.try_reserve(rate_day, ip_hash, RATE_PER_IP_PER_DAY, RATE_GLOBAL_PER_DAY) != "ok":
                db.release_free_rating(free_subjects)
                raise HTTPException(
                    429,
                    {"code": "signup_required", "message": "Today's free ratings are used up - sign up free to get credits for more."},
                )
        elif user:
            if not db.spend_credits(user["id"], RATE_CREDIT_COST):
                raise HTTPException(
                    402,
                    {
                        "code": "credits_required",
                        "message": "You've used your free rating. Get Golden for unlimited ratings, "
                        f"or use {RATE_CREDIT_COST} credit per rating.",
                    },
                )
            charged = "credit"
        else:
            raise HTTPException(
                402,
                {
                    "code": "signup_required",
                    "message": "You've used your free rating. Sign up free to rate again - "
                    f"new accounts get {db.SIGNUP_BONUS_CREDITS} free credits.",
                },
            )

    try:
        rating = agent.rate_team(_rate_team_summary(squad_data))
    except Exception:
        # Never charge for an error: give back whatever this rating took.
        if charged == "free":
            db.release_free_rating(free_subjects)
            db.try_release(rate_day, ip_hash)
        elif charged == "credit":
            db.add_credits(user["id"], RATE_CREDIT_COST)
        logger.exception("agent.rate_team() failed for %s", cache_key)
        raise HTTPException(503, "SIA is temporarily unavailable - please try again in a moment.")

    result = {
        **identity,
        "team_name": squad_data.get("team_name"),
        "gameweek": squad_data["gameweek"],
        **{k: rating[k] for k in ("score", "headline", "strengths", "weaknesses", "transfer_tip", "captain_pick")},
    }
    if len(_rating_cache) >= _RATE_CACHE_MAX:
        _rating_cache.clear()
    _rating_cache[cache_key] = result
    credits_left = db.get_credits(user["id"]) if user else None
    if charged != "admin":
        db.log_action(
            "rate_team",
            {"free": "free rating", "credit": f"{RATE_CREDIT_COST} credit", "golden": "Golden"}.get(charged, charged)
            + f" · scored {rating['score']}/10",
            user_id=user["id"] if user else None,
            visitor_id=None if user else visitor_id,
        )
    return RateTeamResponse(**result, charged=charged, credits_left=credits_left)


@app.get("/api/gameweek")
def gameweek_status() -> dict:
    result = tools.get_next_deadline()
    if "error" in result:
        raise HTTPException(404, result["error"])
    return result


@app.get("/api/news")
def news_feed() -> list[dict]:
    return tools.get_news_feed()


@app.get("/api/team-preview")
def team_preview(team_id: str) -> dict:
    """Public (pre-signup) lookup so a user can confirm the FPL team ID they're
    about to register really is theirs - no auth, since no account exists yet
    at this point in the signup flow."""
    if not team_id.strip().isdigit():
        raise HTTPException(400, "team_id must be numeric.")
    result = tools.get_team_preview(int(team_id))
    if "error" in result:
        raise HTTPException(404, result["error"])
    return result


@app.get("/api/my-squad")
def my_squad(
    team_id: str, gameweek: int | None = None, user: dict = Depends(auth.get_current_user)
) -> dict:
    if not team_id.strip().isdigit():
        raise HTTPException(400, "team_id must be numeric.")
    _require_own_team(user, team_id)

    result = tools.get_user_team(int(team_id), gameweek)
    if "error" in result:
        raise HTTPException(404, result["error"])
    return result


class DraftPick(BaseModel):
    element: int
    multiplier: int
    is_captain: bool
    is_vice_captain: bool


class DraftSaveRequest(BaseModel):
    team_id: str
    gameweek: int
    picks: list[DraftPick]
    bank_m: float


@app.get("/api/draft")
def get_draft(team_id: str, user: dict = Depends(auth.get_current_user)) -> dict:
    if not team_id.strip().isdigit():
        raise HTTPException(400, "team_id must be numeric.")
    _require_own_team(user, team_id)

    gameweek = _current_gameweek()
    # Derived fresh from the manager's actual transfer history each time (not
    # stored with the draft) - it reflects real play up to now, regardless of
    # what's been edited into this particular draft.
    free_transfers = tools.get_free_transfers(int(team_id))
    saved = db.get_draft(user["id"])
    # A draft saved for an earlier gameweek is stale once that gameweek has
    # moved on (real transfers may have happened on the official site since) -
    # only trust it as "the plan" if it's still for the current next gameweek.
    if saved and saved["team_id"] == team_id and saved["gameweek"] == gameweek:
        squad, _ = tools.resolve_picks(saved["picks"])
        return {
            "team_id": saved["team_id"],
            "gameweek": saved["gameweek"],
            "total_budget_m": saved["total_budget_m"],
            "bank_m": saved["bank_m"],
            "squad": squad,
            "saved": True,
            "chips": tools.get_chip_status(int(team_id)),
            "free_transfers": free_transfers,
        }

    # No saved draft yet (or it's for a different team, or stale for an earlier
    # gameweek) - start from the live squad, but the draft is "for" the next
    # upcoming gameweek, not the last locked one - this must match
    # _current_gameweek() so free-advice usage shares one pool.
    live = tools.get_user_team(int(team_id), fixture_gameweek=gameweek)
    if "error" in live:
        raise HTTPException(404, live["error"])
    # Strip last gameweek's live points - they're from a match already played,
    # not relevant to a squad that's carried forward unchanged as next week's plan.
    squad = [
        {k: v for k, v in p.items() if k not in ("gw_points", "gw_points_scored", "gw_points_breakdown")}
        for p in live["squad"]
    ]
    return {
        "team_id": team_id,
        "gameweek": gameweek,
        "total_budget_m": live["total_budget_m"],
        "bank_m": live["bank_m"],
        "squad": squad,
        "saved": False,
        "chips": live["chips"],
        "free_transfers": free_transfers,
    }


@app.post("/api/draft")
def save_draft(req: DraftSaveRequest, user: dict = Depends(auth.get_current_user)) -> dict:
    if not req.team_id.strip().isdigit():
        raise HTTPException(400, "team_id must be numeric.")
    _require_own_team(user, req.team_id)
    if len(req.picks) != 15:
        raise HTTPException(400, "A draft must have exactly 15 picks.")

    starters = [p for p in req.picks if p.multiplier >= 1]
    bench = [p for p in req.picks if p.multiplier == 0]
    if len(starters) != 11 or len(bench) != 4:
        raise HTTPException(400, "Must have exactly 11 starters and 4 bench players.")
    if sum(p.is_captain for p in starters) != 1 or sum(p.is_vice_captain for p in starters) != 1:
        raise HTTPException(400, "Exactly one captain and one vice-captain are required among starters.")

    existing = db.get_draft(user["id"])
    if existing and existing["team_id"] == req.team_id:
        total_budget_m = existing["total_budget_m"]
    else:
        live = tools.get_user_team(int(req.team_id))
        if "error" in live:
            raise HTTPException(404, live["error"])
        total_budget_m = live["total_budget_m"]

    picks_raw = [p.model_dump() for p in req.picks]
    squad, squad_value_now = tools.resolve_picks(picks_raw)
    if len(squad) != 15:
        raise HTTPException(400, "One or more player IDs were not recognized.")

    starting_outfield = [p for p in squad if p["multiplier"] >= 1 and p["position"] != "GKP"]
    def_count = sum(1 for p in starting_outfield if p["position"] == "DEF")
    mid_count = sum(1 for p in starting_outfield if p["position"] == "MID")
    fwd_count = sum(1 for p in starting_outfield if p["position"] == "FWD")
    if not (3 <= def_count <= 5 and 2 <= mid_count <= 5 and 1 <= fwd_count <= 3):
        raise HTTPException(
            400,
            f"Invalid formation ({def_count} DEF / {mid_count} MID / {fwd_count} FWD). "
            "Valid range is 3-5 DEF, 2-5 MID, 1-3 FWD.",
        )

    squad_value_m = squad_value_now / 10
    total = round(squad_value_m + req.bank_m, 1)
    if total > total_budget_m + 0.05:
        raise HTTPException(
            400, f"Over budget: squad (£{squad_value_m}m) + bank (£{req.bank_m}m) exceeds your £{total_budget_m}m limit."
        )

    db.save_draft(
        user["id"], req.team_id, req.gameweek, total_budget_m,
        {"picks": picks_raw, "bank_m": req.bank_m},
    )
    return {"saved": True, "squad_value_m": squad_value_m, "bank_m": req.bank_m, "total_budget_m": total_budget_m}


@app.get("/api/players/search")
def search_players_endpoint(
    q: str, position: str | None = None, user: dict = Depends(auth.get_current_user)
) -> dict:
    result = tools.search_players(q, limit=15)
    players = result.get("players", [])
    if position:
        players = [p for p in players if p["position"] == position]
    return {"players": players[:8]}


class DraftAdviceRequest(BaseModel):
    team_id: str
    gameweek: int
    picks: list[DraftPick]
    bank_m: float


class DraftAdviceResponse(BaseModel):
    summary: str
    proposed_squad: list[dict]
    changes_count: int
    credits: int


def _draft_summary(squad: list[dict], bank_m: float) -> str:
    starters = [p for p in squad if p["multiplier"] >= 1]
    bench = [p for p in squad if p["multiplier"] == 0]
    lines = ["Starting XI:"]
    for p in starters:
        tag = " (C)" if p["is_captain"] else " (VC)" if p["is_vice_captain"] else ""
        lines.append(f"- {p['name']} ({p['position']}, {p['team_short']}) £{p['price_m']}m{tag}")
    lines.append("Bench:")
    for p in bench:
        lines.append(f"- {p['name']} ({p['position']}, {p['team_short']}) £{p['price_m']}m")
    lines.append(f"Bank: £{bank_m}m")
    return "\n".join(lines)


def _find_in_squad(squad: list[dict], name: str) -> dict | None:
    name_l = (name or "").lower().strip()
    if not name_l:
        return None
    for p in squad:
        if name_l in p["name"].lower() or p["name"].lower() in name_l:
            return p
    return None


@app.post("/api/draft/advice", response_model=DraftAdviceResponse)
def draft_advice(req: DraftAdviceRequest, user: dict = Depends(auth.get_current_user)) -> DraftAdviceResponse:
    _require_not_in_maintenance()
    if not req.team_id.strip().isdigit():
        raise HTTPException(400, "team_id must be numeric.")
    _require_own_team(user, req.team_id)

    gameweek = req.gameweek
    is_admin = user.get("is_admin")
    if not is_admin:
        # Draft review always costs credits - it doesn't share the free weekly
        # allowance that chat-delivered advice verdicts get (see /api/chat).
        if db.get_credits(user["id"]) < ADVICE_CREDIT_COST:
            raise HTTPException(
                402,
                f"Draft review costs {ADVICE_CREDIT_COST} credits - buy more above.",
            )
        db.spend_credits(user["id"], ADVICE_CREDIT_COST)

    picks_raw = [p.model_dump() for p in req.picks]
    squad, _ = tools.resolve_picks(picks_raw)
    summary_text = _draft_summary(squad, req.bank_m)
    try:
        result = agent.get_draft_advice_structured(req.team_id, gameweek, summary_text, user_id=user["id"])
    except Exception:
        # Same rationale as /api/chat's try/except - and refund the credits
        # already spent above, since the user got nothing for them.
        logger.exception("agent.get_draft_advice_structured() failed for user_id=%s", user["id"])
        if not is_admin:
            db.add_credits(user["id"], ADVICE_CREDIT_COST)
        raise HTTPException(503, "SIA is temporarily unavailable - please try again in a moment.")
    if not is_admin:
        db.log_action("draft_review", f"{ADVICE_CREDIT_COST} credits", user_id=user["id"])

    proposed = [dict(p) for p in squad]
    changes_count = 0
    for change in result.get("changes", []):
        target = _find_in_squad(proposed, change.get("out_web_name", ""))
        if not target:
            continue
        candidates = tools.search_players(change.get("in_web_name", ""), limit=1).get("players", [])
        if not candidates or candidates[0]["position"] != target["position"]:
            continue
        new_player = candidates[0]
        idx = next(i for i, p in enumerate(proposed) if p["element"] == target["element"])
        proposed[idx] = {
            **target,
            "element": new_player["id"],
            "name": new_player["web_name"],
            "team_short": new_player.get("team_short"),
            "team_code": new_player.get("team_code"),
            "price_m": new_player["price_m"],
            "price_change_m": 0,
            "status": new_player.get("status"),
            "chance_of_playing_next_round": new_player.get("chance_of_playing_next_round"),
            "news": new_player.get("news"),
            "next_fixture": None,
            "swapped": True,
        }
        changes_count += 1

    cap = _find_in_squad(proposed, result.get("captain_web_name", ""))
    cap_element = cap["element"] if cap else None
    vice = _find_in_squad(proposed, result.get("vice_web_name", ""))
    vice_element = vice["element"] if vice else None
    for p in proposed:
        if p["multiplier"] >= 1:
            p["is_captain"] = p["element"] == cap_element
            p["is_vice_captain"] = p["element"] == vice_element
        else:
            p["is_captain"] = False
            p["is_vice_captain"] = False

    return DraftAdviceResponse(
        summary=result.get("summary", ""),
        proposed_squad=proposed,
        changes_count=changes_count,
        credits=db.get_credits(user["id"]),
    )


class AdminUserUsage(BaseModel):
    id: int
    email: str
    created_at: str
    is_admin: bool
    team_id: str | None
    team_name: str | None
    manager_name: str | None
    free_transfers: int | None
    is_golden: bool
    golden_until: str | None
    credits: int
    lifetime_credits_spent: int
    credits_purchased: int
    input_tokens: int
    output_tokens: int
    call_count: int
    api_cost_usd: float
    revenue_usd: float
    credit_value_usd: float


# Rough blended $/credit across the three packs - only used to put a dollar figure
# on credits redeemed that were never actually paid for (signup/referral bonuses),
# for comparison against real API cost. Actual income uses real Whish Pay amounts
# (db.record_purchase), not this estimate.
_CREDIT_PRICED_PACKS = [p for p in billing.CREDIT_PACKS.values() if p["credits"]]  # Golden Pass has none
_CREDIT_USD_RATE = sum(p["amount_cents"] / 100 / p["credits"] for p in _CREDIT_PRICED_PACKS) / len(_CREDIT_PRICED_PACKS)


@app.get("/api/admin/activity")
def admin_activity(admin: dict = Depends(require_admin)) -> dict:
    """Newest sign-ups and purchases for the notification box on /admin.
    Purchases are labelled with their pack where the credits + price match
    one of today's packs (older packs fall back to "N credits")."""
    labels = {(p["credits"], p["amount_cents"]): p["label"] for p in billing.CREDIT_PACKS.values()}
    events = db.get_recent_activity()
    for e in events:
        if e["type"] == "purchase":
            e["pack"] = labels.get((e["credits"], e["amount_cents"]), f"{e['credits']} credits")
            e["amount_usd"] = round(e["amount_cents"] / 100, 2)
    return {"events": events}


@app.get("/api/admin/usage")
def admin_usage(admin: dict = Depends(require_admin)) -> list[AdminUserUsage]:
    rows = db.get_usage_summary()
    out = []
    for r in rows:
        api_cost = sum(
            agent.api_cost_usd(
                m["model"], m["input_tokens"], m["output_tokens"],
                m.get("cache_read_tokens") or 0, m.get("cache_write_tokens") or 0,
            )
            for m in r["tokens_by_model"]
        )
        team_name = manager_name = None
        free_transfers = None
        if r["team_id"]:
            preview = tools.get_team_preview(int(r["team_id"]))
            team_name = preview.get("team_name")
            manager_name = preview.get("manager_name")
            free_transfers = tools.get_free_transfers(int(r["team_id"]))
        out.append(
            AdminUserUsage(
                **{k: r[k] for k in ("id", "email", "created_at", "is_admin", "team_id", "is_golden",
                                      "golden_until", "credits", "lifetime_credits_spent", "credits_purchased",
                                      "input_tokens", "output_tokens", "call_count")},
                team_name=team_name,
                manager_name=manager_name,
                free_transfers=free_transfers,
                api_cost_usd=round(api_cost, 4),
                revenue_usd=round(r["revenue_cents"] / 100, 4),
                credit_value_usd=round(r["lifetime_credits_spent"] * _CREDIT_USD_RATE, 4),
            )
        )
    return out


@app.get("/api/admin/research")
def admin_research(admin: dict = Depends(require_admin)) -> dict:
    """SIA's latest gameweek research briefing, for the admin page, plus
    whether a run is going now and the last failure, if any."""
    cached = db.get_page_cache(agent.GW_RESEARCH_CACHE_KEY)
    status = dict(_research_status)
    if cached is None:
        return {"gameweek": None, **status}
    return {
        "gameweek": cached["gameweek"],
        "generated_at": cached["generated_at"],
        "runs": cached["content"].get("runs", 1),
        "summary": cached["content"].get("summary", ""),
        "items": cached["content"].get("items", []),
        **status,
    }


@app.post("/api/admin/research/run")
def admin_run_research(admin: dict = Depends(require_admin)) -> dict:
    """The admin's "Research now": runs SIA's gameweek research in the
    background right away (one at a time)."""
    if _research_lock.locked():
        return {"started": False, "reason": "already running"}
    next_deadline = tools.get_next_deadline()
    if "error" in next_deadline:
        raise HTTPException(503, "Couldn't read the next FPL deadline.")
    threading.Thread(
        target=_refresh_research_if_due, args=(next_deadline,), kwargs={"force": True},
        daemon=True, name="research-now",
    ).start()
    return {"started": True}


@app.get("/api/admin/visitors")
def admin_visitors(days: int = 30, country: str | None = None, admin: dict = Depends(require_admin)) -> dict:
    return {
        **db.get_visitor_stats(days=days, country=country),
        "funnel": db.get_funnel_stats(days=days, country=country),
        "by_source": db.get_source_stats(days=days, country=country),
    }


@app.post("/api/admin/visitors/clear-mine")
def clear_my_visits(request: Request, admin: dict = Depends(require_admin)) -> dict:
    """Wipes the current browser's own visitor_id from the stats - for
    clearing out an admin's own dev/testing traffic. Going forward, an admin
    session's page views aren't logged at all (see /api/visit), so
    this is only needed once to clean up whatever was already recorded."""
    visitor_id = request.cookies.get("visitor_id")
    if not visitor_id:
        return {"deleted": 0}
    return {"deleted": db.delete_visits_for_visitor(visitor_id)}


class MaintenanceModeRequest(BaseModel):
    enabled: bool


@app.get("/api/admin/maintenance")
def get_maintenance_mode(admin: dict = Depends(require_admin)) -> dict:
    return {"enabled": _maintenance_mode}


@app.post("/api/admin/maintenance")
def set_maintenance_mode(req: MaintenanceModeRequest, admin: dict = Depends(require_admin)) -> dict:
    global _maintenance_mode
    _maintenance_mode = req.enabled
    return {"enabled": _maintenance_mode}


class AdminSetCreditsRequest(BaseModel):
    user_id: int
    credits: int


@app.post("/api/admin/credits")
def admin_set_credits(req: AdminSetCreditsRequest, admin: dict = Depends(require_admin)) -> dict:
    if req.credits < 0:
        raise HTTPException(400, "Credits can't be negative.")
    if db.get_user(req.user_id) is None:
        raise HTTPException(404, "No such user.")
    db.set_credits(req.user_id, req.credits)
    return db.get_user_row(req.user_id)


class AdminSetTeamIdRequest(BaseModel):
    user_id: int
    team_id: str | None = None


@app.post("/api/admin/team-id")
def admin_set_team_id(req: AdminSetTeamIdRequest, admin: dict = Depends(require_admin)) -> dict:
    team_id = req.team_id.strip() if req.team_id else None
    if team_id is not None and not team_id.isdigit():
        raise HTTPException(400, "team_id must be numeric.")
    if db.get_user(req.user_id) is None:
        raise HTTPException(404, "No such user.")
    try:
        db.set_team_id(req.user_id, team_id)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return db.get_user(req.user_id)


class CreatePromoCodeRequest(BaseModel):
    credits: int


@app.post("/api/admin/promo-codes")
def admin_create_promo_code(req: CreatePromoCodeRequest, admin: dict = Depends(require_admin)) -> dict:
    if req.credits <= 0:
        raise HTTPException(400, "Credits must be positive.")
    code = db.create_promo_code(req.credits, admin["id"])
    return {"code": code, "credits": req.credits}


@app.get("/api/admin/promo-codes")
def admin_list_promo_codes(admin: dict = Depends(require_admin)) -> list[dict]:
    return db.list_promo_codes()


@app.delete("/api/admin/promo-codes/{code}")
def admin_delete_promo_code(code: str, admin: dict = Depends(require_admin)) -> dict:
    if not db.delete_promo_code(code):
        raise HTTPException(404, "No such promo code.")
    return {"deleted": True}


class RedeemPromoCodeRequest(BaseModel):
    code: str


@app.post("/api/redeem-promo")
def redeem_promo_code(req: RedeemPromoCodeRequest, user: dict = Depends(auth.get_current_user)) -> dict:
    try:
        credits = db.redeem_promo_code(req.code, user["id"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not user.get("is_admin"):
        db.log_action("promo", f"+{credits} credits", user_id=user["id"])
    return {"credits_added": credits, "credits": db.get_credits(user["id"])}


app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

_asset_version_cache: dict[str, str] = {}


def _asset_version(filename: str) -> str:
    """Short content hash used to cache-bust /static/<filename> references in
    the served HTML, so a deploy's CSS/JS changes take effect for visitors
    immediately instead of waiting on each browser's own cache to expire."""
    cached = _asset_version_cache.get(filename)
    if cached is not None:
        return cached
    digest = hashlib.md5((FRONTEND_DIR / filename).read_bytes()).hexdigest()[:8]
    _asset_version_cache[filename] = digest
    return digest


def _render_page(html_filename: str, *asset_filenames: str) -> HTMLResponse:
    html = (FRONTEND_DIR / html_filename).read_text(encoding="utf-8")
    for asset in asset_filenames:
        html = html.replace(f'/static/{asset}"', f'/static/{asset}?v={_asset_version(asset)}"')
    return HTMLResponse(html)


@app.get("/robots.txt")
def robots_txt() -> PlainTextResponse:
    return PlainTextResponse((FRONTEND_DIR / "robots.txt").read_text(encoding="utf-8"))


@app.get("/sitemap.xml")
def sitemap_xml() -> Response:
    return Response((FRONTEND_DIR / "sitemap.xml").read_text(encoding="utf-8"), media_type="application/xml")


@app.get("/google7b01a54d3d9874e5.html")
def google_site_verification() -> PlainTextResponse:
    # Google Search Console domain-ownership check - must be served at this
    # exact root path with this exact content for verification to pass.
    return PlainTextResponse((FRONTEND_DIR / "google7b01a54d3d9874e5.html").read_text(encoding="utf-8"))


# AI-written content for /captain-picks and /differentials (and their JSON
# twins). Generating it takes Claude 40-60s, which used to land on whichever
# visitor - or search crawler - first hit an empty or expired in-memory cache,
# including right after every deploy. Now it lives in the database (survives
# deploys), stale content is served instantly while a fresh copy is written in
# the background, and _keep_picks_warm refreshes it before visitors notice.
_PICKS_CACHE_TTL_SECONDS = 12 * 60 * 60  # regenerate at most twice a day, or on gameweek rollover
_PICKS_WARM_INTERVAL_SECONDS = 10 * 60
_PICKS_GENERATORS = {
    "captain_picks": agent.get_captain_picks_content,
    "differentials": agent.get_differentials_content,
}
_picks_locks = {key: threading.Lock() for key in _PICKS_GENERATORS}


def _captain_picks_still_fresh(content: dict) -> bool:
    """False if any picked player has since become doubtful/injured/suspended/
    unavailable - an injury update should knock a pick off the page right
    away rather than wait out the full cache TTL."""
    element_ids = [p["element"] for p in content.get("picks", []) if "element" in p]
    if not element_ids:
        return True
    statuses = tools.get_players_status(element_ids)
    return all(statuses.get(eid) == "a" for eid in element_ids)


def _without_unavailable_picks(content: dict) -> dict:
    """Stale content shown while a refresh runs still drops any pick who has
    since been flagged, so an injured player never stays on the page."""
    element_ids = [p["element"] for p in content.get("picks", []) if "element" in p]
    statuses = tools.get_players_status(element_ids)
    picks = [p for p in content.get("picks", []) if "element" not in p or statuses.get(p["element"]) == "a"]
    return {**content, "picks": picks}


def _picks_need_refresh(cached: dict | None, gameweek: int) -> bool:
    return (
        cached is None
        or cached["gameweek"] != gameweek
        or time.time() - cached["generated_at"] >= _PICKS_CACHE_TTL_SECONDS
        or not _captain_picks_still_fresh(cached["content"])
    )


def _regenerate_picks(key: str, gameweek: int) -> dict:
    """Generates and stores fresh content for `key`, at most one run per key
    at a time - a caller arriving mid-run waits for it and reuses its result
    rather than paying for a second Claude call."""
    with _picks_locks[key]:
        cached = db.get_page_cache(key)
        if not _picks_need_refresh(cached, gameweek):
            return cached["content"]
        content = _PICKS_GENERATORS[key](gameweek)
        db.set_page_cache(key, gameweek, time.time(), content)
        return content


def _refresh_picks_in_background(key: str, gameweek: int) -> None:
    if _picks_locks[key].locked():
        return  # already being refreshed

    def run() -> None:
        try:
            _regenerate_picks(key, gameweek)
        except Exception:
            logger.exception("Background %s refresh failed for GW%s", key, gameweek)

    threading.Thread(target=run, daemon=True, name=f"refresh-{key}").start()


def _get_picks_cached(key: str, gameweek: int) -> dict:
    cached = db.get_page_cache(key)
    if cached is not None and cached["gameweek"] == gameweek:
        if _picks_need_refresh(cached, gameweek):
            _refresh_picks_in_background(key, gameweek)
            return _without_unavailable_picks(cached["content"])
        return cached["content"]
    # Nothing for this gameweek yet (the very first run, or a gameweek
    # rollover the warmer hasn't reached) - last week's picks would be wrong,
    # so this one request has to wait for fresh content.
    return _regenerate_picks(key, gameweek)


# SIA's gameweek research (agent.get_gameweek_research): once when a new
# gameweek opens, then daily, then every few hours in the last day before
# the deadline when press conferences and team news land. Capped per
# gameweek - each run is one Opus call with up to 8 web searches (~$0.40).
RESEARCH_REFRESH_SECONDS = 24 * 3600
RESEARCH_FINAL_WINDOW_SECONDS = 30 * 3600
RESEARCH_FINAL_REFRESH_SECONDS = 6 * 3600
RESEARCH_MAX_RUNS_PER_GAMEWEEK = 5
RESEARCH_RETRY_AFTER_FAILURE_SECONDS = 30 * 60
_research_last_failure = 0.0


def _research_due(cached: dict | None, gameweek: int, deadline_ts: float, now: float) -> bool:
    if now >= deadline_ts:
        return False
    if cached is None or cached["gameweek"] != gameweek:
        return True
    if cached["content"].get("runs", 1) >= RESEARCH_MAX_RUNS_PER_GAMEWEEK:
        return False
    age = now - cached["generated_at"]
    if age >= RESEARCH_REFRESH_SECONDS:
        return True
    return deadline_ts - now <= RESEARCH_FINAL_WINDOW_SECONDS and age >= RESEARCH_FINAL_REFRESH_SECONDS


# What the admin research box shows while a run is going or after one failed
# - server logs aren't easy to reach, so failures are surfaced there.
_research_lock = threading.Lock()
_research_status: dict = {"running_since": None, "last_error": None, "last_error_at": None}


def _refresh_research_if_due(next_deadline: dict, force: bool = False) -> None:
    """force: the admin's "Research now" - skips the schedule (not the lock)."""
    global _research_last_failure
    now = time.time()
    if not force and now - _research_last_failure < RESEARCH_RETRY_AFTER_FAILURE_SECONDS:
        return
    gameweek = next_deadline["id"]
    deadline_ts = datetime.fromisoformat(next_deadline["deadline_time"].replace("Z", "+00:00")).timestamp()
    cached = db.get_page_cache(agent.GW_RESEARCH_CACHE_KEY)
    if not force and not _research_due(cached, gameweek, deadline_ts, now):
        return
    if not _research_lock.acquire(blocking=False):
        return  # a run is already going
    _research_status["running_since"] = now
    try:
        content = agent.get_gameweek_research(gameweek, next_deadline["deadline_time"])
    except Exception as exc:
        _research_last_failure = now
        _research_status["last_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        _research_status["last_error_at"] = time.time()
        logger.exception("Gameweek research failed for GW%s", gameweek)
        return
    finally:
        _research_status["running_since"] = None
        _research_lock.release()
    _research_status["last_error"] = None
    previous_runs = cached["content"].get("runs", 1) if cached and cached["gameweek"] == gameweek else 0
    content["runs"] = previous_runs + 1
    db.set_page_cache(agent.GW_RESEARCH_CACHE_KEY, gameweek, time.time(), content)
    logger.info("Gameweek research stored for GW%s (run %s, %s items)", gameweek, content["runs"], len(content.get("items", [])))


def _keep_picks_warm() -> None:
    """Runs for the life of the process (started from _lifespan): every few
    minutes, generates picks content that's missing or for a past gameweek -
    the only cases where a visitor would otherwise have to wait. Expiry and
    newly flagged players are left to the visit-triggered background refresh
    in _get_picks_cached, so idle hours don't pay for Claude calls nobody sees."""
    while True:
        try:
            next_deadline = tools.get_next_deadline()
            if "error" not in next_deadline:
                gameweek = next_deadline["id"]
                # Research first, so a new gameweek's picks pages are written from it.
                _refresh_research_if_due(next_deadline)
                for key in _PICKS_GENERATORS:
                    cached = db.get_page_cache(key)
                    if cached is not None and cached["gameweek"] == gameweek:
                        continue
                    try:
                        _regenerate_picks(key, gameweek)
                    except Exception:
                        logger.exception("Warming %s failed for GW%s", key, gameweek)
        except Exception:
            logger.exception("Picks warmer couldn't read the next deadline")
        time.sleep(_PICKS_WARM_INTERVAL_SECONDS)


def _get_captain_picks_cached(gameweek: int) -> dict:
    return _get_picks_cached("captain_picks", gameweek)


@app.get("/captain-picks")
def captain_picks_page() -> HTMLResponse:
    gameweek = _current_gameweek()
    try:
        content = _get_captain_picks_cached(gameweek)
    except Exception:
        # Best-effort public content page - if generation fails, still show a
        # usable page pointing people at the real (logged-in) chat instead of
        # a bare error. Still logged - silently swallowing this is how an
        # empty Anthropic credit balance went unnoticed (2026-10-26).
        logger.exception("Captain picks generation failed for GW%s", gameweek)
        content = {"intro": "", "picks": []}

    intro = html.escape(content.get("intro") or "")
    picks = content.get("picks") or []

    if picks:
        cards = "\n".join(
            f"""      <div class="captain-pick-card">
        <div class="captain-pick-rank">#{i + 1}</div>
        <div class="captain-pick-body">
          <div class="captain-pick-name">{'<span class="captain-pick-c-badge" title="Top captain pick">C</span> ' if i == 0 else ""}{html.escape(p.get("web_name", ""))}
            <span class="captain-pick-meta">{html.escape(p.get("position", ""))} · {html.escape(p.get("team_short", ""))} · £{p.get("price_m", 0)}m · {html.escape(p.get("opponent", ""))}</span>
          </div>
          <p class="captain-pick-reason">{html.escape(p.get("reason", ""))}</p>
        </div>
      </div>"""
            for i, p in enumerate(picks)
        )
    else:
        cards = '      <p class="captain-picks-empty">Picks for this gameweek are being put together - check back shortly.</p>'

    beacon = _visit_beacon_script("/captain-picks")
    page_title = f"Gameweek {gameweek} Captain Picks - Fantasy Coach"
    page_description = (
        f"SIA's top 5 FPL captain picks for Gameweek {gameweek}, backed by real stats - "
        "form, fixtures, and price. Free AI-powered Fantasy Premier League advice."
    )
    html_out = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <link rel="icon" type="image/png" href="/static/favicon.png?v={_asset_version("favicon.png")}" />
  <title>{html.escape(page_title)}</title>
  <meta name="description" content="{html.escape(page_description)}" />
  <link rel="canonical" href="https://fantasycoach.org/captain-picks" />
  <meta property="og:type" content="article" />
  <meta property="og:site_name" content="Fantasy Coach" />
  <meta property="og:title" content="{html.escape(page_title)}" />
  <meta property="og:description" content="{html.escape(page_description)}" />
  <meta property="og:url" content="https://fantasycoach.org/captain-picks" />
  <meta property="og:image" content="https://fantasycoach.org/static/og-image.png" />
  <meta property="og:image:width" content="1200" />
  <meta property="og:image:height" content="630" />
  <meta name="twitter:card" content="summary_large_image" />
  <meta name="twitter:image" content="https://fantasycoach.org/static/og-image.png" />
  <meta name="twitter:title" content="{html.escape(page_title)}" />
  <meta name="twitter:description" content="{html.escape(page_description)}" />
  <link rel="stylesheet" href="/static/style.css?v={_asset_version("style.css")}" />
</head>
<body>
  <div class="pricing-page">
    <a href="/" class="pricing-back-link">← Back to app</a>
    <header class="pricing-header">
      <img src="/static/logo.jpg?v={_asset_version("logo.jpg")}" alt="Fantasy Coach" class="site-logo" />
      <h1>Gameweek {gameweek} FPL Captain Picks</h1>
      <p class="subtitle">{intro or "SIA's top captain picks for the upcoming gameweek, backed by real stats."}</p>
      <a href="https://www.instagram.com/fantasy.coach.ai/" target="_blank" rel="noopener" class="social-link">
        <svg class="social-link-icon" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <rect x="2" y="2" width="20" height="20" rx="5" ry="5"></rect>
          <path d="M16 11.37A4 4 0 1 1 12.63 8 4 4 0 0 1 16 11.37z"></path>
          <line x1="17.5" y1="6.5" x2="17.51" y2="6.5"></line>
        </svg>
        Follow on Instagram
      </a>
      <a href="https://x.com/fantasycoachai" target="_blank" rel="noopener" class="social-link">
        <svg class="social-link-icon" viewBox="0 0 24 24" width="14" height="14" fill="currentColor">
          <path d="M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z"></path>
        </svg>
        Follow on X
      </a>
      <a href="https://t.me/fantasycoachai" target="_blank" rel="noopener" class="social-link">
        <svg class="social-link-icon" viewBox="0 0 24 24" width="15" height="15" fill="currentColor">
          <path d="M11.944 0A12 12 0 0 0 0 12a12 12 0 0 0 12 12 12 12 0 0 0 12-12A12 12 0 0 0 12 0a12 12 0 0 0-.056 0zm4.962 7.224c.1-.002.321.023.465.14a.506.506 0 0 1 .171.325c.016.093.036.306.02.472-.18 1.898-.962 6.502-1.36 8.627-.168.9-.499 1.201-.82 1.23-.696.065-1.225-.46-1.9-.902-1.056-.693-1.653-1.124-2.678-1.8-1.185-.78-.417-1.21.258-1.91.177-.184 3.247-2.977 3.307-3.23.007-.032.014-.15-.056-.212s-.174-.041-.249-.024c-.106.024-1.793 1.14-5.061 3.345-.48.33-.913.49-1.302.48-.428-.008-1.252-.241-1.865-.44-.752-.245-1.349-.374-1.297-.789.027-.216.325-.437.893-.663 3.498-1.524 5.83-2.529 6.998-3.014 3.332-1.386 4.025-1.627 4.476-1.635z"></path>
        </svg>
        Join our Telegram
      </a>
    </header>

    <div class="captain-picks-list">
{cards}
    </div>

    <p class="content-crosslink"><a href="/differentials">→ This gameweek's differential picks (under 10% owned)</a></p>
    <p class="content-crosslink"><a href="/rate-my-team">→ Rate your own FPL team out of 10 - first rating free, no signup</a></p>
    <a href="/" class="pricing-cta">Get personalized advice for your own squad - free →</a>

    <p class="disclaimer pricing-disclaimer">
      Fantasy Coach is an independent tool, not affiliated with or endorsed by the Premier League
      or Fantasy Premier League. All advice is AI-generated from public data and may be wrong or
      out of date. It's informational only, not a guarantee of results - you make your own FPL
      decisions, and this site and its operator accept no responsibility for points, rank, or any
      other outcome from following it.
    </p>
  </div>
  {beacon}
</body>
</html>
"""
    return HTMLResponse(html_out)


def _get_differentials_cached(gameweek: int) -> dict:
    # Same cache, refresh and injury rules as the captain picks - a
    # low-ownership pick going injured/suspended should leave the page too.
    return _get_picks_cached("differentials", gameweek)


@app.get("/differentials")
def differentials_page() -> HTMLResponse:
    gameweek = _current_gameweek()
    try:
        content = _get_differentials_cached(gameweek)
    except Exception:
        logger.exception("Differentials generation failed for GW%s", gameweek)
        content = {"intro": "", "picks": []}

    intro = html.escape(content.get("intro") or "")
    picks = content.get("picks") or []

    if picks:
        cards = "\n".join(
            f"""      <div class="captain-pick-card">
        <div class="captain-pick-rank">#{i + 1}</div>
        <div class="captain-pick-body">
          <div class="captain-pick-name">{html.escape(p.get("web_name", ""))}
            <span class="captain-pick-meta">{html.escape(p.get("position", ""))} · {html.escape(p.get("team_short", ""))} · £{p.get("price_m", 0)}m · {p.get("ownership_percent", 0)}% owned · {html.escape(p.get("opponent", ""))}</span>
          </div>
          <p class="captain-pick-reason">{html.escape(p.get("reason", ""))}</p>
        </div>
      </div>"""
            for i, p in enumerate(picks)
        )
    else:
        cards = '      <p class="captain-picks-empty">Picks for this gameweek are being put together - check back shortly.</p>'

    beacon = _visit_beacon_script("/differentials")
    page_title = f"Gameweek {gameweek} FPL Differentials - Fantasy Coach"
    page_description = (
        f"SIA's top 5 FPL differential picks for Gameweek {gameweek} - low-ownership players "
        "with strong underlying stats. Free AI-powered Fantasy Premier League advice."
    )
    html_out = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <link rel="icon" type="image/png" href="/static/favicon.png?v={_asset_version("favicon.png")}" />
  <title>{html.escape(page_title)}</title>
  <meta name="description" content="{html.escape(page_description)}" />
  <link rel="canonical" href="https://fantasycoach.org/differentials" />
  <meta property="og:type" content="article" />
  <meta property="og:site_name" content="Fantasy Coach" />
  <meta property="og:title" content="{html.escape(page_title)}" />
  <meta property="og:description" content="{html.escape(page_description)}" />
  <meta property="og:url" content="https://fantasycoach.org/differentials" />
  <meta property="og:image" content="https://fantasycoach.org/static/og-image.png" />
  <meta property="og:image:width" content="1200" />
  <meta property="og:image:height" content="630" />
  <meta name="twitter:card" content="summary_large_image" />
  <meta name="twitter:image" content="https://fantasycoach.org/static/og-image.png" />
  <meta name="twitter:title" content="{html.escape(page_title)}" />
  <meta name="twitter:description" content="{html.escape(page_description)}" />
  <link rel="stylesheet" href="/static/style.css?v={_asset_version("style.css")}" />
</head>
<body>
  <div class="pricing-page">
    <a href="/" class="pricing-back-link">← Back to app</a>
    <header class="pricing-header">
      <img src="/static/logo.jpg?v={_asset_version("logo.jpg")}" alt="Fantasy Coach" class="site-logo" />
      <h1>Gameweek {gameweek} FPL Differentials</h1>
      <p class="subtitle">{intro or "SIA's top low-ownership picks for the upcoming gameweek, backed by real stats."}</p>
      <a href="https://www.instagram.com/fantasy.coach.ai/" target="_blank" rel="noopener" class="social-link">
        <svg class="social-link-icon" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <rect x="2" y="2" width="20" height="20" rx="5" ry="5"></rect>
          <path d="M16 11.37A4 4 0 1 1 12.63 8 4 4 0 0 1 16 11.37z"></path>
          <line x1="17.5" y1="6.5" x2="17.51" y2="6.5"></line>
        </svg>
        Follow on Instagram
      </a>
      <a href="https://x.com/fantasycoachai" target="_blank" rel="noopener" class="social-link">
        <svg class="social-link-icon" viewBox="0 0 24 24" width="14" height="14" fill="currentColor">
          <path d="M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z"></path>
        </svg>
        Follow on X
      </a>
      <a href="https://t.me/fantasycoachai" target="_blank" rel="noopener" class="social-link">
        <svg class="social-link-icon" viewBox="0 0 24 24" width="15" height="15" fill="currentColor">
          <path d="M11.944 0A12 12 0 0 0 0 12a12 12 0 0 0 12 12 12 12 0 0 0 12-12A12 12 0 0 0 12 0a12 12 0 0 0-.056 0zm4.962 7.224c.1-.002.321.023.465.14a.506.506 0 0 1 .171.325c.016.093.036.306.02.472-.18 1.898-.962 6.502-1.36 8.627-.168.9-.499 1.201-.82 1.23-.696.065-1.225-.46-1.9-.902-1.056-.693-1.653-1.124-2.678-1.8-1.185-.78-.417-1.21.258-1.91.177-.184 3.247-2.977 3.307-3.23.007-.032.014-.15-.056-.212s-.174-.041-.249-.024c-.106.024-1.793 1.14-5.061 3.345-.48.33-.913.49-1.302.48-.428-.008-1.252-.241-1.865-.44-.752-.245-1.349-.374-1.297-.789.027-.216.325-.437.893-.663 3.498-1.524 5.83-2.529 6.998-3.014 3.332-1.386 4.025-1.627 4.476-1.635z"></path>
        </svg>
        Join our Telegram
      </a>
    </header>

    <div class="captain-picks-list">
{cards}
    </div>

    <p class="content-crosslink"><a href="/captain-picks">→ This gameweek's top captain picks</a></p>
    <p class="content-crosslink"><a href="/rate-my-team">→ Rate your own FPL team out of 10 - first rating free, no signup</a></p>
    <a href="/" class="pricing-cta">Get personalized advice for your own squad - free →</a>

    <p class="disclaimer pricing-disclaimer">
      Fantasy Coach is an independent tool, not affiliated with or endorsed by the Premier League
      or Fantasy Premier League. All advice is AI-generated from public data and may be wrong or
      out of date. It's informational only, not a guarantee of results - you make your own FPL
      decisions, and this site and its operator accept no responsibility for points, rank, or any
      other outcome from following it.
    </p>
  </div>
  {beacon}
</body>
</html>
"""
    return HTMLResponse(html_out)


# The same cached content as /captain-picks and /differentials, as JSON - read
# by the fpl-social-agent bot so it can post SIA's picks to X/Instagram before
# each deadline instead of only ever living on these pages.
@app.get("/api/public/captain-picks")
def captain_picks_json() -> dict:
    gameweek = _current_gameweek()
    try:
        content = _get_captain_picks_cached(gameweek)
    except Exception:
        raise HTTPException(503, "Captain picks aren't available right now.")
    return {"gameweek": gameweek, **content}


@app.get("/api/public/differentials")
def differentials_json() -> dict:
    gameweek = _current_gameweek()
    try:
        content = _get_differentials_cached(gameweek)
    except Exception:
        raise HTTPException(503, "Differentials aren't available right now.")
    return {"gameweek": gameweek, **content}


@app.get("/")
def index() -> HTMLResponse:
    return _render_page("index.html", "style.css", "app.js", "logo.jpg", "favicon.png")


@app.get("/pricing")
def pricing() -> HTMLResponse:
    return _render_page("pricing.html", "style.css", "logo.jpg", "favicon.png")


@app.get("/privacy")
def privacy() -> HTMLResponse:
    return _render_page("privacy.html", "style.css", "logo.jpg", "favicon.png")


@app.get("/rate-my-team")
def rate_my_team_page() -> HTMLResponse:
    return _render_page("rate.html", "style.css", "logo.jpg", "favicon.png")


@app.get("/admin")
def admin_page() -> HTMLResponse:
    # Not gated here - the page's own fetches to /api/admin/* are the real
    # gate (require_admin, 403 for non-admins); this just serves the shell.
    return _render_page("admin.html", "style.css", "admin.js", "favicon.png")


@app.get("/admin/visitors")
def admin_visitors_page() -> HTMLResponse:
    # Same pattern as /admin - gated by the page's own fetch to
    # /api/admin/visitors (require_admin), not here.
    return _render_page("visitors.html", "style.css", "visitors.js", "favicon.png")


@app.get("/admin/insta")
def admin_insta_page() -> HTMLResponse:
    # Instagram post images of SIA's picks, drawn in the browser. Same pattern
    # as the other admin pages: the page checks /api/me for is_admin itself
    # (the picks data it uses is public anyway).
    return _render_page("insta.html", "style.css", "insta.js", "favicon.png")
