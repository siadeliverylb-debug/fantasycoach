"""Find an FPL team by its name or its manager's name - no Team ID needed.

Most Rate My Team visitors come from a Lebanon-targeted Instagram ad, open
the site on a phone, and can't find their Team ID (the FPL app never shows
it). Every Lebanese FPL team is in the official "Lebanon" country league
(#139, ~28k teams), whose public standings list each team's name, manager
name and ID. A background thread copies that league here once a day, so a
visitor types "Ghosn" or their team name and taps their team.

Kept in SQLite (not memory) so a restart doesn't need the ~570-page download
again; a refresh only replaces the copy after every page came back.

FPL has no search over all ~11M teams, and big countries' leagues run to
millions, so this only covers the country leagues listed in LEAGUES (keyed
by league ID, valued by the country name geojs.io gives for a visitor's IP).
Rate My Team shows the name search only to visitors from those countries;
everyone else gets the screenshot upload, which works worldwide."""

import logging
import re
import time

from . import db, fpl_client as fpl
from .tools import _fold

logger = logging.getLogger("fantasycoach")

LEAGUES = {139: "Lebanon"}
REFRESH_EVERY_SECONDS = 24 * 3600
CHECK_EVERY_SECONDS = 3600
PAGE_DELAY_SECONDS = 0.4  # ~4 min for 28k teams; polite to the FPL API
MAX_PAGES = 2000  # 100k teams - a safety stop, not a real limit
SEARCH_LIMIT = 8


def init() -> None:
    with db._connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS league_entries (
                league_id INTEGER NOT NULL,
                entry_id INTEGER NOT NULL,
                entry_name TEXT NOT NULL,
                player_name TEXT NOT NULL,
                rank INTEGER,
                entry_name_f TEXT NOT NULL,
                player_name_f TEXT NOT NULL,
                PRIMARY KEY (league_id, entry_id)
            );
            CREATE TABLE IF NOT EXISTS league_index_meta (
                league_id INTEGER PRIMARY KEY,
                refreshed_at REAL NOT NULL,
                entries INTEGER NOT NULL
            );
        """)


def _fetch_page(league_id: int, page: int) -> dict:
    for attempt in range(4):
        try:
            return fpl.get_league_standings(league_id, page)
        except Exception:
            if attempt == 3:
                raise
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("unreachable")


def refresh(league_id: int) -> int:
    """Downloads the whole league and swaps it in. Raises (keeping the old
    copy) if any page fails."""
    rows = []
    for page in range(1, MAX_PAGES + 1):
        standings = _fetch_page(league_id, page).get("standings", {})
        for r in standings.get("results", []):
            entry_name = str(r.get("entry_name") or "")
            player_name = str(r.get("player_name") or "")
            rows.append((league_id, int(r["entry"]), entry_name, player_name, r.get("rank"),
                         _fold(entry_name), _fold(player_name)))
        if not standings.get("has_next"):
            break
        time.sleep(PAGE_DELAY_SECONDS)
    with db._connect() as conn:
        conn.execute("DELETE FROM league_entries WHERE league_id = ?", (league_id,))
        conn.executemany("INSERT OR REPLACE INTO league_entries VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        conn.execute(
            "INSERT OR REPLACE INTO league_index_meta VALUES (?, ?, ?)",
            (league_id, time.time(), len(rows)),
        )
    return len(rows)


def _refreshed_at(league_id: int) -> float | None:
    with db._connect() as conn:
        row = conn.execute("SELECT refreshed_at FROM league_index_meta WHERE league_id = ?", (league_id,)).fetchone()
    return row["refreshed_at"] if row else None


def keep_fresh() -> None:
    """Runs for the life of the process (started from main's _lifespan)."""
    while True:
        for league_id in LEAGUES:
            try:
                last = _refreshed_at(league_id)
                if last is None or time.time() - last > REFRESH_EVERY_SECONDS:
                    count = refresh(league_id)
                    logger.info("League index: %s teams copied from league %s", count, league_id)
            except Exception:
                logger.exception("League index refresh failed for league %s", league_id)
        time.sleep(CHECK_EVERY_SECONDS)


def is_ready() -> bool:
    return any(_refreshed_at(league_id) for league_id in LEAGUES)


def covers_country(country: str | None) -> bool:
    """True if this visitor's country league is listed (copied or about to
    be) - decides whether Rate My Team offers the name search."""
    return bool(country) and country in LEAGUES.values()


def search(query: str, limit: int = SEARCH_LIMIT) -> list[dict]:
    """Teams whose name or manager name contains the query (accent- and
    case-insensitive). Names that start with it come first, then the best
    league rank - a common name like "Ali" still surfaces sensible picks."""
    q = _fold(query.strip())[:40]
    if len(q) < 2:
        return []
    like = "%" + re.sub(r"([%_\\])", r"\\\1", q) + "%"
    prefix = like[1:]
    with db._connect() as conn:
        rows = conn.execute(
            """
            SELECT league_id, entry_id, entry_name, player_name, rank FROM league_entries
            WHERE entry_name_f LIKE ? ESCAPE '\\' OR player_name_f LIKE ? ESCAPE '\\'
            ORDER BY CASE WHEN entry_name_f LIKE ? ESCAPE '\\' OR player_name_f LIKE ? ESCAPE '\\'
                          OR player_name_f LIKE ? ESCAPE '\\' THEN 0 ELSE 1 END,
                     rank
            LIMIT ?
            """,
            (like, like, prefix, prefix, "% " + prefix, limit),
        ).fetchall()
    return [
        {"entry_id": r["entry_id"], "entry_name": r["entry_name"], "player_name": r["player_name"],
         "rank": r["rank"], "league": LEAGUES.get(r["league_id"])}
        for r in rows
    ]
