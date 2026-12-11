"""Build a spreadsheet of Daily Faceoff's weekly NHL strength of schedule
for the fantasy playoff weeks.

One sheet per week mirrors DFO's table (each day's opponent, games, SOS,
opponent rating, light nights, rank), plus a summary across all playoff
weeks that shows which of your players are on each team. Games and light
nights are spreadsheet formulas over the daily schedule; SOS, opponent
rating and rank are DFO's numbers.

No Yahoo API calls: the schedule comes from dailyfaceoff.com and your
players from league-player-stats.json (or my_team.json).

Usage (from the project folder):
    python scripts/get-playoff-sos.py
    python scripts/get-playoff-sos.py --json playoff-schedule.json
    python scripts/get-playoff-sos.py --weeks 2027-03-15 2027-03-22 2027-03-29 -o playoff-sos.xlsx
"""

import argparse
import datetime as dt
import json
import os
import re

import requests
from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.formatting.rule import ColorScaleRule, FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

DFO_URL = "https://www.dailyfaceoff.com/nhl-strength-of-schedule/{week}"
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
LIGHT_NIGHT_MAX = 7  # DFO: a light night has 7 or fewer NHL games
# Yahoo team abbreviations that differ from DFO's.
YAHOO_TO_DFO = {"LA": "LAK", "NJ": "NJD", "SJ": "SJS", "TB": "TBL"}

FONT = "Arial"
HEADER_FILL = PatternFill("solid", start_color="1F3864")
SUBHEADER_FILL = PatternFill("solid", start_color="D9E1F2")
LIGHT_FILL = PatternFill("solid", start_color="C6EFCE")
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def fetch_week(week):
    """Return DFO's page data for one week: teams and games per day."""
    resp = requests.get(DFO_URL.format(week=week), headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    resp.raise_for_status()
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, re.S)
    if not m:
        raise RuntimeError(f"No schedule data found on the DFO page for {week}")
    page = json.loads(m.group(1))["props"]["pageProps"]
    return page["teams"], page["gamesPerDay"]


def my_players_by_team(path, team_key):
    """Your players by DFO team abbreviation, from league-player-stats.json
    (filtered to team_key) or my_team.json."""
    if not os.path.exists(path):
        return {}
    roster = json.load(open(path, encoding="utf-8"))["players"]
    if roster and "fantasy_team_key" in roster[0]:
        roster = [dict(p, team=p["nhl_team"]) for p in roster if p["fantasy_team_key"] == team_key]
    out = {}
    for p in roster:
        team = YAHOO_TO_DFO.get(p["team"], p["team"])
        out.setdefault(team, []).append(p["name"])
    return out


def style_header(ws, row, ncols, fill=HEADER_FILL, color="FFFFFF"):
    for c in range(1, ncols + 1):
        cell = ws.cell(row=row, column=c)
        cell.font = Font(name=FONT, bold=True, color=color)
        cell.fill = fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER


def write_week(wb, title, week_label, url, teams, per_day):
    ws = wb.create_sheet(title)
    ws["A1"] = f"NHL Weekly Strength of Schedule: {week_label}"
    ws["A1"].font = Font(name=FONT, bold=True, size=14)
    ws["A2"] = f"Source: Daily Faceoff, {url}"
    ws["A2"].font = Font(name=FONT, italic=True, size=9, color="595959")

    headers = ["Team", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun",
               "Games", "Rem.", "SOS", "Opp Rating", "Light Nights", "SOS Rank"]
    ws.append([])
    ws.append(headers)  # row 4
    style_header(ws, 4, len(headers))

    # Row 5: number of NHL games each day (drives the light-night formulas).
    ws.append(["# Gms"] + [per_day[d] for d in DAYS])
    style_header(ws, 5, 8, fill=SUBHEADER_FILL, color="000000")
    ws["A5"].comment = Comment(f"NHL games that day, from DFO. A day with {LIGHT_NIGHT_MAX} "
                               "or fewer games is a light night (shaded green).", "Claude")

    first = 6
    for i, t in enumerate(teams):
        r = first + i
        row = [t["abbreviation"]]
        for d in DAYS:
            g = t["games"].get(d)
            row.append(None if not g else ("@ " if g["away"] else "") + g["opponentAbbreviation"])
        ws.append(row)
        ws.cell(r, 9, f'=COUNTA(B{r}:H{r})')
        ws.cell(r, 10, f'=I{r}')
        ws.cell(r, 11, t["sos"]["strength"])
        ws.cell(r, 12, t["sos"]["averageOpponentStrength"])
        ws.cell(r, 13, f'=SUMPRODUCT((B{r}:H{r}<>"")*($B$5:$H$5<={LIGHT_NIGHT_MAX}))')
        ws.cell(r, 14, t["sos"]["rank"])
    last = first + len(teams) - 1

    for row in ws.iter_rows(min_row=first, max_row=last, max_col=len(headers)):
        for cell in row:
            cell.font = Font(name=FONT, bold=cell.column == 1)
            cell.alignment = Alignment(horizontal="center")
            cell.border = BORDER
    for r in range(first, last + 1):
        ws.cell(r, 11).number_format = "0.0"
        ws.cell(r, 12).number_format = "0.0"

    # Shade games played on light nights, and color-scale the SOS columns
    # (green = easier schedule, as on DFO: higher is better).
    ws.conditional_formatting.add(
        f"B{first}:H{last}",
        FormulaRule(formula=[f'AND(B{first}<>"",B$5<={LIGHT_NIGHT_MAX})'], fill=LIGHT_FILL))
    ws.conditional_formatting.add(
        "B5:H5", FormulaRule(formula=[f"B5<={LIGHT_NIGHT_MAX}"], fill=LIGHT_FILL))
    for col in ("K", "L"):
        ws.conditional_formatting.add(f"{col}{first}:{col}{last}", ColorScaleRule(
            start_type="min", start_color="F8696B", mid_type="percentile", mid_value=50,
            mid_color="FFEB84", end_type="max", end_color="63BE7B"))

    notes = last + 2
    for i, text in enumerate([
        "Notes",
        "@ = away game. Games, Rem. and Light Nights are formulas over the daily schedule above.",
        "SOS, Opp Rating and SOS Rank are Daily Faceoff's values (higher SOS / Opp Rating = easier "
        "schedule for fantasy; rank 1 = best).",
        f"Light night = a day with {LIGHT_NIGHT_MAX} or fewer NHL games (DFO's definition, checked "
        "against its published counts).",
        "Rem. = games remaining in the week; for a future week it equals Games.",
    ]):
        c = ws.cell(notes + i, 1, text)
        c.font = Font(name=FONT, bold=i == 0, size=9, italic=i > 0)

    widths = [8, 9, 9, 9, 9, 9, 9, 9, 8, 7, 8, 11, 12, 10]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "B6"
    return ws, first, last


