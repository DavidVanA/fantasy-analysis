"""Find even 2-for-1 trade targets for your team from league-player-stats.json.

Makes no API calls. Run scripts/get-league-player-stats.py first.

Each rostered player gets a projected fantasy points per game (FP/G),
blending this season, the last 30 days and the two previous seasons, with
each part weighted by how many games it covers. Value over replacement
(VOR) per game is projected FP/G minus a replacement level for the
position (roughly the best player you could pick up off waivers).

A 2-for-1 is "even" when the VOR you give up (two players) is within a
tolerance of the VOR you get back (one player); the side giving two also
gets a free roster spot. Trades are ranked by how much they improve your
best starting lineup, and also report the effect on the other team's
lineup so both sides can be checked.

With --schedule (the playoff-schedule.json written by get-playoff-sos.py),
trades are ranked by your projected fantasy-playoff points instead: each
playoff day, your best healthy F/D/G whose NHL teams play fill your
starting slots (so team games and light nights count), goalies count for
their share of starts, and each game is nudged up or down by Daily
Faceoff's opponent rating for that week. A trade may cost a little
regular-season value (--max-rs-loss) if it gains playoff points.

Usage:
    python scripts/find-trade-targets.py
    python scripts/find-trade-targets.py --schedule playoff-schedule.json
    python scripts/find-trade-targets.py --tolerance 0.2 --top 25
    python scripts/find-trade-targets.py --give "Artturi Lehkonen"
"""

import argparse
import itertools
import json
from collections import defaultdict

SLOTS = {"F": 6, "D": 4, "G": 2}
# How predictive each window is. Within a window, more games = more weight.
# "early" is this season before the last 30 days, so no game counts twice.
WEIGHTS = {"last30": 1.25, "early": 1.0, "prev1": 0.5, "prev2": 0.25}
PRIOR_GAMES = {"F": 20, "D": 20, "G": 15}  # shrink small samples toward average
# Rest-of-season availability by Yahoo injury status (rough).
AVAILABILITY = {None: 1.0, "DTD": 0.9, "O": 0.6, "IR": 0.5, "IR-LT": 0.25, "NA": 0.0}


def blended_rate(p, denom, avg):
    """Weighted fantasy points per unit of denom(p, window) across windows,
    shrunk toward avg."""
    num = den = 0.0
    for key, w in WEIGHTS.items():
        win = p.get(key)
        d = denom(p, key, win) if win else 0
        if d > 0:
            num += w * win["fpts"]
            den += w * d
    prior = PRIOR_GAMES[p["position"]]
    return (num + prior * avg) / (den + prior)


def best_lineup(players, value):
    """Sum of the best per-game values that fill the starting slots."""
    total = 0.0
    for pos, n in SLOTS.items():
        vals = sorted((value[p["player_key"]] for p in players if p["position"] == pos), reverse=True)
        total += sum(vals[:n])
    return total


YAHOO_TO_DFO = {"LA": "LAK", "NJ": "NJD", "SJ": "SJS", "TB": "TBL"}
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
# Only long-term statuses keep a player out of the March playoffs.
PLAYOFF_AVAILABILITY = {"IR-LT": 0.25, "NA": 0.0}


def load_schedule(path):
    """Return list of playoff days: {nhl_team: matchup_rating} for teams
    that play that day, plus the league-average rating."""
    data = json.load(open(path, encoding="utf-8"))
    ratings = [t["sos"]["averageOpponentStrength"] for w in data["weeks"] for t in w["teams"]]
    avg = sum(ratings) / len(ratings)
    days = []
    for w in data["weeks"]:
        for d in DAYS:
            days.append({t["abbreviation"]: t["sos"]["averageOpponentStrength"]
                         for t in w["teams"] if t["games"].get(d)})
    return days, avg


