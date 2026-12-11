"""Pull your current Yahoo Fantasy roster and output it as JSON.

For each player: name, NHL team, position(s), position rank and season
fantasy points (FPTs).

Position rank is the player's rank by season fantasy points among all
players in the league at their primary position (ties share a rank).
Yahoo's API only exposes overall ranks, so this is computed by paging
through the league's player list for each position, sorted by points.

Usage:
    python get-my-team.py                 # print JSON to stdout
    python get-my-team.py -o team.json    # also write to a file
    python get-my-team.py --sport nfl     # another Yahoo game code
"""

import argparse
import json
import logging

import yahoo_fantasy_api as yfa
from yahoo_oauth import OAuth2

logging.getLogger("yahoo_oauth").setLevel(logging.ERROR)
logging.getLogger("mod_yahoo_oauth").setLevel(logging.ERROR)

API_BASE = "https://fantasysports.yahooapis.com/fantasy/v2"
PAGE_SIZE = 25  # Yahoo's max per request for player collections


def api_get(oauth, path):
    resp = oauth.session.get(f"{API_BASE}/{path}", params={"format": "json"})
    resp.raise_for_status()
    return resp.json()["fantasy_content"]


def flatten(items):
    """Yahoo returns player info as a list of single-key dicts (plus empty
    lists). Merge them into one dict."""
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


def parse_player(raw):
    info = flatten(raw[0])
    extras = flatten(raw[1:])
    selected = flatten(extras.get("selected_position", []))
    points = extras.get("player_points", {}).get("total")
    return {
        "player_key": info["player_key"],
        "name": info["name"]["full"],
        "team": info.get("editorial_team_abbr"),
        "team_full_name": info.get("editorial_team_full_name"),
        "primary_position": info.get("primary_position"),
        "eligible_positions": [p["position"] for p in info.get("eligible_positions", [])],
        "selected_position": selected.get("position"),
        "status": info.get("status"),
        "fpts": float(points) if points is not None else 0.0,
    }


def get_roster(oauth, team_key):
    content = api_get(oauth, f"team/{team_key}/roster/players/stats;type=season")
    players_node = content["team"][1]["roster"]["0"]["players"]
    return [parse_player(p) for p in iter_players(players_node)]


def compute_position_ranks(oauth, league_key, roster):
    """Set 'pos_rank' on each roster player (in place)."""
    by_pos = {}
    for p in roster:
        by_pos.setdefault(p["primary_position"], []).append(p)

    for pos, mine in by_pos.items():
        floor = min(p["fpts"] for p in mine)
        league_points = []
        start = 0
        while True:
            content = api_get(
                oauth,
                f"league/{league_key}/players;position={pos};sort=PTS;sort_type=season;"
                f"start={start};count={PAGE_SIZE}/stats;type=season",
            )
            page = [parse_player(p) for p in iter_players(content["league"][1]["players"])]
            league_points.extend(p["fpts"] for p in page)
            # Stop once we're past the lowest-scoring player of ours at this
            # position (strictly below, so ties are fully counted).
            if len(page) < PAGE_SIZE or page[-1]["fpts"] < floor:
                break
            start += PAGE_SIZE

        for p in mine:
            p["pos_rank"] = 1 + sum(1 for pts in league_points if pts > p["fpts"])


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sport", default="nhl", help="Yahoo game code (default: nhl)")
    parser.add_argument("--league-id", help="League ID (default: your most recent league)")
    parser.add_argument("--oauth-file", default="oauth2.json")
    parser.add_argument("-o", "--output", help="Write JSON to this file as well as stdout")
    args = parser.parse_args()

    oauth = OAuth2(None, None, from_file=args.oauth_file)
    if not oauth.token_is_valid():
        oauth.refresh_access_token()

    gm = yfa.Game(oauth, args.sport)
    league_id = args.league_id or gm.league_ids()[-1]
    lg = gm.to_league(league_id)
    team_key = lg.team_key()

    roster = get_roster(oauth, team_key)
    compute_position_ranks(oauth, league_id, roster)

    result = {
        "league_key": league_id,
        "team_key": team_key,
        "team_name": lg.to_team(team_key).details().get("name"),
        "players": [
            {
                "name": p["name"],
                "team": p["team"],
                "team_full_name": p["team_full_name"],
                "position": p["primary_position"],
                "eligible_positions": p["eligible_positions"],
                "selected_position": p["selected_position"],
                "status": p["status"],
                "pos_rank": p["pos_rank"],
                "fpts": p["fpts"],
            }
            for p in roster
        ],
    }

    text = json.dumps(result, indent=2, ensure_ascii=False)
    print(text)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
