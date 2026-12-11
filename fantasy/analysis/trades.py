"""Even 2-for-1 trade targets.

A 2-for-1 is "even" when the VOR you give up (two players) is within a
tolerance of the VOR you get back (one player). Trades are ranked by how much
they improve your best starting lineup (or, with --playoffs, your projected
fantasy-playoff points), penalised when they hurt the other team's lineup,
since those offers are less likely to be accepted.
"""
import itertools
import json
from collections import defaultdict

from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule, ColorScaleRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .. import config, players as P
from .playoffs import PLAYOFF_AVAILABILITY, dfo_team, playoff_points, schedule_days
from .projection import Model, best_lineup


def find_trades(con, tolerance=0.15, give=(), availability=None, playoffs=False,
                matchup_weight=0.15, max_rs_loss=0.4, keep_all=False):
    rostered = P.rostered(con)
    m = Model(rostered, P.team_schedule(con), overrides=availability)
    if m.unknown_overrides:
        raise SystemExit(f"unknown player(s) in --availability: {', '.join(m.unknown_overrides)}")
    proj, vor = m.proj, m.vor

    by_team = defaultdict(list)
    for p in rostered:
        by_team[p["fantasy_team_key"]].append(p)
    mine = by_team[config.MY_TEAM_KEY]
    unknown = set(give) - {p["name"] for p in mine}
    if unknown:
        raise SystemExit(f"not on your roster: {', '.join(sorted(unknown))}")
    my_base = best_lineup(mine, proj)

    days = None
    if playoffs:
        days, avg_rating = schedule_days(con)
        if not days:
            raise SystemExit("No Daily Faceoff data cached; run: python main.py --refresh dfo update")
        po_game = {p["player_key"]: m.rate[p["player_key"]]
                   * PLAYOFF_AVAILABILITY.get(p.get("status"), 1.0) * m.share[p["player_key"]]
                   for p in rostered}
        po = lambda roster: playoff_points(roster, po_game, days, avg_rating, matchup_weight)
        my_po_base = po(mine)

    standing = {s["team_key"]: s for s in P.standings(con)}
    trades = []
    for pair in itertools.combinations(mine, 2):
        if not set(give) <= {g["name"] for g in pair}:
            continue
        give_keys = {g["player_key"] for g in pair}
        give_vor = sum(vor[k] for k in give_keys)
        for team_key, roster in by_team.items():
            if team_key == config.MY_TEAM_KEY:
                continue
            their_base = best_lineup(roster, proj)
            for get in roster:
                get_vor = vor[get["player_key"]]
                if get_vor <= 0:
                    continue
                gap = (give_vor - get_vor) / get_vor
                if abs(gap) > tolerance:
                    continue
                my_after = [p for p in mine if p["player_key"] not in give_keys] + [get]
                their_after = [p for p in roster if p["player_key"] != get["player_key"]] + list(pair)
                my_gain = best_lineup(my_after, proj) - my_base
                their_gain = best_lineup(their_after, proj) - their_base
                extra = {}
                if days:
                    if my_gain < -max_rs_loss and not keep_all:
                        continue
                    po_gain = po(my_after) - my_po_base
                    if po_gain <= 0 and not keep_all:
                        continue
                    extra["my_playoff_gain_pts"] = round(po_gain, 1)
                elif my_gain <= 0 and not keep_all:
                    continue
                if team_key in standing:
                    st = standing[team_key]
                    extra["partner_rank"] = st["rank"]
                    extra["partner_record"] = f"{st['wins']}-{st['losses']}-{st['ties']}"
                trades.append({**extra, "partner": get["fantasy_team"], "get": get["name"],
                               "give": [g["name"] for g in pair],
                               "give_vor": round(give_vor, 4), "get_vor": round(get_vor, 4),
                               "vor_gap_pct": round(100 * gap, 1),
                               "my_lineup_gain_fpg": round(my_gain, 2),
                               "their_lineup_gain_fpg": round(their_gain, 2)})

    if days:
        # Playoff points gained, less ~10 pts per FP/day the other team loses.
        trades.sort(key=lambda t: t["my_playoff_gain_pts"] + 10 * min(0, t["their_lineup_gain_fpg"]),
                    reverse=True)
    else:
        trades.sort(key=lambda t: t["my_lineup_gain_fpg"] + min(0, t["their_lineup_gain_fpg"]),
                    reverse=True)

    def card(p):
        k = p["player_key"]
        c = {"name": p["name"], "pos": p["position"], "nhl_team": p["nhl_team"],
             "fantasy_team": p["fantasy_team"], "status": p.get("status"),
             "rate_fpg": round(m.rate[k], 2), "availability": round(m.avail[k], 3),
             "proj_fpg": round(proj[k], 2), "vor_fpg": round(vor[k], 2),
             "season": p["season"], "last30": p["last30"], "prev1": p["prev1"], "prev2": p["prev2"]}
        if days:
            c["playoff_games"] = sum(1 for d in days if dfo_team(p["nhl_team"]) in d)
            c["playoff_pts_alone"] = round(playoff_points([p], po_game, days, avg_rating, matchup_weight), 1)
        return c

    return {
        "through": P.through_date(),
        "replacement_fpg": {k: round(v, 2) for k, v in m.repl.items()},
        "my_roster": sorted((card(p) for p in mine), key=lambda c: -c["proj_fpg"]),
        "my_playoff_points": round(my_po_base, 1) if days else None,
        "trades": trades,
        "players": {p["name"]: card(p) for p in rostered},
    }


