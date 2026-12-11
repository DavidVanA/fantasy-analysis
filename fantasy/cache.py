"""Keeps data/fantasy.db up to date from Yahoo (and Daily Faceoff).

ensure_fresh() runs before every command. Each source is fetched at most once
a day (Daily Faceoff once a week) unless forced. Per-game stats are fetched
only for (player, date) pairs never asked before, so an interrupted update
just continues where it stopped.

Yahoo calls in a normal day: rosters 1, transactions 1, standings 1,
last-month free-agent lists 3, yesterday's games ~1 per 25 tracked players
(~13); once a week the season / last-season free-agent lists (6). Newly
tracked players also get their past seasons and season-so-far backfilled.

Tracked players (per-game stats): everyone rostered, anyone added in a
transaction, and today's free-agent lists. A player who has been off every
roster and every list for UNTRACK_DAYS stops being tracked (his history stays).
"""
import datetime as dt
import html
import json
import re
import sys
import time
from collections import defaultdict

import requests

from . import config, db
from .yahoo import Yahoo, flatten, iter_players

SOURCES = ["setup", "rosters", "transactions", "standings", "fa_daily", "fa_weekly", "seasons", "games", "dfo",
           "schedule", "nhl_history", "popularity"]
UNTRACK_DAYS = 14
# Free-agent lists: name -> (Yahoo sort, refreshed by source)
FA_LISTS = {"lastmonth": ("sort_type=lastmonth", "fa_daily"),
            "season": ("sort_type=season", "fa_weekly"),
            "prev_season": ("sort_type=season;sort_season={prev}", "fa_weekly")}
REFETCH_DAYS = 7      # with --force games: re-ask Yahoo about the last week (stat corrections)
DFO_URL = "https://www.dailyfaceoff.com/nhl-strength-of-schedule/{week}"
# The NHL API is used only for the schedule of future games; Yahoo has none.
NHL_SCHEDULE_URL = "https://api-web.nhle.com/v1/schedule/{date}"
NHL_TO_YAHOO = {"LAK": "LA", "NJD": "NJ", "SJS": "SJ", "TBL": "TB"}   # Daily Faceoff uses NHL ones too
YAHOO_TO_NHL = {v: k for k, v in NHL_TO_YAHOO.items()}
# ...and for skaters' games played by season (durability). 100 rows a request.
NHL_SKATERS_URL = ("https://api.nhle.com/stats/rest/en/skater/summary?start={start}&limit=100"
                   "&sort=playerId&cayenneExp=seasonId={season}%20and%20gameTypeId=2")
# Preseason consensus top 250 with average draft position: how well known players are.
POPULARITY_URL = "https://www.dailyfaceoff.com/news/{start}-{end}-fantasy-hockey-rankings-top-250-consensus"
HISTORY_SEASONS = 5      # seasons the durability estimate uses
CONTEXT_SEASONS = 2      # earlier ones, only to tell veterans from newcomers
POSITION_GROUP = {"C": "F", "LW": "F", "RW": "F", "F": "F", "D": "D", "G": "G"}


def today():
    return dt.date.today()


def num(v):
    if v in ("-", "", None):
        return 0
    try:
        f = float(v)
    except ValueError:
        return 0
    return int(f) if f.is_integer() else f


# ---------------------------------------------------------------- helpers
def fresh_today(con, source):
    t = db.last_success(con, source)
    return bool(t) and t[:10] == today().isoformat()


def fresh_within(con, source, days):
    t = db.last_success(con, source)
    return bool(t) and (today() - dt.date.fromisoformat(t[:10])).days < days


def scoring_map(con):
    """{position_type: {stat_id: points}}"""
    out = defaultdict(dict)
    for r in con.execute("SELECT stat_id, position_type, points FROM scoring"):
        out[r["position_type"]][r["stat_id"]] = r["points"]
    return out


def fantasy_points(stats, position_type, scoring):
    return round(sum(num(stats.get(sid)) * pts for sid, pts in scoring[position_type].items()), 2)


