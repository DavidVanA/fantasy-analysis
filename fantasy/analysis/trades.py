"""Value-even trade targets of any shape (1-for-1, 2-for-1, 3-for-2, ...).

A trade is "even" when the total VOR (value over replacement per game) you
give up is within a tolerance of the total VOR you get back. A side that
receives more players than it sends must drop its lowest-projected players to
stay within its roster size; those drops are listed and taken out before the
lineups are compared. Trades where a side would drop a player it just received
(a throw-in) are skipped unless allow_throw_ins. Trades are ranked by how much they improve your best
starting lineup (or, with --playoffs, your projected fantasy-playoff points),
penalised when they hurt the other team's lineup, since those offers are less
likely to be accepted.
"""
import bisect
import itertools
import json
import re
from collections import defaultdict

from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule, ColorScaleRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .. import config, players as P
from .playoffs import PLAYOFF_AVAILABILITY, dfo_team, playoff_points, schedule_days
from .projection import Model, best_lineup

MAX_PER_SIDE = 4   # combinations grow fast beyond this


def parse_shapes(shapes):
    """["2x1", "1x1"] -> [(2, 1), (1, 1)] as (you give, you get)."""
    out = []
    for s in shapes:
        m = re.fullmatch(r"\s*(\d+)\s*[x:-]\s*(\d+)\s*", s)
        if not m:
            raise SystemExit(f"bad --shape {s!r}; use GIVExGET, e.g. 2x1 or 1x1")
        g, r = int(m.group(1)), int(m.group(2))
        if not (1 <= g <= MAX_PER_SIDE and 1 <= r <= MAX_PER_SIDE):
            raise SystemExit(f"--shape {s}: 1 to {MAX_PER_SIDE} players per side")
        out.append((g, r))
    return out


IR_SLOTS = {"IR", "IR+", "NA"}   # don't count against the active roster


def after_trade(roster, out_keys, incoming, proj):
    """Roster after the trade. If the active roster (players not in IR slots) grew,
    the lowest-projected active players are dropped to get back to its size."""
    active = lambda p: p.get("selected_position") not in IR_SLOTS
    kept = [p for p in roster if p["player_key"] not in out_keys]
    incoming = [{**p, "selected_position": None} for p in incoming]   # arrive on the active roster
    new = kept + incoming
    extra = sum(map(active, new)) - sum(map(active, roster))
    if extra <= 0:
        return new, []
    drops = sorted(filter(active, new), key=lambda p: proj[p["player_key"]])[:extra]
    drop_keys = {p["player_key"] for p in drops}
    return [p for p in new if p["player_key"] not in drop_keys], drops


