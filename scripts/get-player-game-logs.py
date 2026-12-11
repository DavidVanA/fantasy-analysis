"""Write a full season game log JSON for one player.

The output file has the same format as get-game-logs.py: one entry per game
with the date, fantasy points (FPTs) and every stat that scores points in
your league, plus season totals. Each game also gets the opponent and
home/road flag.

To keep Yahoo API calls to a minimum:
  - the dates the player actually played come from the NHL's free public
    API, so Yahoo is asked only about those dates (not every day of the
    season);
  - if the output file already exists, only games after its "through" date
    are fetched and appended;
  - --league-id and --player-key each skip one lookup call.

If the NHL lookup fails, it falls back to checking every day with Yahoo.

Usage (from the project folder):
    python scripts/get-player-game-logs.py "Connor McDavid"
    python scripts/get-player-game-logs.py --player-key 477.p.6035
    python scripts/get-player-game-logs.py "Cale Makar" --league-id 477.l.28370
    python scripts/get-player-game-logs.py "Cale Makar" --refresh   # ignore existing file
"""

import argparse
import datetime as dt
import importlib.util
import json
import logging
import os
import sys
import urllib.parse
from pathlib import Path

import requests
import yahoo_fantasy_api as yfa
from yahoo_oauth import OAuth2

# Reuse helpers from get-game-logs.py (hyphenated name, so no plain import).
_spec = importlib.util.spec_from_file_location(
    "get_game_logs", Path(__file__).with_name("get-game-logs.py")
)
_gl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_gl)
api_get, flatten, iter_players = _gl.api_get, _gl.flatten, _gl.iter_players
get_league_scoring, build_game, slugify = _gl.get_league_scoring, _gl.build_game, _gl.slugify
GAMES_PLAYED_STAT_ID = _gl.GAMES_PLAYED_STAT_ID

logging.getLogger("yahoo_oauth").setLevel(logging.ERROR)
logging.getLogger("mod_yahoo_oauth").setLevel(logging.ERROR)

NHL_SEARCH = "https://search.d3.nhle.com/api/v1/search/player"
NHL_GAME_LOG = "https://api-web.nhle.com/v1/player/{id}/game-log/{season}/{game_type}"


def player_info(raw):
    info = flatten(raw[0])
    return {
        "player_key": info["player_key"],
        "name": info["name"]["full"],
        "team": info.get("editorial_team_abbr"),
        "position": info.get("primary_position"),
        "position_type": info.get("position_type"),
    }


def find_player(oauth, league_key, name=None, player_key=None):
    """One Yahoo call: look the player up by key or by name search."""
    if player_key:
        content = api_get(oauth, f"league/{league_key}/players;player_keys={player_key}")
    else:
        content = api_get(
            oauth, f"league/{league_key}/players;search={urllib.parse.quote(name)}"
        )
    matches = [player_info(p) for p in iter_players(content["league"][1]["players"])]
    if not matches:
        sys.exit(f"No Yahoo player found for {player_key or name!r}")
    if len(matches) > 1:
        exact = [m for m in matches if m["name"].lower() == (name or "").lower()]
        if len(exact) != 1:
            lines = "\n".join(f"  {m['player_key']:<14} {m['name']} ({m['team']}, {m['position']})"
                              for m in matches)
            sys.exit(f"Several players match {name!r}; rerun with --player-key:\n{lines}")
        matches = exact
    return matches[0]


def nhl_game_log(player, season_start, season_end):
    """Return {date: {opponent, home_road}} for every NHL game the player
    played in the season window, or None if the NHL lookup fails."""
    try:
        resp = requests.get(NHL_SEARCH, params={
            "culture": "en-us", "limit": 10, "q": player["name"], "active": "true",
        }, timeout=15)
        resp.raise_for_status()
        hits = [h for h in resp.json() if h["name"].lower() == player["name"].lower()]
        if len(hits) > 1:
            hits = [h for h in hits if h.get("teamAbbrev") == player["team"]] or hits[:1]
        if not hits:
            return None
        nhl_id = hits[0]["playerId"]
        season = f"{season_start.year if season_start.month >= 7 else season_start.year - 1}"
        season += str(int(season) + 1)
        games = {}
        for game_type in (2, 3):  # regular season, playoffs
            resp = requests.get(
                NHL_GAME_LOG.format(id=nhl_id, season=season, game_type=game_type), timeout=15
            )
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            for g in resp.json().get("gameLog", []):
                date = dt.date.fromisoformat(g["gameDate"])
                if season_start <= date <= season_end:
                    games[g["gameDate"]] = {
                        "opponent": g.get("opponentAbbrev"),
                        "home_road": g.get("homeRoadFlag"),
                    }
        return games
    except (requests.RequestException, ValueError, KeyError) as e:
        print(f"NHL lookup failed ({e}); checking every day with Yahoo.", file=sys.stderr)
        return None


