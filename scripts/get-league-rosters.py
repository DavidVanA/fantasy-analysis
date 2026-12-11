"""Pull every team's roster in the league and write one JSON file per team.

Each file has the same format as get-my-team.py's output: team info plus,
for each player, name, NHL team, position(s), position rank and season
fantasy points (FPTs).

To keep Yahoo API calls to a minimum, all rosters come from a single league
teams/roster request, season points are fetched for 25 players per request,
and position ranks are computed
from one sorted pass over the league's player list per position, shared by
every team.

Usage:
    python get-league-rosters.py                     # writes league-rosters/*.json
    python get-league-rosters.py -d some-folder      # another output folder
    python get-league-rosters.py --league-id 477.l.28370
"""

import argparse
import importlib.util
import json
import os
import re
from pathlib import Path

import yahoo_fantasy_api as yfa
from yahoo_oauth import OAuth2

# Reuse the helpers from get-my-team.py (its hyphenated name can't be
# imported with a plain import statement).
_spec = importlib.util.spec_from_file_location(
    "get_my_team", Path(__file__).with_name("get-my-team.py")
)
_mt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mt)
api_get, flatten, iter_players, parse_player, PAGE_SIZE = (
    _mt.api_get, _mt.flatten, _mt.iter_players, _mt.parse_player, _mt.PAGE_SIZE,
)


def get_all_rosters(oauth, league_key):
    """Every team's roster in one request, then season points for all
    rostered players in batches of 25 (Yahoo ignores stats nested under
    teams/roster, so they need their own player-collection requests)."""
    content = api_get(oauth, f"league/{league_key}/teams/roster")
    teams_node = content["league"][1]["teams"]
    teams = []
    for key, value in teams_node.items():
        if key == "count":
            continue
        team = value["team"]
        info = flatten(team[0])
        roster_node = flatten(team[1:])["roster"]
        players = [parse_player(p) for p in iter_players(roster_node["0"]["players"])]
        teams.append({"team_key": info["team_key"], "team_name": info.get("name"), "players": players})

    all_players = [p for t in teams for p in t["players"]]
    points = {}
    for i in range(0, len(all_players), PAGE_SIZE):
        keys = ",".join(p["player_key"] for p in all_players[i:i + PAGE_SIZE])
        content = api_get(
            oauth, f"league/{league_key}/players;player_keys={keys}/stats;type=season"
        )
        for raw in iter_players(content["league"][1]["players"]):
            p = parse_player(raw)
            points[p["player_key"]] = p["fpts"]
    for p in all_players:
        p["fpts"] = points.get(p["player_key"], 0.0)
    return teams


def compute_position_ranks(oauth, league_key, players):
    """Set 'pos_rank' on each player (in place), paging through the league's
    player list once per primary position, only as deep as needed."""
    by_pos = {}
    for p in players:
        by_pos.setdefault(p["primary_position"], []).append(p)

    for pos, group in by_pos.items():
        floor = min(p["fpts"] for p in group)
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
            # The list is sorted by points, so once a page ends at or below the
            # lowest rostered score, no later player can outrank anyone here.
            if len(page) < PAGE_SIZE or page[-1]["fpts"] <= floor:
                break
            start += PAGE_SIZE

        for p in group:
            p["pos_rank"] = 1 + sum(1 for pts in league_points if pts > p["fpts"])


def slugify(text):
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower() or "team"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sport", default="nhl", help="Yahoo game code (default: nhl)")
    parser.add_argument("--league-id", help="League ID (default: your most recent league)")
    parser.add_argument("--oauth-file", default="oauth2.json")
    parser.add_argument("-d", "--output-dir", default="league-rosters")
    args = parser.parse_args()

    oauth = OAuth2(None, None, from_file=args.oauth_file)
    if not oauth.token_is_valid():
        oauth.refresh_access_token()

    league_id = args.league_id or yfa.Game(oauth, args.sport).league_ids()[-1]

    teams = get_all_rosters(oauth, league_id)
    compute_position_ranks(oauth, league_id, [p for t in teams for p in t["players"]])

    os.makedirs(args.output_dir, exist_ok=True)
    for t in teams:
        result = {
            "league_key": league_id,
            "team_key": t["team_key"],
            "team_name": t["team_name"],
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
                for p in t["players"]
            ],
        }
        team_num = t["team_key"].rsplit(".", 1)[-1]
        path = Path(args.output_dir) / f"t{team_num}-{slugify(t['team_name'] or '')}.json"
        path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"{path}  ({len(result['players'])} players)")


if __name__ == "__main__":
    main()
