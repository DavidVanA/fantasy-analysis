"""Find free agents worth a look: hot streaks, bounce-back candidates and
players just back from injury.

Each available player (free agent or on waivers) gets the same projected
fantasy points per game (FP/G) that find-trade-targets.py gives rostered
players (this season, last 30 days and last season blended, goalies scaled
by their share of starts), so they can be compared with your roster and
with the league's replacement level. Then each one is checked for:

  hot        last 30 days FP/GP well above their own baseline (earlier this
             season + last season) and good enough to matter
  bounce     scored well per game last season but is well below it this
             season; shooting % (skaters) or save % (goalies) far under
             their career rate suggests bad luck that should even out
  returning  missed a stretch of team games this season, has been back
             for a short time, and is not on IR/out now

Yahoo calls are kept low: available players are pulled sorted by this
season, the last month and last season (F: 2 pages, D and G: 1 page each,
12 calls), then the windows a player is missing are filled in 25 players a
call. Results are cached for the day in <output>.cache.json, so re-running
the same day costs 0 Yahoo calls. Games played, game dates, shooting % and
team schedules come from the free NHL API.

Needs league-player-stats.json (from get-league-player-stats.py) for your
roster and the league-wide averages and replacement levels.

Usage (from the project folder):
    python scripts/find-free-agents.py
    python scripts/find-free-agents.py --top 15 --depth 50
    python scripts/find-free-agents.py --refresh     # ignore today's cache
"""

import argparse
import concurrent.futures as cf
import datetime as dt
import importlib.util
import json
import logging
import sys
from collections import defaultdict
from pathlib import Path

from yahoo_oauth import OAuth2

HERE = Path(__file__).parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_gl = load("get_game_logs", "get-game-logs.py")
_ls = load("get_league_player_stats", "get-league-player-stats.py")
_tt = load("find_trade_targets", "find-trade-targets.py")
flatten, iter_players = _gl.flatten, _gl.iter_players
nhl_get, nhl_ids = _ls.nhl_get, _ls.nhl_ids
SLOTS, AVAILABILITY, WEIGHTS = _tt.SLOTS, _tt.AVAILABILITY, _tt.WEIGHTS
blended_rate = _tt.blended_rate

logging.getLogger("yahoo_oauth").setLevel(logging.ERROR)
logging.getLogger("mod_yahoo_oauth").setLevel(logging.ERROR)

LEAGUE = "477.l.28370"
BATCH = 25
LASTMONTH_DAYS = 30
YAHOO_TO_NHL = {"LA": "LAK", "NJ": "NJD", "SJ": "SJS", "TB": "TBL"}
OUT_STATUSES = {"IR", "IR-LT", "O", "NA", "SUSP"}

# Flag thresholds
HOT_MIN_GP = 5           # games in the last 30 days
HOT_RATIO = 1.25         # last-30 FP/GP vs own baseline
BOUNCE_MIN_PREV_GP = 30  # games last season
BOUNCE_MIN_GP = 5        # games this season
BOUNCE_RATIO = 0.80      # this season FP/GP at most this share of last season's
RETURN_MIN_MISSED = 5    # consecutive team games missed
RETURN_WITHIN_DAYS = 21  # came back this recently
MIN_VALUE = 0.85         # projection (or flag-specific rate) vs replacement level

yahoo_calls = 0


def api_get(oauth, path):
    global yahoo_calls
    yahoo_calls += 1
    return _gl.api_get(oauth, path)


def parse_players(content):
    out = []
    for raw in iter_players(content["league"][1]["players"]):
        p, extra = flatten(raw[0]), flatten(raw[1:])
        pts = extra.get("player_points", {}).get("total")
        out.append(({
            "player_key": p["player_key"],
            "name": p["name"]["full"],
            "nhl_team": p.get("editorial_team_abbr"),
            "position": p.get("primary_position"),
            "status": p.get("status"),
        }, float(pts) if pts is not None else 0.0))
    return out


