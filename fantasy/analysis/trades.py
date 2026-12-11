"""Value-even trade targets of any shape (1-for-1, 2-for-1, 3-for-2, ...).

A trade is "even" when the total VOR (value over replacement per game) you
give up is within a tolerance of the total VOR you get back. A side that
receives more players than it sends must drop its lowest-projected players to
stay within its roster size; those drops are listed and taken out before the
lineups are compared. Trades where a side would drop a player it just received
(a throw-in) are skipped unless allow_throw_ins.

Each team's rest-of-regular-season points are simulated day by day over the
cached NHL schedule, starting its best available players each day. Trades are
ranked by how much they add to yours (or, with --playoffs, to your projected
fantasy-playoff points), penalised when they cost the other team points, since
those offers are less likely to be accepted.
"""
import bisect
import datetime as dt
import itertools
import json
import re
from collections import Counter, defaultdict

from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule, ColorScaleRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .. import config, players as P
from ..term import signed, style
from .playoffs import PLAYOFF_AVAILABILITY, dfo_team, playoff_points, schedule_days
from .projection import load_model, season_points

MAX_PER_SIDE = 4   # combinations grow fast beyond this


def parse_shapes(shapes):
    """["2x1", "1x1"] -> [(2, 1), (1, 1)] as (you give, you get). "any" is every
    shape with up to 2 players a side; "anyN" up to N (3+ is slow: minutes)."""
    out = []
    for s in shapes:
        m = re.fullmatch(r"\s*any(\d*)\s*", s)
        if m:
            n = int(m.group(1) or 2)
            if not 1 <= n <= MAX_PER_SIDE:
                raise SystemExit(f"--shape {s}: 1 to {MAX_PER_SIDE} players per side")
            out += [(g, r) for g in range(1, n + 1) for r in range(1, n + 1)]
            continue
        m = re.fullmatch(r"\s*(\d+)\s*[x:-]\s*(\d+)\s*", s)
        if not m:
            raise SystemExit(f"bad --shape {s!r}; use GIVExGET, e.g. 2x1 or 1x1")
        g, r = int(m.group(1)), int(m.group(2))
        if not (1 <= g <= MAX_PER_SIDE and 1 <= r <= MAX_PER_SIDE):
            raise SystemExit(f"--shape {s}: 1 to {MAX_PER_SIDE} players per side")
        out.append((g, r))
    return list(dict.fromkeys(out))


def names(players):
    return [p["name"] for p in players]


def fpg(window):
    """Fantasy points per game in a {fpts, gp} window, or None without games."""
    return window["fpts"] / window["gp"] if window["gp"] else None


def with_status(names, players):
    """"A, B (DTD)": names joined, each followed by its injury status if any."""
    status = lambda n: (players.get(n) or {}).get("status")
    return ", ".join(n + (f" ({status(n)})" if status(n) else "") for n in names)


IR_SLOTS = {"IR", "IR+", "NA"}   # don't count against the active roster
FA_POOL = 2               # free agents per position a team may pick up
MAX_BASELINE_SWAPS = 2    # free-agent swaps a team is assumed to make anyway
MIN_SWAP_GAIN = 2.0       # points a swap must add to count
IR_ELIGIBLE = {"IR", "IR-LT", "IR-NR", "O", "DTD"}   # statuses that can fill an IR/IR+ slot


def after_trade(roster, out_keys, incoming, proj, pickup=None):
    """Roster after the trade. If the active roster (players not in IR slots) grew,
    the lowest-projected active players are dropped to get back to its size. If it
    shrank, pickup(roster) chooses a free agent for each open spot. Returns
    (roster, drops, pickups)."""
    active = lambda p: p.get("selected_position") not in IR_SLOTS
    kept = [p for p in roster if p["player_key"] not in out_keys]
    # Injured players coming in take the IR slots the outgoing players free up;
    # everyone else arrives on the active roster.
    free_ir = sum(1 for p in roster if p["player_key"] in out_keys and not active(p))
    arriving = []
    for p in sorted(incoming, key=lambda p: p.get("status") not in IR_ELIGIBLE):
        slot = None
        if free_ir and p.get("status") in IR_ELIGIBLE:
            slot, free_ir = "IR", free_ir - 1
        arriving.append({**p, "selected_position": slot})
    new = kept + arriving
    extra = sum(map(active, new)) - sum(map(active, roster))
    if extra < 0 and pickup:
        added = []
        for _ in range(-extra):
            fa = pickup(new)
            new, added = new + [fa], added + [fa]
        return new, [], added
    if extra <= 0:
        return new, [], []
    drops = sorted(filter(active, new), key=lambda p: proj[p["player_key"]])[:extra]
    drop_keys = {p["player_key"] for p in drops}
    return [p for p in new if p["player_key"] not in drop_keys], drops, []


