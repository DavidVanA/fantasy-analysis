"""Read player data from the cache. No API calls."""
import datetime as dt
import json
import unicodedata
from collections import defaultdict

from . import config
from .cache import HISTORY_SEASONS, NHL_TO_YAHOO, YAHOO_TO_NHL, current_fa_keys, season_year

LAST_DAYS = 30   # "last 30" window = the 30 days ending yesterday (Yahoo's lastmonth)


def norm(name):
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return "".join(ch for ch in s if ch.isalnum())


def last_snapshot(con, table):
    return con.execute(f"SELECT MAX(snapshot_date) AS d FROM {table}").fetchone()["d"]


def through_date():
    return (dt.date.today() - dt.timedelta(days=1)).isoformat()


def window_start():
    return (dt.date.today() - dt.timedelta(days=LAST_DAYS)).isoformat()


def stat_abbrs(con):
    return {r["stat_id"]: r["abbr"] for r in con.execute("SELECT stat_id, abbr FROM stat_categories")}


def windows(con, keys=None):
    """{player_key: {"season", "last30", "prev1", "prev2": {"fpts", "gp"}}}"""
    start = window_start()
    out = defaultdict(dict)
    for r in con.execute("""SELECT player_key, COUNT(*) gp, SUM(fpts) fp,
                                   SUM(date >= ?) gp30, SUM(CASE WHEN date >= ? THEN fpts END) fp30
                            FROM player_games GROUP BY player_key""", (start, start)):
        out[r["player_key"]]["season"] = {"fpts": round(r["fp"] or 0, 2), "gp": r["gp"]}
        out[r["player_key"]]["last30"] = {"fpts": round(r["fp30"] or 0, 2), "gp": r["gp30"] or 0}
    year = season_year()
    for r in con.execute("SELECT player_key, season, gp, fpts FROM season_stats"):
        lag = year - r["season"]
        if 1 <= lag <= 2:
            out[r["player_key"]][f"prev{lag}"] = {"fpts": r["fpts"], "gp": r["gp"]}
    zero = {"fpts": 0.0, "gp": 0}
    result = {}
    for k in (keys if keys is not None else out):
        w = out.get(k, {})
        result[k] = {"season": w.get("season", zero), "last30": w.get("last30", zero),
                     "prev1": w.get("prev1"), "prev2": w.get("prev2")}
    return result


def _player_rows(con, keys):
    rows = {}
    for r in con.execute(f"SELECT * FROM players WHERE player_key IN ({','.join('?' * len(keys))})",
                         list(keys)):
        rows[r["player_key"]] = dict(r)
    return rows


def rostered(con):
    """Every rostered player (latest snapshot) with fantasy team and stat windows."""
    snap = last_snapshot(con, "rosters")
    rows = con.execute("""SELECT r.player_key, r.team_key, r.selected_position, t.name AS team_name
                          FROM rosters r LEFT JOIN teams t USING (team_key)
                          WHERE r.snapshot_date=?""", (snap,)).fetchall()
    info = _player_rows(con, [r["player_key"] for r in rows])
    win = windows(con, [r["player_key"] for r in rows])
    out = []
    for r in rows:
        p = info[r["player_key"]]
        out.append({**p, **win[r["player_key"]], "fantasy_team_key": r["team_key"],
                    "fantasy_team": r["team_name"], "selected_position": r["selected_position"]})
    return out


def free_agents(con):
    """Players on the current free-agent lists who aren't rostered now."""
    roster_keys = {p["player_key"] for p in con.execute(
        "SELECT player_key FROM rosters WHERE snapshot_date=?", (last_snapshot(con, "rosters"),))}
    keys = sorted(current_fa_keys(con) - roster_keys)
    info = _player_rows(con, keys)
    win = windows(con, keys)
    return [{**info[k], **win[k], "fantasy_team_key": None, "fantasy_team": None} for k in keys]


def team_schedule(con):
    """{NHL team: sorted dates it played}, from any cached player's games
    (with ~300 tracked players every team is covered)."""
    out = defaultdict(set)
    for r in con.execute("""SELECT g.date, p.nhl_team FROM player_games g
                            JOIN players p USING (player_key)"""):
        out[r["nhl_team"]].add(r["date"])
    return {t: sorted(d) for t, d in out.items()}


