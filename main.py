"""Yahoo fantasy hockey analysis for David's Dazzling Team.

Every command first brings the player cache (data/fantasy.db) up to date:
each Yahoo source is fetched at most once a day, so later commands that day
make no Yahoo calls. --refresh SOURCE / --force refetch, --offline skips the update.

Usage:
    python main.py update                     # refresh the cache only
    python main.py --refresh rosters update   # refetch one source (--force: all)
    python main.py player "Quinn Hughes"      # game log, last 30, past seasons
    python main.py roster ["Team name"]       # a fantasy roster (default: yours)
    python main.py changes [--days 7]         # recent adds, drops and trades
    python main.py standings
    python main.py trades [--shape 1x1 --shape 3x1] [--playoffs] [--xlsx]
    python main.py free-agents
    python main.py playoffs                   # playoff schedule workbook
    python main.py api-stats                  # Yahoo request counts / rate-limit events
    python main.py setup-oauth                # write oauth2.json from .env
"""
import argparse
import datetime as dt
import json
import os
import sys
import time

from fantasy import cache, config, db, players as P
from fantasy.term import style

SOURCES_HELP = f"one or more of {', '.join(cache.SOURCES)}, or all"


def out_path(name):
    config.OUTPUT_DIR.mkdir(exist_ok=True)
    return config.OUTPUT_DIR / name


# ---------------------------------------------------------------- commands
def cmd_update(con, args):
    pass   # ensure_fresh already ran


def cmd_player(con, args):
    matches = P.find(con, args.name)
    if not matches:
        sys.exit(f"No cached player matches {args.name!r}. Only rostered players and tracked "
                 "free agents are cached.")
    if len(matches) > 1 and not args.first:
        for m in matches:
            print(f"  {m['name']} ({m['position']}, {m['nhl_team']}) {m['player_key']}")
        sys.exit("Several players match; give the full name or use --first")
    p = matches[0]
    k = p["player_key"]
    w = P.windows(con, [k])[k]
    log = P.game_log(con, k)
    tot = P.stat_totals(con, k)
    owner = con.execute("""SELECT t.name FROM rosters r JOIN teams t USING (team_key)
                           WHERE r.player_key=? AND r.snapshot_date=?""",
                        (k, P.last_snapshot(con, "rosters"))).fetchone()
    out = {"name": p["name"], "player_key": k, "nhl_team": p["nhl_team"], "position": p["position"],
           "status": p["status"], "fantasy_team": owner["name"] if owner else "free agent",
           "through": P.through_date(), "windows": w,
           "past_seasons": {str(s): v for s, v in tot.items() if s != "season"}, "games": log}
    if args.json:
        path = out_path(f"player-{P.norm(p['name'])}.json")
        path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Wrote {path}", file=sys.stderr)

    def line(label, win):
        if not win or not win["gp"]:
            return f"  {label:<14} -"
        return f"  {label:<14} {win['gp']:>3} GP  {win['fpts']:>7.2f} FP  {win['fpts'] / win['gp']:.2f} FP/GP"

    print(f"{p['name']}  {p['position']}  {p['nhl_team']}  {p['status'] or ''}  "
          f"({out['fantasy_team']})  stats through {out['through']}")
    year = cache.season_year()
    print(line(f"{year}-{str(year + 1)[2:]}", w["season"]))
    print(line("last 30 days", w["last30"]))
    print(line(f"{year - 1}-{str(year)[2:]}", w["prev1"]))
    print(line(f"{year - 2}-{str(year - 1)[2:]}", w["prev2"]))
    goalie = p["position"] == "G"
    if not goalie:
        dur, league = P.durability(con)
        d = dur.get(k)
        if d:
            hist = ", ".join(f"{s}-{str(s + 1)[2:]} {gp}" for s, gp in d["all_seasons"].items())
            print(f"  durability     expects {d['share']:.0%} of games played (league-relevant avg "
                  f"{league:.0%}); NHL GP: {hist or 'none'}")
    missed = P.missed_games(con, k, p["nhl_team"])
    mmss = lambda s: f"{s // 60}:{s % 60:02d}" if s is not None else "-"
    if log:
        label = "no start" if goalie else "missed"
        print(f"  {label + ':':<14} {len(missed)} of {len(log) + len(missed)} team games"
              + (f" ({', '.join(d[5:] for d in missed[-10:])}{', ...' if len(missed) > 10 else ''})" if missed else ""))
        tois = [g["toi"] for g in log if g["toi"] is not None]
        recent = [g["toi"] for g in log[-10:] if g["toi"] is not None]
        if tois and not goalie:
            print(f"  {'TOI':<14} {mmss(sum(tois) // len(tois))} per game this season, "
                  f"{mmss(sum(recent) // len(recent))} over the last {len(recent)}")
        cats = list(log[0]["stats"])
        print("\n  " + f"{'date':<11}{'FP':>6}{'TOI':>7}  " + " ".join(f"{c:>4}" for c in cats))
        rows = sorted([(g["date"], g) for g in log] + [(d, None) for d in missed], key=lambda x: x[0])
        for date, g in rows[-args.games:] if args.games else rows:
            if g is None:
                print(style(f"  {date:<11}{'-':>6}{'-':>7}  {label} (team played)", "yellow"))
            else:
                print(f"  {date:<11}{g['fpts']:>6.2f}{mmss(g['toi']):>7}  "
                      + " ".join(f"{g['stats'][c]:>4}" for c in cats))