def explain_none(give, get, rostered, m, mine, by_team, packages, shapes, total, tolerance,
                 rejected, near, they_improve, max_rs_loss):
    """Plain-language reasons no trade was found for the named players."""
    lines = []
    by_name = {p["name"]: p for p in rostered}
    for name in list(give) + list(get):
        p, k = by_name[name], by_name[name]["player_key"]
        now = fpg(p["season"])
        if p["position"] == "G":
            per = m.proj[k] / m.share[k] if m.share[k] else 0.0
            head = (f"projects {per:.2f} FP per start and {m.share[k]:.0%} of his team's starts, "
                    f"{m.proj[k]:.2f} FP per team game" + (f" ({now:.2f} per start so far)" if now else ""))
        else:
            head = f"projects {m.proj[k]:.2f} FP/G" + (f" ({now:.2f} so far this season)" if now else "")
        lines.append(f"{name}: {head}. A replacement-level {p['position']} projects "
                     f"{m.repl[p['position']]:.2f}, so his value over replacement (VOR) is {m.vor[k]:.2f}.")
        if p["position"] != "G" and now and p["season"]["gp"] >= 10 and now > 1.2 * m.proj[k]:
            lines.append(f"  -> He's scoring well above his projection. Past seasons (a little) and expected "
                         "games missed pull it down; if you believe this season is real, he's worth more than the model says.")
        if m.vor[k] <= 0:
            if name in get:
                lines.append(f"  -> The model sees {name} as no better than the best free agents, so it never "
                             "asks for him. If you think he's better than projected (a breakout, a new role), "
                             "the model is underrating him.")
            else:
                lines.append(f"  -> {name} has no value over replacement, so on his own he can't bring back "
                             "anyone of value. Pair him with another player (e.g. --shape 2x1).")
        rate = m.rate[k] * m.share[k]
        if rate and m.proj[k] < 0.9 * rate:
            lines.append(f"  -> His projection is cut to {m.proj[k] / rate:.0%} of his per-game rate for "
                         f"durability ({m.durability[k]:.0%} of games expected).")
        if p.get("status"):
            lines.append(f"  -> Currently {p['status']}; that doesn't lower his projection.")
    if any(m.vor[by_name[n]["player_key"]] <= 0 for n in list(give) + list(get)):
        return lines

    if not rejected["checked"]:
        best = None
        for n_give, n_get in shapes:
            for offer in itertools.combinations(mine, n_give):
                gv = total(offer)
                if not set(give) <= {g["name"] for g in offer} or gv <= 0:
                    continue
                for team_key in by_team:
                    if (n_get, team_key) not in packages:
                        continue
                    for v, c in zip(*packages[n_get, team_key]):
                        if set(get) <= {p["name"] for p in c}:
                            gap = abs(gv - v) / v
                            if best is None or gap < best[0]:
                                best = (gap, offer, c, gv, v)
        if best:
            gap, offer, c, gv, v = best
            lines.append(f"No trade is close enough in value (within {tolerance:.0%} VOR). The closest: give "
                         f"{' + '.join(g['name'] for g in offer)} (VOR {gv:.2f}) for "
                         f"{' + '.join(p['name'] for p in c)} (VOR {v:.2f}), {gap:.0%} apart. "
                         f"Try --tolerance {min(5.0, gap + 0.05):.2f} or more shapes (--shape any).")
        else:
            lines.append("No package of these shapes includes the named players; try --shape any.")
        return lines

    n = rejected["checked"]
    lines.append(f"{n} value-even trade{'s were' if n > 1 else ' was'} checked, and none passed:")
    pts = lambda x: f"{x:+.1f}"
    example = lambda n: (f" Closest: give {' + '.join(n['give'])} for {' + '.join(n['get'])} "
                         f"({n['partner']}): you {pts(n['my_rs'])} season pts, them {pts(n['their_rs'])}"
                         + (f", playoffs {pts(n['po'])}" if n["po"] is not None else "") + ".")
    text = {
        "throw_in": "would make a side drop a player it just received (--allow-throw-ins keeps them).",
        "they_improve": f"don't add more than {they_improve} points for the partner (--they-improve).",
        "rs_loss": f"cost you more than {max_rs_loss:g} regular-season points (--max-rs-loss).",
        "no_po_gain": "don't add fantasy-playoff points for you.",
        "no_rs_gain": "don't add rest-of-season points for you: what you get back doesn't beat what "
                      "you give up, once both lineups are simulated over the schedule.",
    }
    for reason, why in text.items():
        if rejected[reason]:
            lines.append(f"  - {rejected[reason]} {why}" + (example(near[reason]) if reason in near else ""))
    if any(rejected[r] for r in ("rs_loss", "no_po_gain", "no_rs_gain")):
        lines.append("  --all lists the trades that don't help you anyway.")
    return lines


