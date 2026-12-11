"""Collect current, recent and past-season fantasy production for every
rostered player in the league, as input for trade analysis.

For each player on any team's roster it records:
  - Yahoo fantasy points (league scoring) for this season, the last 30
    days, and the two previous seasons
  - games played for each of those windows, from the NHL's free public API
    (Yahoo doesn't report games played alongside league scoring stats)

Yahoo calls are kept low: 1 call for all rosters, then 25 players per call
for each of season / last month / 2 past seasons (about 37 calls in total).
NHL calls (free, no key) fill in games played.

Usage (from the project folder):
    python scripts/get-league-player-stats.py --league-id 477.l.28370
    python scripts/get-league-player-stats.py -o league-player-stats.json
"""

import argparse
import concurrent.futures as cf
import datetime as dt
import importlib.util
import json
import os
import logging
import sys
import time
import unicodedata
from pathlib import Path

import requests
import yahoo_fantasy_api as yfa
from yahoo_oauth import OAuth2

_spec = importlib.util.spec_from_file_location(
    "get_game_logs", Path(__file__).with_name("get-game-logs.py")
)
_gl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_gl)
api_get, flatten, iter_players = _gl.api_get, _gl.flatten, _gl.iter_players

logging.getLogger("yahoo_oauth").setLevel(logging.ERROR)
logging.getLogger("mod_yahoo_oauth").setLevel(logging.ERROR)

BATCH = 25
NHL = "https://api-web.nhle.com/v1"
NHL_TEAMS = ["ANA", "BOS", "BUF", "CGY", "CAR", "CHI", "COL", "CBJ", "DAL", "DET", "EDM",
             "FLA", "LAK", "MIN", "MTL", "NSH", "NJD", "NYI", "NYR", "OTT", "PHI", "PIT",
             "SJS", "SEA", "STL", "TBL", "TOR", "UTA", "VAN", "VGK", "WSH", "WPG"]
LASTMONTH_DAYS = 30  # Yahoo's "lastmonth" = the 30 days ending yesterday


def norm(name):
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return "".join(ch for ch in s if ch.isalnum())


def get_rosters(oauth, league_key):
    content = api_get(oauth, f"league/{league_key}/teams/roster")
    players = []
    for k, v in content["league"][1]["teams"].items():
        if k == "count":
            continue
        info = flatten(v["team"][0])
        roster = flatten(v["team"][1:])["roster"]
        for raw in iter_players(roster["0"]["players"]):
            p = flatten(raw[0])
            sel = flatten(flatten(raw[1:]).get("selected_position", []))
            players.append({
                "player_key": p["player_key"],
                "name": p["name"]["full"],
                "nhl_team": p.get("editorial_team_abbr"),
                "position": p.get("primary_position"),
                "position_type": p.get("position_type"),
                "status": p.get("status"),
                "selected_position": sel.get("position"),
                "fantasy_team_key": info["team_key"],
                "fantasy_team": info.get("name"),
            })
    return players


def get_points(oauth, league_key, keys, stat_type):
    out = {}
    for i in range(0, len(keys), BATCH):
        chunk = ",".join(keys[i:i + BATCH])
        content = api_get(oauth, f"league/{league_key}/players;player_keys={chunk}/stats;type={stat_type}")
        for raw in iter_players(content["league"][1]["players"]):
            key = flatten(raw[0])["player_key"]
            pts = flatten(raw[1:]).get("player_points", {}).get("total")
            out[key] = float(pts) if pts is not None else 0.0
    return out


def nhl_get(path, url=None, params=None):
    """GET from the NHL API, backing off when rate limited."""
    for attempt in range(8):
        r = requests.get(url or f"{NHL}/{path}", params=params, timeout=30)
        if r.status_code == 429:
            time.sleep(min(10.0, float(r.headers.get("Retry-After") or 2 ** attempt)))
            continue
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def pos_group(code):
    """NHL position code (C, L, R, D, G) or Yahoo position -> F, D or G."""
    return {"C": "F", "L": "F", "R": "F"}.get(code, code)


def nhl_ids(players):
    """Map player_key -> NHL player id via team rosters, then name search.
    Names are matched together with position (F/D/G), since some players
    share a name (e.g. Vancouver's two Elias Petterssons)."""
    by_name = {}
    with cf.ThreadPoolExecutor(3) as ex:
        for roster in ex.map(lambda t: nhl_get(f"roster/{t}/current"), NHL_TEAMS):
            for group in ("forwards", "defensemen", "goalies"):
                for p in (roster or {}).get(group, []):
                    name = f"{p['firstName']['default']} {p['lastName']['default']}"
                    by_name.setdefault((norm(name), pos_group(p["positionCode"])), []).append(p["id"])
    ids = {}
    for p in players:
        hits = by_name.get((norm(p["name"]), p["position"]), [])
        if len(hits) == 1:
            ids[p["player_key"]] = hits[0]
            continue
        found = nhl_get(None, "https://search.d3.nhle.com/api/v1/search/player",
                        {"culture": "en-us", "limit": 10, "q": p["name"]}) or []
        res = [h for h in found if norm(h["name"]) == norm(p["name"])
               and pos_group(h.get("positionCode")) == p["position"]]
        if res:
            ids[p["player_key"]] = int(res[0]["playerId"])
        else:
            print(f"  no NHL id for {p['name']}", file=sys.stderr)
    return ids