def get_player_day_stats(oauth, player_key, date):
    """One Yahoo call: the player's stats for a date, or None if no game."""
    content = api_get(oauth, f"player/{player_key}/stats;type=date;date={date}")
    raw = content["player"]
    stats = {str(s["stat"]["stat_id"]): s["stat"]["value"]
             for s in flatten(raw[1:])["player_stats"]["stats"]}
    gp = stats.get(GAMES_PLAYED_STAT_ID, "-")
    return stats if gp not in ("-", "", None) and float(gp) > 0 else None


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("name", nargs="?", help="Player's full name, e.g. \"Cale Makar\"")
    parser.add_argument("--player-key", help="Yahoo player key, e.g. 477.p.6035 (skips the name search)")
    parser.add_argument("--sport", default="nhl", help="Yahoo game code (default: nhl)")
    parser.add_argument("--league-id", help="League key (default: your most recent league)")
    parser.add_argument("--oauth-file", default="oauth2.json")
    parser.add_argument("-d", "--out-dir", default="game-logs", help="Output folder (default: game-logs)")
    parser.add_argument("--through", help="Last date to include, YYYY-MM-DD (default: yesterday)")
    parser.add_argument("--refresh", action="store_true",
                        help="Refetch the whole season instead of appending to an existing file")
    args = parser.parse_args()
    if not args.name and not args.player_key:
        parser.error("give a player name or --player-key")

    oauth = OAuth2(None, None, from_file=args.oauth_file)
    if not oauth.token_is_valid():
        oauth.refresh_access_token()

    league_key = args.league_id or yfa.Game(oauth, args.sport).league_ids()[-1]
    league, categories = get_league_scoring(oauth, league_key)
    player = find_player(oauth, league_key, args.name, args.player_key)
    cats = [c for c in categories if c["position_type"] == player["position_type"]]

    season_start = dt.date.fromisoformat(league["start_date"])
    through = (dt.date.fromisoformat(args.through) if args.through
               else dt.date.today() - dt.timedelta(days=1))
    end = min(through, dt.date.fromisoformat(league["end_date"]))

    path = os.path.join(args.out_dir, f"{slugify(player['name'])}.json")
    games, start = [], season_start
    if not args.refresh and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            existing = json.load(f)
        if existing.get("player_key") == player["player_key"] and existing.get("through"):
            games = existing.get("games", [])
            start = dt.date.fromisoformat(existing["through"]) + dt.timedelta(days=1)

    nhl_games = nhl_game_log(player, season_start, end)
    if nhl_games is not None:
        dates = sorted(d for d in nhl_games if start.isoformat() <= d <= end.isoformat())
    else:
        dates = [(start + dt.timedelta(days=n)).isoformat() for n in range((end - start).days + 1)]

    for i, date in enumerate(dates, 1):
        print(f"\rFetching {date} ({i}/{len(dates)})", end="", file=sys.stderr, flush=True)
        stats = get_player_day_stats(oauth, player["player_key"], date)
        if stats is not None:
            game = build_game(date, stats, cats)
            if nhl_games and date in nhl_games:
                game.update(nhl_games[date])
            games.append(game)
    if dates:
        print(file=sys.stderr)

    games.sort(key=lambda g: g["date"])
    totals = {c["abbr"]: sum(g["stats"][c["abbr"]] for g in games) for c in cats}
    season_fpts = round(sum(g["fpts"] for g in games), 2)
    doc = {
        "name": player["name"],
        "team": player["team"],
        "position": player["position"],
        "player_key": player["player_key"],
        "through": max(end, start - dt.timedelta(days=1)).isoformat(),
        "games_played": len(games),
        "season_fpts": season_fpts,
        "fpts_per_game": round(season_fpts / len(games), 2) if games else 0.0,
        "season_totals": {k: round(v, 2) for k, v in totals.items()},
        "scoring": {c["abbr"]: c["points"] for c in cats},
        "games": games,
    }
    os.makedirs(args.out_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print(f"{player['name']:<25} {len(games):>3} GP  {season_fpts:>7} FPTs  -> {path}")


if __name__ == "__main__":
    main()
