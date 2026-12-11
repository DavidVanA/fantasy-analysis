"""SQLite cache: connection and schema."""
import datetime as dt
import sqlite3

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
-- Every NHL stat Yahoo reports (names for stat ids).
CREATE TABLE IF NOT EXISTS stat_categories (
    stat_id TEXT PRIMARY KEY,
    name TEXT,
    abbr TEXT,
    position_type TEXT
);
-- League scoring: points per unit of each stat.
CREATE TABLE IF NOT EXISTS scoring (
    stat_id TEXT PRIMARY KEY,
    abbr TEXT,
    position_type TEXT,
    points REAL
);
CREATE TABLE IF NOT EXISTS players (
    player_key TEXT PRIMARY KEY,
    player_id TEXT,            -- numeric part, same across seasons
    name TEXT,
    nhl_team TEXT,
    position TEXT,             -- F / D / G
    position_type TEXT,        -- P / G
    status TEXT,               -- Yahoo injury status (IR, DTD, ...) or NULL
    updated TEXT
);
-- Players whose per-game stats are cached.
CREATE TABLE IF NOT EXISTS tracked (
    player_key TEXT PRIMARY KEY,
    reason TEXT,               -- rostered / fa
    since TEXT
);
-- One row per player per game played this season.
CREATE TABLE IF NOT EXISTS player_games (
    player_key TEXT,
    date TEXT,
    fpts REAL,
    stats TEXT,                -- JSON {stat_id: value}
    PRIMARY KEY (player_key, date)
);
-- Every (player, date) already asked of Yahoo, including days without a game.
CREATE TABLE IF NOT EXISTS day_fetched (
    player_key TEXT,
    date TEXT,
    PRIMARY KEY (player_key, date)
);
-- Full past-season totals (season = start year, e.g. 2025 for 2025-26).
CREATE TABLE IF NOT EXISTS season_stats (
    player_key TEXT,
    season INTEGER,
    gp INTEGER,
    fpts REAL,
    stats TEXT,
    fetched_on TEXT,
    PRIMARY KEY (player_key, season)
);
CREATE TABLE IF NOT EXISTS teams (
    team_key TEXT PRIMARY KEY,
    name TEXT,
    manager TEXT
);
CREATE TABLE IF NOT EXISTS rosters (
    snapshot_date TEXT,
    team_key TEXT,
    player_key TEXT,
    selected_position TEXT,
    PRIMARY KEY (snapshot_date, player_key)
);
-- Top available players per list (lastmonth daily; season, prev_season weekly).
CREATE TABLE IF NOT EXISTS fa_lists (
    snapshot_date TEXT,
    list TEXT,
    player_key TEXT,
    PRIMARY KEY (snapshot_date, list, player_key)
);
DROP TABLE IF EXISTS free_agents;
CREATE TABLE IF NOT EXISTS transactions (
    transaction_key TEXT PRIMARY KEY,
    ts INTEGER,                -- unix time
    type TEXT,                 -- add / drop / add/drop / trade
    status TEXT
);
CREATE TABLE IF NOT EXISTS transaction_players (
    transaction_key TEXT,
    player_key TEXT,
    action TEXT,               -- add / drop / trade
    source_type TEXT,          -- freeagents / waivers / team
    source_team_key TEXT,
    destination_type TEXT,
    destination_team_key TEXT,
    PRIMARY KEY (transaction_key, player_key)
);
CREATE TABLE IF NOT EXISTS standings (
    snapshot_date TEXT,
    team_key TEXT,
    rank INTEGER,
    playoff_seed INTEGER,
    wins INTEGER, losses INTEGER, ties INTEGER,
    points_for REAL, points_against REAL,
    games_back TEXT,
    PRIMARY KEY (snapshot_date, team_key)
);
-- Daily Faceoff strength-of-schedule pages for the fantasy playoff weeks.
CREATE TABLE IF NOT EXISTS dfo_weeks (
    week TEXT PRIMARY KEY,     -- Monday, YYYY-MM-DD
    week_number INTEGER,
    data TEXT,                 -- JSON {games_per_day, teams}
    fetched_on TEXT
);
CREATE TABLE IF NOT EXISTS nhl_games (
    game_id INTEGER PRIMARY KEY,
    date TEXT,                 -- local game date, YYYY-MM-DD
    away TEXT,                 -- Yahoo team abbreviations
    home TEXT,
    state TEXT,                -- NHL gameScheduleState, e.g. OK, PPD
    fetched_on TEXT
);
CREATE INDEX IF NOT EXISTS nhl_games_date ON nhl_games(date);
CREATE TABLE IF NOT EXISTS nhl_skater_seasons (
    nhl_id INTEGER,
    season INTEGER,            -- start year, e.g. 2025 for 2025-26
    name TEXT,
    position TEXT,             -- C, L, R or D
    teams TEXT,                -- NHL abbreviations, comma separated, last = latest
    gp INTEGER,
    PRIMARY KEY (nhl_id, season)
);
CREATE TABLE IF NOT EXISTS popularity (
    season INTEGER,
    rank INTEGER,              -- Daily Faceoff consensus rank (preseason)
    name TEXT,
    team TEXT,                 -- Daily Faceoff abbreviation
    positions TEXT,            -- e.g. C,LW
    adp REAL,                  -- average draft position across platforms
    PRIMARY KEY (season, rank)
);
CREATE TABLE IF NOT EXISTS fetch_log (
    source TEXT,
    fetched_at TEXT,
    ok INTEGER,
    note TEXT
);
-- Every Yahoo request, for working out the rate limit.
CREATE TABLE IF NOT EXISTS api_requests (
    ts REAL,                   -- unix time
    endpoint TEXT,
    status INTEGER,
    ms INTEGER
);
CREATE INDEX IF NOT EXISTS api_requests_ts ON api_requests(ts);
CREATE TABLE IF NOT EXISTS rate_limit_events (
    ts REAL,
    status INTEGER,
    body TEXT,
    last_1m INTEGER,
    last_10m INTEGER,
    last_60m INTEGER,
    since_start INTEGER        -- requests since the update started
);
"""


def connect(path=None):
    path = path or config.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def get_meta(con, key, default=None):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(con, key, value):
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, str(value)))
    con.commit()


def last_success(con, source):
    row = con.execute("SELECT MAX(fetched_at) AS t FROM fetch_log WHERE source=? AND ok=1",
                      (source,)).fetchone()
    return row["t"]


def log_fetch(con, source, ok=True, note=None):
    con.execute("INSERT INTO fetch_log VALUES (?, ?, ?, ?)",
                (source, dt.datetime.now().isoformat(timespec="seconds"), int(ok), note))
    con.commit()