def nhl_games_played(nhl_id, seasons, current, month_start, month_end):
    landing = nhl_get(f"player/{nhl_id}/landing") or {}
    gp = {s: 0 for s in seasons}
    for row in landing.get("seasonTotals", []):
        if row.get("leagueAbbrev") == "NHL" and row.get("gameTypeId") == 2 and row["season"] in gp:
            gp[row["season"]] += row.get("gamesPlayed", 0)
    log = nhl_get(f"player/{nhl_id}/game-log/{current}/2") or {}
    dates = [g["gameDate"] for g in log.get("gameLog", [])]
    month = sum(1 for d in dates if month_start <= d <= month_end)
    return gp, month, len(dates)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sport", default="nhl")
    parser.add_argument("--league-id")
    parser.add_argument("--oauth-file", default="oauth2.json")
    parser.add_argument("-o", "--output", default="league-player-stats.json")
    parser.add_argument("--refresh-rosters", action="store_true",
                        help="Re-pull rosters (1 Yahoo call) even if today's data is cached; "
                             "stats are fetched only for players not already cached")
    args = parser.parse_args()

    oauth = OAuth2(None, None, from_file=args.oauth_file)
    if not oauth.token_is_valid():
        oauth.refresh_access_token()
    league_key = args.league_id or yfa.Game(oauth, args.sport).league_ids()[-1]

    today = dt.date.today()
    yesterday = today - dt.timedelta(days=1)
    this_year = today.year if today.month >= 7 else today.year - 1  # season start year
    yahoo_seasons = [this_year - 2, this_year - 1]
    nhl_season = lambda y: int(f"{y}{y + 1}")

    # Yahoo results are cached for the day so a failure later never costs
    # the Yahoo calls again.
    cache_path = Path(args.output).with_suffix(".yahoo-cache.json")
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    windows = {"season": "season", "lastmonth": "lastmonth"}
    windows.update({str(y): f"season;season={y}" for y in yahoo_seasons})
    fresh = cache.get("date") == today.isoformat() and cache.get("league_key") == league_key
    if fresh and not args.refresh_rosters:
        players, points = cache["players"], cache["points"]
        print("Using today's cached Yahoo data (0 Yahoo calls)", file=sys.stderr)
    else:
        players = get_rosters(oauth, league_key)
        points = cache["points"] if fresh else {w: {} for w in windows}
        new_keys = [p["player_key"] for p in players if p["player_key"] not in points["season"]]
        if new_keys:
            print(f"Fetching stats for {len(new_keys)} player(s) not cached", file=sys.stderr)
            for w, t in windows.items():
                points[w].update(get_points(oauth, league_key, new_keys, t))
        cache_path.write_text(json.dumps({"date": today.isoformat(), "league_key": league_key,
                                          "players": players, "points": points}), encoding="utf-8")
    print(f"{len(players)} rostered players", file=sys.stderr)

    month_start = (yesterday - dt.timedelta(days=LASTMONTH_DAYS - 1)).isoformat()

    # Players already looked up today keep their NHL games played; only new
    # players hit the (rate-limited) NHL API.
    previous = {}
    if os.path.exists(args.output):
        prev = json.load(open(args.output, encoding="utf-8"))
        if prev.get("through") == yesterday.isoformat():
            previous = {p["player_key"]: p for p in prev["players"] if p.get("nhl_id")}
    todo = [p for p in players if p["player_key"] not in previous]
    print(f"NHL lookups needed for {len(todo)} player(s)", file=sys.stderr)
    ids = nhl_ids(todo) if todo else {}
    seasons = [nhl_season(y) for y in yahoo_seasons + [this_year]]

    def fill(p):
        old = previous.get(p["player_key"])
        if old:
            k = p["player_key"]
            p["nhl_id"] = old["nhl_id"]
            p["season"] = {"fpts": points["season"].get(k, 0.0), "gp": old["season"]["gp"]}
            p["last30"] = {"fpts": points["lastmonth"].get(k, 0.0), "gp": old["last30"]["gp"]}
            for y in yahoo_seasons:
                key = f"{y}-{str(y + 1)[2:]}"
                p[key] = {"fpts": points[str(y)].get(k, 0.0), "gp": old[key]["gp"]}
            return p
        nid = ids.get(p["player_key"])
        p["nhl_id"] = nid
        gp, month, cur = (nhl_games_played(nid, seasons, nhl_season(this_year), month_start,
                                           yesterday.isoformat()) if nid else ({}, 0, 0))
        k = p["player_key"]
        p["season"] = {"fpts": points["season"].get(k, 0.0), "gp": cur}
        p["last30"] = {"fpts": points["lastmonth"].get(k, 0.0), "gp": month}
        for y in yahoo_seasons:
            p[f"{y}-{str(y + 1)[2:]}"] = {"fpts": points[str(y)].get(k, 0.0), "gp": gp.get(nhl_season(y), 0)}
        return p

    with cf.ThreadPoolExecutor(3) as ex:
        players = list(ex.map(fill, players))

    result = {"league_key": league_key, "through": yesterday.isoformat(),
              "last30_window": [month_start, yesterday.isoformat()], "players": players}
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print(f"Wrote {len(players)} players -> {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