def find_trades(con, shapes=((2, 1),), tolerance=0.15, give=(), get=(), availability=None,
                playoffs=False, matchup_weight=0.15, max_rs_loss=30, keep_all=False,
                allow_throw_ins=False, they_improve=None, name_weight=0.0, explain=0,
                partner_view="surface"):
    """partner_view: how the other team's side is judged. "surface": the
    projected points above replacement of the players changing hands, the same
    for every team (what another manager sees). "schedule": the night-by-night
    simulation of his lineup, as for your side.

    name_weight: extra value for well-known players. Each player in the
    preseason consensus rankings is worth name_weight x his projected points x
    his popularity (1 for the first pick, halving every 50 picks) on top, to
    whoever has him: both managers value names, so it moves with the player."""
    rostered = P.rostered(con)
    free_agents = P.free_agents(con)
    m = load_model(con, rostered, others=free_agents, overrides=availability)
    if m.unknown_overrides:
        raise SystemExit(f"unknown player(s) in --availability: {', '.join(m.unknown_overrides)}")
    proj, vor = m.proj, m.vor

    by_team = defaultdict(list)
    for p in rostered:
        by_team[p["fantasy_team_key"]].append(p)
    mine = by_team[config.MY_TEAM_KEY]
    unknown = set(give) - {p["name"] for p in mine}
    if unknown:
        raise SystemExit(f"not on your roster: {', '.join(sorted(unknown))}")
    others = {p["name"] for k, r in by_team.items() if k != config.MY_TEAM_KEY for p in r}
    unknown = set(get) - others
    if unknown:
        raise SystemExit(f"not on another team's roster: {', '.join(sorted(unknown))}")
    start = (dt.date.fromisoformat(P.through_date()) + dt.timedelta(days=1)).isoformat()
    rs_days = [teams for _, teams in P.regular_season_days(con, start)]
    rs_games = Counter(team for day in rs_days for team in day)   # games left per NHL team
    # Goalies: points per start, and the chance of starting when the team plays.
    per_game = {k: proj[k] / m.share[k] if m.share[k] else 0.0 for k in proj}
    rs = lambda roster: season_points(roster, per_game, rs_days, m.share)
    popular = P.popularity(con) if name_weight else {}
    fame = lambda k: name_weight * popular.get(k, (0.0,))[0]
    name_rs = lambda players: sum(fame(p["player_key"]) * proj[p["player_key"]] * rs_games[p["nhl_team"]]
                                  for p in players)
    # Free agents a team could pick up: the best healthy ones at each position.
    healthy = [p for p in free_agents if not p.get("status")]
    best_fa = [p for pos in config.SLOTS
               for p in sorted((p for p in healthy if p["position"] == pos),
                               key=lambda p: -proj[p["player_key"]])[:FA_POOL]]
    everyone = rostered + best_fa
    named = set(give) | set(get)   # never assumed dropped

    def available(roster):
        """The free agents in the pool not on this roster, as they'd arrive (active)."""
        taken = {p["player_key"] for p in roster}
        return [{**p, "selected_position": None} for p in best_fa if p["player_key"] not in taken]

    def pickup(roster):
        """The free agent who adds the most points to a roster with an open spot."""
        return max(available(roster), key=lambda p: rs(roster + [p]))

    def improve(roster):
        """The roster after the free-agent swaps the team could make anyway (drop
        one of its weakest active players for a better free agent). Trades are
        measured from this baseline, so they don't get credit for those moves."""
        roster, dropped, added = list(roster), [], []
        for _ in range(MAX_BASELINE_SWAPS):
            base, pool = rs(roster), available(roster)
            active = [p for p in roster if p.get("selected_position") not in IR_SLOTS and p not in added
                      and p["name"] not in named]
            best = None
            for d in sorted(active, key=lambda p: proj[p["player_key"]])[:5]:
                rest = [x for x in roster if x is not d]
                for a in pool:
                    g = rs(rest + [a]) - base
                    if g > MIN_SWAP_GAIN and (best is None or g > best[0]):
                        best = (g, d, a)
            if not best:
                break
            _, d, a = best
            roster = [x for x in roster if x is not d] + [a]
            dropped.append(d)
            added.append(a)
        return roster, dropped, added

    original = dict(by_team)
    baseline = {k: improve(r) for k, r in by_team.items()}
    baseline_added = {p["player_key"] for _, _, added in baseline.values() for p in added}
    by_team = {k: v[0] for k, v in baseline.items()}
    mine = by_team[config.MY_TEAM_KEY]
    tradeable = lambda roster: [p for p in roster if p["player_key"] not in baseline_added]
    my_base = rs(mine)

    # Surface value: projected points above replacement over a standard number
    # of games, the same for every team, plus the name bonus.
    std_games = sum(rs_games.values()) / max(1, len(rs_games))
    surface = lambda players: sum((m.surface_vor[p["player_key"]] + fame(p["player_key"])
                                   * m.surface_rate[p["player_key"]]) * std_games for p in players)

    days = None
    if playoffs:
        days, avg_rating = schedule_days(con)
        if not days:
            raise SystemExit("No Daily Faceoff data cached; run: python main.py --refresh dfo update")
        po_game = {p["player_key"]: m.rate[p["player_key"]] * PLAYOFF_AVAILABILITY.get(p.get("status"), 1.0)
                   * m.durability[p["player_key"]] for p in everyone}
        po = lambda roster: playoff_points(roster, po_game, days, avg_rating, matchup_weight, m.share)
        po_games = lambda p: sum(1 for d in days if dfo_team(p["nhl_team"]) in d)
        name_po = lambda players: sum(fame(p["player_key"]) * po_game[p["player_key"]] * m.share[p["player_key"]]
                                      * po_games(p) for p in players)
        my_po_base = po(mine)

    standing = {s["team_key"]: s for s in P.standings(con)}
    their_base = {k: rs(r) for k, r in by_team.items()}
    total = lambda combo: sum(vor[p["player_key"]] for p in combo)
    # Every partner's packages of each size, sorted by total VOR, so the
    # value-even ones for a given offer are found with a binary search.
    # Players with no value over replacement aren't asked for.
    packages = {}
    for n_get in {r for _, r in shapes}:
        for team_key, roster in by_team.items():
            if team_key == config.MY_TEAM_KEY:
                continue
            useful = [p for p in tradeable(roster) if vor[p["player_key"]] > 0]
            combos = sorted(((total(c), c) for c in itertools.combinations(useful, n_get)),
                            key=lambda x: x[0])
            packages[n_get, team_key] = ([v for v, _ in combos], [c for _, c in combos])

    trades = []
    # Why value-even candidates were turned down, with the best one for each
    # reason, to explain an empty result for --give/--get.
    rejected, near = Counter(), {}

    def reject(reason, offer, package, mine_rs, theirs_rs, po_gain=None):
        rejected[reason] += 1
        score = theirs_rs if reason == "they_improve" else po_gain if po_gain is not None else mine_rs
        if reason not in near or score > near[reason]["score"]:
            near[reason] = {"score": score, "give": names(offer),
                            "get": names(package), "partner": package[0]["fantasy_team"],
                            "my_rs": mine_rs, "their_rs": theirs_rs, "po": po_gain}

    for n_give, n_get in shapes:
        for offer in itertools.combinations(tradeable(mine), n_give):
            if not set(give) <= {g["name"] for g in offer}:
                continue
            give_keys = {g["player_key"] for g in offer}
            give_vor = total(offer)
            if give_vor <= 0:
                continue
            # |give - get| / get <= tol  <=>  give/(1+tol) <= get <= give/(1-tol)
            lo = give_vor / (1 + tolerance)
            hi = give_vor / (1 - tolerance) if tolerance < 1 else float("inf")
            for team_key, roster in by_team.items():
                if team_key == config.MY_TEAM_KEY:
                    continue
                vals, combos = packages[n_get, team_key]
                for i in range(bisect.bisect_left(vals, lo), bisect.bisect_right(vals, hi)):
                    package, get_vor = combos[i], vals[i]
                    if not set(get) <= {p["name"] for p in package}:
                        continue
                    get_keys = {p["player_key"] for p in package}
                    rejected["checked"] += 1
                    my_after, my_drops, my_adds = after_trade(mine, give_keys, package, proj, pickup)
                    their_after, their_drops, their_adds = after_trade(roster, get_keys, offer, proj, pickup)
                    # A player the other side would drop right away is a throw-in: the
                    # same deal without him already appears as a smaller trade.
                    if not allow_throw_ins and (
                            give_keys & {p["player_key"] for p in their_drops}
                            or get_keys & {p["player_key"] for p in my_drops}):
                        rejected["throw_in"] += 1
                        continue
                    my_name = name_rs(package) - name_rs(offer)
                    my_gain = rs(my_after) - my_base + my_name
                    their_sched = rs(their_after) - their_base[team_key] - my_name
                    their_surface = surface(offer) + surface(their_adds) - surface(package) - surface(their_drops)
                    their_gain = their_surface if partner_view == "surface" else their_sched
                    if they_improve is not None and their_gain <= they_improve:
                        reject("they_improve", offer, package, my_gain, their_gain)
                        continue
                    extra = {}
                    if days:
                        my_name_po = name_po(package) - name_po(offer) if name_weight else 0.0
                        po_gain = po(my_after) - my_po_base + my_name_po
                        if my_gain < -max_rs_loss and not keep_all:
                            reject("rs_loss", offer, package, my_gain, their_gain, po_gain)
                            continue
                        if po_gain <= 0 and not keep_all:
                            reject("no_po_gain", offer, package, my_gain, their_gain, po_gain)
                            continue
                        extra["my_playoff_gain_pts"] = round(po_gain, 1)
                        if name_weight:
                            extra["my_name_po_pts"] = round(my_name_po, 1)
                    elif my_gain <= 0 and not keep_all:
                        reject("no_rs_gain", offer, package, my_gain, their_gain)
                        continue
                    if name_weight:
                        extra["my_name_pts"] = round(my_name, 1)
                    if team_key in standing:
                        st = standing[team_key]
                        extra["partner_rank"] = st["rank"]
                        extra["partner_record"] = f"{st['wins']}-{st['losses']}-{st['ties']}"
                    trades.append({**extra, "shape": f"{n_give}-for-{n_get}",
                                   "partner": package[0]["fantasy_team"],
                                   "get": names(package),
                                   "give": names(offer),
                                   "you_drop": names(my_drops),
                                   "they_drop": names(their_drops),
                                   "you_add": names(my_adds),
                                   "they_add": names(their_adds),
                                   "give_vor": round(give_vor, 4), "get_vor": round(get_vor, 4),
                                   "vor_gap_pct": round(100 * (give_vor - get_vor) / get_vor, 1),
                                   "my_rs_gain_pts": round(my_gain, 1),
                                   "their_gain_pts": round(their_gain, 1),
                                   "their_rs_gain_pts": round(their_sched, 1),
                                   "their_surface_gain_pts": round(their_surface, 1)})

    if days:
        # Playoff points gained, less 1 pt per 10 regular-season points the other team loses.
        trades.sort(key=lambda t: t["my_playoff_gain_pts"] + 0.1 * min(0, t["their_gain_pts"]),
                    reverse=True)
    else:
        trades.sort(key=lambda t: t["my_rs_gain_pts"] + min(0, t["their_gain_pts"]),
                    reverse=True)

    # Per-player breakdown of the first `explain` trades: what each player is
    # worth to the team he leaves and to the team he joins, in the simulation.
    by_name = {p["name"]: p for p in everyone}
    for t in trades[:explain]:
        team_key = next(k for k, r in original.items() if r and r[0]["fantasy_team"] == t["partner"])
        roster = by_team[team_key]
        offer = [by_name[n] for n in t["give"]]
        package = [by_name[n] for n in t["get"]]
        my_after, _, _ = after_trade(mine, {p["player_key"] for p in offer}, package, proj, pickup)
        their_after, _, _ = after_trade(roster, {p["player_key"] for p in package}, offer, proj, pickup)
        without = lambda team, p: rs(team) - rs([x for x in team if x["player_key"] != p["player_key"]])
        r1 = lambda v, d=1: None if v is None else round(v, d)
        rows = []

        def row(p, role, old, new):
            k, games = p["player_key"], rs_games[p["nhl_team"]]
            rows.append({"name": p["name"], "role": role, "nhl_team": p["nhl_team"], "pos": p["position"],
                         "status": p.get("status"), "rate": round(m.rate[k], 2),
                         "durability": round(m.durability[k], 2), "share": round(m.share[k], 2),
                         "proj": round(proj[k], 2), "games": games, "alone": round(proj[k] * games, 1),
                         "old": r1(old), "new": r1(new),
                         "name_pts": round(fame(k) * proj[k] * games, 1) if name_weight else None,
                         "season_fpg": r1(fpg(p["season"]), 2), "last30_fpg": r1(fpg(p["last30"]), 2),
                         "surface_rate": round(m.surface_rate[k], 2), "surface_vor": round(m.surface_vor[k], 2),
                         "surface_pts": round(surface([p]), 1)})
        for p in offer:
            row(p, "give", without(mine, p), without(their_after, p))
        for p in package:
            row(p, "get", without(roster, p), without(my_after, p))
        # Dropped players: what they'd still add to the roster after the trade.
        for role, key, team in (("they drop", "they_drop", their_after), ("you drop", "you_drop", my_after)):
            for n in t[key]:
                row(by_name[n], role, without(team + [by_name[n]], by_name[n]), None)
        for role, key, team in (("you add", "you_add", my_after), ("they add", "they_add", their_after)):
            for n in t[key]:
                row(by_name[n], role, None, without(team, by_name[n]))
        t["breakdown"] = rows

    def card(p):
        k = p["player_key"]
        c = {"name": p["name"], "pos": p["position"], "nhl_team": p["nhl_team"],
             "fantasy_team": p["fantasy_team"], "status": p.get("status"),
             "rate_fpg": round(m.rate[k], 2), "availability": round(m.avail[k], 3),
             "proj_fpg": round(proj[k], 2), "vor_fpg": round(vor[k], 2),
             "season": p["season"], "last30": p["last30"], "prev1": p["prev1"], "prev2": p["prev2"]}
        if days:
            c["playoff_games"] = po_games(p)
            c["playoff_pts_alone"] = round(playoff_points([p], po_game, days, avg_rating, matchup_weight, m.share), 1)
        return c

    why_none = []
    if not trades and (give or get):
        why_none = explain_none(
            give, get, rostered, m, mine, by_team, packages, shapes, total, tolerance, rejected, near,
            they_improve=they_improve, max_rs_loss=max_rs_loss)

    return {
        "why_none": why_none,
        "name_weight": name_weight,
        "partner_view": partner_view,
        "std_games": round(std_games, 1),
        "baseline": {original[k][0]["fantasy_team"]: {"drop": names(d), "add": names(a)}
                     for k, (_, d, a) in baseline.items() if a and original[k]},
        "through": P.through_date(),
        "shapes": [f"{g}-for-{r}" for g, r in shapes],
        "replacement_fpg": {k: round(v, 2) for k, v in m.repl.items()},
        "my_roster": sorted((card(p) for p in original[config.MY_TEAM_KEY]), key=lambda c: -c["proj_fpg"]),
        "my_playoff_points": round(my_po_base, 1) if days else None,
        "trades": trades,
        "players": {p["name"]: card(p) for p in everyone},
    }


