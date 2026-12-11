"""Turn trade-options-all.json into a filterable spreadsheet.

No API calls. Make the input first:
    python scripts/find-trade-targets.py --schedule playoff-schedule.json \\
        --standings standings.json --tolerance 0.3 --all --top 100000 -o trade-options-all.json

Usage (from the project folder):
    python scripts/build-trade-workbook.py
    python scripts/build-trade-workbook.py -i trade-options-all.json -o trade-options.xlsx
"""

import argparse
import json

from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule, ColorScaleRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

FONT = "Arial"
HEADER_FILL = PatternFill("solid", start_color="1F3864")
THIN = Side(style="thin", color="D9D9D9")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
GOOD = PatternFill("solid", start_color="C6EFCE")
BAD = PatternFill("solid", start_color="FFC7CE")
SCALE = dict(start_type="min", start_color="F8696B", mid_type="num", mid_value=0,
             mid_color="FFFFFF", end_type="max", end_color="63BE7B")


def header(ws, row, names, widths):
    for i, (name, w) in enumerate(zip(names, widths), 1):
        c = ws.cell(row, i, name)
        c.font = Font(name=FONT, bold=True, color="FFFFFF")
        c.fill = HEADER_FILL
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = BORDER
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[row].height = 45


def body_style(ws, first, last, ncols, formats):
    for row in ws.iter_rows(min_row=first, max_row=last, max_col=ncols):
        for c in row:
            c.font = Font(name=FONT, size=10)
            c.border = BORDER
            fmt = formats.get(c.column)
            if fmt:
                c.number_format = fmt
                c.alignment = Alignment(horizontal="center")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-i", "--input", default="trade-options-all.json")
    ap.add_argument("-o", "--output", default="trade-options.xlsx")
    args = ap.parse_args()
    data = json.load(open(args.input, encoding="utf-8"))
    players = data["players"]
    trades = sorted(data["trades"], key=lambda t: -t.get("my_playoff_gain_pts", 0))

    wb = Workbook()

    # ---- All trades -------------------------------------------------------
    ws = wb.active
    ws.title = "All Trades"
    cols = ["Partner", "Partner Rank", "Partner Record", "You Get", "Get Pos", "Get NHL Team",
            "Get Playoff Games", "You Give (1)", "Give 1 Pos", "Give 1 NHL Team", "You Give (2)",
            "Give 2 Pos", "Give 2 NHL Team", "Value In (VOR/g)", "Value Out (VOR/g)",
            "Value Gap (Out vs In)", "Your Reg-Season Change (FP/day)",
            "Their Reg-Season Change (FP/day)", "Your Playoff Change (pts)",
            "Helps Your Season?", "Helps Your Playoffs?", "Helps Their Lineup?"]
    widths = [22, 8, 9, 22, 6, 8, 9, 20, 6, 8, 20, 6, 8, 9, 9, 10, 12, 12, 11, 9, 9, 9]
    header(ws, 1, cols, widths)
    for i, t in enumerate(trades):
        r = i + 2
        get = players[t["get"]]
        g1, g2 = (players[n] for n in t["give"])
        ws.append([
            t["partner"], t.get("partner_rank"), t.get("partner_record"),
            get["name"], get["pos"], get["nhl_team"], get.get("playoff_games"),
            g1["name"], g1["pos"], g1["nhl_team"], g2["name"], g2["pos"], g2["nhl_team"],
            t["get_vor"], t["give_vor"], f"=IF(N{r}=0,0,(O{r}-N{r})/N{r})",
            t["my_lineup_gain_fpg"], t["their_lineup_gain_fpg"], t.get("my_playoff_gain_pts"),
            f'=IF(Q{r}>0,"Yes","No")', f'=IF(S{r}>0,"Yes","No")', f'=IF(R{r}>0,"Yes","No")',
        ])
    last = len(trades) + 1
    body_style(ws, 2, last, len(cols), {
        2: "0", 3: "@", 5: "@", 6: "@", 7: "0", 9: "@", 10: "@", 12: "@", 13: "@",
        14: "0.00", 15: "0.00", 16: "+0%;-0%;0%", 17: "+0.00;-0.00;0.00",
        18: "+0.00;-0.00;0.00", 19: "+0.0;-0.0;0.0", 20: "@", 21: "@", 22: "@"})
    for col in ("Q", "R", "S"):
        ws.conditional_formatting.add(f"{col}2:{col}{last}", ColorScaleRule(**SCALE))
    for col in ("T", "U", "V"):
        ws.conditional_formatting.add(f"{col}2:{col}{last}",
                                      CellIsRule(operator="equal", formula=['"Yes"'], fill=GOOD))
        ws.conditional_formatting.add(f"{col}2:{col}{last}",
                                      CellIsRule(operator="equal", formula=['"No"'], fill=BAD))
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{last}"
    ws.freeze_panes = "E2"

    # ---- Players ------------------------------------------------------------
    wp = wb.create_sheet("Players")
    pcols = ["Player", "Pos", "NHL Team", "Fantasy Team", "Status", "Proj FP/G (rest of season)",
             "Value Over Replacement (VOR/g)", "Rate FP/GP", "Availability",
             "2026-27 FPts", "2026-27 GP", "Last 30 FPts", "Last 30 GP",
             "2025-26 FPts", "2025-26 GP", "2024-25 FPts", "2024-25 GP",
             "Playoff Games (Wk 24-26)", "Playoff Pts if Always Started"]
    header(wp, 1, pcols, [22, 5, 8, 22, 7, 10, 10, 8, 9, 9, 7, 9, 7, 9, 7, 9, 7, 9, 10])
    rows = sorted(players.values(), key=lambda c: (c["fantasy_team"] != data["my_roster"][0]["fantasy_team"],
                                                   c["fantasy_team"], c["pos"], -c["proj_fpg"]))
    for c in rows:
        win = lambda k: c.get(k) or {"fpts": None, "gp": None}
        wp.append([c["name"], c["pos"], c["nhl_team"], c["fantasy_team"], c["status"],
                   c["proj_fpg"], c["vor_fpg"], c["rate_fpg"], c["availability"],
                   win("season")["fpts"], win("season")["gp"], win("last30")["fpts"], win("last30")["gp"],
                   win("prev1")["fpts"], win("prev1")["gp"], win("prev2")["fpts"], win("prev2")["gp"],
                   c.get("playoff_games"), c.get("playoff_pts_alone")])
    plast = len(rows) + 1
    body_style(wp, 2, plast, len(pcols), {6: "0.00", 7: "0.00", 8: "0.00", 9: "0%", 10: "0.0",
                                         11: "0", 12: "0.0", 13: "0", 14: "0.0", 15: "0",
                                         16: "0.0", 17: "0", 18: "0", 19: "0.0"})
    for col in ("F", "G", "S"):
        wp.conditional_formatting.add(f"{col}2:{col}{plast}", ColorScaleRule(
            start_type="min", start_color="F8696B", mid_type="percentile", mid_value=50,
            mid_color="FFEB84", end_type="max", end_color="63BE7B"))
    wp.auto_filter.ref = f"A1:{get_column_letter(len(pcols))}{plast}"
    wp.freeze_panes = "B2"

    # ---- Read me ------------------------------------------------------------
    wr = wb.create_sheet("Read Me", 0)
    lines = [
        ("Trade options: every value-even 2-for-1 for David's Dazzling Team", True),
        ("", False),
        (f"{len(trades)} trades. Use the filter arrows on 'All Trades' (e.g. Helps Your Playoffs? = Yes, "
         "or You Get = a player). Sorted by Your Playoff Change, best first.", False),
        ("", False),
        ("Columns", True),
        ("Value In / Value Out: projected fantasy points per game above a waiver-level player at the "
         "position (the 2 players you give vs the 1 you get).", False),
        ("Value Gap: how much more (+) or less (-) value you send than you receive. Every trade here is "
         "within +/-30%; under about +/-15% is a fair offer, positive means you're overpaying.", False),
        ("Your / Their Reg-Season Change: change in each team's best starting lineup, in fantasy points "
         "per game day, for the rest of the regular season.", False),
        ("Your Playoff Change: change in your projected points over fantasy weeks 24-26 (Mar 15 - Apr 4), "
         "simulated day by day with Daily Faceoff's schedule, goalie start shares and a small "
         "opponent-strength adjustment. Your current roster projects "
         f"{data.get('my_playoff_points')} points.", False),
        ("Partner Rank / Record: standings when the data was pulled (8 of 12 teams make the playoffs).",
         False),
        ("", False),
        ("Assumptions", True),
        ("Projections blend the last 30 days, the rest of this season and the two previous seasons "
         "(Yahoo fantasy points; games played from the NHL API). Mikhail Sergachev counted at 85% of "
         "remaining games (week-to-week, expected back mid-December). Short-term injuries are assumed "
         "healed by the playoffs.", False),
        ("These are projections, not guarantees, and the model can't see what a manager personally "
         "values (stars, keepers, rivalries).", False),
        ("", False),
        ("Rebuild (from the project folder)", True),
        ("python scripts/get-league-player-stats.py --league-id 477.l.28370   (about 37 Yahoo calls, "
         "cached per day)", False),
        ("python scripts/get-standings.py --league-id 477.l.28370   (1 Yahoo call)", False),
        ("python scripts/get-playoff-sos.py   (no Yahoo calls)", False),
        ("python scripts/find-trade-targets.py --schedule playoff-schedule.json --standings "
         "standings.json --availability \"Mikhail Sergachev=0.85\" --tolerance 0.3 --all --top 100000 "
         "-o trade-options-all.json", False),
        ("python scripts/build-trade-workbook.py", False),
    ]
    for i, (text, bold) in enumerate(lines, 1):
        c = wr.cell(i, 1, text)
        c.font = Font(name=FONT, bold=bold, size=14 if i == 1 else 10)
        c.alignment = Alignment(wrap_text=True, vertical="top")
    wr.column_dimensions["A"].width = 120

    wb.calculation.fullCalcOnLoad = True
    wb.save(args.output)
    print(f"Wrote {args.output}: {len(trades)} trades, {len(rows)} players")


if __name__ == "__main__":
    main()