def cmd_roster(con, args):
    rows = P.rostered(con)
    if args.all:
        team_keys = {r["fantasy_team_key"] for r in rows}
    elif args.team:
        team_keys = {r["fantasy_team_key"] for r in rows if P.norm(args.team) in P.norm(r["fantasy_team"] or "")}
        if not team_keys:
            sys.exit(f"No team matches {args.team!r}")
    else:
        team_keys = {config.MY_TEAM_KEY}
    # Position rank: by season fantasy points among all cached players at the position.
    everyone = P.windows(con)
    pos_of = {r["player_key"]: r["position"] for r in con.execute("SELECT player_key, position FROM players")}
    for tk in sorted(team_keys, key=lambda k: int(k.rsplit(".", 1)[-1])):
        team = [r for r in rows if r["fantasy_team_key"] == tk]
        print(f"\n{team[0]['fantasy_team']} ({tk})")
        order = {"F": 0, "D": 1, "G": 2}
        for p in sorted(team, key=lambda p: (order.get(p["position"], 3), -p["season"]["fpts"])):
            rank = 1 + sum(1 for k, w in everyone.items()
                           if pos_of.get(k) == p["position"] and w["season"]["fpts"] > p["season"]["fpts"])
            s, l = p["season"], p["last30"]
            print(f"  {p['selected_position'] or '':<3} {p['name']:<24} {p['position']} {p['nhl_team']:<4} "
                  f"{p['status'] or '':<5} #{rank:<4} {s['fpts']:>6.1f} FP {s['gp']:>3} GP   "
                  f"last 30: {l['fpts']:>5.1f} FP {l['gp']:>2} GP")
    print("\n# = rank by season fantasy points among cached players at that position")


def cmd_changes(con, args):
    tx = P.transactions(con, args.days)
    print(f"Adds, drops and trades in the last {args.days} days:")
    for t in tx:
        moves = "; ".join(f"{m['action']} {m['player']} ({m['pos']} {m['nhl_team']}) "
                          f"{m['from']} -> {m['to']}" for m in t["moves"])
        print(f"  {t['when']}  {moves}")
    if not tx:
        print("  none")
    # Roster snapshots also catch moves that aren't transactions (e.g. commissioner edits).
    snaps, changes = P.roster_changes(con)
    if len(snaps) < 2:
        return
    days = (dt.date.today() - dt.date.fromisoformat(snaps[0])).days + 1
    explained = {m["player"] for t in P.transactions(con, days) for m in t["moves"]}
    other = [c for c in changes if c["player"] not in explained]
    if other:
        print(f"\nOther roster differences {snaps[0]} -> {snaps[1]}:")
        for c in other:
            print(f"  {c['player']:<26} {c['from']} -> {c['to']}")


def cmd_standings(con, args):
    for t in P.standings(con):
        print(f"{t['rank']:>2}. {t['name']:<30} {t['wins']}-{t['losses']}-{t['ties']}  "
              f"PF {t['points_for']:.1f}  PA {t['points_against']:.1f}  GB {t['games_back']}")


def cmd_trades(con, args):
    from fantasy.analysis import trades
    avail = dict(a.rsplit("=", 1) for a in args.availability)
    out = trades.find_trades(con, shapes=trades.parse_shapes(args.shape or ["2x1"]),
                             tolerance=args.tolerance, give=args.give, get=args.get, availability=avail,
                             playoffs=args.playoffs, matchup_weight=args.matchup_weight,
                             max_rs_loss=args.max_rs_loss, keep_all=args.all,
                             allow_throw_ins=args.allow_throw_ins, they_improve=args.they_improve,
                             name_weight=args.name_weight, explain=args.top if args.explain else 0,
                             partner_view=args.partner_view)
    trades.print_report(out, args.top)
    path = out_path("trades.json")
    trades.save_json(out, path)
    print(f"\nWrote {path}", file=sys.stderr)
    if args.xlsx:
        x = out_path("trades.xlsx")
        trades.write_workbook(out, x, args.tolerance)
        print(f"Wrote {x}", file=sys.stderr)