def parse_player_info(raw0):
    p = flatten(raw0)
    pos = p.get("primary_position") or (p.get("display_position") or "").split(",")[0] or None
    return {
        "player_key": p["player_key"],
        "player_id": p.get("player_id") or p["player_key"].split(".p.")[-1],
        "name": p["name"]["full"],
        "nhl_team": p.get("editorial_team_abbr"),
        "position": POSITION_GROUP.get(pos, pos),
        "position_type": p.get("position_type"),
        "status": p.get("status") or None,
    }


def upsert_player(con, p, has_status=True):
    """Insert or update a player. Missing fields keep their stored values; status is
    only updated by sources that report it (transactions don't)."""
    con.execute(f"""INSERT INTO players VALUES (:player_key, :player_id, :name, :nhl_team, :position,
                       :position_type, :status, :updated)
                   ON CONFLICT(player_key) DO UPDATE SET name=excluded.name,
                       nhl_team=COALESCE(excluded.nhl_team, nhl_team),
                       position=COALESCE(excluded.position, position),
                       position_type=COALESCE(excluded.position_type, position_type),
                       {"status=excluded.status," if has_status else ""}
                       updated=excluded.updated""",
                {**p, "updated": today().isoformat()})


def track(con, keys, reason):
    con.executemany("INSERT OR IGNORE INTO tracked VALUES (?, ?, ?)",
                    [(k, reason, today().isoformat()) for k in keys])


def season_year(d=None):
    d = d or today()
    return d.year if d.month >= 7 else d.year - 1


# ---------------------------------------------------------------- sources
def fetch_setup(con, y):
    """Season constants: past-season game keys, stat names, league scoring and dates."""
    year = season_year()
    seasons = ",".join(str(year - i) for i in range(1, config.PAST_SEASONS + 1))
    games = y.get(f"games;game_codes=nhl;seasons={seasons}")["games"]
    for k, v in games.items():
        if k != "count":
            g = flatten(v["game"]) if isinstance(v["game"], list) else v["game"]
            db.set_meta(con, f"game_key_{g['season']}", g["game_key"])

    stats = y.get("game/nhl/stat_categories")["game"][1]["stat_categories"]["stats"]
    for s in stats:
        s = s["stat"]
        ptypes = [pt["position_type"]["position_type"] if isinstance(pt.get("position_type"), dict)
                  else pt.get("position_type") for pt in s.get("position_types", [])]
        con.execute("INSERT OR REPLACE INTO stat_categories VALUES (?, ?, ?, ?)",
                    (str(s["stat_id"]), s.get("name"), s.get("display_name"), ",".join(filter(None, ptypes))))

    league = y.get(f"league/{config.LEAGUE_KEY}/settings")["league"]
    info, settings = league[0], league[1]["settings"][0]
    mods = {str(s["stat"]["stat_id"]): float(s["stat"]["value"])
            for s in settings["stat_modifiers"]["stats"]}
    con.execute("DELETE FROM scoring")
    for s in settings["stat_categories"]["stats"]:
        s = s["stat"]
        sid = str(s["stat_id"])
        if sid in mods:
            con.execute("INSERT INTO scoring VALUES (?, ?, ?, ?)",
                        (sid, s["display_name"], s["position_type"], mods[sid]))
    for k in ("start_date", "end_date", "current_week", "num_teams", "season"):
        if k in info:
            db.set_meta(con, k, info[k])
    for k in ("playoff_start_week", "num_playoff_teams"):
        if k in settings:
            db.set_meta(con, k, settings[k])
    db.set_meta(con, "setup_season", year)
    con.commit()


