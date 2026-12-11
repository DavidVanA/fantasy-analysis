"""Read player data from the cache. No API calls."""
import datetime as dt
import json
import unicodedata
from collections import defaultdict

from . import config
from .cache import current_fa_keys, season_year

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
    """[{date, fpts, stats: {abbr: value}}] using the league's scoring stats."""
    p = con.execute("SELECT position_type FROM players WHERE player_key=?", (player_key,)).fetchone()
    cats = [(r["stat_id"], r["abbr"]) for r in con.execute(
        "SELECT stat_id, abbr FROM scoring WHERE position_type=? ORDER BY rowid", (p["position_type"],))]
    log = []
    for r in con.execute("SELECT date, fpts, stats FROM player_games WHERE player_key=? ORDER BY date",
                         (player_key,)):
        st = json.loads(r["stats"])
        log.append({"date": r["date"], "fpts": r["fpts"],
                    "stats": {a: _num(st.get(sid)) for sid, a in cats}})
    return log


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