def yahoo_data(oauth, prev_year, depth, cache_path, today, refresh):
    """Available players and their Yahoo fantasy points for each window.
    Saved to the cache after every window so a failure never repeats calls."""
    windows = {"season": ("season", "season"),
               "last30": ("lastmonth", "lastmonth"),
               "prev1": (f"season;sort_season={prev_year}", f"season;season={prev_year}")}
    cache = {}
    if cache_path.exists() and not refresh:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        if cache.get("date") != today:
            cache = {}
    cache.setdefault("date", today)
    players = cache.setdefault("players", {})
    points = cache.setdefault("points", {w: {} for w in windows})
    done = cache.setdefault("pulled", [])

    def save():
        cache_path.write_text(json.dumps(cache), encoding="utf-8")

    pages = {"F": max(1, depth * 2 // BATCH), "D": max(1, depth // BATCH), "G": max(1, depth // BATCH)}
    for w, (sort_type, stat_type) in windows.items():
        if w in done:
            continue
        for pos, n in pages.items():
            for page in range(n):
                content = api_get(oauth, f"league/{LEAGUE}/players;status=A;position={pos};sort=PTS;"
                                         f"sort_type={sort_type};start={page * BATCH};count={BATCH}"
                                         f"/stats;type={stat_type}")
                for p, pts in parse_players(content):
                    players[p["player_key"]] = p
                    points[w][p["player_key"]] = pts
        done.append(w)
        save()

    # Fill in the windows each player wasn't pulled for.
    for w, (_, stat_type) in windows.items():
        missing = [k for k in players if k not in points[w]]
        for i in range(0, len(missing), BATCH):
            chunk = ",".join(missing[i:i + BATCH])
            content = api_get(oauth, f"league/{LEAGUE}/players;player_keys={chunk}/stats;type={stat_type}")
            for p, pts in parse_players(content):
                points[w][p["player_key"]] = pts
        save()
    return list(players.values()), points


def team_schedules(season_start, through):
    """NHL team abbrev -> sorted dates of regular-season games played."""
    games = defaultdict(list)
    day = season_start
    while day and day <= through:
        week = nhl_get(f"schedule/{day}") or {}
        for d in week.get("gameWeek", []):
            if d["date"] > through:
                continue
            for g in d["games"]:
                if g.get("gameType") == 2 and g.get("gameState") in ("OFF", "FINAL"):
                    games[g["awayTeam"]["abbrev"]].append(d["date"])
                    games[g["homeTeam"]["abbrev"]].append(d["date"])
        day = week.get("nextStartDate")
    return {t: sorted(set(v)) for t, v in games.items()}


def nhl_player(nid, season, prev_season):
    landing = nhl_get(f"player/{nid}/landing") or {}
    log = (nhl_get(f"player/{nid}/game-log/{season}/2") or {}).get("gameLog", [])
    all_totals = landing.get("seasonTotals", [])
    totals = [t for t in all_totals if t.get("leagueAbbrev") == "NHL" and t.get("gameTypeId") == 2]

    def sum_season(s):
        rows = [t for t in totals if t["season"] == s]
        out = defaultdict(float)
        for r in rows:
            for k in ("gamesPlayed", "goals", "shots", "shotsAgainst", "goalsAgainst"):
                out[k] += r.get(k) or 0
        return dict(out)

    return {
        "team": landing.get("currentTeamAbbrev"),
        "career": landing.get("careerTotals", {}).get("regularSeason", {}),
        "prev": sum_season(prev_season),
        "minors_gp": sum(t.get("gamesPlayed") or 0 for t in all_totals
                         if t["season"] == season and t.get("leagueAbbrev") != "NHL"),
        "games": [{k: g.get(k) for k in ("gameDate", "teamAbbrev", "goals", "assists", "shots",
                                         "powerPlayPoints", "toi", "gamesStarted", "decision",
                                         "shotsAgainst", "goalsAgainst")} for g in log],
    }


def missed_stretches(dates, team_of, team_dates, through):
    """[(first missed date, games missed, return date or None)] for runs of
    team games a player sat out, before his first game and between games."""
    played = sorted(dates)
    out = []
    prev = None
    for d in played + [None]:
        team = team_of.get(d) if d else team_of.get("current")
        tdates = team_dates.get(team, [])
        gap = [t for t in tdates if (prev is None or t > prev) and (d is None or t < d) and t <= through]
        if gap:
            out.append((gap[0], len(gap), d))
        prev = d
    return out


def rate(win):
    return win["fpts"] / win["gp"] if win and win["gp"] else None


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-i", "--input", default="league-player-stats.json",
                    help="Rostered players' stats from get-league-player-stats.py")
    ap.add_argument("--team-key", default=f"{LEAGUE}.t.4", help="Your fantasy team key")
    ap.add_argument("--oauth-file", default="oauth2.json")
    ap.add_argument("--depth", type=int, default=25,
                    help="Available players to pull per window for D and G (twice as many F); "
                         "rounded to pages of 25 (default 25)")
    ap.add_argument("--top", type=int, default=10, help="Players to show per list (default 10)")
    ap.add_argument("--refresh", action="store_true", help="Ignore today's cached Yahoo data")
    ap.add_argument("-o", "--output", default="free-agents.json")
    args = ap.parse_args()

    today = dt.date.today()
    through = (today - dt.timedelta(days=1)).isoformat()
    month_start = (today - dt.timedelta(days=LASTMONTH_DAYS)).isoformat()
    year = today.year if today.month >= 7 else today.year - 1
    season, prev_season = int(f"{year}{year + 1}"), int(f"{year - 1}{year}")

    # --- Yahoo: available players and their fantasy points -----------------
    cache_path = Path(args.output).with_suffix(".cache.json")
    oauth = OAuth2(None, None, from_file=args.oauth_file)  # token refresh only, not a Fantasy call
    if not oauth.token_is_valid():
        oauth.refresh_access_token()
    fas, points = yahoo_data(oauth, year - 1, args.depth, cache_path, today.isoformat(), args.refresh)
    c = json.loads(cache_path.read_text(encoding="utf-8"))
    print(f"{len(fas)} available players, {yahoo_calls} Yahoo call(s)", file=sys.stderr)

    # --- NHL: ids, game logs, team schedules (free) ------------------------
    nhl_cache = c.get("nhl", {})
    todo = [p for p in fas if p["player_key"] not in nhl_cache]
    if todo:
        print(f"NHL lookups for {len(todo)} player(s)...", file=sys.stderr)
        ids = nhl_ids(todo)
        with cf.ThreadPoolExecutor(3) as ex:
            found = list(ex.map(lambda p: (p["player_key"], ids.get(p["player_key"]),
                                           nhl_player(ids[p["player_key"]], season, prev_season)
                                           if p["player_key"] in ids else None), todo))
        for key, nid, data in found:
            nhl_cache[key] = {"nhl_id": nid, **(data or {})}
    if "schedule" not in c:
        week = nhl_get(f"schedule/{year}-10-01") or {}
        c["schedule"] = team_schedules(week.get("regularSeasonStartDate", f"{year}-10-01"), through)
    c["nhl"] = nhl_cache
    cache_path.write_text(json.dumps(c), encoding="utf-8")
    team_dates = c["schedule"]

    # --- League context: rostered players, projections, replacement --------
    league = json.load(open(args.input, encoding="utf-8"))
    rostered = league["players"]
    for p in rostered:
        seasons = sorted(k for k in p if k[:2] == "20" and "-" in k)
        p["prev1"], p["prev2"] = (p[seasons[-1]], p[seasons[-2]]) if len(seasons) >= 2 else (None, None)
    rostered_keys = {p["player_key"] for p in rostered}

    for p in fas:
        k, n = p["player_key"], nhl_cache.get(p["player_key"], {})
        games = n.get("games", [])
        dates = [g["gameDate"] for g in games if g["gameDate"] <= through]
        p["nhl_id"] = n.get("nhl_id")
        p["season"] = {"fpts": points["season"].get(k, 0.0), "gp": len(dates)}
        p["last30"] = {"fpts": points["last30"].get(k, 0.0),
                       "gp": sum(1 for d in dates if month_start <= d <= through)}
        p["prev1"] = {"fpts": points["prev1"].get(k, 0.0), "gp": int(n.get("prev", {}).get("gamesPlayed", 0))}
        p["prev2"] = None

    everyone = rostered + [p for p in fas if p["player_key"] not in rostered_keys]
    for p in everyone:
        p["early"] = {"fpts": p["season"]["fpts"] - p["last30"]["fpts"],
                      "gp": p["season"]["gp"] - p["last30"]["gp"]}

    def team_games(p, since=None):
        t = YAHOO_TO_NHL.get(p["nhl_team"], p["nhl_team"])
        return sum(1 for d in team_dates.get(t, []) if since is None or d >= since)

    def start_share(p):
        tg, tg30 = team_games(p), team_games(p, month_start)
        num = WEIGHTS["last30"] * p["last30"]["gp"] + WEIGHTS["early"] * p["early"]["gp"]
        den = WEIGHTS["last30"] * tg30 + WEIGHTS["early"] * (tg - tg30)
        return min(1.0, num / den) if den else 0.0

    per_gp = lambda p, key, win: win["gp"]
    pos_avg = {}
    for pos in SLOTS:
        group = [p for p in rostered if p["position"] == pos]
        pos_avg[pos] = sum(p["season"]["fpts"] for p in group) / max(1, sum(p["season"]["gp"] for p in group))
    proj = {}
    for p in everyone:
        r = blended_rate(p, per_gp, pos_avg[p["position"]])
        share = start_share(p) if p["position"] == "G" else 1.0
        p["_rate"], p["_share"] = r, share
        proj[p["player_key"]] = r * AVAILABILITY.get(p.get("status"), 0.8) * share
    n_teams = len({p["fantasy_team_key"] for p in rostered})
    repl = {}
    for pos, n in SLOTS.items():
        vals = sorted((proj[p["player_key"]] for p in rostered if p["position"] == pos), reverse=True)
        repl[pos] = vals[min(len(vals) - 1, n * n_teams)]
    mine = [p for p in rostered if p["fantasy_team_key"] == args.team_key]
    my_bar = {}
    for pos, n in SLOTS.items():
        group = sorted((p for p in mine if p["position"] == pos), key=lambda p: proj[p["player_key"]])
        starters = sorted((proj[p["player_key"]] for p in group), reverse=True)
        my_bar[pos] = {"worst_starter": starters[n - 1] if len(starters) >= n else 0.0,
                       "drop_candidate": group[0]["name"] if group else None,
                       "drop_candidate_proj": proj[group[0]["player_key"]] if group else 0.0}

    # --- Flags --------------------------------------------------------------
    results = []
    for p in fas:
        if p["player_key"] in rostered_keys or p["position"] not in SLOTS:
            continue
        k, pos, n = p["player_key"], p["position"], nhl_cache.get(p["player_key"], {})
        games = [g for g in n.get("games", []) if g["gameDate"] <= through]
        bar = repl[pos]
        share = p["_share"] if pos == "G" else 1.0
        flags, notes = [], []
        r_season, r_30, r_prev = rate(p["season"]), rate(p["last30"]), rate(p["prev1"])
        injured = p.get("status") in OUT_STATUSES

        # Hot streak: last 30 days vs own baseline (earlier this season + last season)
        if r_30 is not None and p["last30"]["gp"] >= HOT_MIN_GP:
            base_p = {**p, "last30": None}
            base = blended_rate(base_p, per_gp, pos_avg[pos])
            if r_30 >= HOT_RATIO * base and r_30 * share >= MIN_VALUE * bar and not injured:
                flags.append("hot")
                pts = sum((g.get("goals") or 0) + (g.get("assists") or 0) for g in games[:10])
                notes.append(f"last 30: {r_30:.2f} FP/GP over {p['last30']['gp']} GP vs "
                             f"baseline {base:.2f}" + (f"; {pts} pts in last {min(10, len(games))} GP"
                                                       if pos != "G" else ""))

        # Bounce-back: good last season, well below it now, unlucky percentages
        if (r_prev is not None and r_season is not None and p["prev1"]["gp"] >= BOUNCE_MIN_PREV_GP
                and p["season"]["gp"] >= BOUNCE_MIN_GP and r_season <= BOUNCE_RATIO * r_prev
                and r_prev * share >= MIN_VALUE * bar):
            flags.append("bounce")
            note = f"{r_season:.2f} FP/GP this season vs {r_prev:.2f} last season"
            career = n.get("career", {})
            if pos == "G":
                sa = sum(g.get("shotsAgainst") or 0 for g in games)
                ga = sum(g.get("goalsAgainst") or 0 for g in games)
                if sa and career.get("savePctg"):
                    note += f"; SV% {1 - ga / sa:.3f} vs career {career['savePctg']:.3f}"
            else:
                shots = sum(g.get("shots") or 0 for g in games)
                goals = sum(g.get("goals") or 0 for g in games)
                prev = n.get("prev", {})
                if shots and career.get("shots"):
                    note += (f"; SH% {100 * goals / shots:.1f} vs career "
                             f"{100 * career['goals'] / career['shots']:.1f}")
                if games and prev.get("gamesPlayed"):
                    note += (f"; SOG/GP {shots / len(games):.1f} vs "
                             f"{prev['shots'] / prev['gamesPlayed']:.1f} last season")
            if injured:
                note += f"; currently {p['status']}"
            notes.append(note)

        # Returning from injury: missed a run of games, back recently, healthy now
        if games and not injured:
            team_of = {g["gameDate"]: g["teamAbbrev"] for g in games}
            team_of["current"] = n.get("team") or games[0]["teamAbbrev"]
            cutoff = (today - dt.timedelta(days=RETURN_WITHIN_DAYS)).isoformat()
            stretches = [s for s in missed_stretches(team_of.keys() - {"current"}, team_of, team_dates, through)
                         if s[1] >= RETURN_MIN_MISSED and s[2] and s[2] >= cutoff]
            if stretches:
                start, missed, back = max(stretches, key=lambda s: s[2])
                since = [g for g in games if g["gameDate"] >= back]
                since_fp = rate(p["last30"]) or 0.0
                expect = max(r_prev or 0.0, since_fp, p["_rate"])
                if expect * share >= MIN_VALUE * bar:
                    flags.append("returning")
                    why = (f"called up? ({n['minors_gp']} minor-league GP this season)"
                           if n.get("minors_gp") else "likely injury")
                    notes.append(f"missed {missed} team games from {start}, back {back} "
                                 f"({len(since)} GP since, {why}); last season {r_prev or 0:.2f} FP/GP")

        if not flags:
            continue
        pk = proj[k]
        results.append({
            "name": p["name"], "pos": pos, "nhl_team": p["nhl_team"], "status": p.get("status"),
            "flags": flags, "notes": notes,
            "proj_fpg": round(pk, 2),
            "vs_replacement": round(pk - bar, 2),
            "vs_my_worst_starter": round(pk - my_bar[pos]["worst_starter"], 2),
            "start_share": round(share, 2) if pos == "G" else None,
            "season": p["season"], "last30": p["last30"], "prev_season": p["prev1"],
            "player_key": k, "nhl_id": p.get("nhl_id"),
        })

    results.sort(key=lambda r: r["proj_fpg"] - repl[r["pos"]], reverse=True)
    out = {
        "through": through, "last30_window": [month_start, through],
        "replacement_fpg": {k: round(v, 2) for k, v in repl.items()},
        "my_team": {pos: {**v, "worst_starter": round(v["worst_starter"], 2),
                          "drop_candidate_proj": round(v["drop_candidate_proj"], 2)}
                    for pos, v in my_bar.items()},
        "players": results,
    }
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")

    # --- Report -------------------------------------------------------------
    print(f"\nStats through {through}. Replacement FP/G: "
          + ", ".join(f"{k} {v:.2f}" for k, v in repl.items()))
    print("Your weakest by position: " + ", ".join(
        f"{pos} {v['drop_candidate']} ({v['drop_candidate_proj']:.2f}), worst starter {v['worst_starter']:.2f}"
        for pos, v in my_bar.items()))
    titles = {"hot": "HOT STREAKS", "bounce": "BOUNCE-BACK CANDIDATES", "returning": "BACK FROM INJURY"}
    for flag, title in titles.items():
        rows = [r for r in results if flag in r["flags"]][:args.top]
        print(f"\n== {title} ({len([r for r in results if flag in r['flags']])}) ==")
        for r in rows:
            mark = "*" if r["vs_my_worst_starter"] > 0 else " "
            st = f" [{r['status']}]" if r["status"] else ""
            print(f"{mark} {r['name']:<24} {r['pos']} {r['nhl_team']:<4}{st:<7} proj {r['proj_fpg']:.2f} "
                  f"({r['vs_my_worst_starter']:+.2f} vs your worst starter)")
            print(f"      {r['notes'][list(r['flags']).index(flag)]}")
    print("\n* = projects above your worst starter at that position")
    print(f"Wrote {len(results)} players -> {args.output}  ({yahoo_calls} Yahoo calls this run)",
          file=sys.stderr)


if __name__ == "__main__":
    main()