def future_days(con, start, end):
    """[(date, {teams playing})] for every date in [start, end], from the
    cached NHL schedule. Days without games are included (as empty sets)."""
    teams = defaultdict(set)
    for r in con.execute("SELECT date, away, home FROM nhl_games WHERE date BETWEEN ? AND ? "
                         "AND COALESCE(state, 'OK') = 'OK'", (start, end)):
        teams[r["date"]].update((r["away"], r["home"]))
    d, last, out = dt.date.fromisoformat(start), dt.date.fromisoformat(end), []
    while d <= last:
        out.append((d.isoformat(), teams.get(d.isoformat(), set())))
        d += dt.timedelta(days=1)
    return out


def match_one(by_name, by_last, name, pos, team, same_team=None):
    """The one entry indexed under this full name and position (narrowed by
    same_team when there are several), else under last name, position and team.
    None if there isn't exactly one."""
    hits = by_name.get((norm(name), pos), [])
    if len(hits) > 1 and same_team:
        hits = [h for h in hits if same_team(h)]
    if not hits:
        hits = by_last.get((norm(name.split()[-1]), pos, team), [])
    return hits[0] if len(hits) == 1 else None


def regular_season_days(con, start):
    """future_days from start through the day before the fantasy playoffs."""
    end = dt.date.fromisoformat(config.PLAYOFF_WEEKS[0]) - dt.timedelta(days=1)
    days = future_days(con, start, end.isoformat())
    if not any(teams for _, teams in days):
        raise SystemExit("No NHL schedule cached; run: python main.py --refresh schedule update")
    return days


SEASON_GAMES = 82        # every season in the durability window had 82 games
ESTABLISHED_GP = 60      # history starts at a skater's first season with this many games
DURABILITY_PRIOR_GAMES = 164   # shrink toward the league rate as if two seasons were seen


def durability(con):
    """Expected share of games a skater plays, from NHL games played in past
    seasons (counted from his first full-time season), shrunk toward the
    league-wide rate. Returns ({player_key: {"share", "seasons"}}, league_rate).
    Goalies aren't included: their games played measure starts, not health."""
    year = season_year()
    first_window = year - HISTORY_SEASONS
    rows = con.execute("SELECT * FROM nhl_skater_seasons").fetchall()
    if not rows:
        return {}, 1.0
    hist, context, info, most = defaultdict(dict), defaultdict(dict), {}, defaultdict(int)
    for r in rows:
        most[r["season"]] = max(most[r["season"]], r["gp"])
        if first_window <= r["season"] < year:
            hist[r["nhl_id"]][r["season"]] = r["gp"]
        elif r["season"] < first_window:
            context[r["nhl_id"]][r["season"]] = r["gp"]
        if r["season"] == year or r["nhl_id"] not in info:
            team = r["teams"].split(",")[-1]
            info[r["nhl_id"]] = (r["name"], "D" if r["position"] == "D" else "F", NHL_TO_YAHOO.get(team, team))

    def established(nhl_id):
        """Seasons in the window from his first full-time one; all of them if he
        was already full-time before it (2019-20 and 2020-21 were short)."""
        seasons = hist.get(nhl_id, {})
        if any(gp >= ESTABLISHED_GP / SEASON_GAMES * most[s] for s, gp in context[nhl_id].items()):
            return dict(seasons)
        first = next((s for s in sorted(seasons) if seasons[s] >= ESTABLISHED_GP), None)
        return {s: gp for s, gp in seasons.items() if first is not None and s >= first}

    by_name, by_last = defaultdict(list), defaultdict(list)
    for i, (name, pos, team) in info.items():
        by_name[norm(name), pos].append(i)
        by_last[norm(name.split()[-1]), pos, team].append(i)
    out = {}
    for p in con.execute("SELECT player_key, name, position, nhl_team FROM players "
                         "WHERE position IN ('F', 'D')"):
        nhl_id = match_one(by_name, by_last, p["name"], p["position"], p["nhl_team"],
                           same_team=lambda i: info[i][2] == p["nhl_team"])
        if nhl_id is None:
            continue
        out[p["player_key"]] = {"seasons": established(nhl_id), "nhl_id": nhl_id,
                                "all_seasons": dict(sorted(hist.get(nhl_id, {}).items()))}
    # The baseline is the rate of the cached (fantasy-relevant) skaters, not the
    # whole league, whose depth players are often scratched or sent down.
    played = [gp for v in out.values() for gp in v["seasons"].values()]
    league = sum(played) / (SEASON_GAMES * len(played)) if played else 1.0
    for v in out.values():
        n = len(v["seasons"])
        v["share"] = min(1.0, (sum(v["seasons"].values()) + DURABILITY_PRIOR_GAMES * league)
                         / (SEASON_GAMES * n + DURABILITY_PRIOR_GAMES))
    return out, league