def fetch_rosters(con, y):
    content = y.get(f"league/{config.LEAGUE_KEY}/teams/roster")
    snap = today().isoformat()
    con.execute("DELETE FROM rosters WHERE snapshot_date=?", (snap,))
    keys = []
    for k, v in content["league"][1]["teams"].items():
        if k == "count":
            continue
        info = flatten(v["team"][0])
        managers = info.get("managers", [])
        manager = (managers[0]["manager"].get("nickname") if managers else None)
        con.execute("INSERT OR REPLACE INTO teams VALUES (?, ?, ?)",
                    (info["team_key"], info.get("name"), manager))
        roster = flatten(v["team"][1:])["roster"]
        for raw in iter_players(roster["0"]["players"]):
            p = parse_player_info(raw[0])
            sel = flatten(flatten(raw[1:]).get("selected_position", []))
            upsert_player(con, p)
            con.execute("INSERT OR REPLACE INTO rosters VALUES (?, ?, ?, ?)",
                        (snap, info["team_key"], p["player_key"], sel.get("position")))
            keys.append(p["player_key"])
    track(con, keys, "rostered")
    con.commit()
    print(f"Rosters: {len(keys)} rostered players", file=sys.stderr)


def fetch_standings(con, y):
    league = y.get(f"league/{config.LEAGUE_KEY}/standings")["league"]
    snap = today().isoformat()
    for k, v in league[1]["standings"][0]["teams"].items():
        if k == "count":
            continue
        base, extra = flatten(v["team"][0]), flatten(v["team"][1:])
        st = extra["team_standings"]
        ot = st.get("outcome_totals", {})
        con.execute("INSERT OR REPLACE INTO standings VALUES (?,?,?,?,?,?,?,?,?,?)", (
            snap, base["team_key"],
            int(st["rank"]) if st.get("rank") not in (None, "") else None,
            int(st["playoff_seed"]) if st.get("playoff_seed") not in (None, "") else None,
            int(ot.get("wins", 0)), int(ot.get("losses", 0)), int(ot.get("ties", 0)),
            float(extra.get("team_points", {}).get("total", st.get("points_for", 0)) or 0),
            float(st.get("points_against", 0) or 0), str(st.get("games_back"))))
        con.execute("INSERT OR IGNORE INTO teams VALUES (?, ?, NULL)", (base["team_key"], base["name"]))
    db.set_meta(con, "current_week", league[0].get("current_week"))
    con.commit()


def fetch_free_agents(con, y, lists):
    """Top available players at each position for the given lists (see FA_LISTS)."""
    prev = season_year() - 1
    snap = today().isoformat()
    keys = set()
    for name in lists:
        sort = FA_LISTS[name][0].format(prev=prev)
        con.execute("DELETE FROM fa_lists WHERE snapshot_date=? AND list=?", (snap, name))
        for pos, n in config.FA_DEPTH.items():
            content = y.get(f"league/{config.LEAGUE_KEY}/players;status=A;position={pos};"
                            f"sort=PTS;{sort};start=0;count={n}")
            for raw in iter_players(content["league"][1]["players"]):
                p = parse_player_info(raw[0])
                upsert_player(con, p)
                keys.add(p["player_key"])
                con.execute("INSERT OR IGNORE INTO fa_lists VALUES (?, ?, ?)", (snap, name, p["player_key"]))
    track(con, keys, "fa")
    con.commit()
    print(f"Free agents: {len(keys)} on the {', '.join(lists)} list(s)", file=sys.stderr)


def current_fa_keys(con):
    """Players on the latest snapshot of each free-agent list."""
    return {r["player_key"] for r in con.execute(
        """SELECT player_key FROM fa_lists f
           WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM fa_lists g WHERE g.list = f.list)""")}


