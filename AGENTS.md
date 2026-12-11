# Environment
- `league-rosters` contains the roster of the other teams. This should be checked for changes daily.
- `game-logs` contains the game logs of the players on my roster. It should be checked for changes daily.

# Instructions
- Reduce Yahoo API calls as much as possible.
- The NHL API (refer to [here](https://github.com/Zmalski/NHL-API-Reference)) should be used when possible
    - The NHL API is rate limited and may require delays between requests. Add provisions for if calls fail.
- If you're suggesting a trade involving any specific player, pull their game logs for the year as well as their stats for previous years.
    - After pulling these stats, consider if the player is expected to play better or worse than they are currently playing.
