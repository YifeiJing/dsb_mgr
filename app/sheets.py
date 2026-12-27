"""Export the applying members and the assignment to a Google spreadsheet (Sheets API, service account).

Four membership tabs, each with only the members who applied for at least one team: the first team's
exclusive sign-ups, the second team's exclusive sign-ups (both sorted by rank, then power), and everyone
who was not on last week's team list. The assignment export adds one roster tab per team. Each tab is
replaced on every export.
"""
import os

from . import policy, store

HEADERS = ["Name", "Rank", "Power (M)", "VS score", "Applied team", "Last applied team", "Last team", "Points"]
RAW_HEADERS = ["Name", "Rank", "Power (M)", "VS score", "Applied teams", "Last applied teams",
               "Last team", "Last role", "Points"]
ASSIGN_HEADERS = ["Name", "Power (M)", "Merit or rotation", "Last applied team", "Current applied team", "Last points"]
CREDENTIALS_ENV = "GSHEETS_CREDENTIALS"  # path to the Google service-account JSON key
RANK_ORDER = ["R1", "R2", "R3", "R4", "R5"]  # higher index = higher rank, leaders first


def _open_book(settings: dict):
    key = os.environ.get(CREDENTIALS_ENV, "")
    if not key or not os.path.exists(key):
        raise RuntimeError(f"{CREDENTIALS_ENV} must be set to the path of a Google service-account key file.")
    try:
        import gspread  # imported here so the app runs without it until an export is attempted
        return gspread.service_account(key).open_by_key(settings["sheet"])
    except ImportError:
        raise RuntimeError("gspread is not installed (add it to requirements.txt).")
    except gspread.exceptions.GSpreadException as e:
        raise RuntimeError(f"Can't open the spreadsheet: {e}. Check the ID in Settings and that the sheet is "
                           "shared with the service account (Editor).") from e


def _replace(book, title: str, rows: list[list]):
    """Clear the tab and write `rows` into it, creating the tab on the first export. Returns the worksheet."""
    ws = next((w for w in book.worksheets() if w.title == title), None)
    if ws is None:
        ws = book.add_worksheet(title, max(1, len(rows)), len(rows[0]))
    ws.clear()
    ws.update(rows, "A1")
    return ws


NO_SHOW_FILL = {"backgroundColor": {"red": 1, "green": 0.85, "blue": 0.85}}  # light red
MERIT_FILL = {"backgroundColor": {"red": 0.85, "green": 0.9, "blue": 1.0}}  # light blue


def ranges_for(rows: list[list], names: set[str]) -> list[str]:
    """A1 ranges of the rows whose member is in `names`."""
    if not rows:
        return []
    cols = chr(64 + len(rows[0]))
    return [f"A{i}:{cols}{i}" for i, row in enumerate(rows[1:], start=2) if row[0] in names]


def no_show_ranges(rows: list[list], members_by_name: dict) -> list[str]:
    """A1 ranges of the rows whose member was on last week's team list but scored nothing."""
    if not rows:
        return []
    cols = chr(64 + len(rows[0]))
    return [f"A{i}:{cols}{i}" for i, row in enumerate(rows[1:], start=2)
            if (m := members_by_name.get(row[0])) and (m.get("last_role") or "") in ("main", "sub")
            and not m.get("points")]


def _sheet_key(m: dict):
    """The sheet order: R5/R4 on top, then the rotation groups (applied last week but no team > no last
    application > on the list with points > on the list without points), each group by power."""
    if m["rank"] in policy.LEADER_RANKS:
        return (0, -RANK_ORDER.index(m["rank"]), -(m["power"] or 0), m["name"].lower())
    has_applied = bool(m.get("last_choices"))
    has_team = bool(m.get("last_slot") or m.get("last_role"))
    has_points = (m.get("points") or 0) > 0
    if has_applied and not has_team:
        group = 1
    elif not has_applied and not has_team:
        group = 2
    elif has_team and has_points:
        group = 3
    else:
        group = 4
    return (1, group, -(m["power"] or 0), m["name"].lower())


def _power_key(m: dict):
    return (-(m["power"] or 0), m["name"].lower())


def _vs_key(m: dict):
    return (-(m["vs_score"] or 0), m["name"].lower())