def playoff_points(players, per_game, days, avg_rating, weight):
    """Projected fantasy points over the playoff days, starting the best
    available players at each position every day."""
    total = 0.0
    for day in days:
        for pos, n in SLOTS.items():
            vals = []
            for p in players:
                team = YAHOO_TO_DFO.get(p["nhl_team"], p["nhl_team"])
                if p["position"] == pos and team in day:
                    vals.append(per_game[p["player_key"]] * (1 + weight * (day[team] - avg_rating) / avg_rating))
            total += sum(sorted(vals, reverse=True)[:n])
    return total


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-i", "--input", default="league-player-stats.json")
    ap.add_argument("--team-key", default="477.l.28370.t.4", help="Your fantasy team key")
    ap.add_argument("--tolerance", type=float, default=0.15,
                    help="Max VOR gap between the two sides, as a fraction (default 0.15)")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--availability", action="append", default=[], metavar="NAME=FRACTION",
                    help="Override a player's expected share of remaining games, "
                         "e.g. --availability \"Mikhail Sergachev=0.85\" (repeatable)")
    ap.add_argument("--give", action="append", default=[], metavar="NAME",
                    help="Only show trades that include this player of yours (repeatable)")
    ap.add_argument("--schedule", help="playoff-schedule.json from get-playoff-sos.py; "
                                         "ranks trades by playoff points")
    ap.add_argument("--matchup-weight", type=float, default=0.15,
                    help="How much DFO's opponent rating moves a game's value: a team "
                         "with twice the average rating gets +15%% (default 0.15)")
    ap.add_argument("--max-rs-loss", type=float, default=0.4,
                    help="With --schedule: most regular-season lineup FP/day you'll give up "
                         "(default 0.4, about 1.5 points a week)")
    ap.add_argument("--standings", help="standings.json from get-standings.py; adds each "
                                          "partner's rank and record")
    ap.add_argument("--all", action="store_true",
                    help="Keep every value-even trade, even ones that don't help you")
    ap.add_argument("-o", "--output", default="trade-targets.json")
    args = ap.parse_args()

    data = json.load(open(args.input, encoding="utf-8"))
    players = data["players"]
    for p in players:
        seasons = sorted(k for k in p if k[:2] == "20" and "-" in k)
        p["prev1"], p["prev2"] = (p[seasons[-1]], p[seasons[-2]]) if len(seasons) >= 2 else (None, None)
        p["early"] = {"fpts": p["season"]["fpts"] - p["last30"]["fpts"],
                      "gp": p["season"]["gp"] - p["last30"]["gp"]}

    # Games each NHL team has played (most games by any rostered teammate),
    # for goalie start shares.
    team_games = defaultdict(lambda: {"season": 0, "last30": 0})
    for p in players:
        tg = team_games[p["nhl_team"]]
        for w in ("season", "last30"):
            tg[w] = max(tg[w], p[w]["gp"])

    def per_gp(p, key, win):
        return win["gp"]

    # Every position gets a per-game-played rate. Goalies are then scaled
    # by their current share of starts (this season, recent games weighted
    # up), since a goalie's weekly value depends on how often he plays.
    pos_avg = {}
    for pos in SLOTS:
        group = [p for p in players if p["position"] == pos]
        pos_avg[pos] = (sum(p["season"]["fpts"] for p in group)
                        / max(1, sum(p["season"]["gp"] for p in group)))
    rate = {p["player_key"]: blended_rate(p, per_gp, pos_avg[p["position"]]) for p in players}

    def start_share(p):
        tg = team_games[p["nhl_team"]]
        early_tg = tg["season"] - tg["last30"]
        num = WEIGHTS["last30"] * p["last30"]["gp"] + WEIGHTS["early"] * p["early"]["gp"]
        den = WEIGHTS["last30"] * tg["last30"] + WEIGHTS["early"] * early_tg
        return min(1.0, num / den) if den else 0.0

    avail = {p["player_key"]: (AVAILABILITY.get(p.get("status"), 0.8)
                               * (start_share(p) if p["position"] == "G" else 1.0))
             for p in players}
    overrides = dict(a.rsplit("=", 1) for a in args.availability)
    for p in players:
        if p["name"] in overrides:
            avail[p["player_key"]] = float(overrides.pop(p["name"]))
    if overrides:
        ap.error(f"unknown player(s) in --availability: {', '.join(overrides)}")
    proj = {k: rate[k] * avail[k] for k in rate}

    # Replacement level: the projection of the last starter-quality player
    # at each position league-wide (12 teams x starting slots), i.e. what a
    # team can find on its bench or waivers.
    teams = {p["fantasy_team_key"] for p in players}
    repl = {}
    for pos, n in SLOTS.items():
        vals = sorted((proj[p["player_key"]] for p in players if p["position"] == pos), reverse=True)
        repl[pos] = vals[min(len(vals) - 1, n * len(teams))]
    vor = {p["player_key"]: max(0.0, proj[p["player_key"]] - repl[p["position"]]) for p in players}

    by_team = defaultdict(list)
    for p in players:
        by_team[p["fantasy_team_key"]].append(p)
    mine = by_team[args.team_key]
    unknown = set(args.give) - {p["name"] for p in mine}
    if unknown:
        ap.error(f"not on your roster: {', '.join(sorted(unknown))}")
    my_base = best_lineup(mine, proj)

    days = None
    if args.schedule:
        days, avg_rating = load_schedule(args.schedule)
        po_game = {p["player_key"]: rate[p["player_key"]]
                   * PLAYOFF_AVAILABILITY.get(p.get("status"), 1.0)
                   * (start_share(p) if p["position"] == "G" else 1.0)
                   for p in players}
        missing = {p["nhl_team"] for p in players
                   if YAHOO_TO_DFO.get(p["nhl_team"], p["nhl_team"]) not in
                   {t for d in days for t in d}}
        if missing:
            print(f"Warning: no playoff games found for NHL team(s) {sorted(missing)}")
        po = lambda roster: playoff_points(roster, po_game, days, avg_rating, args.matchup_weight)
        my_po_base = po(mine)

    standing = {}
    if args.standings:
        for t in json.load(open(args.standings, encoding="utf-8"))["teams"]:
            standing[t["team_key"]] = t

    trades = []
    for give in itertools.combinations(mine, 2):
        if not set(args.give) <= {g["name"] for g in give}:
            continue
        give_keys = {g["player_key"] for g in give}
        give_vor = sum(vor[k] for k in give_keys)
        for team_key, roster in by_team.items():
            if team_key == args.team_key:
                continue
            their_base = best_lineup(roster, proj)
            for get in roster:
                get_vor = vor[get["player_key"]]
                if get_vor <= 0:
                    continue
                gap = (give_vor - get_vor) / get_vor
                if abs(gap) > args.tolerance:
                    continue
                my_after = [p for p in mine if p["player_key"] not in give_keys] + [get]
                their_after = [p for p in roster if p["player_key"] != get["player_key"]] + list(give)
                my_gain = best_lineup(my_after, proj) - my_base
                their_gain = best_lineup(their_after, proj) - their_base
                extra = {}
                if days:
                    if my_gain < -args.max_rs_loss and not args.all:
                        continue
                    po_gain = po(my_after) - my_po_base
                    if po_gain <= 0 and not args.all:
                        continue
                    extra = {"my_playoff_gain_pts": round(po_gain, 1)}
                elif my_gain <= 0 and not args.all:
                    continue
                if team_key in standing:
                    st = standing[team_key]
                    extra["partner_rank"] = st["rank"]
                    extra["partner_record"] = f"{st['wins']}-{st['losses']}-{st['ties']}"
                trades.append({**extra,
                    "partner": get["fantasy_team"],
                    "get": get["name"],
                    "give": [g["name"] for g in give],
                    "give_vor": round(give_vor, 4),
                    "get_vor": round(get_vor, 4),
                    "vor_gap_pct": round(100 * gap, 1),
                    "my_lineup_gain_fpg": round(my_gain, 2),
                    "their_lineup_gain_fpg": round(their_gain, 2),
                })

    # Prefer trades that help you and don't hurt them much (more likely accepted).
    if days:
        # Playoff points gained, less a penalty if the other team's lineup
        # gets worse (3 weeks of ~3.5 game days per their FP/day loss).
        trades.sort(key=lambda t: t["my_playoff_gain_pts"]
                    + 10 * min(0, t["their_lineup_gain_fpg"]), reverse=True)
    else:
        trades.sort(key=lambda t: (t["my_lineup_gain_fpg"] + min(0, t["their_lineup_gain_fpg"])),
                    reverse=True)

    def card(p):
        k = p["player_key"]
        return {
            "name": p["name"], "pos": p["position"], "nhl_team": p["nhl_team"],
            "fantasy_team": p["fantasy_team"], "status": p.get("status"),
            "rate_fpg": round(rate[k], 2), "availability": avail[k], "proj_fpg": round(proj[k], 2), "vor_fpg": round(vor[k], 2),
            "season": p["season"], "last30": p["last30"], "prev1": p["prev1"], "prev2": p["prev2"],
            **({"playoff_games": sum(1 for d in days if YAHOO_TO_DFO.get(p["nhl_team"], p["nhl_team"]) in d),
                "playoff_pts_alone": round(playoff_points([p], po_game, days, avg_rating,
                                                          args.matchup_weight), 1)} if days else {}),
        }

    out = {
        "replacement_fpg": {k: round(v, 2) for k, v in repl.items()},
        "my_roster": sorted((card(p) for p in mine), key=lambda c: -c["proj_fpg"]),
        "my_playoff_points": round(my_po_base, 1) if days else None,
        "trades": trades[:args.top],
        "players": {p["name"]: card(p) for p in players},
    }
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")

    print("Replacement FP/G:", out["replacement_fpg"])
    print("\nYour roster (projected FP/G, VOR):")
    for c in out["my_roster"]:
        po_txt = (f"  playoffs: {c['playoff_games']:>2} games, {c['playoff_pts_alone']:>5.1f} pts"
                  if days else "")
        print(f"  {c['name']:<22}{c['pos']:<2} {c['proj_fpg']:>5.2f} {c['vor_fpg']:>5.2f}{po_txt}  {c['status'] or ''}")
    print(f"\nTop {len(out['trades'])} even 2-for-1 trades:")
    for t in out["trades"]:
        rank = f" #{t['partner_rank']} {t['partner_record']}" if "partner_rank" in t else ""
        print(f"  {' + '.join(t['give']):<44} -> {t['get']:<22} ({t['partner']}{rank})  "
              f"VOR {t['give_vor']:.2f} vs {t['get_vor']:.2f}  me {t['my_lineup_gain_fpg']:+.2f}  "
              f"them {t['their_lineup_gain_fpg']:+.2f}"
              + (f"  playoffs {t['my_playoff_gain_pts']:+.1f} pts" if days else ""))


if __name__ == "__main__":
    main()
