"""Project-wide settings."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "fantasy.db"
OUTPUT_DIR = ROOT / "output"
OAUTH_FILE = ROOT / "oauth2.json"

LEAGUE_KEY = "477.l.28370"
MY_TEAM_KEY = f"{LEAGUE_KEY}.t.4"
PAST_SEASONS = 2           # previous seasons kept for projections

BATCH = 25                 # Yahoo's max players per request

# Free agents tracked with per-game stats: the top N available players at each
# position by each sort (this season, last month, last season), unioned.
FA_DEPTH = {"F": 25, "D": 15, "G": 10}

# Fantasy playoffs (weeks 24-26): Mondays of each week.
PLAYOFF_WEEKS = ["2027-03-15", "2027-03-22", "2027-03-29"]
PLAYOFF_FIRST_WEEK = 24

SLOTS = {"F": 6, "D": 4, "G": 2}   # starting lineup