def fetch_transactions(con, y):
    """Adds, drops and trades since the last stored one (25 per call).
    Players added to a team start being tracked right away."""
    known = {r["transaction_key"] for r in con.execute("SELECT transaction_key FROM transactions")}
    first_snapshot = con.execute("SELECT MIN(snapshot_date) AS d FROM rosters").fetchone()["d"]
    stop_ts = (dt.datetime.fromisoformat(first_snapshot) - dt.timedelta(days=7)).timestamp() \
        if first_snapshot else 0
    start, added, new = 0, set(), 0
    while True:
        content = y.get(f"league/{config.LEAGUE_KEY}/transactions;types=add,drop,trade;"
                        f"start={start};count=25")
        node = content["league"][1]["transactions"]
        items = [v["transaction"] for k, v in node.items() if k != "count"] if isinstance(node, dict) else []
        done = not items or len(items) < 25
        for t in items:
            meta = t[0]
            tkey, ts = meta["transaction_key"], int(meta["timestamp"])
            if tkey in known or ts < stop_ts:
                done = True
                continue
            new += 1
            con.execute("INSERT OR REPLACE INTO transactions VALUES (?, ?, ?, ?)",
                        (tkey, ts, meta.get("type"), meta.get("status")))
            players = t[1].get("players", {}) if len(t) > 1 else {}
            for raw in iter_players(players):
                p = parse_player_info(raw[0])
                upsert_player(con, p, has_status=False)
                td = raw[1]["transaction_data"]
                td = td[0] if isinstance(td, list) else td
                con.execute("INSERT OR REPLACE INTO transaction_players VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (tkey, p["player_key"], td.get("type"), td.get("source_type"),
                             td.get("source_team_key"), td.get("destination_type"),
                             td.get("destination_team_key")))
                if td.get("destination_type") == "team" and meta.get("status") == "successful":
                    added.add(p["player_key"])
        con.commit()
        if done:
            break
        start += 25
    track(con, added, "rostered")
    con.commit()
    print(f"Transactions: {new} new", file=sys.stderr)


def prune_tracked(con):
    """Stop tracking players off every roster and free-agent list for UNTRACK_DAYS."""
    cutoff = (today() - dt.timedelta(days=UNTRACK_DAYS)).isoformat()
    keep = current_fa_keys(con)
    keep |= {r["player_key"] for r in con.execute(
        "SELECT DISTINCT player_key FROM rosters WHERE snapshot_date >= ?", (cutoff,))}
    cutoff_ts = dt.datetime.fromisoformat(cutoff).timestamp()
    keep |= {r["player_key"] for r in con.execute(
        """SELECT DISTINCT tp.player_key FROM transaction_players tp JOIN transactions t USING (transaction_key)
           WHERE t.ts >= ?""", (cutoff_ts,))}
    stale = [r["player_key"] for r in con.execute(
        "SELECT player_key FROM tracked WHERE since < ?", (cutoff,)) if r["player_key"] not in keep]
    con.executemany("DELETE FROM tracked WHERE player_key=?", [(k,) for k in stale])
    con.commit()
    if stale:
        print(f"Stopped tracking {len(stale)} player(s) unowned and off the lists for "
              f"{UNTRACK_DAYS}+ days", file=sys.stderr)


def fetch_past_seasons(con, y):
    """Full-season totals (GP + every stat) for tracked players missing them. Once per player."""
    scoring = scoring_map(con)
    year = season_year()
    calls_before = y.calls
    for season in range(year - config.PAST_SEASONS, year):
        gk = db.get_meta(con, f"game_key_{season}")
        if not gk:
            continue
        todo = con.execute("""SELECT p.player_id, p.player_key, p.position_type FROM tracked t
                              JOIN players p USING (player_key)
                              WHERE p.player_key NOT IN (SELECT player_key FROM season_stats
                                                         WHERE season=?)""", (season,)).fetchall()
        by_id = {r["player_id"]: r for r in todo}
        ids = list(by_id)
        for i in range(0, len(ids), config.BATCH):
            chunk = ids[i:i + config.BATCH]
            ask = list(chunk)
            content = None
            while ask:
                keys = ",".join(f"{gk}.p.{pid}" for pid in ask)
                try:
                    content = y.get(f"game/{gk}/players;player_keys={keys}/stats")
                    break
                except RuntimeError as e:
                    # Yahoo rejects the whole batch when one player (a rookie) has no
                    # record that season; drop him and ask again.
                    m = re.search(rf"Player key {gk}\.p\.(\d+) does not exist", str(e))
                    if not m or m.group(1) not in ask:
                        raise
                    ask.remove(m.group(1))
            got = set()
            for raw in iter_players(content["game"][1]["players"] if content else []):
                pid = flatten(raw[0]).get("player_id")
                stats = {str(s["stat"]["stat_id"]): s["stat"]["value"]
                         for s in flatten(raw[1:])["player_stats"]["stats"]}
                r = by_id[pid]
                con.execute("INSERT OR REPLACE INTO season_stats VALUES (?, ?, ?, ?, ?, ?)",
                            (r["player_key"], season, num(stats.get("0")),
                             fantasy_points(stats, r["position_type"], scoring),
                             json.dumps(stats), today().isoformat()))
                got.add(pid)
            for pid in set(chunk) - got:   # didn't play in the NHL that season
                con.execute("INSERT OR REPLACE INTO season_stats VALUES (?, ?, 0, 0, '{}', ?)",
                            (by_id[pid]["player_key"], season, today().isoformat()))
            con.commit()
    if y.calls > calls_before:
        print(f"Past seasons: {y.calls - calls_before} Yahoo calls", file=sys.stderr)