def cmd_free_agents(con, args):
    from fantasy.analysis import free_agents
    out = free_agents.find_free_agents(con)
    free_agents.print_report(out, args.top)
    path = out_path("free-agents.json")
    free_agents.save_json(out, path)
    print(f"\nWrote {path}", file=sys.stderr)


def cmd_schedule(con, args):
    """Teams ranked by their NHL schedule for the rest of the regular season."""
    from fantasy.analysis.playoffs import LIGHT_NIGHT_MAX, dfo_team, schedule_days
    today = cache.today()
    rs = P.regular_season_days(con, today.isoformat())
    rs_end = rs[-1][0]
    po_end = dt.date.fromisoformat(config.PLAYOFF_WEEKS[-1]) + dt.timedelta(days=6)
    po = P.future_days(con, config.PLAYOFF_WEEKS[0], po_end.isoformat())
    light = lambda teams: len(teams) // 2 <= LIGHT_NIGHT_MAX
    teams = sorted({t for _, d in rs + po for t in d})
    po_days, _ = schedule_days(con)
    rows = []
    for t in teams:
        dates = [d for d, ts in rs if t in ts]
        b2b = sum(1 for d in dates if (dt.date.fromisoformat(d) - dt.timedelta(days=1)).isoformat() in dates)
        ratings = [d[dfo_team(t)] for d in po_days if dfo_team(t) in d]
        rows.append({"team": t, "games": len(dates), "light": sum(1 for d, ts in rs if t in ts and light(ts)),
                     "b2b": b2b, "po_games": sum(1 for _, ts in po if t in ts),
                     "po_light": sum(1 for _, ts in po if t in ts and light(ts)),
                     "po_rating": sum(ratings) / len(ratings) if ratings else None})
    key = {"games": lambda r: (r["games"], r["light"]), "light": lambda r: (r["light"], r["games"]),
           "playoffs": lambda r: (r["po_games"], r["po_light"], r["po_rating"] or 0)}[args.sort]
    rows.sort(key=key, reverse=True)
    print(f"Schedule {today.isoformat()} to {rs_end} (regular season), then fantasy playoffs "
          f"{config.PLAYOFF_WEEKS[0]} to {po_end.isoformat()}. Sorted by {args.sort}.")
    print(style(f"Light night = {LIGHT_NIGHT_MAX} or fewer NHL games (fewer of your players compete for "
                "lineup slots). Playoff matchup: Daily Faceoff rating, higher = easier opponents.", "dim"))
    print(style(f"\n  {'#':>2}  {'Team':<5}{'Games':>6}{'Light':>7}{'B2B':>5}   {'PO games':>8}{'PO light':>9}"
                f"{'PO matchup':>11}", "bold"))
    top, bottom = rows[0]["games"], rows[-1]["games"]
    for i, r in enumerate(rows, 1):
        g = f"{r['games']:>6}"
        g = style(g, "green") if r["games"] == top else style(g, "red") if r["games"] == bottom else g
        po_r = f"{r['po_rating']:.1f}" if r["po_rating"] is not None else "-"
        print(f"  {i:>2}  {r['team']:<5}{g}{r['light']:>7}{r['b2b']:>5}   {r['po_games']:>8}{r['po_light']:>9}{po_r:>11}")
    if args.weeks:
        monday = today - dt.timedelta(days=today.weekday())
        weeks = [monday + dt.timedelta(weeks=i) for i in range(args.weeks)]
        days = dict(P.future_days(con, weeks[0].isoformat(), (weeks[-1] + dt.timedelta(days=6)).isoformat()))
        print(style(f"\n  Games per week (week of; this week counts only games from today)\n  {'Team':<5}"
                    + "".join(f"{w.strftime('%m-%d'):>7}" for w in weeks), "bold"))
        for r in rows:
            counts = [sum(1 for i in range(7) if r["team"] in days.get((w + dt.timedelta(days=i)).isoformat(), ()))
                      for w in weeks]
            print(f"  {r['team']:<5}" + "".join(
                style(f"{c:>7}", "green") if c >= 4 else style(f"{c:>7}", "red") if c <= 2 else f"{c:>7}"
                for c in counts))


