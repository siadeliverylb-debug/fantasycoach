"""Telegram alerts to the site owner when SIA's Claude calls start failing.

Twice now (an empty Anthropic credit balance on 2026-10-26, and again in
December) the AI went down for every visitor and nobody noticed for days,
because every caller catches the error and shows a friendly "temporarily
unavailable" message. This pings the owner's own Telegram chat instead.

Setup: ADMIN_TELEGRAM_CHAT_ID (the owner's numeric chat ID - send /myid to
the bot to get it) plus the existing TELEGRAM_BOT_TOKEN. With either unset,
alerts are logged and skipped, never raised.

Kept dependency-free (no imports from the rest of the backend) so agent.py
and main.py can both use it without an import cycle."""

import collections
import logging
import os
import threading
import time

import requests

logger = logging.getLogger("fantasycoach")

# The same problem is reported at most once per window - a dead API key would
# otherwise send one message per visitor.
ALERT_COOLDOWN_SECONDS = 3 * 60 * 60

# Overloaded/rate-limited/network errors are often a blip the SDK's own
# retries didn't quite cover - only worth waking someone for when they keep
# happening.
TRANSIENT_FAILURES_TO_ALERT = 3
TRANSIENT_WINDOW_SECONDS = 15 * 60

_lock = threading.Lock()
_last_sent: dict[str, float] = {}
_transient_failures: dict[str, collections.deque] = collections.defaultdict(collections.deque)


def notify_admin(key: str, text: str) -> None:
    """Sends `text` to the owner's Telegram chat, at most once per
    ALERT_COOLDOWN_SECONDS for a given `key`. Never raises, never blocks the
    caller (the send runs on a background thread)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("ADMIN_TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        logger.warning("Admin alert not sent (ADMIN_TELEGRAM_CHAT_ID/TELEGRAM_BOT_TOKEN unset): %s", text)
        return
    now = time.time()
    with _lock:
        if now - _last_sent.get(key, 0) < ALERT_COOLDOWN_SECONDS:
            return
        _last_sent[key] = now

    def send() -> None:
        try:
            requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": f"🚨 fantasycoach.org\n\n{text}"},
                timeout=15,
            )
        except requests.RequestException:
            logger.exception("Couldn't send admin alert")

    threading.Thread(target=send, daemon=True, name="admin-alert").start()


def ai_call_failed(status_code: int | None, model: str | None, detail: str) -> None:
    """Called for every Claude API call that failed after the SDK's retries.
    Client errors (bad key, no credits, retired model - anything 4xx except
    429) never fix themselves, so they alert straight away; overloaded, rate
    limits, 5xx and network errors only once they repeat."""
    detail = (detail or "")[:500]
    transient = status_code is None or status_code == 429 or status_code >= 500
    key = f"claude:{status_code or 'connection'}"
    if transient:
        now = time.time()
        with _lock:
            recent = _transient_failures[key]
            recent.append(now)
            while recent and now - recent[0] > TRANSIENT_WINDOW_SECONDS:
                recent.popleft()
            if len(recent) < TRANSIENT_FAILURES_TO_ALERT:
                return
    what = f"HTTP {status_code}" if status_code else "a network error"
    notify_admin(
        key,
        f"SIA's Claude calls are failing ({what}, model {model}).\n\n{detail}\n\n"
        "Visitors are seeing \"SIA is temporarily unavailable\". If this mentions "
        "credit balance, top up at console.anthropic.com.",
    )