def team_game_days(con):
    """{date: set of NHL teams with at least one cached game that day}"""
    out = defaultdict(set)
    for r in con.execute("""SELECT g.date, p.nhl_team FROM player_games g
                            JOIN players p USING (player_key)"""):
        out[r["date"]].add(r["nhl_team"])
    return out


def fetch_games(con, y, force=False):
    """Per-game stats for every tracked player, every date not yet asked."""
    start = db.get_meta(con, "start_date")
    end = min(today() - dt.timedelta(days=1), dt.date.fromisoformat(db.get_meta(con, "end_date")))
    if force:
        cutoff = (end - dt.timedelta(days=REFETCH_DAYS - 1)).isoformat()
        con.execute("DELETE FROM day_fetched WHERE date >= ?", (cutoff,))
        con.commit()
    scoring = scoring_map(con)
    players = {r["player_key"]: r for r in con.execute(
        "SELECT p.* FROM tracked JOIN players p USING (player_key)")}
    fetched = defaultdict(set)
    for r in con.execute("SELECT player_key, date FROM day_fetched"):
        fetched[r["date"]].add(r["player_key"])
    # A date counts as fully known once most tracked players were asked about it;
    # then a newly tracked player is only asked about dates his NHL team played.
    known_days = {d for d, ks in fetched.items() if len(ks) >= 0.5 * len(players)}
    team_days = team_game_days(con)

    day = dt.date.fromisoformat(start)
    dates = []
    while day <= end:
        dates.append(day.isoformat())
        day += dt.timedelta(days=1)
    calls_before = y.calls
    for i, d in enumerate(dates):
        need = sorted(k for k in players if k not in fetched[d])
        if not need:
            continue
        if d in known_days:
            skip = [k for k in need if players[k]["nhl_team"] not in team_days[d]]
            con.executemany("INSERT OR IGNORE INTO day_fetched VALUES (?, ?)", [(k, d) for k in skip])
            need = [k for k in need if k not in set(skip)]
        for b in range(0, len(need), config.BATCH):
            chunk = need[b:b + config.BATCH]
            content = y.get(f"game/nhl/players;player_keys={','.join(chunk)}/stats;type=date;date={d}")
            for raw in iter_players(content["game"][1]["players"]):
                key = flatten(raw[0])["player_key"]
                stats = {str(s["stat"]["stat_id"]): s["stat"]["value"]
                         for s in flatten(raw[1:])["player_stats"]["stats"]}
                if num(stats.get("0")) > 0:   # stat 0 = games played
                    con.execute("INSERT OR REPLACE INTO player_games VALUES (?, ?, ?, ?)",
                                (key, d, fantasy_points(stats, players[key]["position_type"], scoring),
                                 json.dumps({k: v for k, v in stats.items() if v not in ("-", "")})))
                else:
                    con.execute("DELETE FROM player_games WHERE player_key=? AND date=?", (key, d))
            con.executemany("INSERT OR IGNORE INTO day_fetched VALUES (?, ?)", [(k, d) for k in chunk])
            con.commit()
        if need:
            m1, _, _ = y.counts()
            print(f"\rGames: {d} ({i + 1}/{len(dates)} days, {y.calls - calls_before} calls, "
                  f"{m1}/min)   ", end="", file=sys.stderr, flush=True)
    if y.calls > calls_before:
        print(file=sys.stderr)