def cmd_playoffs(con, args):
    from fantasy.analysis import playoffs
    mine = [p for p in P.rostered(con) if p["fantasy_team_key"] == config.MY_TEAM_KEY]
    path = out_path("playoff-sos.xlsx")
    order, totals = playoffs.build_workbook(con, mine, path)
    teams = {playoffs.dfo_team(p["nhl_team"]) for p in mine}
    print("Playoff weeks, your players' NHL teams (games, light nights):")
    for t in order:
        if t in teams:
            print(f"  {t:<4} {totals[t][0]:>2} games, {totals[t][1]} light nights  "
                  + ", ".join(p["name"] for p in mine if playoffs.dfo_team(p["nhl_team"]) == t))
    print(f"Wrote {path}", file=sys.stderr)


def cmd_api_stats(con, args):
    now = time.time()
    day0 = dt.datetime.combine(dt.date.today(), dt.time()).timestamp()
    n_today = con.execute("SELECT COUNT(*) FROM api_requests WHERE ts >= ?", (day0,)).fetchone()[0]
    n_all = con.execute("SELECT COUNT(*) FROM api_requests").fetchone()[0]
    print(f"Yahoo requests: {n_today} today, {n_all} logged in total")
    for label, secs in (("minute", 60), ("hour", 3600)):
        row = con.execute(f"""SELECT CAST(ts / {secs} AS INTEGER) AS b, COUNT(*) AS n FROM api_requests
                              GROUP BY b ORDER BY n DESC LIMIT 1""").fetchone()
        if row:
            when = dt.datetime.fromtimestamp(row["b"] * secs).strftime("%Y-%m-%d %H:%M")
            print(f"  busiest {label}: {row['n']} requests ({when})")
    # Sliding-window peak per minute (not just clock minutes).
    ts = [r[0] for r in con.execute("SELECT ts FROM api_requests ORDER BY ts")]
    peak, j = 0, 0
    for i, t in enumerate(ts):
        while ts[j] < t - 60:
            j += 1
        peak = max(peak, i - j + 1)
    print(f"  peak in any 60-second window: {peak}")
    by_status = con.execute("SELECT status, COUNT(*) n FROM api_requests GROUP BY status").fetchall()
    print("  by HTTP status: " + ", ".join(f"{r['status']}: {r['n']}" for r in by_status))
    events = con.execute("SELECT * FROM rate_limit_events ORDER BY ts").fetchall()
    print(f"\nRate-limit events: {len(events)}")
    for e in events:
        when = dt.datetime.fromtimestamp(e["ts"]).strftime("%Y-%m-%d %H:%M:%S")
        print(f"  {when}  HTTP {e['status']}  after {e['last_1m']}/1 min, {e['last_10m']}/10 min, "
              f"{e['last_60m']}/60 min ({e['since_start']} in that run)")
    if args.endpoints:
        print("\nBy endpoint (last 7 days):")
        for r in con.execute("""SELECT endpoint, COUNT(*) n, AVG(ms) ms FROM api_requests
                                WHERE ts >= ? GROUP BY endpoint ORDER BY n DESC""", (now - 7 * 86400,)):
            print(f"  {r['n']:>5}  {r['ms']:>6.0f} ms  {r['endpoint']}")


def cmd_setup_oauth(con, args):
    from dotenv import load_dotenv
    load_dotenv(config.ROOT / ".env")
    creds = {"consumer_key": os.getenv("YAHOO_FANTASY_CLIENT_ID"),
             "consumer_secret": os.getenv("YAHOO_FANTASY_CLIENT_SECRET")}
    if not all(creds.values()):
        sys.exit("Set YAHOO_FANTASY_CLIENT_ID and YAHOO_FANTASY_CLIENT_SECRET in .env")
    config.OAUTH_FILE.write_text(json.dumps(creds), encoding="utf-8")
    print(f"Wrote {config.OAUTH_FILE}; the first Yahoo call will open the browser to authorize.")