def print_breakdown(t):
    """Each player's numbers and his worth to the team he leaves and joins."""
    name_col = any(r["name_pts"] is not None for r in t["breakdown"])
    head = (f"       {'':<10}{'Player':<22}{'NHL':<5}{'FP/G':>6}{'Avail':>7}{'Proj':>6}{'Games':>6}"
            f"{'Alone':>7}{'Leaves':>8}{'Joins':>7}" + (f"{'Name':>6}" if name_col else ""))
    print(style(head, "dim"))
    cell = lambda v: f"{v:+.0f}" if v is not None else "-"
    f = lambda v: f"{v:.2f}" if v is not None else "-"
    for r in t["breakdown"]:
        avail = r["durability"] * r["share"]
        name = r["name"] + (f" ({r['status']})" if r["status"] else "")
        print(f"       {r['role']:<10}{name[:21]:<22}{r['nhl_team']:<5}{r['rate']:>6.2f}{avail:>7.0%}"
              f"{r['proj']:>6.2f}{r['games']:>6}{r['alone']:>7.0f}{cell(r['old']):>8}{cell(r['new']):>7}"
              + (f"{r['name_pts']:>6.1f}" if name_col else ""))
    pitch = [r for r in t["breakdown"] if r["role"] in ("give", "get")]
    print(style(f"\n       {'Pitch (what they see)':<32}{'Season':>7}{'Last30':>7}{'Proj':>6}{'Above':>7}{'Value':>7}", "dim"))
    for r in pitch:
        print(f"       {r['role']:<10}{r['name'][:21]:<22}{f(r['season_fpg']):>7}{f(r['last30_fpg']):>7}"
              f"{r['surface_rate']:>6.2f}{r['surface_vor']:>7.2f}{r['surface_pts']:>7.0f}")
    tot = lambda role: sum(r["surface_pts"] for r in pitch if r["role"] == role)
    print(f"       Value: they get {tot('give'):.0f}, you get {tot('get'):.0f}")
    print(style("       Season / Last30: FP per game so far (Yahoo shows these). Proj: projected FP per game "
                "(goalies: x share of starts). Above: Proj minus a replacement player.\n"
                "       Value: Above x a standard number of games (+ name value), the partner's surface view.\n", "dim"))
    print(style("       FP/G: per game played (goalies: per start). Avail: durability x start share. "
                "Proj = FP/G x Avail. Alone: Proj x games left before the fantasy playoffs.\n"
                "       Leaves / Joins: points the player adds to the team he leaves / joins, in the "
                "night-by-night simulation\n       (less than Alone when his games would sit on the bench). "
                "They overlap, so they don't add up exactly to the trade's totals.", "dim"))