def fetch_dfo(con):
    """Daily Faceoff weekly strength of schedule for the fantasy playoff weeks."""
    for i, week in enumerate(config.PLAYOFF_WEEKS):
        resp = requests.get(DFO_URL.format(week=week), headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        resp.raise_for_status()
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, re.S)
        if not m:
            raise RuntimeError(f"No schedule data on the Daily Faceoff page for {week}")
        page = json.loads(m.group(1))["props"]["pageProps"]
        con.execute("INSERT OR REPLACE INTO dfo_weeks VALUES (?, ?, ?, ?)",
                    (week, config.PLAYOFF_FIRST_WEEK + i,
                     json.dumps({"games_per_day": page["gamesPerDay"], "teams": page["teams"]}),
                     today().isoformat()))
    con.commit()


def nhl_json(url, pause):
    """GET an NHL API page as JSON, waiting a moment first unless it's the first request."""
    if pause:
        time.sleep(0.5)
    resp = requests.get(url, headers={"User-Agent": "fantasy-analysis"}, timeout=30)
    resp.raise_for_status()
    return resp.json()


def fetch_nhl_schedule(con):
    """Every regular-season NHL game from today on (one request per week)."""
    start = today().isoformat()
    date, end, calls, rows = start, None, 0, []
    while date and (end is None or date <= end):
        page = nhl_json(NHL_SCHEDULE_URL.format(date=date), calls)
        calls += 1
        end = end or page["regularSeasonEndDate"]
        for day in page["gameWeek"]:
            for g in day["games"]:
                if g["gameType"] == 2 and start <= day["date"] <= end:
                    team = lambda side: NHL_TO_YAHOO.get(g[side]["abbrev"], g[side]["abbrev"])
                    rows.append((g["id"], day["date"], team("awayTeam"), team("homeTeam"),
                                 g.get("gameScheduleState"), start))
        date = page.get("nextStartDate")
    with con:
        con.execute("DELETE FROM nhl_games WHERE date >= ?", (start,))
        con.executemany("INSERT OR REPLACE INTO nhl_games VALUES (?, ?, ?, ?, ?, ?)", rows)
    print(f"NHL schedule: {len(rows)} games through {end} ({calls} NHL API requests)", file=sys.stderr)


def fetch_nhl_history(con, refetch=False):
    """Games played by every NHL skater in the last HISTORY_SEASONS seasons (each
    fetched once) and this season (refetched; used to match players by team)."""
    year, calls = season_year(), 0
    for season in range(year - HISTORY_SEASONS - CONTEXT_SEASONS, year + 1):
        have = con.execute("SELECT 1 FROM nhl_skater_seasons WHERE season=? LIMIT 1", (season,)).fetchone()
        if have and season < year and not refetch:
            continue
        rows, start, total = [], 0, None
        while total is None or start < total:
            page = nhl_json(NHL_SKATERS_URL.format(start=start, season=f"{season}{season + 1}"), calls)
            calls += 1
            total = page["total"]
            if not page["data"]:
                break
            rows += [(r["playerId"], season, r["skaterFullName"], r["positionCode"], r["teamAbbrevs"],
                      r["gamesPlayed"]) for r in page["data"]]
            start += len(page["data"])
        with con:
            con.execute("DELETE FROM nhl_skater_seasons WHERE season=?", (season,))
            con.executemany("INSERT OR REPLACE INTO nhl_skater_seasons VALUES (?, ?, ?, ?, ?, ?)", rows)
    print(f"NHL skater history: {calls} NHL API requests", file=sys.stderr)


