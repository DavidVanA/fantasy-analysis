"""Yahoo Fantasy API client.

Every request is logged in the api_requests table. When Yahoo throttles us
(HTTP 429 / 999, or a "Request denied" body) the request counts for the last
1, 10 and 60 minutes are saved in rate_limit_events and printed, so the
limit can be read off later with `python main.py api-stats`.
"""
import logging
import re
import sys
import time

from yahoo_oauth import OAuth2

from . import config

logging.getLogger("yahoo_oauth").setLevel(logging.ERROR)
logging.getLogger("mod_yahoo_oauth").setLevel(logging.ERROR)

API_BASE = "https://fantasysports.yahooapis.com/fantasy/v2"
BACKOFF = [60, 120, 240, 480]   # seconds to wait after each rate-limit response


class RateLimited(RuntimeError):
    pass


def flatten(items):
    """Merge Yahoo's list of single-key dicts (plus empty lists) into one dict."""
    out = {}
    for item in items:
        if isinstance(item, dict):
            out.update(item)
    return out


def iter_players(players_node):
    """Yield the raw 'player' lists from a Yahoo 'players' collection."""
    if not isinstance(players_node, dict):
        return  # empty collection comes back as []
    for key, value in players_node.items():
        if key != "count":
            yield value["player"]


def endpoint_name(path):
    """Path with keys, dates and numbers replaced, for grouping requests."""
    path = re.sub(r"player_keys=[^/;]+", "player_keys=*", path)
    path = re.sub(r"\d+\.l\.\d+(\.t\.\d+)?", "{key}", path)
    path = re.sub(r"\d{4}-\d{2}-\d{2}", "{date}", path)
    return re.sub(r"=\d+", "=n", path)


class Yahoo:
    def __init__(self, con, max_rpm=None, quiet=False):
        self.con = con
        self.max_rpm = max_rpm
        self.quiet = quiet
        self.calls = 0
        self.started = time.time()
        self._oauth = None

    @property
    def oauth(self):
        if self._oauth is None:
            if not config.OAUTH_FILE.exists():
                sys.exit(f"Missing {config.OAUTH_FILE}: run: python main.py setup-oauth")
            self._oauth = OAuth2(None, None, from_file=str(config.OAUTH_FILE))
        if not self._oauth.token_is_valid():  # local check, refreshes the 1-hour token
            self._oauth.refresh_access_token()
        return self._oauth

    def counts(self):
        now = time.time()
        q = "SELECT COUNT(*) FROM api_requests WHERE ts >= ?"
        return tuple(self.con.execute(q, (now - s,)).fetchone()[0] for s in (60, 600, 3600))

    def _pace(self):
        if not self.max_rpm:
            return
        while True:
            rows = self.con.execute("SELECT ts FROM api_requests WHERE ts >= ? ORDER BY ts",
                                    (time.time() - 60,)).fetchall()
            if len(rows) < self.max_rpm:
                return
            time.sleep(max(0.5, rows[0]["ts"] + 60 - time.time()))

    def get(self, path):
        """GET a Fantasy API path; return the 'fantasy_content' node."""
        for attempt in range(len(BACKOFF) + 1):
            self._pace()
            t0 = time.time()
            resp = self.oauth.session.get(f"{API_BASE}/{path}", params={"format": "json"})
            ms = int(1000 * (time.time() - t0))
            self.calls += 1
            self.con.execute("INSERT INTO api_requests VALUES (?, ?, ?, ?)",
                             (t0, endpoint_name(path), resp.status_code, ms))
            self.con.commit()
            body = resp.text[:500]
            limited = resp.status_code in (429, 999) or (
                resp.status_code >= 400 and re.search(r"request denied|rate limit|too many", body, re.I))
            if limited:
                m1, m10, m60 = self.counts()
                self.con.execute("INSERT INTO rate_limit_events VALUES (?, ?, ?, ?, ?, ?, ?)",
                                 (t0, resp.status_code, body, m1, m10, m60, self.calls))
                self.con.commit()
                print(f"\nRATE LIMITED by Yahoo (HTTP {resp.status_code}) after {m1} requests in the "
                      f"last minute, {m10} in 10 min, {m60} in 60 min ({self.calls} this run).",
                      file=sys.stderr)
                if attempt == len(BACKOFF):
                    raise RateLimited(f"still rate limited after {len(BACKOFF)} retries")
                print(f"Waiting {BACKOFF[attempt]}s before retrying...", file=sys.stderr)
                time.sleep(BACKOFF[attempt])
                continue
            if resp.status_code == 401 and attempt == 0:
                self._oauth.refresh_access_token()
                continue
            if not resp.ok:
                raise RuntimeError(f"Yahoo HTTP {resp.status_code} for {path}: {body}")
            if not self.quiet and self.calls % 25 == 0:
                m1, _, m60 = self.counts()
                print(f"  [{self.calls} Yahoo calls this run; {m1}/min, {m60}/hour]", file=sys.stderr)
            return resp.json()["fantasy_content"]