def print_report(out, top):
    po = out["my_playoff_points"] is not None
    players = out["players"]
    repl = ", ".join(f"{k} {v:.2f}" for k, v in out["replacement_fpg"].items())
    print(style("Your roster", "bold") + style(f"   (replacement FP/G: {repl})", "dim"))
    print(style(f"  {'Player':<24}{'Pos':<4}{'FP/G':>6}{'VOR':>6}"
                + (f"{'PO games':>10}{'PO pts':>8}" if po else ""), "dim"))
    for c in out["my_roster"]:
        line = f"  {c['name']:<24}{c['pos']:<4}{c['proj_fpg']:>6.2f}{c['vor_fpg']:>6.2f}"
        if po:
            line += f"{c['playoff_games']:>10}{c['playoff_pts_alone']:>8.1f}"
        print(line + (" " + style(c["status"], "yellow") if c["status"] else ""))
    if po:
        print(f"  Your roster projects {style(out['my_playoff_points'], 'bold')} fantasy-playoff points.")

    mine_name = out["my_roster"][0]["fantasy_team"] if out["my_roster"] else None
    mv = out["baseline"].get(mine_name)
    if mv:
        print(style(f"  Baseline: you'd drop {', '.join(mv['drop'])} for {', '.join(mv['add'])} anyway; "
                    "trades are measured from that roster.", "dim"))
    shown = out["trades"][:top]
    if not shown and out.get("why_none"):
        print("\n" + style("No trades found.", "bold"))
        for line in out["why_none"]:
            print("  " + line)
        return
    print("\n" + style(f"Top {len(shown)} of {len(out['trades'])} value-even trades", "bold")
          + style(f"  ({', '.join(out['shapes'])})", "dim"))
    status = lambda n: (players.get(n) or {}).get("status")
    tag = lambda n, color: f"{n} ({players[n]['pos']}" + (
        ", " + (style(status(n), "yellow", "bold") if color else status(n)) if status(n) else "") + ")"
    who = lambda names, color=True: ", ".join(tag(n, color) for n in names)
    pad = lambda names: who(names) + " " * (width - len(who(names, False)))
    width = max([len(who(t["give"], False)) for t in shown] + [len(who(t["get"], False)) for t in shown] + [0])
    for i, t in enumerate(shown, 1):
        rank = f"  #{t['partner_rank']}, {t['partner_record']}" if "partner_rank" in t else ""
        print(f"\n{i:>3}. " + style(t["partner"], "bold", "cyan") + style(rank, "dim")
              + style(f"   {t['shape']}", "dim"))
        print(f"     {style('Give', 'red')}   {pad(t['give'])}  " + style(f"VOR {t['give_vor']:.2f}", "dim"))
        print(f"     {style('Get ', 'green')}   {pad(t['get'])}  " + style(f"VOR {t['get_vor']:.2f}", "dim"))
        label = lambda word: f" {word}" if t.get("breakdown") else ""   # the views are named with --explain
        print(f"     Season you {signed(t['my_rs_gain_pts'], '+.1f', ' pts')}   "
              f"them {signed(t['their_surface_gain_pts'], '+.1f', label('surface'))} "
              f"({signed(t['their_rs_gain_pts'], '+.1f', label('schedule'))})")
        if po:
            print(f"     Playoffs  you {signed(t['my_playoff_gain_pts'], '+.1f', ' pts')}")
        if "my_name_pts" in t:
            name = f"you {signed(t['my_name_pts'], '+.1f', ' season pts')}"
            if "my_name_po_pts" in t:
                name += f", {signed(t['my_name_po_pts'], '+.1f', ' playoff pts')}"
            print(f"     Name   {name}" + style("  (name value, included above; them the opposite)", "dim"))
        moves = [f"{what} {with_status(t[key], players)}" for what, key in
                 (("you drop", "you_drop"), ("they drop", "they_drop"),
                  ("you pick up", "you_add"), ("they pick up", "they_add")) if t[key]]
        if moves:
            print("     " + style("Moves  " + "; ".join(moves), "yellow"))
        if t.get("breakdown"):
            print_breakdown(t)


