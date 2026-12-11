"""Save the league standings to standings.json (one Yahoo API call).

Usage (from the project folder):
    python scripts/get-standings.py --league-id 477.l.28370
"""

import argparse
import importlib.util
import json
import logging
from pathlib import Path

import yahoo_fantasy_api as yfa
from yahoo_oauth import OAuth2

_spec = importlib.util.spec_from_file_location(
    "get_game_logs", Path(__file__).with_name("get-game-logs.py"))
_gl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_gl)
api_get, flatten = _gl.api_get, _gl.flatten

logging.getLogger("yahoo_oauth").setLevel(logging.ERROR)
logging.getLogger("mod_yahoo_oauth").setLevel(logging.ERROR)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sport", default="nhl")
    ap.add_argument("--league-id")
    ap.add_argument("--oauth-file", default="oauth2.json")
    ap.add_argument("-o", "--output", default="standings.json")
    args = ap.parse_args()

    oauth = OAuth2(None, None, from_file=args.oauth_file)
    if not oauth.token_is_valid():
        oauth.refresh_access_token()
    league_key = args.league_id or yfa.Game(oauth, args.sport).league_ids()[-1]

    league = api_get(oauth, f"league/{league_key}/standings")["league"]
    info = league[0]
    teams = []
    for k, v in league[1]["standings"][0]["teams"].items():
        if k == "count":
            continue
        t = v["team"]
        base = flatten(t[0])
        extra = flatten(t[1:])
        st = extra["team_standings"]
        ot = st.get("outcome_totals", {})
        teams.append({
            "team_key": base["team_key"],
            "name": base["name"],
            "rank": int(st["rank"]) if st.get("rank") not in (None, "") else None,
            "playoff_seed": st.get("playoff_seed"),
            "wins": int(ot.get("wins", 0)), "losses": int(ot.get("losses", 0)),
            "ties": int(ot.get("ties", 0)),
            "points_for": float(extra.get("team_points", {}).get("total", st.get("points_for", 0)) or 0),
            "points_against": float(st.get("points_against", 0) or 0),
            "games_back": st.get("games_back"),
        })
    teams.sort(key=lambda t: t["rank"] or 99)
    out = {"league_key": league_key, "current_week": info.get("current_week"),
           "end_week": info.get("end_week"), "teams": teams}
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")
    for t in teams:
        print(f"{t['rank']:>2}. {t['name']:<28} {t['wins']}-{t['losses']}-{t['ties']}  "
              f"PF {t['points_for']:.1f}  GB {t['games_back']}")


if __name__ == "__main__":
    main()
