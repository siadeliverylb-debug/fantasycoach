"""FPL planning skills for SIA, built on projections.project_all:

- best_transfers: searches every 1- and 2-transfer move for a squad and
  scores each by the projected points of the best XI it can field (plus the
  captain) over the next few gameweeks, minus hits - so SIA's transfer
  advice comes from an actual search over budget, the 3-per-club rule and
  free transfers instead of being eyeballed.
- gameweek_outlook: blank and double gameweeks coming up, and clubs with
  postponed matches still to be rescheduled (future doubles).
- chip_windows: FPL now gives each chip twice a season, in two windows
  (GW1/2-19 and GW20-38) read from bootstrap-static's "chips"; a first-half
  chip not used by the end of its window is lost."""

from itertools import combinations

from . import fpl_client as fpl, projections

HIT_COST = 4
BENCH_WEIGHT = 0.1  # bench points only count via auto-subs - a small tiebreak
CANDIDATES_PER_POSITION = 30  # best projected players per position considered as buys
PAIR_SHORTLIST = 6  # best buys per sold player carried into the 2-transfer search
MIN_XI = {"GKP": 1, "DEF": 3, "MID": 2, "FWD": 1}  # FPL formation minimums
MAX_XI = {"GKP": 1, "DEF": 5, "MID": 5, "FWD": 3}


def _gw_score(players: list[tuple[str, float]]) -> tuple[float, float]:
    """(best XI points incl. captain, bench points) for one gameweek, given
    (position, xpts) for all 15. Fill the formation minimums with each
    position's best, then the best of the rest up to 11 within the maximums."""
    by_pos: dict[str, list[float]] = {}
    for pos, xp in players:
        by_pos.setdefault(pos, []).append(xp)
    for vals in by_pos.values():
        vals.sort(reverse=True)
    xi: list[float] = []
    rest: list[tuple[float, str]] = []
    count = {pos: 0 for pos in MAX_XI}
    for pos, vals in by_pos.items():
        need = MIN_XI.get(pos, 0)
        xi.extend(vals[:need])
        count[pos] = min(need, len(vals))
        rest.extend((v, pos) for v in vals[need:])
    rest.sort(reverse=True)
    bench = 0.0
    for v, pos in rest:
        if len(xi) < 11 and count[pos] < MAX_XI[pos]:
            xi.append(v)
            count[pos] += 1
        else:
            bench += v
    captain = max(xi) if xi else 0.0
    return sum(xi) + captain, bench


def _squad_score(ids: list[int], pos_of: dict[int, str], proj: dict, n_gws: int) -> float:
    total = 0.0
    for i in range(n_gws):
        xi, bench = _gw_score([(pos_of[e], proj[e]["by_gameweek"][i]["xpts"] if proj.get(e) else 0.0) for e in ids])
        total += xi + BENCH_WEIGHT * bench
    return total