# ---------------------------------------------------------------- workbook
FONT = "Arial"
HEADER_FILL = PatternFill("solid", start_color="1F3864")
THIN = Side(style="thin", color="D9D9D9")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
GOOD = PatternFill("solid", start_color="C6EFCE")
BAD = PatternFill("solid", start_color="FFC7CE")
SCALE = dict(start_type="min", start_color="F8696B", mid_type="num", mid_value=0,
             mid_color="FFFFFF", end_type="max", end_color="63BE7B")


def _header(ws, row, names, widths):
    for i, (name, w) in enumerate(zip(names, widths), 1):
        c = ws.cell(row, i, name)
        c.font = Font(name=FONT, bold=True, color="FFFFFF")
        c.fill = HEADER_FILL
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = BORDER
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[row].height = 45


def _body(ws, first, last, ncols, formats):
    for row in ws.iter_rows(min_row=first, max_row=last, max_col=ncols):
        for c in row:
            c.font = Font(name=FONT, size=10)
            c.border = BORDER
            fmt = formats.get(c.column)
            if fmt:
                c.number_format = fmt
                c.alignment = Alignment(horizontal="center")


def write_workbook(out, path, tolerance):
    players = out["players"]
    trades = sorted(out["trades"], key=lambda t: -t.get("my_playoff_gain_pts", t["my_rs_gain_pts"]))
    wb = Workbook()
    ws = wb.active
    ws.title = "All Trades"
    cols = ["Partner", "Partner Rank", "Partner Record", "Shape", "You Get", "Get Pos", "You Give",
            "Give Pos", "Your Roster Moves", "Their Roster Moves", "Value In (VOR/g)", "Value Out (VOR/g)",
            "Value Gap (Out vs In)", "Your Reg-Season Change (pts)",
            "Their Change (pts, " + out["partner_view"] + ")", "Your Playoff Change (pts)",
            "Helps Your Season?", "Helps Your Playoffs?", "Helps Them?",
            "Their Change, Surface (pts)", "Their Change, Simulated (pts)"]
    _header(ws, 1, cols, [22, 8, 9, 8, 34, 10, 34, 10, 20, 20, 9, 9, 10, 12, 12, 11, 9, 9, 9, 12, 12])
    listed = lambda ns: with_status(ns, players)
    moves = lambda drop, add: "; ".join([f"drop {listed(drop)}"] * bool(drop) + [f"add {listed(add)}"] * bool(add))
    pos = lambda ns: "/".join(players[n]["pos"] for n in ns)
    for i, t in enumerate(trades):
        r = i + 2
        ws.append([t["partner"], t.get("partner_rank"), t.get("partner_record"), t["shape"],
                   listed(t["get"]), pos(t["get"]), listed(t["give"]), pos(t["give"]),
                   moves(t["you_drop"], t["you_add"]), moves(t["they_drop"], t["they_add"]),
                   t["get_vor"], t["give_vor"], f"=IF(K{r}=0,0,(L{r}-K{r})/K{r})",
                   t["my_rs_gain_pts"], t["their_gain_pts"], t.get("my_playoff_gain_pts"),
                   f'=IF(N{r}>0,"Yes","No")', f'=IF(P{r}>0,"Yes","No")', f'=IF(O{r}>0,"Yes","No")',
                   t["their_surface_gain_pts"], t["their_rs_gain_pts"]])
    last = len(trades) + 1
    _body(ws, 2, last, len(cols), {2: "0", 11: "0.00", 12: "0.00", 13: "+0%;-0%;0%",
                                   **{c: "+0.0;-0.0;0.0" for c in (14, 15, 16, 20, 21)}})
    for col in ("N", "O", "P"):
        ws.conditional_formatting.add(f"{col}2:{col}{last}", ColorScaleRule(**SCALE))
    for col in ("Q", "R", "S"):
        ws.conditional_formatting.add(f"{col}2:{col}{last}",
                                      CellIsRule(operator="equal", formula=['"Yes"'], fill=GOOD))
        ws.conditional_formatting.add(f"{col}2:{col}{last}",
                                      CellIsRule(operator="equal", formula=['"No"'], fill=BAD))
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{last}"
    ws.freeze_panes = "E2"

    wp = wb.create_sheet("Players")
    pcols = ["Player", "Pos", "NHL Team", "Fantasy Team", "Status", "Proj FP/G (rest of season)",
             "Value Over Replacement (VOR/g)", "Rate FP/GP", "Availability",
             "This Season FPts", "This Season GP", "Last 30 FPts", "Last 30 GP",
             "Last Season FPts", "Last Season GP", "2 Seasons Ago FPts", "2 Seasons Ago GP",
             "Playoff Games", "Playoff Pts if Always Started"]
    _header(wp, 1, pcols, [22, 5, 8, 22, 7, 10, 10, 8, 9, 9, 7, 9, 7, 9, 7, 9, 7, 9, 10])
    my_team = out["my_roster"][0]["fantasy_team"] if out["my_roster"] else None
    rows = sorted(players.values(), key=lambda c: (c["fantasy_team"] != my_team, c["fantasy_team"] or "",
                                                   c["pos"], -c["proj_fpg"]))
    for c in rows:
        win = lambda k: c.get(k) or {"fpts": None, "gp": None}
        wp.append([c["name"], c["pos"], c["nhl_team"], c["fantasy_team"], c["status"],
                   c["proj_fpg"], c["vor_fpg"], c["rate_fpg"], c["availability"],
                   win("season")["fpts"], win("season")["gp"], win("last30")["fpts"], win("last30")["gp"],
                   win("prev1")["fpts"], win("prev1")["gp"], win("prev2")["fpts"], win("prev2")["gp"],
                   c.get("playoff_games"), c.get("playoff_pts_alone")])
    plast = len(rows) + 1
    _body(wp, 2, plast, len(pcols), {6: "0.00", 7: "0.00", 8: "0.00", 9: "0%", 10: "0.0", 11: "0",
                                     12: "0.0", 13: "0", 14: "0.0", 15: "0", 16: "0.0", 17: "0",
                                     18: "0", 19: "0.0"})
    for col in ("F", "G", "S"):
        wp.conditional_formatting.add(f"{col}2:{col}{plast}", ColorScaleRule(
            start_type="min", start_color="F8696B", mid_type="percentile", mid_value=50,
            mid_color="FFEB84", end_type="max", end_color="63BE7B"))
    wp.auto_filter.ref = f"A1:{get_column_letter(len(pcols))}{plast}"
    wp.freeze_panes = "B2"

    wr = wb.create_sheet("Read Me", 0)
    lines = [
        (f"Trade options: value-even {', '.join(out['shapes'])} trades (stats through {out['through']})", True),
        ("", False),
        (f"{len(trades)} trades, VOR within +/-{round(100 * tolerance)}%. Use the filter arrows on "
         "'All Trades'. Sorted by Your Playoff Change (or season change), best first.", False),
        ("", False),
        ("Columns", True),
        ("Value In / Out: total projected fantasy points per game above a waiver-level player at the position.", False),
        ("Your / Their Roster Moves: when a side receives more players than it sends, its lowest-projected "
         "players are dropped to keep its roster size (assumed full). When it sends more, it picks up the "
         "free agent that adds the most points.", False),
        ("Value Gap: how much more (+) or less (-) value you send than you receive.", False),
        ("Your Reg-Season Change: change in your projected points for the rest of the regular season, "
         "simulated day by day over the NHL schedule with your best available lineup each night. Measured "
         "from your roster after the free-agent swaps you could make anyway.", False),
        (f"Their Change ({out['partner_view']}): how the trade looks for the other team. Surface: the projected "
         "points above replacement of the players changing hands over a standard number of games (no schedule, "
         "bench or durability: what another manager sees). Simulated: like yours. Both are in the last two "
         "columns.", False),
        ("Your Playoff Change: change in projected points over the fantasy playoff weeks, simulated day by "
         "day with Daily Faceoff's schedule, goalie start shares and an opponent-strength adjustment. "
         f"Your current roster projects {out.get('my_playoff_points')} points.", False),
        ("", False),
        ("Assumptions", True),
        ("Projections are about 75% this season (the last 30 days weighted a bit higher), with a little weight on the two previous seasons "
         "(Yahoo stats, league scoring). Current injuries are shown in parentheses after names but do not lower projections; durability (past games played) does.", False),
        ("", False),
        ("Rebuild: python main.py trades --playoffs --shape 1x1 --shape 2x1 --all --tolerance 0.3 --xlsx", True),
    ]
    for i, (text, bold) in enumerate(lines, 1):
        c = wr.cell(i, 1, text)
        c.font = Font(name=FONT, bold=bold, size=14 if i == 1 else 10)
        c.alignment = Alignment(wrap_text=True, vertical="top")
    wr.column_dimensions["A"].width = 120
    wb.calculation.fullCalcOnLoad = True
    wb.save(path)


def save_json(out, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")
