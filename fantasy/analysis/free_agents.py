"""Free agents worth a look: hot streaks, bounce-back candidates and players
back from a long absence.

Each available player gets the same projection as rostered players, so they
can be compared with replacement level and your worst starter. Flags:

  hot        last 30 days FP/GP well above their own baseline (earlier this
             season + past seasons) and good enough to matter
  bounce     scored well per game last season but well below it now; a
             shooting % (skaters) or save % (goalies) far under their past two
             seasons suggests bad luck that should even out
  returning  missed a run of his NHL team's games, came back recently, and is
             not on IR/out now (injury, or a call-up from the minors)
"""
import datetime as dt
import json

from .. import config, players as P
from .projection import SLOTS, blended_rate, load_model

OUT_STATUSES = {"IR", "IR-LT", "O", "NA", "SUSP"}
HOT_MIN_GP = 5           # games in the last 30 days
HOT_RATIO = 1.25         # last-30 FP/GP vs own baseline
BOUNCE_MIN_PREV_GP = 30  # games last season
BOUNCE_MIN_GP = 5        # games this season
BOUNCE_RATIO = 0.80      # this season FP/GP at most this share of last season's
RETURN_MIN_MISSED = 5    # consecutive team games missed
RETURN_WITHIN_DAYS = 21  # came back this recently
MIN_VALUE = 0.85         # projection (or flag-specific rate) vs replacement level


def rate(win):
    return win["fpts"] / win["gp"] if win and win["gp"] else None


def missed_stretches(played, team_dates, through):
    """[(first missed date, games missed, return date or None)] for runs of
    team games a player sat out, before his first game and between games."""
    out, prev = [], None
    for d in sorted(played) + [None]:
        gap = [t for t in team_dates if (prev is None or t > prev) and (d is None or t < d) and t <= through]
        if gap:
            out.append((gap[0], len(gap), d))
        prev = d
    return out


def ratio(totals, num, den):
    n, d = totals.get(num, 0), totals.get(den, 0)
    return (n / d, d) if d else (None, 0)