def write_summary(wb, weeks, sheet_info, teams_sorted, players):
    ws = wb.create_sheet("Playoff Summary", 0)
    ws["A1"] = "Fantasy playoffs: NHL schedule by team"
    ws["A1"].font = Font(name=FONT, bold=True, size=14)
    ws["A2"] = ("Daily Faceoff strength of schedule, summed over the playoff weeks. "
                "Higher SOS = easier schedule; more games and light nights = more fantasy points.")
    ws["A2"].font = Font(name=FONT, italic=True, size=9, color="595959")

    headers = ["Team", "Your Players"]
    for _, label, _ in weeks:
        headers.append(f"Games {label}")
    headers += ["Total Games", "Total Light Nights"]
    for _, label, _ in weeks:
        headers.append(f"SOS {label}")
    headers += ["Avg SOS", "Avg SOS Rank"]
    ws.append([])
    ws.append(headers)  # row 4
    style_header(ws, 4, len(headers))

    n = len(weeks)
    first = 5
    for i, abbr in enumerate(teams_sorted):
        r = first + i
        ws.cell(r, 1, abbr)
        ws.cell(r, 2, ", ".join(players.get(abbr, [])))
        col = 3
        game_cols, sos_cols, light_terms, rank_terms = [], [], [], []
        for sheet, f, l in sheet_info:
            ref = f"'{sheet}'!"
            match = f"MATCH($A{r},{ref}$A${f}:$A${l},0)"
            ws.cell(r, col, f"=INDEX({ref}$I${f}:$I${l},{match})")
            game_cols.append(get_column_letter(col))
            light_terms.append(f"INDEX({ref}$M${f}:$M${l},{match})")
            rank_terms.append(f"INDEX({ref}$N${f}:$N${l},{match})")
            col += 1
        ws.cell(r, col, f"=SUM({game_cols[0]}{r}:{game_cols[-1]}{r})")
        ws.cell(r, col + 1, "=" + "+".join(light_terms))
        col += 2
        for sheet, f, l in sheet_info:
            ref = f"'{sheet}'!"
            ws.cell(r, col, f"=INDEX({ref}$K${f}:$K${l},MATCH($A{r},{ref}$A${f}:$A${l},0))")
            ws.cell(r, col).number_format = "0.0"
            sos_cols.append(get_column_letter(col))
            col += 1
        ws.cell(r, col, f"=AVERAGE({sos_cols[0]}{r}:{sos_cols[-1]}{r})")
        ws.cell(r, col).number_format = "0.0"
        ws.cell(r, col + 1, f"=({'+'.join(rank_terms)})/{n}")
        ws.cell(r, col + 1).number_format = "0.0"
    last = first + len(teams_sorted) - 1

    for row in ws.iter_rows(min_row=first, max_row=last, max_col=len(headers)):
        for cell in row:
            cell.font = Font(name=FONT, bold=cell.column == 1 or (cell.column == 2 and bool(cell.value)))
            cell.alignment = Alignment(horizontal="left" if cell.column == 2 else "center",
                                       wrap_text=cell.column == 2, vertical="center")
            cell.border = BORDER
    ws.conditional_formatting.add(f"B{first}:B{last}", FormulaRule(
        formula=[f'B{first}<>""'], fill=PatternFill("solid", start_color="FFF2CC")))
    scale = dict(start_type="min", start_color="F8696B", mid_type="percentile", mid_value=50,
                 mid_color="FFEB84", end_type="max", end_color="63BE7B")
    total_games = get_column_letter(3 + n)
    total_light = get_column_letter(4 + n)
    avg_sos = get_column_letter(5 + 2 * n)
    for c in (total_games, total_light, avg_sos):
        ws.conditional_formatting.add(f"{c}{first}:{c}{last}", ColorScaleRule(**scale))

    note = last + 2
    for i, text in enumerate([
        "Notes",
        "Rows are sorted by total games, then light nights, then average SOS when the file was built.",
        "Your Players comes from your Yahoo roster (league-player-stats.json). Each week's numbers link "
        "to its sheet.",
        "Avg SOS Rank = average of DFO's weekly ranks (1 = best schedule that week).",
    ]):
        c = ws.cell(note + i, 1, text)
        c.font = Font(name=FONT, bold=i == 0, size=9, italic=i > 0)

    ws.column_dimensions["A"].width = 8
    ws.column_dimensions["B"].width = 34
    for c in range(3, len(headers) + 1):
        ws.column_dimensions[get_column_letter(c)].width = 11
    ws.row_dimensions[4].height = 30
    ws.freeze_panes = "C5"


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--weeks", nargs="+", default=["2027-03-15", "2027-03-22", "2027-03-29"],
                    help="Monday of each playoff week, YYYY-MM-DD (default: weeks 24-26)")
    ap.add_argument("--first-week-number", type=int, default=24,
                    help="Fantasy week number of the first week (default: 24)")
    ap.add_argument("--roster", default="league-player-stats.json",
                    help="league-player-stats.json (default) or my_team.json")
    ap.add_argument("--team-key", default="477.l.28370.t.4", help="Your fantasy team key")
    ap.add_argument("-o", "--output", default="playoff-sos.xlsx")
    ap.add_argument("--json", default="playoff-schedule.json",
                    help="Also save the raw schedule here, for find-trade-targets.py")
    args = ap.parse_args()

    wb = Workbook()
    wb.remove(wb.active)
    weeks, sheet_info, totals, raw = [], [], {}, []
    for i, week in enumerate(args.weeks):
        start = dt.date.fromisoformat(week)
        end = start + dt.timedelta(days=6)
        num = args.first_week_number + i
        label = f"Wk {num}"
        teams, per_day = fetch_week(week)
        raw.append({"week": week, "week_number": num, "games_per_day": per_day, "teams": teams})
        url = DFO_URL.format(week=week)
        title = f"Wk {num} ({start:%b} {start.day})"
        week_label = f"Week {num}, {start:%B} {start.day} - {end:%B} {end.day}, {end.year}"
        _, f, l = write_week(wb, title, week_label, url, teams, per_day)
        weeks.append((week, label, url))
        sheet_info.append((title, f, l))
        for t in teams:
            tot = totals.setdefault(t["abbreviation"], [0, 0, 0.0])
            tot[0] += t["sos"]["games"]
            tot[1] += t["sos"]["lightNights"]
            tot[2] += t["sos"]["strength"]
        print(f"{title}: {len(teams)} teams  <- {url}")

    order = sorted(totals, key=lambda a: (-totals[a][0], -totals[a][1], -totals[a][2], a))
    write_summary(wb, weeks, sheet_info, order, my_players_by_team(args.roster, args.team_key))
    # openpyxl stores formulas without results; have Excel compute them on open.
    wb.calculation.fullCalcOnLoad = True
    wb.save(args.output)
    print(f"Wrote {args.output}")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"source": DFO_URL, "light_night_max": LIGHT_NIGHT_MAX, "weeks": raw}, f, indent=1)
        print(f"Wrote {args.json}")


if __name__ == "__main__":
    main()