GOALIE_ABSENCE_GAMES = 8   # this many team games in a row without a start = likely injured
ESTABLISHED_STARTER_GP = 40   # ...but only for goalies with this many games last season


def goalie_absences(con, team_schedule):
    """{goalie player_key: team game dates in long runs without a start}. Those
    games are left out of his start share: he was most likely injured. Only for
    established starters; a backup who sat for weeks just wasn't playing."""
    out = {}
    for r in con.execute("SELECT p.player_key, p.nhl_team FROM players p JOIN season_stats s "
                         "ON s.player_key = p.player_key AND s.season = ? AND s.gp >= ? WHERE p.position = 'G'",
                         (season_year() - 1, ESTABLISHED_STARTER_GP)):
        played = set(game_dates(con, r["player_key"]))
        if not played:
            continue
        run, skip = [], set()
        for d in team_schedule.get(r["nhl_team"], []) + [None]:
            if d is not None and d not in played:
                run.append(d)
                continue
            if len(run) >= GOALIE_ABSENCE_GAMES:
                skip.update(run)
            run = []
        if skip:
            out[r["player_key"]] = skip
    return out


POPULAR_HALF_LIFE = 50   # draft picks over which popularity halves (about 4 rounds)


def popularity(con):
    """{player_key: (popularity 0-1, ADP)} for players in the preseason consensus
    rankings: 1.0 for the first pick, halving every POPULAR_HALF_LIFE picks, so
    name value is concentrated in the stars."""
    rows = con.execute("SELECT * FROM popularity WHERE season=?", (season_year(),)).fetchall()
    by_name, by_last = defaultdict(list), defaultdict(list)
    for r in rows:
        group = "G" if r["positions"] == "G" else "D" if r["positions"] == "D" else "F"
        by_name[norm(r["name"]), group].append(r)
        by_last[norm(r["name"].split()[-1]), group, r["team"]].append(r)
    out = {}
    for p in con.execute("SELECT player_key, name, position, nhl_team FROM players"):
        hit = match_one(by_name, by_last, p["name"], p["position"],
                        YAHOO_TO_NHL.get(p["nhl_team"], p["nhl_team"]))
        if hit is None:
            continue
        pick = hit["adp"] or hit["rank"]
        out[p["player_key"]] = (0.5 ** ((pick - 1) / POPULAR_HALF_LIFE), pick)
    return out


def game_dates(con, player_key):
    return [r["date"] for r in con.execute(
        "SELECT date FROM player_games WHERE player_key=? ORDER BY date", (player_key,))]


def stat_totals(con, player_key):
    """Summed raw stats this season and per past season: {label: {abbr: value}}."""
    abbr = stat_abbrs(con)
    totals = defaultdict(float)
    for r in con.execute("SELECT stats FROM player_games WHERE player_key=?", (player_key,)):
        for sid, v in json.loads(r["stats"]).items():
            try:
                totals[abbr.get(sid, sid)] += float(v)
            except ValueError:
                pass
    out = {"season": dict(totals)}
    for r in con.execute("SELECT season, stats FROM season_stats WHERE player_key=?", (player_key,)):
        st = {}
        for sid, v in json.loads(r["stats"]).items():
            try:
                st[abbr.get(sid, sid)] = float(v)
            except ValueError:
                pass
        out[r["season"]] = st
    return out