def best_transfers(squad: dict, gameweeks: int = 5, max_transfers: int = 2) -> dict:
    """squad: tools.get_next_gameweek_squad output (squad, bank_m,
    free_transfers). Returns the baseline (no transfers) and the best moves."""
    gameweeks = max(1, min(projections.MAX_GAMEWEEKS, int(gameweeks)))
    max_transfers = 2 if max_transfers >= 2 else 1
    bootstrap = fpl.get_bootstrap()
    positions = {t["id"]: t["singular_name_short"] for t in bootstrap["element_types"]}
    teams = {t["id"]: t["short_name"] for t in bootstrap["teams"]}
    elements = {p["id"]: p for p in bootstrap["elements"]}
    proj = projections.project_all(gameweeks)
    n_gws = min(len(r["by_gameweek"]) for r in proj.values()) if proj else 0
    if n_gws == 0:
        return {"error": "No upcoming gameweeks to plan for."}

    ids = [p["element"] for p in squad["squad"]]
    if len(ids) != 15 or any(e not in elements for e in ids):
        return {"error": "Need the full 15-player squad to plan transfers."}
    pos_of = {e: positions[elements[e]["element_type"]] for e in elements}
    price = {e: elements[e]["now_cost"] for e in elements}  # tenths of £m
    club = {e: elements[e]["team"] for e in elements}
    bank = round(float(squad.get("bank_m") or 0) * 10)
    free = int(squad.get("free_transfers") or 1)

    def total(e: int) -> float:
        return proj[e]["total"] if e in proj else 0.0

    pool: dict[str, list[int]] = {}
    for e, p in elements.items():
        if e in ids or total(e) <= 0:
            continue
        pool.setdefault(pos_of[e], []).append(e)
    for pos in pool:
        pool[pos] = sorted(pool[pos], key=total, reverse=True)[:CANDIDATES_PER_POSITION]

    base = _squad_score(ids, pos_of, proj, n_gws)

    def clubs_ok(new_ids: list[int]) -> bool:
        counts: dict[int, int] = {}
        for e in new_ids:
            counts[club[e]] = counts.get(club[e], 0) + 1
            if counts[club[e]] > 3:
                return False
        return True

    singles: list[tuple[float, int, int]] = []
    shortlist: dict[int, list[int]] = {}
    for out in ids:
        options = []
        for buy in pool.get(pos_of[out], []):
            if price[buy] > bank + price[out]:
                continue
            new_ids = [buy if e == out else e for e in ids]
            if not clubs_ok(new_ids):
                continue
            gain = _squad_score(new_ids, pos_of, proj, n_gws) - base
            options.append((gain, buy))
            singles.append((gain, out, buy))
        options.sort(reverse=True)
        shortlist[out] = [b for _, b in options[:PAIR_SHORTLIST]]

    doubles: list[tuple[float, int, int, int, int]] = []
    if max_transfers >= 2:
        for o1, o2 in combinations(ids, 2):
            for b1 in shortlist.get(o1, []):
                for b2 in shortlist.get(o2, []):
                    if b1 == b2 or price[b1] + price[b2] > bank + price[o1] + price[o2]:
                        continue
                    new_ids = [b1 if e == o1 else b2 if e == o2 else e for e in ids]
                    if not clubs_ok(new_ids):
                        continue
                    gain = _squad_score(new_ids, pos_of, proj, n_gws) - base
                    doubles.append((gain, o1, b1, o2, b2))

    def player(e: int) -> dict:
        return {
            "name": elements[e]["web_name"],
            "team": teams.get(club[e]),
            "position": pos_of[e],
            "price_m": price[e] / 10,
            "projected_points": round(total(e), 1),
            "status": elements[e]["status"],
            "news": elements[e].get("news") or None,
        }

    def option(gain: float, moves: list[tuple[int, int]]) -> dict:
        n = len(moves)
        hit = HIT_COST * max(0, n - free)
        spent = sum(price[b] - price[o] for o, b in moves)
        return {
            "transfers": [{"out": player(o), "in": player(b)} for o, b in moves],
            "points_gain": round(gain, 1),
            "hit_cost": hit,
            "net_gain": round(gain - hit, 1),
            "bank_after_m": (bank - spent) / 10,
        }

    singles.sort(reverse=True)
    doubles.sort(reverse=True)
    best_single = [option(g, [(o, b)]) for g, o, b in singles[:3]]
    best_double = []
    seen = set()
    for g, o1, b1, o2, b2 in doubles:
        key = frozenset((b1, b2))
        if key in seen:
            continue
        seen.add(key)
        best_double.append(option(g, [(o1, b1), (o2, b2)]))
        if len(best_double) == 2:
            break

    return {
        "gameweeks": [r["gameweek"] for r in next(iter(proj.values()))["by_gameweek"]][:n_gws],
        "free_transfers": free,
        "bank_m": bank / 10,
        "squad_projected_points": round(base, 1),
        "best_single_transfers": best_single,
        "best_double_transfers": best_double,
        "method": (
            "Each option is scored by the projected points of the best XI the squad can field plus the "
            "captain, summed over these gameweeks (bench counts 10%). Prices are current prices - the "
            "manager's selling price can be up to a little lower for players who rose since they were "
            "bought. Hits are -4 per transfer beyond the free ones."
        ),
    }


def gameweek_outlook(gameweeks: int = 8) -> dict:
    bootstrap = fpl.get_bootstrap()
    teams = {t["id"]: t["short_name"] for t in bootstrap["teams"]}
    gws = projections._upcoming_gameweeks(max(1, min(12, int(gameweeks))))
    counts: dict[tuple[int, int], int] = {}
    unscheduled: dict[int, int] = {}
    for f in fpl.get_fixtures():
        if f.get("finished"):
            continue
        if f.get("event") is None:
            for t in (f["team_h"], f["team_a"]):
                unscheduled[t] = unscheduled.get(t, 0) + 1
        elif f["event"] in gws:
            for t in (f["team_h"], f["team_a"]):
                counts[(t, f["event"])] = counts.get((t, f["event"]), 0) + 1
    rows = []
    for gw in gws:
        blank = sorted(teams[t] for t in teams if counts.get((t, gw), 0) == 0)
        double = sorted(teams[t] for t in teams if counts.get((t, gw), 0) >= 2)
        rows.append({"gameweek": gw, "blank_teams": blank, "double_teams": double})
    return {
        "gameweeks": rows,
        "postponed_to_reschedule": {teams[t]: n for t, n in sorted(unscheduled.items())},
        "note": (
            "Blank = no fixture that gameweek, double = two. Postponed matches with no date yet are "
            "usually moved into a future gameweek, creating doubles for those clubs."
        ),
    }


def chip_windows(used: list[dict], next_gw: int | None) -> dict[str, dict]:
    """Per chip key, the window (from bootstrap-static's "chips") that the
    next gameweek falls in, and whether it was used in that window.
    `used` is entry history's chips list ([{"name", "event"}])."""
    gw = next_gw or 1
    by_name: dict[str, list[tuple[int, int]]] = {}
    for w in fpl.get_bootstrap().get("chips") or []:
        by_name.setdefault(w["name"], []).append((w.get("start_event") or 1, w.get("stop_event") or 38))
    out: dict[str, dict] = {}
    for name, windows in by_name.items():
        windows.sort()
        # The window holding the next gameweek; past the last one, the last.
        start, stop = next(((s, e) for s, e in windows if s <= gw <= e), windows[-1])
        out[name] = {
            "window_start": start,
            "window_end": stop,
            "used_gameweek": next((c["event"] for c in used if c["name"] == name and start <= c["event"] <= stop), None),
            "in_window": start <= gw <= stop,
        }
    return out
