# Yahoo fantasy hockey analysis

Analysis for a Yahoo Fantasy NHL points league: player game logs, trade targets, free-agent pickups and the fantasy-playoff schedule. It's built on a local cache of Yahoo player data.

## Setup

```
pip install -r requirements.txt
```

Create a `.env` file:

```dotenv
YAHOO_FANTASY_CLIENT_ID="..."
YAHOO_FANTASY_CLIENT_SECRET="..."
```

Then run `python main.py setup-oauth`. The first Yahoo call opens a browser to authorize.

## Usage

```
python main.py update                        # refresh the cache
python main.py player "Quinn Hughes"         # game log with TOI and missed games, last 30 days, past seasons
python main.py roster                        # your roster (or: roster "Book hockey", roster --all)
python main.py changes [--days 7]            # recent adds, drops and trades
python main.py standings
python main.py trades --playoffs --xlsx      # value-even trades ranked by playoff points
python main.py trades --shape 1x1 --shape 3x2 --get "Martin Necas"   # any shape: GIVExGET (default 2x1)
python main.py trades --playoffs --they-improve  # only trades that also help the partner
python main.py trades --partner-view schedule   # judge the partner by his simulated lineup instead of surface value
python main.py trades --shape any --get "Alex Tuch"   # every shape up to 2-for-2 (any3: up to 3-for-3, slow)
python main.py trades --name-weight            # value well-known players a little higher (default 0.10)
python main.py trades --get "Kirill Kaprizov" --explain   # each player's rate, durability, games left and worth to each team
python main.py free-agents                   # hot / bounce-back / returning pickups
python main.py schedule [--sort games|light|playoffs] [--weeks 4]   # teams ranked by schedule for the rest of the season
python main.py playoffs                      # Daily Faceoff playoff schedule workbook
python main.py api-stats                     # Yahoo request rates and rate-limit events
```

Your side of a trade is simulated day by day over the remaining NHL schedule, starting from your roster after the free-agent swaps you could make anyway (shown as "Baseline"), so trades don't get credit for those. The partner's side has two views (`--partner-view`): `surface` (default) is what another manager sees, the projected points above replacement of the players changing hands over a standard number of games, with no schedule, bench or durability effects; `schedule` simulates his lineup like yours. `--explain` adds a "Pitch" table with the numbers to show him. Each night, every team starts its best players whose NHL teams play. Goalies count only when they start, weighted by their share of starts; runs of 8+ straight team games without a start (likely injuries) are left out of that share. Skater projections are per game played, so missed games only count through durability and injury status. A team left with an open roster spot picks up the best free agent. Skaters are expected to play a share of the remaining games based on their NHL games played over the last five seasons, counted from their first full-time season and pulled toward the average for fantasy-relevant players (about 89%); `player` shows each skater's estimate. Current injuries are shown after names, e.g. "Nathan MacKinnon (F, IR)", but don't lower projections; an injured player coming in takes an IR slot freed by the trade. `--name-weight W` adds W x projected points x popularity for each player to whoever has him, where popularity is 1 for the first pick in Daily Faceoff's preseason consensus ADP and halves every 50 picks. When `--give` or `--get` finds no trades, the report explains why: no value over replacement, no package close enough in value (with the closest one), or which filter turned the candidates down. "Season" is the change in points for the rest of the regular season; "Playoffs" is the change over the fantasy-playoff weeks.

Global options go before the command:
- `--offline` skips the cache update.
- `--refresh SOURCE` refetches one source (repeatable), and `--force` refetches all of them. Sources: setup, rosters, transactions, standings, fa_daily, fa_weekly, seasons, games, dfo, schedule, nhl_history. Refreshing `games` re-asks Yahoo about the last 7 days, to pick up stat corrections.
- `--max-rpm N` caps Yahoo requests per minute.

## How the cache works

`data/fantasy.db` (SQLite) is updated before every command:

| Data | Yahoo calls | When |
|---|---|---|
| League scoring, stat names, past-season game keys | 3 | once a season |
| All rosters, standings | 2 | daily (kept as dated snapshots) |
| League transactions (adds, drops, trades) since the last update | 1 | daily |
| Top free agents by last month | 3 | daily |
| Top free agents by this season / last season | 6 | weekly |
| Past-season totals for newly tracked players | 1 per 25 players per season | once per player |
| Per-game stats for every tracked player | 1 per 25 players per day | each new day |
| Daily Faceoff playoff strength of schedule | 0 (web page) | weekly |
| NHL schedule of remaining regular-season games | 0 (about 18 NHL API requests) | weekly |
| Daily Faceoff preseason consensus rankings and ADP (name value) | 0 (web page) | once a season |
| NHL games played by skater, last 7 seasons (durability) | 0 (about 70 NHL API requests once, then about 10) | weekly (current season only) |

Per-game stats are kept for these players:
- everyone rostered
- anyone added in a transaction
- anyone on the current free-agent lists

A player who has been off every roster and every list for 14 days stops being tracked. His history stays in the cache.

A normal day costs about 20 Yahoo calls. When a new player shows up on the free-agent lists, his season so far is backfilled, but only on dates his NHL team played. That's up to 1 call per team game day for each group of 25 new players. The first run backfilled the whole season, which took about 950 calls.

Fantasy points are calculated from Yahoo's raw stats using the league's scoring settings. Every request is logged in `api_requests`. Rate-limit responses are saved, with the request counts for the previous 1, 10 and 60 minutes, in `rate_limit_events`.
