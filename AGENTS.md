# Environment
- `main.py` is the only entry point. Every command first updates the player cache in `data/fantasy.db` (SQLite). Each Yahoo source is fetched at most once a day; `--refresh SOURCE` (or `--force` for all) refetches and `--offline` skips the update.
- The cache holds per-game stats for every rostered player plus the top ~100 free agents, past-season totals, daily roster and standings snapshots, Daily Faceoff playoff schedules, the NHL schedule of future games, and NHL games played per season (for durability).
- League transactions (adds, drops, trades) are cached daily and rosters are snapshotted daily. `python main.py changes` lists recent moves.
- My roster's game logs are refreshed daily. `python main.py player "Name"` shows one player's game log and past seasons.
- Generated reports go to `output/`.

# Instructions
- Reduce Yahoo API calls as much as possible. Read from the cache, and add new data to the cache instead of fetching it ad hoc.
- Use the Yahoo API for player stats. The NHL API is used only for the schedule of future games (`nhl_games`, weekly, about 18 requests) and skaters' games played by season (`nhl_skater_seasons`, past seasons once, the current season weekly, about 10 requests). Daily Faceoff is used only for playoff strength of schedule.
- Every Yahoo request is logged. Check `python main.py api-stats` for the request rate and any rate-limit events before running anything that makes many calls.
    - Observed limit (2026-12-11): HTTP 999 "Request denied" after about 290 requests in one minute. It cleared after about 4 minutes of backoff. Later that hour more than 1,320 requests went through without a block, so the limit looks like a per-minute burst rather than an hourly cap.
- If you're suggesting a trade involving any specific player, pull their game logs for the year as well as their stats for previous years (`python main.py player "Name"`).
    - After pulling these stats, consider if the player is expected to play better or worse than they are currently playing.
