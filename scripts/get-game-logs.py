"""Write a season game log JSON for every player on your Yahoo Fantasy roster.

Creates one file per player in an output folder (default: game-logs/).
Each file lists every game the player has appeared in this season with:
  - the date
  - fantasy points (FPTs) for that game
  - every stat that scores points in your league (see
    fantasy_league_scoring.xlsx), for the player's position type

Scoring values are read from the league settings through the API, so FPTs
always match what Yahoo awards. Days without a game are skipped; a game is
counted when Yahoo reports Games Played for that date.

Usage:
    python get-game-logs.py                     # writes to game-logs/
    python get-game-logs.py -d logs             # different output folder
    python get-game-logs.py --through 2026-12-01
"""

import argparse
import datetime as dt
import json
import logging
import os
import re
import sys

import yahoo_fantasy_api as yfa
from yahoo_oauth import OAuth2

logging.getLogger("yahoo_oauth").setLevel(logging.ERROR)
logging.getLogger("mod_yahoo_oauth").setLevel(logging.ERROR)

API_BASE = "https://fantasysports.yahooapis.com/fantasy/v2"
BATCH_SIZE = 25  # Yahoo's max players per request
GAMES_PLAYED_STAT_ID = "0"


def api_get(oauth, path):
    resp = oauth.session.get(f"{API_BASE}/{path}", params={"format": "json"})
    resp.raise_for_status()
    return resp.json()["fantasy_content"]


def flatten(items):
    """Merge Yahoo's list of single-key dicts (plus empty lists) into one dict."""
    out = {}
    for item in items:
        if isinstance(item, dict):
            out.update(item)
    return out


def iter_players(players_node):
    """Yield the raw 'player' lists from a Yahoo 'players' collection."""
    if not isinstance(players_node, dict):
        return  # empty collection comes back as []
    for key, value in players_node.items():
        if key != "count":
            yield value["player"]


def get_league_scoring(oauth, league_key):
    """Return league info plus the scoring categories: a list of
    {stat_id, name, abbr, position_type, points} dicts."""
    league = api_get(oauth, f"league/{league_key}/settings")["league"]
    settings = league[1]["settings"][0]
    modifiers = {
        str(s["stat"]["stat_id"]): float(s["stat"]["value"])
        for s in settings["stat_modifiers"]["stats"]
    }
    categories = []
    for s in settings["stat_categories"]["stats"]:
        s = s["stat"]
        stat_id = str(s["stat_id"])
        if stat_id in modifiers:
            categories.append({
                "stat_id": stat_id,
                "name": s["name"],
                "abbr": s["display_name"],
                "position_type": s["position_type"],
                "points": modifiers[stat_id],
            })
    return league[0], categories


def get_roster(oauth, team_key):
    content = api_get(oauth, f"team/{team_key}/roster/players")
    roster = []
    for raw in iter_players(content["team"][1]["roster"]["0"]["players"]):
        info = flatten(raw[0])
        roster.append({
            "player_key": info["player_key"],
            "name": info["name"]["full"],
            "team": info.get("editorial_team_abbr"),
            "position": info.get("primary_position"),
            "position_type": info.get("position_type"),
        })
    return roster


def get_day_stats(oauth, player_keys, date):
    """Return {player_key: {stat_id: value}} for players who played on date."""
    played = {}
    for i in range(0, len(player_keys), BATCH_SIZE):
        keys = ",".join(player_keys[i:i + BATCH_SIZE])
        content = api_get(
            oauth, f"game/nhl/players;player_keys={keys}/stats;type=date;date={date}"
        )
        for raw in iter_players(content["game"][1]["players"]):
            key = flatten(raw[0])["player_key"]
            stats = {
                str(s["stat"]["stat_id"]): s["stat"]["value"]
                for s in raw[1]["player_stats"]["stats"]
            }
            gp = stats.get(GAMES_PLAYED_STAT_ID, "-")
            if gp not in ("-", "", None) and float(gp) > 0:
                played[key] = stats
    return played


def to_number(value):
    if value in ("-", "", None):
        return 0
    num = float(value)
    return int(num) if num.is_integer() else num


def build_game(date, stats, categories):
    game_stats = {}
    fpts = 0.0
    for cat in categories:
        value = to_number(stats.get(cat["stat_id"]))
        game_stats[cat["abbr"]] = value
        fpts += value * cat["points"]
    return {"date": date, "fpts": round(fpts, 2), "stats": game_stats}


def slugify(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sport", default="nhl", help="Yahoo game code (default: nhl)")
    parser.add_argument("--league-id", help="League key (default: your most recent league)")
    parser.add_argument("--oauth-file", default="oauth2.json")
    parser.add_argument("-d", "--out-dir", default="game-logs", help="Output folder (default: game-logs)")
    parser.add_argument("--through", help="Last date to include, YYYY-MM-DD (default: yesterday)")
    args = parser.parse_args()

    oauth = OAuth2(None, None, from_file=args.oauth_file)
    if not oauth.token_is_valid():
        oauth.refresh_access_token()

    gm = yfa.Game(oauth, args.sport)
    league_key = args.league_id or gm.league_ids()[-1]
    team_key = gm.to_league(league_key).team_key()

    league, categories = get_league_scoring(oauth, league_key)
    roster = get_roster(oauth, team_key)

    start = dt.date.fromisoformat(league["start_date"])
    through = (
        dt.date.fromisoformat(args.through)
        if args.through
        else dt.date.today() - dt.timedelta(days=1)
    )
    end = min(through, dt.date.fromisoformat(league["end_date"]))

    logs = {p["player_key"]: [] for p in roster}
    player_cats = {
        p["player_key"]: [c for c in categories if c["position_type"] == p["position_type"]]
        for p in roster
    }
    player_keys = list(logs)

    total_days = (end - start).days + 1
    for n in range(total_days):
        date = (start + dt.timedelta(days=n)).isoformat()
        print(f"\rFetching {date} ({n + 1}/{total_days})", end="", file=sys.stderr, flush=True)
        for key, stats in get_day_stats(oauth, player_keys, date).items():
            logs[key].append(build_game(date, stats, player_cats[key]))
    print(file=sys.stderr)

    os.makedirs(args.out_dir, exist_ok=True)
    for p in roster:
        games = logs[p["player_key"]]
        cats = player_cats[p["player_key"]]
        totals = {c["abbr"]: sum(g["stats"][c["abbr"]] for g in games) for c in cats}
        season_fpts = round(sum(g["fpts"] for g in games), 2)
        doc = {
            "name": p["name"],
            "team": p["team"],
            "position": p["position"],
            "player_key": p["player_key"],
            "through": end.isoformat(),
            "games_played": len(games),
            "season_fpts": season_fpts,
            "fpts_per_game": round(season_fpts / len(games), 2) if games else 0.0,
            "season_totals": {k: round(v, 2) for k, v in totals.items()},
            "scoring": {c["abbr"]: c["points"] for c in cats},
            "games": games,
        }
        path = os.path.join(args.out_dir, f"{slugify(p['name'])}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
            f.write("\n")
        print(f"{p['name']:<25} {len(games):>3} GP  {season_fpts:>7} FPTs  -> {path}")


if __name__ == "__main__":
    main()
