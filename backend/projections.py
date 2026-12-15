"""Expected FPL points (xPts) per player for the next few gameweeks.

A deliberately simple, explainable model built only from FPL's own public
data (bootstrap-static + fixtures) - no paid feeds. Per fixture it adds up:

- appearance points from how often and how long the player starts, scaled
  by availability (injury / suspension news, chance of playing);
- goals and assists from the player's xG and xA per 90, scaled by the
  fixture (FPL's difficulty rating) and home/away;
- clean sheets, goals conceded and saves for defenders/keepers;
- defensive-contribution points (2 pts for hitting the CBIT/CBIRT threshold);
- bonus at the player's own bonus rate.

That underlying estimate is blended with the player's actual points per game
(more weight on the actual when there are few minutes to go on), so one hot
or cold stretch of xG doesn't dominate. Doubles count twice, blanks score 0.
Numbers are estimates for comparing options, not predictions to bet on.
"""

from __future__ import annotations

from . import fpl_client as fpl

# Points per FPL scoring rules (current season).
GOAL_POINTS = {"GKP": 10, "DEF": 6, "MID": 5, "FWD": 4}
ASSIST_POINTS = 3
CLEAN_SHEET_POINTS = {"GKP": 4, "DEF": 4, "MID": 1, "FWD": 0}
DEFENSIVE_CONTRIBUTION_POINTS = 2
DEFENSIVE_CONTRIBUTION_THRESHOLD = {"DEF": 10, "MID": 12, "FWD": 12}  # CBIT for DEF, CBIRT for MID/FWD

# Fixture adjustment from FPL's difficulty rating (1 = easiest, 5 = hardest),
# from the player's own team's point of view.
ATTACK_MULT = {1: 1.25, 2: 1.12, 3: 1.0, 4: 0.88, 5: 0.75}
DEFENCE_MULT = {1: 1.2, 2: 1.1, 3: 1.0, 4: 0.85, 5: 0.7}
HOME_ATTACK, AWAY_ATTACK = 1.06, 0.94
HOME_DEFENCE, AWAY_DEFENCE = 1.05, 0.95
MAX_CLEAN_SHEET_PROB = 0.55
# A player's clean-sheet rate is pulled 40% toward the league-typical rate -
# a few lucky/unlucky weeks shouldn't dominate.
LEAGUE_CLEAN_SHEET_RATE = 0.28
CLEAN_SHEET_SHRINK = 0.4

# Availability for gameweeks after the next one, by status, when FPL's
# chance-of-playing only describes the next round.
LATER_AVAILABILITY = {"a": 1.0, "d": 0.9, "i": 0.3, "s": 0.5, "u": 0.0, "n": 0.0}

# Weight on the underlying model vs. actual points per game; scaled down for
# players with few minutes (MODEL_FULL_WEIGHT_MINUTES or more = full weight).
MODEL_WEIGHT = 0.75
MODEL_FULL_WEIGHT_MINUTES = 450

MAX_GAMEWEEKS = 6


