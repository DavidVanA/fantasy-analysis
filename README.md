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
python main.py player "Quinn Hughes"         # game log, last 30 days, past seasons
python main.py roster                        # your roster (or: roster "Book hockey", roster --all)
python main.py changes [--days 7]            # recent adds, drops and trades
python main.py standings
python main.py trades --playoffs --xlsx      # value-even trades ranked by playoff points
python main.py trades --shape 1x1 --shape 3x2 --get "Martin Necas"   # any shape: GIVExGET (default 2x1)
python main.py free-agents                   # hot / bounce-back / returning pickups
python main.py playoffs                      # Daily Faceoff playoff schedule workbook
python main.py api-stats                     # Yahoo request rates and rate-limit events
```

Global options go before the command:
- `--offline` skips the cache update.
- `--refresh SOURCE` refetches one source (repeatable), and `--force` refetches all of them. Sources: setup, rosters, transactions, standings, fa_daily, fa_weekly, seasons, games, dfo. Refreshing `games` re-asks Yahoo about the last 7 days, to pick up stat corrections.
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

Per-game stats are kept for these players:
- everyone rostered
- anyone added in a transaction
- anyone on the current free-agent lists

A player who has been off every roster and every list for 14 days stops being tracked. His history stays in the cache.

A normal day costs about 20 Yahoo calls. When a new player shows up on the free-agent lists, his season so far is backfilled, but only on dates his NHL team played. That's up to 1 call per team game day for each group of 25 new players. The first run backfilled the whole season, which took about 950 calls.

Fantasy points are calculated from Yahoo's raw stats using the league's scoring settings. Every request is logged in `api_requests`. Rate-limit responses are saved, with the request counts for the previous 1, 10 and 60 minutes, in `rate_limit_events`.