def _order_pool(pool: list[dict], merit_split: bool) -> tuple[list[dict], set[str]]:
    """Leaders first, then (on the A/B sheets) the merit picks, then the rotation groups.

    Returns (ordered members, the merit pick names).
    """
    pool = sorted(pool, key=_sheet_key)
    leaders = [m for m in pool if m["rank"] in policy.LEADER_RANKS]
    rest = [m for m in pool if m["rank"] not in policy.LEADER_RANKS]
    if not merit_split:
        return [*leaders, *rest], set()
    n = max(0, policy.MERIT_SPOTS - len(leaders))  # what remains of the 12 merit spots
    power_picks = sorted(rest, key=_power_key)[:(n + 1) // 2]  # an odd N gives the extra spot to power
    chosen = {id(m) for m in power_picks}
    vs_picks = sorted((m for m in rest if id(m) not in chosen), key=_vs_key)[:n // 2]
    merit = [*power_picks, *vs_picks]
    return [*leaders, *merit, *[m for m in rest if id(m) not in {id(x) for x in merit}]], \
        {m["name"] for m in merit}


def _row(m: dict, applied: str) -> list:
    last = m.get("last_slot") or ""
    if last and m.get("last_role"):
        last = f"{last} ({m['last_role']})"
    points = m.get("points")
    return [m["name"], m["rank"], round((m["power"] or 0) / 1e6, 1), m["vs_score"] or 0, applied,
            ", ".join(m.get("last_choices") or []), last,
            points if points is not None else "-"]  # "-" = not in any battle's results, 0 = scored nothing


def _was_on_a_list(m: dict, history: dict) -> bool:
    """Whether the member was on last week's team list: the snapshot's play status, or the live last team."""
    return history.get(m["name"], {}).get("played", "") in ("main", "sub") or (m.get("last_role") or "") in ("main", "sub")


def build_sheets(members: list[dict], slots: list[str], history: dict) -> tuple[dict[str, list[list]], dict[str, set[str]]]:
    """(tab title -> rows, tab title -> merit pick names) for the export tabs."""
    def valid(m: dict) -> list[str]:
        return [c for c in m["choices"] if c in slots]

    applying = [m for m in members if valid(m)]
    a, b = (slots + ["", ""])[:2]
    a_only, merit_a = _order_pool([m for m in applying if valid(m) == [a]], merit_split=True)
    b_only, merit_b = _order_pool([m for m in applying if valid(m) == [b]], merit_split=True)
    both, _ = _order_pool([m for m in applying if {a, b} <= set(valid(m))], merit_split=False)
    fresh, _ = _order_pool([m for m in applying if not _was_on_a_list(m, history)], merit_split=False)
    tabs = {
        f"{a} only": [HEADERS, *[_row(m, a) for m in a_only]],
        f"{b} only": [HEADERS, *[_row(m, b) for m in b_only]],
        f"{a} & {b}": [HEADERS, *[_row(m, ", ".join(valid(m))) for m in both]],
        "Not on last week's list": [HEADERS, *[_row(m, ", ".join(valid(m))) for m in fresh]],
    }
    merits = {f"{a} only": merit_a, f"{b} only": merit_b, f"{a} & {b}": set(),
              "Not on last week's list": set()}
    return tabs, merits


def build_raw_rows(members: list[dict]) -> list[list]:
    """Header + one row per member with every Members-table field (R5/R4 first, then the groups)."""
    rows = [RAW_HEADERS]
    for m in sorted(members, key=_sheet_key):
        rows.append([m["name"], m["rank"], round((m["power"] or 0) / 1e6, 1), m["vs_score"] or 0,
                     ", ".join(m["choices"]), ", ".join(m.get("last_choices") or []),
                     m.get("last_slot") or "", m.get("last_role") or "",
                     m["points"] if m.get("points") is not None else ""])
    return rows


def export_members(alliance: str) -> dict:
    """Write the applying members to the alliance's spreadsheet tabs, replacing each tab's contents."""
    settings = store.get_settings(alliance)
    if not settings["sheet"]:
        raise ValueError("Set the Google spreadsheet ID in Settings first.")
    book = _open_book(settings)
    members = store.get_members(alliance)
    by_name = {m["name"]: m for m in members}
    tabs, merit_by_title = build_sheets(members, settings["slots"], store.last_week(alliance))
    tabs["Members (raw)"] = build_raw_rows(members)
    for title, rows in tabs.items():
        ws = _replace(book, title, rows)
        ranges = ranges_for(rows, merit_by_title.get(title, set()))  # the merit picks: light blue
        if ranges:
            ws.format(ranges, MERIT_FILL)
        ranges = no_show_ranges(rows, by_name)  # a last team but no points: marked red
        if ranges:
            ws.format(ranges, NO_SHOW_FILL)
    return {"url": book.url, "count": sum(len(rows) - 1 for rows in tabs.values())}


def build_assign_rows(group: dict, history: dict) -> list[list]:
    """Header + one row per member of one team's roster (main, then sub), then the power totals."""
    def row(m: dict) -> list:
        points = m.get("points")
        return [m["name"], round((m["power"] or 0) / 1e6, 1), m.get("spot") or "rotation",
                ", ".join(history.get(m["name"], {}).get("choices", [])),
                ", ".join(m["choices"]),
                points if points is not None else "-"]
    total = lambda lst: round(sum(m["power"] or 0 for m in lst) / 1e6, 1)
    return [ASSIGN_HEADERS, *[row(m) for m in [*group["main"], *group["sub"]]],
            ["Total (main)", total(group["main"]), "", "", "", ""],
            ["Total (sub)", total(group["sub"]), "", "", "", ""]]


def export_assign(alliance: str) -> dict:
    """Write the assignment to the spreadsheet - one roster tab per team, replacing each tab's contents."""
    settings = store.get_settings(alliance)
    if not settings["sheet"]:
        raise ValueError("Set the Google spreadsheet ID in Settings first.")
    book = _open_book(settings)
    members = store.get_members(alliance)
    by_name = {m["name"]: m for m in members}
    history = store.last_week(alliance)
    result, _ = policy.assign(members, settings["slots"], history)
    count = 0
    for s, group in result.items():
        rows = build_assign_rows(group, history)
        ws = _replace(book, f"Assign {s}", rows)
        merit_names = {m["name"] for m in group["main"] if m["spot"] == "merit"}
        ranges = ranges_for(rows, merit_names)  # the merit spots: light blue
        if ranges:
            ws.format(ranges, MERIT_FILL)
        ranges = no_show_ranges(rows, by_name)  # a last team but no points: marked red
        if ranges:
            ws.format(ranges, NO_SHOW_FILL)
        count += len(rows) - 1
    return {"url": book.url, "count": count}