def print_report(out, top):
    print("Replacement FP/G:", out["replacement_fpg"])
    print("\nYour roster (projected FP/G, VOR):")
    po = out["my_playoff_points"] is not None
    for c in out["my_roster"]:
        po_txt = (f"  playoffs: {c['playoff_games']:>2} games, {c['playoff_pts_alone']:>5.1f} pts" if po else "")
        print(f"  {c['name']:<24}{c['pos']:<2} {c['proj_fpg']:>5.2f} {c['vor_fpg']:>5.2f}{po_txt}  {c['status'] or ''}")
    if po:
        print(f"Your roster projects {out['my_playoff_points']} fantasy-playoff points.")
    shown = out["trades"][:top]
    print(f"\nTop {len(shown)} of {len(out['trades'])} even 2-for-1 trades:")
    for t in shown:
        rank = f" #{t['partner_rank']} {t['partner_record']}" if "partner_rank" in t else ""
        print(f"  {' + '.join(t['give']):<44} -> {t['get']:<22} ({t['partner']}{rank})  "
              f"VOR {t['give_vor']:.2f} vs {t['get_vor']:.2f}  me {t['my_lineup_gain_fpg']:+.2f}  "
              f"them {t['their_lineup_gain_fpg']:+.2f}"
              + (f"  playoffs {t['my_playoff_gain_pts']:+.1f} pts" if po else ""))


# ---------------------------------------------------------------- workbook
FONT = "Arial"
HEADER_FILL = PatternFill("solid", start_color="1F3864")
THIN = Side(style="thin", color="D9D9D9")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
GOOD = PatternFill("solid", start_color="C6EFCE")
BAD = PatternFill("solid", start_color="FFC7CE")
SCALE = dict(start_type="min", start_color="F8696B", mid_type="num", mid_value=0,
             mid_color="FFFFFF", end_type="max", end_color="63BE7B")


def _header(ws, row, names, widths):
    for i, (name, w) in enumerate(zip(names, widths), 1):
        c = ws.cell(row, i, name)
        c.font = Font(name=FONT, bold=True, color="FFFFFF")
        c.fill = HEADER_FILL
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = BORDER
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[row].height = 45


def _body(ws, first, last, ncols, formats):
    for row in ws.iter_rows(min_row=first, max_row=last, max_col=ncols):
        for c in row:
            c.font = Font(name=FONT, size=10)
            c.border = BORDER
            fmt = formats.get(c.column)
            if fmt:
                c.number_format = fmt
                c.alignment = Alignment(horizontal="center")