def find_trades(con, shapes=((2, 1),), tolerance=0.15, give=(), get=(), availability=None,
                playoffs=False, matchup_weight=0.15, max_rs_loss=0.4, keep_all=False,
                allow_throw_ins=False):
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
    others = {p["name"] for k, r in by_team.items() if k != config.MY_TEAM_KEY for p in r}
    unknown = set(get) - others
    if unknown:
        raise SystemExit(f"not on another team's roster: {', '.join(sorted(unknown))}")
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
    their_base = {k: best_lineup(r, proj) for k, r in by_team.items()}
    total = lambda combo: sum(vor[p["player_key"]] for p in combo)
    # Every partner's packages of each size, sorted by total VOR, so the
    # value-even ones for a given offer are found with a binary search.
    # Players with no value over replacement aren't asked for.
    packages = {}
    for n_get in {r for _, r in shapes}:
        for team_key, roster in by_team.items():
            if team_key == config.MY_TEAM_KEY:
                continue
            useful = [p for p in roster if vor[p["player_key"]] > 0]
            combos = sorted(((total(c), c) for c in itertools.combinations(useful, n_get)),
                            key=lambda x: x[0])
            packages[n_get, team_key] = ([v for v, _ in combos], [c for _, c in combos])

    trades = []
    for n_give, n_get in shapes:
        for offer in itertools.combinations(mine, n_give):
            if not set(give) <= {g["name"] for g in offer}:
                continue
            give_keys = {g["player_key"] for g in offer}
            give_vor = total(offer)
            if give_vor <= 0:
                continue
            # |give - get| / get <= tol  <=>  give/(1+tol) <= get <= give/(1-tol)
            lo = give_vor / (1 + tolerance)
            hi = give_vor / (1 - tolerance) if tolerance < 1 else float("inf")
            for team_key, roster in by_team.items():
                if team_key == config.MY_TEAM_KEY:
                    continue
                vals, combos = packages[n_get, team_key]
                for i in range(bisect.bisect_left(vals, lo), bisect.bisect_right(vals, hi)):
                    package, get_vor = combos[i], vals[i]
                    if not set(get) <= {p["name"] for p in package}:
                        continue
                    get_keys = {p["player_key"] for p in package}
                    my_after, my_drops = after_trade(mine, give_keys, package, proj)
                    their_after, their_drops = after_trade(roster, get_keys, offer, proj)
                    # A player the other side would drop right away is a throw-in: the
                    # same deal without him already appears as a smaller trade.
                    if not allow_throw_ins and (
                            give_keys & {p["player_key"] for p in their_drops}
                            or get_keys & {p["player_key"] for p in my_drops}):
                        continue
                    my_gain = best_lineup(my_after, proj) - my_base
                    their_gain = best_lineup(their_after, proj) - their_base[team_key]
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
                    trades.append({**extra, "shape": f"{n_give}-for-{n_get}",
                                   "partner": package[0]["fantasy_team"],
                                   "get": [p["name"] for p in package],
                                   "give": [g["name"] for g in offer],
                                   "you_drop": [p["name"] for p in my_drops],
                                   "they_drop": [p["name"] for p in their_drops],
                                   "give_vor": round(give_vor, 4), "get_vor": round(get_vor, 4),
                                   "vor_gap_pct": round(100 * (give_vor - get_vor) / get_vor, 1),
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
        "shapes": [f"{g}-for-{r}" for g, r in shapes],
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
    print(f"\nTop {len(shown)} of {len(out['trades'])} value-even trades ({', '.join(out['shapes'])}):")
    for t in shown:
        rank = f" #{t['partner_rank']} {t['partner_record']}" if "partner_rank" in t else ""
        drops = ""
        if t["you_drop"]:
            drops += f"  [you drop {', '.join(t['you_drop'])}]"
        if t["they_drop"]:
            drops += f"  [they drop {', '.join(t['they_drop'])}]"
        print(f"  {t['shape']}: give {' + '.join(t['give'])} -> get {' + '.join(t['get'])} "
              f"({t['partner']}{rank})")
        print(f"      VOR {t['give_vor']:.2f} out vs {t['get_vor']:.2f} in, me {t['my_lineup_gain_fpg']:+.2f}/day, "
              f"them {t['their_lineup_gain_fpg']:+.2f}/day"
              + (f", playoffs {t['my_playoff_gain_pts']:+.1f} pts" if po else "") + drops)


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
    cols = ["Partner", "Partner Rank", "Partner Record", "Shape", "You Get", "Get Pos", "You Give",
            "Give Pos", "You Must Drop", "They Must Drop", "Value In (VOR/g)", "Value Out (VOR/g)",
            "Value Gap (Out vs In)", "Your Reg-Season Change (FP/day)",
            "Their Reg-Season Change (FP/day)", "Your Playoff Change (pts)",
            "Helps Your Season?", "Helps Your Playoffs?", "Helps Their Lineup?"]
    _header(ws, 1, cols, [22, 8, 9, 8, 34, 10, 34, 10, 20, 20, 9, 9, 10, 12, 12, 11, 9, 9, 9])
    names = lambda ns: ", ".join(ns)
    pos = lambda ns: "/".join(players[n]["pos"] for n in ns)
    for i, t in enumerate(trades):
        r = i + 2
        ws.append([t["partner"], t.get("partner_rank"), t.get("partner_record"), t["shape"],
                   names(t["get"]), pos(t["get"]), names(t["give"]), pos(t["give"]),
                   names(t["you_drop"]), names(t["they_drop"]),
                   t["get_vor"], t["give_vor"], f"=IF(K{r}=0,0,(L{r}-K{r})/K{r})",
                   t["my_lineup_gain_fpg"], t["their_lineup_gain_fpg"], t.get("my_playoff_gain_pts"),
                   f'=IF(N{r}>0,"Yes","No")', f'=IF(P{r}>0,"Yes","No")', f'=IF(O{r}>0,"Yes","No")'])
    last = len(trades) + 1
    _body(ws, 2, last, len(cols), {2: "0", 11: "0.00", 12: "0.00", 13: "+0%;-0%;0%",
                                   14: "+0.00;-0.00;0.00", 15: "+0.00;-0.00;0.00", 16: "+0.0;-0.0;0.0"})
    for col in ("N", "O", "P"):
        ws.conditional_formatting.add(f"{col}2:{col}{last}", ColorScaleRule(**SCALE))
    for col in ("Q", "R", "S"):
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
        (f"Trade options: value-even {', '.join(out['shapes'])} trades (stats through {out['through']})", True),
        ("", False),
        (f"{len(trades)} trades, VOR within +/-{round(100 * tolerance)}%. Use the filter arrows on "
         "'All Trades'. Sorted by Your Playoff Change (or season change), best first.", False),
        ("", False),
        ("Columns", True),
        ("Value In / Out: total projected fantasy points per game above a waiver-level player at the position.", False),
        ("You / They Must Drop: when a side receives more players than it sends, its lowest-projected players "
         "are dropped to keep its roster size (assumed full).", False),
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
        ("Rebuild: python main.py trades --playoffs --shape 1x1 --shape 2x1 --all --tolerance 0.3 --xlsx", True),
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
