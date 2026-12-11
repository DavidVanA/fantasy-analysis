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

See [How trades are evaluated](#how-trades-are-evaluated) for what goes into each suggestion.

Global options go before the command:
- `--offline` skips the cache update.
- `--refresh SOURCE` refetches one source (repeatable), and `--force` refetches all of them. Sources: setup, rosters, transactions, standings, fa_daily, fa_weekly, seasons, games, dfo, schedule, nhl_history, popularity. Refreshing `games` re-asks Yahoo about the last 7 days, to pick up stat corrections.
- `--max-rpm N` caps Yahoo requests per minute.

## How trades are evaluated

Everything that goes into a trade suggestion, in the order it's applied. Numbers in parentheses are the current settings or values in this league (12 teams; starting lineup 6 F, 4 D, 2 G).

### 1. Each player's projection (fantasy points per game)

Built from Yahoo game logs and season totals, scored with the league's settings.

| Source | Weight per game played | Typical share of a skater's projection |
|---|---|---|
| Last 30 days | 1.25 | about 36% |
| This season before the last 30 days | 1.0 | about 40% |
| Last season | 0.07 | about 12% |
| Two seasons ago | 0.03 | about 5% |
| Position average (4 games' worth; goalies 10) | — | about 9% (goalies about 28%) |

The shares are medians for rostered skaters at about 30 games played. Past seasons fade as this season goes on, and a player with few games is pulled harder toward his position's average. Goalies are projected per start, and pulled toward average harder because their results swing more.

Games a player has missed don't lower his rate: it's points per game played.

### 2. Expected games

- **Durability (skaters).** This is the share of games he's expected to play, based on NHL games played over the last five seasons. It counts from his first full-time season (60+ games); a veteran who was already full-time before the window uses all five. The estimate is pulled toward the average for fantasy-relevant skaters (89%), as if two more average seasons had been seen. Values run from about 67% to 97%. `player "Name"` shows each skater's estimate.
- **Current injuries don't count.** DTD, O, IR and IR-LT are shown after names but don't lower projections. Only NA (not with an NHL team) counts as 0.
- **Goalie start share.** This is the share of his team's games he has started this season, with the last 30 days weighted 1.25. For established starters (40+ games last season, currently 5 goalies), runs of 8+ straight team games without a start are treated as injuries and left out.
- **Projection.** Projected points per game = rate × durability × start share. `--availability "Name=0.85"` overrides durability × start share for one player.

### 3. Value over replacement (VOR): which trades count as "even"

A replacement player is the 73rd-best F (6 slots × 12 teams + 1), the 49th D or the 25th G among rostered players. That's roughly the best waiver pickup (currently F 2.98, D 2.22, G 2.59 points per game). A player's VOR is his projection minus that, and never below 0.

A trade is considered when the total VOR you give and get are within `--tolerance` (15%) of each other. Players with no VOR are never asked for.

### 4. Roster moves around the trade

- **Baseline.** Before any trade, each team makes up to 2 free-agent swaps it could make anyway. A swap drops one of its 5 weakest active players for one of the top 2 healthy free agents at each position, and must add more than 2 points. Trades are measured from that roster, so they don't get credit for those swaps. Yours is printed as "Baseline". Players you name with `--give` or `--get` are never assumed dropped.
- **Uneven trades.**
  - A team receiving more players than it sends drops its lowest-projected active players.
  - A team sending more picks up the free agent who adds the most points for each open spot.
  - An injured player (DTD, O, IR, IR-LT, IR-NR) coming in takes an IR slot the trade frees.
- **Throw-ins.** A trade where a side would immediately drop a player it just received is skipped, because the smaller trade already covers it. `--allow-throw-ins` keeps these.

### 5. What the trade is worth to you

- **Season.** Your rest-of-regular-season points are simulated night by night over the NHL schedule, through the day before the fantasy playoffs. That's 36 to 43 games left per NHL team.
  - Each night your best players whose teams play fill the starting slots, so bench players count on nights a starter is off.
  - Each player counts at his rate × durability.
  - Goalies count only when they start; every start outcome is weighed by its chance.
- **Playoffs (`--playoffs`).** The same simulation over the fantasy-playoff weeks, using Daily Faceoff's schedule. Each game is nudged by opponent strength: points × (1 + 0.15 × how far the opponent rating is above average, as a fraction). `--matchup-weight` sets the 0.15.
- **Name value (`--name-weight`, off by default; 0.10 when given without a number).** Each player is worth W × projected points × popularity to whoever has him. Popularity is 1 for the first pick in Daily Faceoff's preseason consensus ADP and halves every 50 picks.

### 6. What the trade is worth to the other team

`--partner-view` picks which of two views is used for filtering and ranking. Both are shown as "them X (Y)".

| View | What it measures |
|---|---|
| Surface (default, first number) | What another manager sees: the change in projected points above replacement for the players changing hands, with no durability, schedule or bench effects, over 39 games, the average left (plus name value with `--name-weight`). Replacement here is F 3.29, D 2.42, G 2.59. `--explain` shows these numbers in a "Pitch" table. |
| Schedule (second number) | His lineup simulated night by night, the same way as yours. |

### 7. Filters and ranking

| Rule | Default |
|---|---|
| Without `--playoffs`: drop trades that don't add regular-season points for you | on (`--all` keeps them) |
| With `--playoffs`: drop trades that don't add playoff points for you | on (`--all` keeps them) |
| With `--playoffs`: drop trades that cost you more than this many regular-season points | 30 (`--max-rs-loss`) |
| `--they-improve [PTS]`: keep only trades that add more than PTS for the other team | off |

Trades are ranked by your gain, minus a penalty when the other team loses points (those offers are less likely to be accepted):
- **Regular season:** your season gain + their change, when their change is negative.
- **With `--playoffs`:** your playoff gain + 0.1 × their change, when their change is negative.

When `--give` or `--get` finds nothing, the report explains why. Possible reasons: no value over replacement, no package close enough in value (it shows the closest one), or which filter turned the candidates down.

### Not taken into account

- Opponent strength in the regular season.
- Back-to-backs, and which goalie starts on a given night.
- Line changes, power-play time and ice time, except as they show up in points.
- Trade deadlines, and the other team's needs beyond its simulated lineup.
- Weekly matchups: the simulation counts season points, not head-to-head wins.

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