def find(con, name):
    """Players matching a name (accent/case-insensitive; exact match wins)."""
    n = norm(name)
    rows = [dict(r) for r in con.execute("SELECT * FROM players")]
    exact = [r for r in rows if norm(r["name"]) == n]
    return exact or [r for r in rows if n in norm(r["name"])]


def game_log(con, player_key):
    """[{date, fpts, toi (seconds), stats: {abbr: value}}] using the league's
    scoring stats."""
    p = con.execute("SELECT position_type FROM players WHERE player_key=?", (player_key,)).fetchone()
    cats = [(r["stat_id"], r["abbr"]) for r in con.execute(
        "SELECT stat_id, abbr FROM scoring WHERE position_type=? ORDER BY rowid", (p["position_type"],))]
    log = []
    for r in con.execute("SELECT date, fpts, stats FROM player_games WHERE player_key=? ORDER BY date",
                         (player_key,)):
        st = json.loads(r["stats"])
        toi = st.get("28" if p["position_type"] == "G" else "33")
        log.append({"date": r["date"], "fpts": r["fpts"], "toi": int(float(toi)) if toi not in (None, "", "-") else None,
                    "stats": {a: _num(st.get(sid)) for sid, a in cats}})
    return log


def missed_games(con, player_key, nhl_team):
    """Dates his current NHL team played without him. If he played games his
    current team didn't (he was traded), only games after the last of those count."""
    team = team_schedule(con).get(nhl_team, [])
    played = set(game_dates(con, player_key))
    since = max(played - set(team), default="")
    return [d for d in team if d > since and d not in played]


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0
    return int(f) if f.is_integer() else f


def roster_changes(con):
    """Adds/drops/moves between the two latest roster snapshots."""
    snaps = [r["snapshot_date"] for r in con.execute(
        "SELECT DISTINCT snapshot_date FROM rosters ORDER BY snapshot_date DESC LIMIT 2")]
    if len(snaps) < 2:
        return snaps, []
    new, old = snaps

    def load(snap):
        return {r["player_key"]: r["team_key"] for r in con.execute(
            "SELECT player_key, team_key FROM rosters WHERE snapshot_date=?", (snap,))}

    a, b = load(old), load(new)
    names = {r["player_key"]: r["name"] for r in con.execute("SELECT player_key, name FROM players")}
    teams = {r["team_key"]: r["name"] for r in con.execute("SELECT team_key, name FROM teams")}
    changes = []
    for k in sorted(set(a) | set(b), key=lambda k: names.get(k, k)):
        if a.get(k) == b.get(k):
            continue
        changes.append({"player": names.get(k, k), "from": teams.get(a.get(k), "free agent"),
                        "to": teams.get(b.get(k), "free agent")})
    return (old, new), changes


def transactions(con, days):
    """Adds, drops and trades in the last `days` days, newest first."""
    since = (dt.datetime.now() - dt.timedelta(days=days)).timestamp()
    teams = {r["team_key"]: r["name"] for r in con.execute("SELECT team_key, name FROM teams")}
    out = []
    for t in con.execute("SELECT * FROM transactions WHERE ts >= ? AND status='successful' ORDER BY ts DESC",
                         (since,)):
        moves = []
        for m in con.execute("""SELECT tp.*, p.name, p.position, p.nhl_team FROM transaction_players tp
                                JOIN players p USING (player_key) WHERE transaction_key=?""",
                             (t["transaction_key"],)):
            src = teams.get(m["source_team_key"], m["source_type"])
            dst = teams.get(m["destination_team_key"], m["destination_type"])
            moves.append({"action": m["action"], "player": m["name"], "pos": m["position"],
                          "nhl_team": m["nhl_team"], "from": src, "to": dst})
        out.append({"when": dt.datetime.fromtimestamp(t["ts"]).strftime("%Y-%m-%d %H:%M"),
                    "type": t["type"], "moves": moves})
    return out


def standings(con):
    snap = last_snapshot(con, "standings")
    return [dict(r) for r in con.execute(
        """SELECT s.*, t.name FROM standings s JOIN teams t USING (team_key)
           WHERE snapshot_date=? ORDER BY rank""", (snap,))]

