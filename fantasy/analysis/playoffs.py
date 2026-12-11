"""Fantasy-playoff schedule: Daily Faceoff's weekly strength of schedule
(cached in dfo_weeks) as a spreadsheet, and a day-by-day lineup simulation
used to rank trades by playoff points."""
import datetime as dt
import json

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.formatting.rule import ColorScaleRule, FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .. import config
from ..cache import DFO_URL, YAHOO_TO_NHL as YAHOO_TO_DFO
from .projection import expected_top

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
LIGHT_NIGHT_MAX = 7   # DFO: a light night has 7 or fewer NHL games
# Injuries don't lower projections; only NA (not with an NHL team) does.
PLAYOFF_AVAILABILITY = {"NA": 0.0}

FONT = "Arial"
HEADER_FILL = PatternFill("solid", start_color="1F3864")
SUBHEADER_FILL = PatternFill("solid", start_color="D9E1F2")
LIGHT_FILL = PatternFill("solid", start_color="C6EFCE")
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def dfo_team(nhl_team):
    return YAHOO_TO_DFO.get(nhl_team, nhl_team)


def load_weeks(con):
    rows = con.execute("SELECT * FROM dfo_weeks ORDER BY week").fetchall()
    return [{"week": r["week"], "week_number": r["week_number"], **json.loads(r["data"])} for r in rows]


def schedule_days(con):
    """Playoff days as [{dfo_team: opponent rating}], plus the average rating."""
    weeks = load_weeks(con)
    ratings = [t["sos"]["averageOpponentStrength"] for w in weeks for t in w["teams"]]
    if not ratings:
        return [], 0.0
    avg = sum(ratings) / len(ratings)
    days = []
    for w in weeks:
        for d in DAYS:
            days.append({t["abbreviation"]: t["sos"]["averageOpponentStrength"]
                         for t in w["teams"] if t["games"].get(d)})
    return days, avg


def playoff_points(players, per_game, days, avg_rating, weight, chance=None):
    """Projected points over the playoff days, starting the best available
    players at each position every day, nudged by opponent rating. per_game is
    points per game played; chance is the probability of playing when the team
    does (goalie starts)."""
    total = 0.0
    for day in days:
        for pos, n in config.SLOTS.items():
            entries = []
            for p in players:
                team = dfo_team(p["nhl_team"])
                if p["position"] == pos and team in day:
                    v = per_game[p["player_key"]] * (1 + weight * (day[team] - avg_rating) / avg_rating)
                    entries.append((v, (chance or {}).get(p["player_key"], 1.0)))
            if entries:
                total += expected_top(tuple(sorted(entries)), n)
    return total


# ---------------------------------------------------------------- workbook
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
    ws.append(["# Gms"] + [per_day[d] for d in DAYS])  # row 5 drives the light-night formulas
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
    ws.conditional_formatting.add(
        f"B{first}:H{last}",
        FormulaRule(formula=[f'AND(B{first}<>"",B$5<={LIGHT_NIGHT_MAX})'], fill=LIGHT_FILL))
    ws.conditional_formatting.add("B5:H5", FormulaRule(formula=[f"B5<={LIGHT_NIGHT_MAX}"], fill=LIGHT_FILL))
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
        f"Light night = a day with {LIGHT_NIGHT_MAX} or fewer NHL games (DFO's definition).",
        "Rem. = games remaining in the week; for a future week it equals Games.",
    ]):
        c = ws.cell(notes + i, 1, text)
        c.font = Font(name=FONT, bold=i == 0, size=9, italic=i > 0)
    for i, w in enumerate([8, 9, 9, 9, 9, 9, 9, 9, 8, 7, 8, 11, 12, 10], 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "B6"
    return first, last


def write_summary(wb, labels, sheet_info, teams_sorted, players):
    ws = wb.create_sheet("Playoff Summary", 0)
    ws["A1"] = "Fantasy playoffs: NHL schedule by team"
    ws["A1"].font = Font(name=FONT, bold=True, size=14)
    ws["A2"] = ("Daily Faceoff strength of schedule, summed over the playoff weeks. "
                "Higher SOS = easier schedule; more games and light nights = more fantasy points.")
    ws["A2"].font = Font(name=FONT, italic=True, size=9, color="595959")

    headers = ["Team", "Your Players"] + [f"Games {l}" for l in labels] + ["Total Games", "Total Light Nights"]
    headers += [f"SOS {l}" for l in labels] + ["Avg SOS", "Avg SOS Rank"]
    ws.append([])
    ws.append(headers)  # row 4
    style_header(ws, 4, len(headers))

    n = len(labels)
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
    for c in (get_column_letter(3 + n), get_column_letter(4 + n), get_column_letter(5 + 2 * n)):
        ws.conditional_formatting.add(f"{c}{first}:{c}{last}", ColorScaleRule(**scale))

    note = last + 2
    for i, text in enumerate([
        "Notes",
        "Rows are sorted by total games, then light nights, then average SOS.",
        "Your Players comes from your Yahoo roster. Each week's numbers link to its sheet.",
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


def build_workbook(con, my_players, path):
    """my_players: list of player dicts (name, nhl_team) on your roster."""
    weeks = load_weeks(con)
    if not weeks:
        raise SystemExit("No Daily Faceoff data cached; run: python main.py --refresh dfo update")
    wb = Workbook()
    wb.remove(wb.active)
    labels, sheet_info, totals = [], [], {}
    for w in weeks:
        start = dt.date.fromisoformat(w["week"])
        end = start + dt.timedelta(days=6)
        num = w["week_number"]
        title = f"Wk {num} ({start:%b} {start.day})"
        label = f"Week {num}, {start:%B} {start.day} - {end:%B} {end.day}, {end.year}"
        f, l = write_week(wb, title, label, DFO_URL.format(week=w["week"]), w["teams"], w["games_per_day"])
        labels.append(f"Wk {num}")
        sheet_info.append((title, f, l))
        for t in w["teams"]:
            tot = totals.setdefault(t["abbreviation"], [0, 0, 0.0])
            tot[0] += t["sos"]["games"]
            tot[1] += t["sos"]["lightNights"]
            tot[2] += t["sos"]["strength"]
    order = sorted(totals, key=lambda a: (-totals[a][0], -totals[a][1], -totals[a][2], a))
    mine = {}
    for p in my_players:
        mine.setdefault(dfo_team(p["nhl_team"]), []).append(p["name"])
    write_summary(wb, labels, sheet_info, order, mine)
    wb.calculation.fullCalcOnLoad = True   # openpyxl writes formulas without results
    wb.save(path)
    return order, totals
