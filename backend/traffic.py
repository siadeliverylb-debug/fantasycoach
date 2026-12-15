"""Works out where a visit came from (Instagram, Google, a shared link...) so
/admin/visitors can show which channels actually bring sign-ups.

Kept dependency-free so it can be tested on its own."""

import re
from urllib.parse import urlparse

# Short tags people actually type into links ("fantasycoach.org/?ref=ig").
_TAG_ALIASES = {
    "insta": "instagram", "ig": "instagram", "instagram": "instagram",
    "x": "x", "twitter": "x", "tw": "x",
    "fb": "facebook", "facebook": "facebook",
    "tg": "telegram", "telegram": "telegram",
    "wa": "whatsapp", "whatsapp": "whatsapp",
    "tt": "tiktok", "tiktok": "tiktok",
}

# Referring site -> source name, matched on the host or any parent domain.
_REFERRER_HOSTS = {
    "instagram.com": "instagram",
    "facebook.com": "facebook", "fb.com": "facebook", "messenger.com": "facebook",
    "t.co": "x", "x.com": "x", "twitter.com": "x",
    "t.me": "telegram", "telegram.org": "telegram",
    "whatsapp.com": "whatsapp", "wa.me": "whatsapp",
    "tiktok.com": "tiktok",
    "reddit.com": "reddit",
    "youtube.com": "youtube", "youtu.be": "youtube",
    "bing.com": "search (other)", "duckduckgo.com": "search (other)",
    "yahoo.com": "search (other)", "yandex.ru": "search (other)", "ecosia.org": "search (other)",
}

_OWN_HOSTS = ("fantasycoach.org", "fantasycoach.fly.dev", "localhost", "127.0.0.1")


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def classify_source(ref: str | None, referrer: str | None, user_agent: str | None) -> str | None:
    """Returns a short source name for a visit, or None for a click between
    the site's own pages (not a new arrival, so not worth recording).

    In order of trust:
    1. An explicit tag in the link - ?utm_source=, ?src= or ?ref= (a numeric
       ?ref= is a user's invite link, so it's "referral link").
    2. Instagram's / Facebook's in-app browser, recognisable by its
       User-Agent - links tapped inside Instagram usually arrive with no
       referrer at all, so this is what catches link-in-bio and story taps.
    3. The referring site.
    4. Otherwise "direct" (typed in, bookmarked, or opened from an app that
       sends no referrer, e.g. WhatsApp)."""
    tag = (ref or "").strip().lower()
    if tag:
        if tag.isdigit():
            return "referral link"
        tag = re.sub(r"[^a-z0-9_.-]", "", tag)[:30]
        if tag:
            return _TAG_ALIASES.get(tag, tag)

    ua = user_agent or ""
    if "Instagram" in ua:
        return "instagram"
    if "FBAN" in ua or "FBAV" in ua:
        return "facebook"

    host = ""
    if referrer:
        try:
            host = (urlparse(referrer.strip()).hostname or "").lower()
        except ValueError:
            host = ""
    if host:
        if any(_host_matches(host, own) for own in _OWN_HOSTS):
            return None
        if re.search(r"(^|\.)google\.[a-z.]+$", host):
            return "google"
        for domain, name in _REFERRER_HOSTS.items():
            if _host_matches(host, domain):
                return name
        return host.removeprefix("www.")[:60]
    return "direct"