def _f(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _availability(p: dict, gw_index: int) -> float:
    if gw_index == 0:
        chance = p.get("chance_of_playing_next_round")
        if chance is not None:
            return _f(chance) / 100
        return 1.0 if p.get("status") == "a" else 0.0
    return LATER_AVAILABILITY.get(p.get("status"), 0.0)


def _fixture_points(p: dict, position: str, team_played: int, difficulty: int, home: bool, avail: float) -> float:
    if avail <= 0 or position not in GOAL_POINTS:
        return 0.0
    minutes = _f(p.get("minutes"))
    starts = _f(p.get("starts"))
    played = max(team_played, 1)
    start_rate = min(1.0, starts / played)
    mins_per_start = min(90.0, minutes / starts) if starts else 0.0
    plays = avail * start_rate                                  # P(starts this fixture)
    p60 = plays * (1.0 if mins_per_start >= 70 else mins_per_start / 90)
    exp_minutes = plays * mins_per_start
    if exp_minutes <= 0:
        return 0.0
    m90 = exp_minutes / 90

    att = ATTACK_MULT.get(difficulty, 1.0) * (HOME_ATTACK if home else AWAY_ATTACK)
    dfn = DEFENCE_MULT.get(difficulty, 1.0) * (HOME_DEFENCE if home else AWAY_DEFENCE)

    pts = plays + p60  # 1 for playing, +1 more for 60+ minutes
    pts += _f(p.get("expected_goals_per_90")) * m90 * att * GOAL_POINTS[position]
    pts += _f(p.get("expected_assists_per_90")) * m90 * att * ASSIST_POINTS

    if CLEAN_SHEET_POINTS[position]:
        cs_rate = (1 - CLEAN_SHEET_SHRINK) * _f(p.get("clean_sheets_per_90")) + CLEAN_SHEET_SHRINK * LEAGUE_CLEAN_SHEET_RATE
        p_cs = min(MAX_CLEAN_SHEET_PROB, cs_rate * dfn)
        pts += p_cs * p60 * CLEAN_SHEET_POINTS[position]
    if position in ("GKP", "DEF"):
        conceded = _f(p.get("expected_goals_conceded_per_90")) / dfn * m90
        pts -= conceded / 2  # -1 per 2 goals conceded
    if position == "GKP":
        pts += _f(p.get("saves_per_90")) * m90 / 3  # 1 per 3 saves
    threshold = DEFENSIVE_CONTRIBUTION_THRESHOLD.get(position)
    if threshold:
        ratio = _f(p.get("defensive_contribution_per_90")) / threshold
        pts += min(0.8, 0.5 * ratio ** 3) * p60 * DEFENSIVE_CONTRIBUTION_POINTS

    bonus_per_90 = _f(p.get("bonus")) / max(minutes / 90, 1.0)
    pts += bonus_per_90 * m90 * att ** 0.5

    # Blend with actual points per game (per appearance).
    actual = _f(p.get("points_per_game")) * plays
    weight = MODEL_WEIGHT * min(1.0, minutes / MODEL_FULL_WEIGHT_MINUTES)
    return weight * pts + (1 - weight) * actual


def _upcoming_gameweeks(gameweeks: int) -> list[int]:
    events = fpl.get_bootstrap()["events"]
    nxt = next((e["id"] for e in events if e.get("is_next")), None)
    if nxt is None:
        nxt = next((e["id"] for e in events if not e.get("finished")), None)
    if nxt is None:
        return []
    last = max(e["id"] for e in events)
    return [gw for gw in range(nxt, nxt + gameweeks) if gw <= last]


def project_all(gameweeks: int = 3) -> dict:
    """{element_id: {"total": float, "by_gameweek": [{gameweek, fixtures, xpts}]}}
    for every player, over the next `gameweeks` gameweeks."""
    gameweeks = max(1, min(MAX_GAMEWEEKS, int(gameweeks)))
    bootstrap = fpl.get_bootstrap()
    positions = {t["id"]: t["singular_name_short"] for t in bootstrap["element_types"]}
    teams = {t["id"]: t for t in bootstrap["teams"]}
    gws = _upcoming_gameweeks(gameweeks)

    # Games each club has played so far, counted from finished fixtures -
    # bootstrap-static's teams[].played is not kept up to date (it reads 0),
    # which made every player look like an every-week starter.
    played_by_team: dict[int, int] = {}
    fixtures_by_team_gw: dict[tuple[int, int], list[dict]] = {}
    for f in fpl.get_fixtures():
        if f.get("finished") or f.get("finished_provisional"):
            played_by_team[f["team_h"]] = played_by_team.get(f["team_h"], 0) + 1
            played_by_team[f["team_a"]] = played_by_team.get(f["team_a"], 0) + 1
        if f.get("event") in gws:
            fixtures_by_team_gw.setdefault((f["team_h"], f["event"]), []).append(f)
            fixtures_by_team_gw.setdefault((f["team_a"], f["event"]), []).append(f)

    out = {}
    for p in bootstrap["elements"]:
        position = positions.get(p["element_type"])
        rows, total = [], 0.0
        for i, gw in enumerate(gws):
            avail = _availability(p, i)
            gw_pts, labels = 0.0, []
            for f in fixtures_by_team_gw.get((p["team"], gw), []):
                home = f["team_h"] == p["team"]
                opp = teams.get(f["team_a"] if home else f["team_h"], {})
                difficulty = f["team_h_difficulty"] if home else f["team_a_difficulty"]
                gw_pts += _fixture_points(p, position, played_by_team.get(p["team"], 0), difficulty, home, avail)
                labels.append(f"{opp.get('short_name', '?')} ({'H' if home else 'A'})")
            rows.append({"gameweek": gw, "fixtures": ", ".join(labels) or "no fixture", "xpts": round(gw_pts, 1)})
            total += gw_pts
        out[p["id"]] = {"total": round(total, 1), "by_gameweek": rows}
    return out
