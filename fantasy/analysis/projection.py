"""Projected fantasy points per game (FP/G) and value over replacement (VOR).

Each player's rate is mostly this season (the last 30 days weighted a bit
higher), with a little weight on the two previous seasons and a few games of
the position average for small samples.
Goalies are scaled by their share of their team's starts, skaters by how many
games they've played in past seasons (durability). Current injuries don't
lower projections.
"""
import functools
import itertools

from .. import config
from ..players import durability, goalie_absences, team_schedule, window_start

SLOTS = config.SLOTS
# "early" is this season before the last 30 days, so no game counts twice.
# Weights per game played. Past seasons count a little (about 25% at midseason,
# less as this season goes on); this season's games carry the projection.
WEIGHTS = {"last30": 1.25, "early": 1.0, "prev1": 0.07, "prev2": 0.03}
# Games of position average, for small samples. Goalies' results swing more
# from game to game, so they're pulled toward average harder.
PRIOR_GAMES = {"F": 4, "D": 4, "G": 10}
# Injury statuses (DTD, O, IR, IR-LT) are shown in reports but don't lower
# projections; only NA (not with an NHL team) does. Durability covers the
# games a player is expected to miss.
AVAILABILITY = {"NA": 0.0}


def add_early(players):
    for p in players:
        p["early"] = {"fpts": p["season"]["fpts"] - p["last30"]["fpts"],
                      "gp": p["season"]["gp"] - p["last30"]["gp"]}


def blended_rate(p, avg, skip=()):
    num = den = 0.0
    for key, w in WEIGHTS.items():
        win = p.get(key)
        if key in skip or not win or not win["gp"]:
            continue
        num += w * win["fpts"]
        den += w * win["gp"]
    prior = PRIOR_GAMES[p["position"]]
    return (num + prior * avg) / (den + prior)


@functools.lru_cache(maxsize=None)
def expected_top(entries, n):
    """Expected sum of the n best values on one night. entries: ((value, chance
    of playing), ...). A goalie plays only if he starts; the manager sets the
    lineup once starters are known, so every start outcome is weighed."""
    sure = [v for v, c in entries if c >= 1]
    maybe = [(v, c) for v, c in entries if 0 < c < 1]
    top = sorted(sure, reverse=True)[:n]
    if not maybe or len(top) == n and top[-1] >= max(v for v, _ in maybe):
        return sum(top)
    total = 0.0
    for outcome in itertools.product((0, 1), repeat=len(maybe)):
        chance, vals = 1.0, list(sure)
        for played, (v, c) in zip(outcome, maybe):
            chance *= c if played else 1 - c
            if played:
                vals.append(v)
        total += chance * sum(sorted(vals, reverse=True)[:n])
    return total


def season_points(players, value, days, chance=None):
    """Projected points over days (a list of sets of NHL teams playing),
    starting the best available players at each position every day, so bench
    players count on nights a starter's team is off. value: points per game
    played; chance: probability of playing when the team does (goalie starts)."""
    total = 0.0
    for pos, n in SLOTS.items():
        group = [(p["nhl_team"], (value[p["player_key"]], (chance or {}).get(p["player_key"], 1.0)))
                 for p in players if p["position"] == pos]
        for day in days:
            entries = tuple(sorted(e for t, e in group if t in day))
            if entries:
                total += expected_top(entries, n)
    return total


def load_model(con, rostered, others=(), overrides=None):
    """A Model of the cached players, with durability and goalie absences."""
    schedule = team_schedule(con)
    return Model(rostered, schedule, others, overrides, durability(con), goalie_absences(con, schedule))


class Model:
    """Projections for a population of players.

    rostered: every rostered player (sets position averages and replacement
    levels). others: extra players (e.g. free agents) to project too.
    """

    def __init__(self, rostered, team_schedule, others=(), overrides=None, durability=None,
                 absences=None):
        """durability: P.durability(con), the expected share of games each
        skater plays. absences: P.goalie_absences(con, ...), team games left
        out of a goalie's start share."""
        self.rostered = list(rostered)
        everyone = {p["player_key"]: p for p in list(self.rostered) + list(others)}
        self.players = list(everyone.values())
        add_early(self.players)
        self.team_dates, self.start = team_schedule, window_start()
        self.absences = absences or {}

        self.pos_avg = {}
        for pos in SLOTS:
            group = [p for p in self.rostered if p["position"] == pos]
            self.pos_avg[pos] = (sum(p["season"]["fpts"] for p in group)
                                 / max(1, sum(p["season"]["gp"] for p in group)))
        self.rate = {p["player_key"]: blended_rate(p, self.pos_avg[p["position"]]) for p in self.players}
        self.share = {p["player_key"]: self.start_share(p) if p["position"] == "G" else 1.0
                      for p in self.players}
        dur, league = durability or ({}, 1.0)
        self.durability = {k: (1.0 if p["position"] == "G" else dur.get(k, {}).get("share", league))
                           for k, p in everyone.items()}
        self.avail = {k: AVAILABILITY.get(p.get("status"), 1.0) * self.share[k] * self.durability[k]
                      for k, p in everyone.items()}
        overrides = dict(overrides or {})
        for p in self.players:
            if p["name"] in overrides:
                self.avail[p["player_key"]] = float(overrides.pop(p["name"]))
        self.unknown_overrides = list(overrides)
        self.proj = {k: self.rate[k] * self.avail[k] for k in self.rate}

        # Replacement level: the projection of the first non-starter league-wide
        # (teams x starting slots), i.e. roughly the best waiver pickup.
        self.repl, self.vor = self.above_replacement(self.proj)

        # "Surface" value: how a trade looks to another manager. Projected points
        # per game (goalies: per start x share of starts), without durability,
        # injuries or schedule, above the same replacement level.
        self.surface_rate = {k: self.rate[k] * self.share[k] for k in self.rate}
        self.surface_repl, self.surface_vor = self.above_replacement(self.surface_rate)

    def above_replacement(self, value):
        """({position: replacement value}, {player_key: value above it, at least 0})."""
        n_teams = len({p["fantasy_team_key"] for p in self.rostered})
        repl = {}
        for pos, n in SLOTS.items():
            vals = sorted((value[p["player_key"]] for p in self.rostered if p["position"] == pos), reverse=True)
            repl[pos] = vals[min(len(vals) - 1, n * n_teams)] if vals else 0.0
        return repl, {p["player_key"]: max(0.0, value[p["player_key"]] - repl[p["position"]])
                      for p in self.players}

    def start_share(self, p):
        skip = self.absences.get(p["player_key"], set())
        dates = [d for d in self.team_dates.get(p["nhl_team"], []) if d not in skip]
        tg, tg30 = len(dates), sum(1 for d in dates if d >= self.start)
        num = WEIGHTS["last30"] * p["last30"]["gp"] + WEIGHTS["early"] * p["early"]["gp"]
        den = WEIGHTS["last30"] * tg30 + WEIGHTS["early"] * (tg - tg30)
        return min(1.0, num / den) if den else 0.0