def find_free_agents(con):
    rostered = P.rostered(con)
    fas = [p for p in P.free_agents(con) if p["position"] in SLOTS]
    schedule = P.team_schedule(con)
    m = load_model(con, rostered, others=fas)
    repl, proj = m.repl, m.proj
    through = P.through_date()
    cutoff = (dt.date.today() - dt.timedelta(days=RETURN_WITHIN_DAYS)).isoformat()

    mine = [p for p in rostered if p["fantasy_team_key"] == config.MY_TEAM_KEY]
    my_bar = {}
    for pos, n in SLOTS.items():
        group = sorted((p for p in mine if p["position"] == pos), key=lambda p: proj[p["player_key"]])
        starters = sorted((proj[p["player_key"]] for p in group), reverse=True)
        my_bar[pos] = {"worst_starter": round(starters[n - 1], 2) if len(starters) >= n else 0.0,
                       "drop_candidate": group[0]["name"] if group else None,
                       "drop_candidate_proj": round(proj[group[0]["player_key"]], 2) if group else 0.0}

    results = []
    for p in fas:
        k, pos = p["player_key"], p["position"]
        bar, share = repl[pos], m.share[k]
        flags, notes = [], []
        r_season, r_30, r_prev = rate(p["season"]), rate(p["last30"]), rate(p["prev1"])
        injured = p.get("status") in OUT_STATUSES
        dates = P.game_dates(con, k)

        if r_30 is not None and p["last30"]["gp"] >= HOT_MIN_GP:
            base = blended_rate(p, m.pos_avg[pos], skip=("last30",))
            if r_30 >= HOT_RATIO * base and r_30 * share >= MIN_VALUE * bar and not injured:
                flags.append("hot")
                note = f"last 30: {r_30:.2f} FP/GP over {p['last30']['gp']} GP vs baseline {base:.2f}"
                if pos != "G":
                    last10 = P.game_log(con, k)[-10:]
                    pts = sum(g["stats"].get("G", 0) + g["stats"].get("A", 0) for g in last10)
                    note += f"; {pts} pts in last {len(last10)} GP"
                notes.append(note)

        if (r_prev is not None and r_season is not None and p["prev1"]["gp"] >= BOUNCE_MIN_PREV_GP
                and p["season"]["gp"] >= BOUNCE_MIN_GP and r_season <= BOUNCE_RATIO * r_prev
                and r_prev * share >= MIN_VALUE * bar):
            flags.append("bounce")
            note = f"{r_season:.2f} FP/GP this season vs {r_prev:.2f} last season"
            tot = P.stat_totals(con, k)
            now = tot.get("season", {})
            past = {}
            for season, st in tot.items():
                if season != "season":
                    for a, v in st.items():
                        past[a] = past.get(a, 0) + v
            if pos == "G":
                sv, sa = ratio(now, "SV", "SA")
                sv_past, _ = ratio(past, "SV", "SA")
                if sv is not None and sv_past is not None:
                    note += f"; SV% {sv:.3f} vs {sv_past:.3f} past 2 seasons"
            else:
                sh, shots = ratio(now, "G", "SOG")
                sh_past, _ = ratio(past, "G", "SOG")
                if sh is not None and sh_past is not None:
                    note += f"; SH% {100 * sh:.1f} vs {100 * sh_past:.1f} past 2 seasons"
                prev = tot.get(max((s for s in tot if s != "season"), default=None), {})
                if p["season"]["gp"] and p["prev1"]["gp"] and prev.get("SOG") is not None:
                    note += (f"; SOG/GP {shots / p['season']['gp']:.1f} vs "
                             f"{prev['SOG'] / p['prev1']['gp']:.1f} last season")
            if injured:
                note += f"; currently {p['status']}"
            notes.append(note)

        if dates and not injured:
            team_dates = schedule.get(p["nhl_team"], [])
            stretches = [s for s in missed_stretches(dates, team_dates, through)
                         if s[1] >= RETURN_MIN_MISSED and s[2] and s[2] >= cutoff]
            if stretches:
                start, missed, back = max(stretches, key=lambda s: s[2])
                since = sum(1 for d in dates if d >= back)
                expect = max(r_prev or 0.0, r_30 or 0.0, m.rate[k])
                if expect * share >= MIN_VALUE * bar:
                    flags.append("returning")
                    notes.append(f"missed {missed} team games from {start}, back {back} "
                                 f"({since} GP since; injury or call-up); last season {r_prev or 0:.2f} FP/GP")

        if not flags:
            continue
        results.append({
            "name": p["name"], "pos": pos, "nhl_team": p["nhl_team"], "status": p.get("status"),
            "flags": flags, "notes": notes, "proj_fpg": round(proj[k], 2),
            "vs_replacement": round(proj[k] - bar, 2),
            "vs_my_worst_starter": round(proj[k] - my_bar[pos]["worst_starter"], 2),
            "start_share": round(share, 2) if pos == "G" else None,
            "season": p["season"], "last30": p["last30"], "prev_season": p["prev1"], "player_key": k,
        })
    results.sort(key=lambda r: r["proj_fpg"] - repl[r["pos"]], reverse=True)
    return {"through": through, "last30_window": [P.window_start(), through],
            "replacement_fpg": {k: round(v, 2) for k, v in repl.items()},
            "my_team": my_bar, "players": results}


def print_report(out, top):
    print(f"Stats through {out['through']}. Replacement FP/G: "
          + ", ".join(f"{k} {v:.2f}" for k, v in out["replacement_fpg"].items()))
    print("Your weakest by position: " + ", ".join(
        f"{pos} {v['drop_candidate']} ({v['drop_candidate_proj']:.2f}), worst starter {v['worst_starter']:.2f}"
        for pos, v in out["my_team"].items()))
    titles = {"hot": "HOT STREAKS", "bounce": "BOUNCE-BACK CANDIDATES", "returning": "BACK FROM ABSENCE"}
    for flag, title in titles.items():
        rows = [r for r in out["players"] if flag in r["flags"]]
        print(f"\n== {title} ({len(rows)}) ==")
        for r in rows[:top]:
            mark = "*" if r["vs_my_worst_starter"] > 0 else " "
            st = f" [{r['status']}]" if r["status"] else ""
            print(f"{mark} {r['name']:<24} {r['pos']} {r['nhl_team']:<4}{st:<7} proj {r['proj_fpg']:.2f} "
                  f"({r['vs_my_worst_starter']:+.2f} vs your worst starter)")
            print(f"      {r['notes'][r['flags'].index(flag)]}")
    print("\n* = projects above your worst starter at that position")


def save_json(out, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")