def fetch_popularity(con):
    """Daily Faceoff's preseason consensus rankings and ADP (one web page)."""
    year = season_year()
    resp = requests.get(POPULARITY_URL.format(start=year, end=str(year + 1)[2:]),
                        headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    resp.raise_for_status()
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, re.S)
    if not m:
        raise RuntimeError("No page data on the Daily Faceoff rankings page")
    page = html.unescape(json.dumps(json.loads(m.group(1))).encode().decode("unicode_escape", errors="ignore"))
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        cells = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)]
        if len(cells) >= 10 and cells[0].isdigit():
            adp = float(cells[9]) if re.fullmatch(r"[\d.]+", cells[9]) else None
            rows.append((year, int(cells[0]), cells[1], cells[2], cells[3], adp))
    if len(rows) < 100:
        raise RuntimeError(f"Only {len(rows)} ranked players found on the Daily Faceoff rankings page")
    with con:
        con.execute("DELETE FROM popularity WHERE season=?", (year,))
        con.executemany("INSERT INTO popularity VALUES (?, ?, ?, ?, ?, ?)", rows)
    print(f"Popularity: {len(rows)} ranked players from Daily Faceoff", file=sys.stderr)


# ---------------------------------------------------------------- driver
def ensure_fresh(con, force=(), max_rpm=None, offline=False):
    """Bring the cache up to date. force: source names, or 'all'."""
    force = set(SOURCES) if "all" in force else set(force)
    unknown = force - set(SOURCES)
    if unknown:
        sys.exit(f"Unknown source(s) {sorted(unknown)}; choose from {SOURCES} or all")
    if offline:
        return None
    y = Yahoo(con, max_rpm=max_rpm)

    def run(source, fn, due):
        if source not in force and not due:
            return
        try:
            fn()
        except Exception as e:
            db.log_fetch(con, source, ok=False, note=str(e)[:300])
            raise
        db.log_fetch(con, source, note=f"{y.calls} Yahoo calls so far")

    setup_due = db.get_meta(con, "setup_season") != str(season_year())
    run("setup", lambda: fetch_setup(con, y), setup_due)
    run("rosters", lambda: fetch_rosters(con, y), not fresh_today(con, "rosters"))
    run("transactions", lambda: fetch_transactions(con, y), not fresh_today(con, "transactions"))
    run("standings", lambda: fetch_standings(con, y), not fresh_today(con, "standings"))
    run("fa_daily", lambda: fetch_free_agents(con, y, ["lastmonth"]), not fresh_today(con, "fa_daily"))
    run("fa_weekly", lambda: fetch_free_agents(con, y, ["season", "prev_season"]),
        not fresh_within(con, "fa_weekly", 7))
    prune_tracked(con)
    run("seasons", lambda: fetch_past_seasons(con, y), True)       # only missing players
    run("games", lambda: fetch_games(con, y, force="games" in force), True)  # only missing dates
    last = con.execute("SELECT MAX(fetched_on) AS d FROM dfo_weeks").fetchone()["d"]
    dfo_due = not last or (today() - dt.date.fromisoformat(last)).days >= 7
    run("dfo", lambda: fetch_dfo(con), dfo_due)
    # Weekly, to pick up postponed and rescheduled games.
    run("schedule", lambda: fetch_nhl_schedule(con), not fresh_within(con, "schedule", 7))
    run("nhl_history", lambda: fetch_nhl_history(con, refetch="nhl_history" in force),
        not fresh_within(con, "nhl_history", 7))
    have = con.execute("SELECT 1 FROM popularity WHERE season=? LIMIT 1", (season_year(),)).fetchone()
    run("popularity", lambda: fetch_popularity(con), not have)
    if y.calls:
        m1, m10, m60 = y.counts()
        print(f"Cache updated: {y.calls} Yahoo calls ({m1} in the last minute, {m60} in the last hour)",
              file=sys.stderr)
    return y
