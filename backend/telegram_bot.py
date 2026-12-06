"""Telegram bot front-end for SIA - same agent.chat() the website uses, just
a different door in. No website account needed: a chat_id stands in for a
user_id long enough to remember which FPL team a chat is asking about
(see db.telegram_users), and every call passes user_id=None to agent.chat(),
which already handles that gracefully (skips usage logging, falls back to
a team's live squad when there's no saved draft to look up)."""

import asyncio
import hmac
import logging
import os

import requests
from fastapi import APIRouter, HTTPException, Request

from . import agent, db, tools

logger = logging.getLogger("fantasycoach")

router = APIRouter(prefix="/api/telegram", tags=["telegram"])

TELEGRAM_API_BASE = "https://api.telegram.org"

# Mirrors main.py's website free tier (FREE_CHAT_MESSAGES_PER_GAMEWEEK /
# FREE_ADVICE_USES_PER_GAMEWEEK) - kept as separate constants rather than
# imported, since main.py imports this module and importing back would be
# circular. No credits/Golden tier here: a Telegram chat has no website
# account to bill against, so past the free allowance it just points people
# at the site instead of spending credits.
FREE_CHAT_MESSAGES_PER_GAMEWEEK = 3
FREE_ADVICE_USES_PER_GAMEWEEK = 1

LIMIT_REACHED_MESSAGE = (
    "You've used this week's free messages here. Head to fantasycoach.org "
    "and sign up for more - free every gameweek, plus credit packs for extra."
)

WELCOME_MESSAGE = (
    "⚽ Hey, I'm SIA - your Fantasy Premier League assistant.\n\n"
    "Set your FPL team ID first:\n"
    "/setteam 1234567\n\n"
    "(Find it in your team's URL on fantasy.premierleague.com, e.g. "
    "the number in /entry/1234567/event/1)\n\n"
    "Then just ask me anything - \"who should I captain?\", \"is my transfer "
    "worth it?\", \"how's my rank?\""
)


def _bot_token() -> str | None:
    return os.environ.get("TELEGRAM_BOT_TOKEN")


def _webhook_secret() -> str | None:
    return os.environ.get("TELEGRAM_WEBHOOK_SECRET")


def register_webhook() -> None:
    """(Re-)registers the webhook with Telegram, including the secret_token
    Telegram then echoes back on every delivery - called at startup so
    setting/rotating TELEGRAM_WEBHOOK_SECRET is just a Fly secret change and
    the bot token never has to leave the server. Best-effort: a failure here
    leaves the previous registration in place, it never blocks startup."""
    token, secret, base_url = _bot_token(), _webhook_secret(), os.environ.get("BASE_URL")
    if not (token and secret and base_url):
        return
    try:
        body = requests.post(
            f"{TELEGRAM_API_BASE}/bot{token}/setWebhook",
            json={"url": f"{base_url}/api/telegram/webhook", "secret_token": secret},
            timeout=10,
        ).json()
        if not body.get("ok"):
            logger.error("Telegram setWebhook failed: %s", body.get("description"))
    except (requests.RequestException, ValueError):
        logger.exception("Telegram setWebhook failed")


def _send_message(chat_id: int, text: str) -> None:
    token = _bot_token()
    if not token:
        return
    try:
        requests.post(
            f"{TELEGRAM_API_BASE}/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=15,
        )
    except requests.RequestException:
        pass  # best-effort - Telegram will not retry a 200, nothing more to do


def _handle_message(chat_id: int, text: str) -> None:
    """Runs off the request/response cycle - agent.chat() can take 10-30+
    seconds with tool calls, well past what Telegram expects from a webhook
    before it assumes failure and retries (which would otherwise mean a
    second identical reply landing in the chat)."""
    if text.startswith("/start"):
        _send_message(chat_id, WELCOME_MESSAGE)
    elif text.startswith("/myid"):
        # Lets the site owner find the number to set as ADMIN_TELEGRAM_CHAT_ID
        # (see alerts.py). Harmless for anyone else - it's their own chat's ID.
        _send_message(chat_id, f"Your chat ID is {chat_id}")
    elif text.startswith("/setteam"):
        parts = text.split(maxsplit=1)
        team_id = parts[1].strip() if len(parts) > 1 else ""
        if not team_id.isdigit():
            _send_message(chat_id, "That doesn't look like a team ID - it should be just numbers, e.g. /setteam 1234567")
        else:
            db.set_telegram_team_id(chat_id, team_id)
            _send_message(
                chat_id,
                f"Got it - team {team_id} saved. Ask me anything about your squad now.\n\n"
                f"Want the full experience - live squad tracker, real club crests, and more? "
                f"Sign up free (your team ID's already filled in):\n"
                f"https://fantasycoach.org/?team_id={team_id}",
            )
    else:
        next_deadline = tools.get_next_deadline()
        if "error" in next_deadline:
            logger.error("get_next_deadline() failed for chat_id=%s: %s", chat_id, next_deadline["error"])
            _send_message(chat_id, "SIA is temporarily unavailable - please try again in a moment.")
            return
        gameweek = next_deadline["id"]

        chat_used = db.get_telegram_chat_count(chat_id, gameweek)
        advice_used = db.get_telegram_advice_count(chat_id, gameweek)
        if chat_used >= FREE_CHAT_MESSAGES_PER_GAMEWEEK and advice_used >= FREE_ADVICE_USES_PER_GAMEWEEK:
            _send_message(chat_id, LIMIT_REACHED_MESSAGE)
            return

        team_id = db.get_telegram_team_id(chat_id)
        try:
            reply = agent.chat([{"role": "user", "content": text}], team_id=team_id, user_id=None)
        except Exception:
            logger.exception("agent.chat() failed for chat_id=%s", chat_id)
            _send_message(chat_id, "SIA is temporarily unavailable - please try again in a moment.")
            return

        if agent.reply_has_advice_tag(reply):
            db.increment_telegram_advice_count(chat_id, gameweek)
        else:
            db.increment_telegram_chat_count(chat_id, gameweek)
        _send_message(chat_id, agent.strip_player_tags(reply))


@router.post("/webhook")
async def telegram_webhook(request: Request) -> dict:
    # Without this anyone could POST fake updates straight to this URL - each
    # one a paid agent.chat() call, and a made-up chat_id per request dodges
    # the per-chat free limit entirely. Only enforced once the secret is set
    # (register_webhook hands the same value to Telegram at startup).
    secret = _webhook_secret()
    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if secret and not hmac.compare_digest(received, secret):
        raise HTTPException(403)

    update = await request.json()
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    text = (message.get("text") or "").strip()

    if chat_id and text:
        asyncio.create_task(asyncio.to_thread(_handle_message, chat_id, text))

    return {"ok": True}