def write_workbook(out, path, tolerance):
    players = out["players"]
    trades = sorted(out["trades"], key=lambda t: -t.get("my_playoff_gain_pts", t["my_lineup_gain_fpg"]))
    wb = Workbook()
    ws = wb.active
    ws.title = "All Trades"
    cols = ["Partner", "Partner Rank", "Partner Record", "You Get", "Get Pos", "Get NHL Team",
            "Get Playoff Games", "You Give (1)", "Give 1 Pos", "Give 1 NHL Team", "You Give (2)",
            "Give 2 Pos", "Give 2 NHL Team", "Value In (VOR/g)", "Value Out (VOR/g)",
            "Value Gap (Out vs In)", "Your Reg-Season Change (FP/day)",
            "Their Reg-Season Change (FP/day)", "Your Playoff Change (pts)",
            "Helps Your Season?", "Helps Your Playoffs?", "Helps Their Lineup?"]
    _header(ws, 1, cols, [22, 8, 9, 22, 6, 8, 9, 20, 6, 8, 20, 6, 8, 9, 9, 10, 12, 12, 11, 9, 9, 9])
    for i, t in enumerate(trades):
        r = i + 2
        get = players[t["get"]]
        g1, g2 = (players[n] for n in t["give"])
        ws.append([t["partner"], t.get("partner_rank"), t.get("partner_record"),
                   get["name"], get["pos"], get["nhl_team"], get.get("playoff_games"),
                   g1["name"], g1["pos"], g1["nhl_team"], g2["name"], g2["pos"], g2["nhl_team"],
                   t["get_vor"], t["give_vor"], f"=IF(N{r}=0,0,(O{r}-N{r})/N{r})",
                   t["my_lineup_gain_fpg"], t["their_lineup_gain_fpg"], t.get("my_playoff_gain_pts"),
                   f'=IF(Q{r}>0,"Yes","No")', f'=IF(S{r}>0,"Yes","No")', f'=IF(R{r}>0,"Yes","No")'])
    last = len(trades) + 1
    _body(ws, 2, last, len(cols), {2: "0", 7: "0", 14: "0.00", 15: "0.00", 16: "+0%;-0%;0%",
                                   17: "+0.00;-0.00;0.00", 18: "+0.00;-0.00;0.00", 19: "+0.0;-0.0;0.0"})
    for col in ("Q", "R", "S"):
        ws.conditional_formatting.add(f"{col}2:{col}{last}", ColorScaleRule(**SCALE))
    for col in ("T", "U", "V"):
        ws.conditional_formatting.add(f"{col}2:{col}{last}",
                                      CellIsRule(operator="equal", formula=['"Yes"'], fill=GOOD))
        ws.conditional_formatting.add(f"{col}2:{col}{last}",
                                      CellIsRule(operator="equal", formula=['"No"'], fill=BAD))
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{last}"
    ws.freeze_panes = "E2"

    wp = wb.create_sheet("Players")
    pcols = ["Player", "Pos", "NHL Team", "Fantasy Team", "Status", "Proj FP/G (rest of season)",
             "Value Over Replacement (VOR/g)", "Rate FP/GP", "Availability",
             "This Season FPts", "This Season GP", "Last 30 FPts", "Last 30 GP",
             "Last Season FPts", "Last Season GP", "2 Seasons Ago FPts", "2 Seasons Ago GP",
             "Playoff Games", "Playoff Pts if Always Started"]
    _header(wp, 1, pcols, [22, 5, 8, 22, 7, 10, 10, 8, 9, 9, 7, 9, 7, 9, 7, 9, 7, 9, 10])
    my_team = out["my_roster"][0]["fantasy_team"] if out["my_roster"] else None
    rows = sorted(players.values(), key=lambda c: (c["fantasy_team"] != my_team, c["fantasy_team"] or "",
                                                   c["pos"], -c["proj_fpg"]))
    for c in rows:
        win = lambda k: c.get(k) or {"fpts": None, "gp": None}
        wp.append([c["name"], c["pos"], c["nhl_team"], c["fantasy_team"], c["status"],
                   c["proj_fpg"], c["vor_fpg"], c["rate_fpg"], c["availability"],
                   win("season")["fpts"], win("season")["gp"], win("last30")["fpts"], win("last30")["gp"],
                   win("prev1")["fpts"], win("prev1")["gp"], win("prev2")["fpts"], win("prev2")["gp"],
                   c.get("playoff_games"), c.get("playoff_pts_alone")])
    plast = len(rows) + 1
    _body(wp, 2, plast, len(pcols), {6: "0.00", 7: "0.00", 8: "0.00", 9: "0%", 10: "0.0", 11: "0",
                                     12: "0.0", 13: "0", 14: "0.0", 15: "0", 16: "0.0", 17: "0",
                                     18: "0", 19: "0.0"})
    for col in ("F", "G", "S"):
        wp.conditional_formatting.add(f"{col}2:{col}{plast}", ColorScaleRule(
            start_type="min", start_color="F8696B", mid_type="percentile", mid_value=50,
            mid_color="FFEB84", end_type="max", end_color="63BE7B"))
    wp.auto_filter.ref = f"A1:{get_column_letter(len(pcols))}{plast}"
    wp.freeze_panes = "B2"

    wr = wb.create_sheet("Read Me", 0)
    lines = [
        (f"Trade options: value-even 2-for-1s (stats through {out['through']})", True),
        ("", False),
        (f"{len(trades)} trades, VOR within +/-{round(100 * tolerance)}%. Use the filter arrows on "
         "'All Trades'. Sorted by Your Playoff Change (or season change), best first.", False),
        ("", False),
        ("Columns", True),
        ("Value In / Out: projected fantasy points per game above a waiver-level player at the position.", False),
        ("Value Gap: how much more (+) or less (-) value you send than you receive.", False),
        ("Your / Their Reg-Season Change: change in each team's best starting lineup, FP per game day.", False),
        ("Your Playoff Change: change in projected points over the fantasy playoff weeks, simulated day by "
         "day with Daily Faceoff's schedule, goalie start shares and an opponent-strength adjustment. "
         f"Your current roster projects {out.get('my_playoff_points')} points.", False),
        ("", False),
        ("Assumptions", True),
        ("Projections blend the last 30 days, the rest of this season and the two previous seasons "
         "(Yahoo stats, league scoring). Short-term injuries are assumed healed by the playoffs.", False),
        ("", False),
        ("Rebuild: python main.py trades --playoffs --all --tolerance 0.3 --xlsx", True),
    ]
    for i, (text, bold) in enumerate(lines, 1):
        c = wr.cell(i, 1, text)
        c.font = Font(name=FONT, bold=bold, size=14 if i == 1 else 10)
        c.alignment = Alignment(wrap_text=True, vertical="top")
    wr.column_dimensions["A"].width = 120
    wb.calculation.fullCalcOnLoad = True
    wb.save(path)


def save_json(out, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")
