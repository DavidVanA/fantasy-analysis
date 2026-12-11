"""Projected fantasy points per game (FP/G) and value over replacement (VOR).

Each player's rate blends this season, the last 30 days and the two previous
seasons, each window weighted by how predictive it is and by how many games
it covers, and shrunk toward the position average for small samples.
Goalies are scaled by their share of their team's starts.
"""
from .. import config
from ..players import window_start

SLOTS = config.SLOTS
# "early" is this season before the last 30 days, so no game counts twice.
WEIGHTS = {"last30": 1.25, "early": 1.0, "prev1": 0.5, "prev2": 0.25}
PRIOR_GAMES = {"F": 20, "D": 20, "G": 15}
# Rest-of-season availability by Yahoo injury status (rough).
AVAILABILITY = {None: 1.0, "DTD": 0.9, "O": 0.6, "IR": 0.5, "IR-LT": 0.25, "NA": 0.0}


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


def best_lineup(players, value):
    """Sum of the best per-game values that fill the starting slots."""
    total = 0.0
    for pos, n in SLOTS.items():
        vals = sorted((value[p["player_key"]] for p in players if p["position"] == pos), reverse=True)
        total += sum(vals[:n])
    return total


class Model:
    """Projections for a population of players.

    rostered: every rostered player (sets position averages and replacement
    levels). others: extra players (e.g. free agents) to project too.
    """

    def __init__(self, rostered, team_schedule, others=(), overrides=None):
        self.rostered = list(rostered)
        everyone = {p["player_key"]: p for p in list(self.rostered) + list(others)}
        self.players = list(everyone.values())
        add_early(self.players)
        start = window_start()
        self.team_games = {t: (len(d), sum(1 for x in d if x >= start)) for t, d in team_schedule.items()}

        self.pos_avg = {}
        for pos in SLOTS:
            group = [p for p in self.rostered if p["position"] == pos]
            self.pos_avg[pos] = (sum(p["season"]["fpts"] for p in group)
                                 / max(1, sum(p["season"]["gp"] for p in group)))
        self.rate = {p["player_key"]: blended_rate(p, self.pos_avg[p["position"]]) for p in self.players}
        self.share = {p["player_key"]: self.start_share(p) if p["position"] == "G" else 1.0
                      for p in self.players}
        self.avail = {k: AVAILABILITY.get(p.get("status"), 0.8) * self.share[k]
                      for k, p in everyone.items()}
        overrides = dict(overrides or {})
        for p in self.players:
            if p["name"] in overrides:
                self.avail[p["player_key"]] = float(overrides.pop(p["name"]))
        self.unknown_overrides = list(overrides)
        self.proj = {k: self.rate[k] * self.avail[k] for k in self.rate}

        # Replacement level: the projection of the first non-starter league-wide
        # (teams x starting slots), i.e. roughly the best waiver pickup.
        n_teams = len({p["fantasy_team_key"] for p in self.rostered})
        self.repl = {}
        for pos, n in SLOTS.items():
            vals = sorted((self.proj[p["player_key"]] for p in self.rostered if p["position"] == pos),
                          reverse=True)
            self.repl[pos] = vals[min(len(vals) - 1, n * n_teams)] if vals else 0.0
        self.vor = {p["player_key"]: max(0.0, self.proj[p["player_key"]] - self.repl[p["position"]])
                    for p in self.players}

    def start_share(self, p):
        tg, tg30 = self.team_games.get(p["nhl_team"], (0, 0))
        num = WEIGHTS["last30"] * p["last30"]["gp"] + WEIGHTS["early"] * p["early"]["gp"]
        den = WEIGHTS["last30"] * tg30 + WEIGHTS["early"] * (tg - tg30)
        return min(1.0, num / den) if den else 0.0