# ---------------------------------------------------------------- CLI
def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--force", action="store_true", help="refetch every source even if fetched today")
    ap.add_argument("--refresh", action="append", default=[], metavar="SOURCE",
                    help=f"refetch one source even if fetched today ({SOURCES_HELP}); repeatable")
    ap.add_argument("--offline", action="store_true", help="skip the cache update (no API calls)")
    ap.add_argument("--max-rpm", type=int, help="cap Yahoo requests per minute")
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("update", help="refresh the cache").set_defaults(fn=cmd_update)

    s = sub.add_parser("player", help="one player's game log and stats")
    s.add_argument("name")
    s.add_argument("--games", type=int, default=0, help="show only the last N games")
    s.add_argument("--json", action="store_true", help="also write output/player-<name>.json")
    s.add_argument("--first", action="store_true", help="take the first match if several")
    s.set_defaults(fn=cmd_player)

    s = sub.add_parser("roster", help="a fantasy team's roster (default: yours)")
    s.add_argument("team", nargs="?")
    s.add_argument("--all", action="store_true", help="every team")
    s.set_defaults(fn=cmd_roster)

    s = sub.add_parser("changes", help="recent adds, drops and trades")
    s.add_argument("--days", type=int, default=7)
    s.set_defaults(fn=cmd_changes)
    sub.add_parser("standings").set_defaults(fn=cmd_standings)

    s = sub.add_parser("trades", help="value-even trade targets (any shape, default 2-for-1)")
    s.add_argument("--shape", action="append", metavar="GIVExGET",
                   help="players you give x players you get, e.g. 1x1, 2x1, 3x2 (repeatable; default 2x1). "
                        "'any' = every shape up to 2 a side; 'any3' up to 3 (takes a few minutes)")
    s.add_argument("--playoffs", action="store_true", help="rank by fantasy-playoff points")
    s.add_argument("--tolerance", type=float, default=0.15, help="max VOR gap, fraction (default 0.15)")
    s.add_argument("--top", type=int, default=20)
    s.add_argument("--give", action="append", default=[], metavar="NAME",
                   help="only trades that include this player of yours (repeatable)")
    s.add_argument("--get", action="append", default=[], metavar="NAME",
                   help="only trades that bring back this player (repeatable)")
    s.add_argument("--availability", action="append", default=[], metavar="NAME=FRACTION",
                   help='override expected share of remaining games, e.g. "Mikhail Sergachev=0.85"')
    s.add_argument("--matchup-weight", type=float, default=0.15)
    s.add_argument("--max-rs-loss", type=float, default=30,
                   help="with --playoffs: most regular-season points you'll give up (default 30)")
    s.add_argument("--they-improve", nargs="?", type=float, const=0.0, default=None, metavar="PTS",
                   help="only trades that add to the partner's rest-of-regular-season points "
                        "(by more than PTS, default 0)")
    s.add_argument("--partner-view", choices=["surface", "schedule"], default="surface",
                   help="judge the partner's side by projected points above replacement (surface, "
                        "default: what he sees) or by simulating his lineup over the schedule")
    s.add_argument("--explain", action="store_true",
                   help="break down each listed trade player by player (what he's worth to each team)")
    s.add_argument("--name-weight", nargs="?", type=float, const=0.10, default=0.0, metavar="W",
                   help="value well-known players higher: + W x projected points x popularity "
                        "(1 for the top draft pick, halving every 50 picks; default W 0.10)")
    s.add_argument("--all", action="store_true", help="keep value-even trades that don't help you")
    s.add_argument("--allow-throw-ins", action="store_true",
                   help="keep trades where a side would drop a player it just received")
    s.add_argument("--xlsx", action="store_true", help="also write output/trades.xlsx")
    s.set_defaults(fn=cmd_trades)

    s = sub.add_parser("free-agents", help="hot / bounce-back / returning free agents")
    s.add_argument("--top", type=int, default=10)
    s.set_defaults(fn=cmd_free_agents)

    s = sub.add_parser("schedule", help="NHL teams ranked by schedule for the rest of the season")
    s.add_argument("--sort", choices=["games", "light", "playoffs"], default="games",
                   help="games left (default), light-night games, or fantasy-playoff games")
    s.add_argument("--weeks", type=int, default=0, metavar="N", help="also show games per week for the next N weeks")
    s.set_defaults(fn=cmd_schedule)

    sub.add_parser("playoffs", help="playoff schedule workbook").set_defaults(fn=cmd_playoffs)

    s = sub.add_parser("api-stats", help="Yahoo request rates and rate-limit events")
    s.add_argument("--endpoints", action="store_true")
    s.set_defaults(fn=cmd_api_stats)

    sub.add_parser("setup-oauth", help="write oauth2.json from .env").set_defaults(fn=cmd_setup_oauth)

    args = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):   # names like "Matthews’" on a cp1252 console
        stream.reconfigure(errors="replace", line_buffering=True)
    con = db.connect()
    if args.command not in ("api-stats", "setup-oauth"):
        force = ["all"] if args.force else [x for r in args.refresh for x in r.split(",")]
        cache.ensure_fresh(con, force=force, max_rpm=args.max_rpm, offline=args.offline)
    args.fn(con, args)



if __name__ == "__main__":
    main()
