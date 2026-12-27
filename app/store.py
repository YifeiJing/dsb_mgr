import difflib
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta

DB_PATH = os.environ.get("DSB_DB", os.path.join(os.path.dirname(__file__), "..", "dsb.db"))
DEFAULT_SETTINGS = {"slots": ["A", "B"], "main": 20, "sub": 10, "mode": "attendance", "sheet": ""}
FUZZY_CUTOFF = 0.85
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
# Attendance is judged from the latest battle and any other battle within this window of it
# (the two teams fight at different times of the same event).
RESULT_WINDOW = timedelta(days=3)


DEFAULT_ALLIANCE = "Default"  # where data and accounts from before alliances existed are placed
_ready: set[str] = set()
_schema_lock = threading.Lock()

# Tables whose rows belong to an alliance; the alliance column is NOCASE so "dget" and "DGET" are one alliance.
ALLIANCE_TABLES = {
    "members": ("alliance TEXT COLLATE NOCASE NOT NULL, name TEXT, rank TEXT, power INTEGER, choices TEXT,"
                " last_slot TEXT, last_role TEXT, vs_score INTEGER, mark TEXT,"
                " PRIMARY KEY (alliance, name)", "name, rank, power, choices"),
    "results": ("alliance TEXT COLLATE NOCASE NOT NULL, battle_time TEXT, name TEXT, points INTEGER,"
                " PRIMARY KEY (alliance, battle_time, name)", "battle_time, name, points"),
    "rosters": ("alliance TEXT COLLATE NOCASE NOT NULL, battle_time TEXT, name TEXT, team TEXT, role TEXT,"
                " PRIMARY KEY (alliance, battle_time, name)", "battle_time, name, team, role"),
    "settings": ("alliance TEXT COLLATE NOCASE PRIMARY KEY, data TEXT", "data"),
}


def _columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def _ensure_schema() -> None:
    """Create tables; move rows saved before alliances existed into DEFAULT_ALLIANCE (once per database file)."""
    with _schema_lock:
        if DB_PATH in _ready:
            return
        con = sqlite3.connect(DB_PATH, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            for table, (ddl, copy_cols) in ALLIANCE_TABLES.items():
                cols = _columns(con, table)
                if cols and "alliance" not in cols:  # legacy single-alliance table
                    con.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy")
                    con.execute(f"CREATE TABLE {table} ({ddl})")
                    con.execute(f"INSERT INTO {table} (alliance, {copy_cols}) SELECT ?, {copy_cols} FROM {table}_legacy",
                                (DEFAULT_ALLIANCE,))
                    con.execute(f"DROP TABLE {table}_legacy")
                else:
                    con.execute(f"CREATE TABLE IF NOT EXISTS {table} ({ddl})")
            for col, typ in (("last_slot", "TEXT"), ("last_role", "TEXT"), ("vs_score", "INTEGER"), ("mark", "TEXT")):
                if col not in _columns(con, "members"):  # columns added after the first release
                    con.execute(f"ALTER TABLE members ADD COLUMN {col} {typ}")
            con.execute(
                "CREATE TABLE IF NOT EXISTS weeks (alliance TEXT COLLATE NOCASE NOT NULL, name TEXT, week TEXT,"
                " choices TEXT, played TEXT, vs_score INTEGER, mark TEXT, PRIMARY KEY (alliance, week, name))"
            )
            con.execute(
                "CREATE TABLE IF NOT EXISTS users (username TEXT PRIMARY KEY COLLATE NOCASE, password_hash TEXT,"
                " is_admin INTEGER, created_at INTEGER, alliance TEXT COLLATE NOCASE NOT NULL DEFAULT 'Default')"
            )
            if "alliance" not in _columns(con, "users"):
                con.execute(f"ALTER TABLE users ADD COLUMN alliance TEXT COLLATE NOCASE NOT NULL DEFAULT '{DEFAULT_ALLIANCE}'")
            con.execute("CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, username TEXT, expires_at INTEGER)")
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()
        _ready.add(DB_PATH)


def connect() -> sqlite3.Connection:
    _ensure_schema()
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def normalize_alliance(name: str) -> str:
    name = re.sub(r"\s+", " ", name or "").strip()
    if not 1 <= len(name) <= 40 or re.search(r"[/\\\x00-\x1f]", name):
        raise ValueError("Alliance name must be 1-40 characters and cannot contain / or \\.")
    return name


def alliance_exists(con: sqlite3.Connection, alliance: str) -> bool:
    return any(con.execute(f"SELECT 1 FROM {t} WHERE alliance = ? LIMIT 1", (alliance,)).fetchone()
               for t in ("users", *ALLIANCE_TABLES))


def list_alliances() -> list[dict]:
    """Every alliance with its account and member counts."""
    found: dict[str, dict] = {}
    with connect() as con:
        for key, table in (("accounts", "users"), ("members", "members")):
            for r in con.execute(f"SELECT alliance, COUNT(*) AS n FROM {table} GROUP BY alliance"):
                entry = found.setdefault(r["alliance"].lower(), {"name": r["alliance"], "accounts": 0, "members": 0})
                entry[key] = r["n"]
        for t in ("results", "rosters", "settings"):
            for r in con.execute(f"SELECT DISTINCT alliance FROM {t}"):
                found.setdefault(r["alliance"].lower(), {"name": r["alliance"], "accounts": 0, "members": 0})
    return sorted(found.values(), key=lambda a: a["name"].lower())


def rename_alliance(old: str, new: str) -> None:
    new = normalize_alliance(new)
    with connect() as con:
        if not alliance_exists(con, old):
            raise LookupError(f"No such alliance: {old}")
        if new.lower() != old.lower() and alliance_exists(con, new):
            raise ValueError(f"The alliance '{new}' already exists.")
        for table in ("users", *ALLIANCE_TABLES):
            con.execute(f"UPDATE {table} SET alliance = ? WHERE alliance = ?", (new, old))


def current_battles(times: list[str]) -> list[str]:
    """Battles (newest first in `times`) within RESULT_WINDOW of the latest one."""
    if not times:
        return []
    latest = datetime.strptime(times[0], TIME_FORMAT)
    return [t for t in times if latest - datetime.strptime(t, TIME_FORMAT) <= RESULT_WINDOW]


def get_battles(alliance: str) -> list[dict]:
    with connect() as con:
        rows = con.execute(
            "SELECT battle_time, COUNT(*) AS n FROM results WHERE alliance = ?"
            " GROUP BY battle_time ORDER BY battle_time DESC", (alliance,)
        ).fetchall()
        rosters = {
            r["battle_time"]: {"team": r["team"], "main": r["main"], "sub": r["sub"]}
            for r in con.execute(
                "SELECT battle_time, MAX(team) AS team, SUM(role = 'main') AS main, SUM(role = 'sub') AS sub"
                " FROM rosters WHERE alliance = ? GROUP BY battle_time", (alliance,)
            )
        }
    current = set(current_battles([r["battle_time"] for r in rows]))
    return [{"battle_time": r["battle_time"], "rows": r["n"], "current": r["battle_time"] in current,
             "roster": rosters.get(r["battle_time"])} for r in rows]


def delete_battle(alliance: str, battle_time: str) -> None:
    with connect() as con:
        for table in ("results", "rosters"):
            con.execute(f"DELETE FROM {table} WHERE alliance = ? AND battle_time = ?", (alliance, battle_time))


def delete_roster(alliance: str, battle_time: str) -> None:
    with connect() as con:
        con.execute("DELETE FROM rosters WHERE alliance = ? AND battle_time = ?", (alliance, battle_time))


def _derived_teams(alliance: str) -> dict[str, tuple[str, str]]:
    """name -> (team, role) from the current battles' team lists."""
    current = [b["battle_time"] for b in get_battles(alliance) if b["current"]]
    if not current:
        return {}
    marks = ",".join("?" * len(current))
    with connect() as con:
        return {r["name"]: (r["team"], r["role"]) for r in con.execute(
            f"SELECT name, team, role FROM rosters WHERE alliance = ? AND battle_time IN ({marks})"
            " ORDER BY battle_time", [alliance, *current])}


def get_members(alliance: str) -> list[dict]:
    """Members plus fields derived from the current battles and the last week's snapshot.

    points: their points (None when not in the results). last_slot / last_role: a manually saved team and role,
    or the team list of a current battle when no manual value is saved. last_choices: the teams they applied
    to last week (editable - correcting it fixes the rotation priority's history).
    """
    roster = _derived_teams(alliance)
    last = last_week(alliance)
    current = [b["battle_time"] for b in get_battles(alliance) if b["current"]]
    marks = ",".join("?" * len(current))
    with connect() as con:
        rows = con.execute(
            "SELECT name, rank, power, choices, last_slot, last_role, vs_score, mark FROM members WHERE alliance = ?"
            " ORDER BY name COLLATE NOCASE", (alliance,)).fetchall()
        points = dict(con.execute(
            f"SELECT name, SUM(points) FROM results WHERE alliance = ? AND battle_time IN ({marks}) GROUP BY name",
            [alliance, *current]
        ).fetchall()) if current else {}
    return [{**dict(r), "choices": json.loads(r["choices"] or "[]"),
             "points": points.get(r["name"]),  # None = not in any current battle's results
             "last_slot": r["last_slot"] if r["last_slot"] is not None else roster.get(r["name"], ("", ""))[0],
             "last_role": r["last_role"] if r["last_role"] is not None else roster.get(r["name"], ("", ""))[1],
             "vs_score": r["vs_score"] or 0, "mark": r["mark"],
             "last_choices": (last.get(r["name"]) or {}).get("choices", [])}
            for r in rows]


def save_members(alliance: str, members: list[dict]) -> None:
    """Replace all members. A row carrying `orig_name` that differs from `name` is a rename: keep its history.

    last_slot / last_role are saved only when they differ from the value derived from the team lists -
    the page always sends the shown cell, so an untouched cell (equal to the derived value) keeps deriving.
    A manually set last team also becomes that member's row in the latest battle's team list (and clearing
    it removes the row), so a lost team-list screenshot can be filled in by hand in the Members table.
    """
    derived = _derived_teams(alliance)
    with connect() as con:
        for m in members:
            orig, name = m.get("orig_name"), m.get("name", "").strip()
            if orig and name and orig != name:
                for table in ("results", "rosters"):
                    con.execute(f"UPDATE OR REPLACE {table} SET name = ? WHERE alliance = ? AND name = ?",
                                (name, alliance, orig))
        con.execute("DELETE FROM members WHERE alliance = ?", (alliance,))
        rows, manual = [], []
        for m in members:
            name = m.get("name", "").strip()
            if not name:
                continue
            slot, role = m.get("last_slot"), m.get("last_role")
            if slot is not None:
                slot = None if str(slot).strip() == derived.get(name, ("", ""))[0] else str(slot).strip()
            if role is not None:
                role = None if str(role).strip() == derived.get(name, ("", ""))[1] else str(role).strip()
            rows.append((alliance, name, m.get("rank") or "R1", int(m.get("power") or 0),
                         json.dumps(m.get("choices") or []), slot, role,
                         int(m.get("vs_score") or 0),
                         m.get("mark") if m.get("mark") in ("no_show", "excused") else None))
            if slot is not None:
                manual.append((name, slot, role or ""))
        con.executemany(
            "INSERT OR REPLACE INTO members (alliance, name, rank, power, choices, last_slot, last_role, vs_score, mark)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        battle = con.execute("SELECT MAX(battle_time) FROM results WHERE alliance = ?", (alliance,)).fetchone()[0]
        if battle:
            for name, slot, role in manual:
                if slot:
                    con.execute("INSERT OR REPLACE INTO rosters (alliance, battle_time, name, team, role)"
                                " VALUES (?, ?, ?, ?, ?)", (alliance, battle, name, slot, role))
                else:
                    con.execute("DELETE FROM rosters WHERE alliance = ? AND battle_time = ? AND name = ?",
                                (alliance, battle, name))
        # a corrected "last applied teams" cell fixes the latest week's history (the rotation priority)
        week = con.execute("SELECT MAX(week) FROM weeks WHERE alliance = ?", (alliance,)).fetchone()[0] \
            or datetime.now().strftime("%G-W%V")
        stored_last = {r["name"]: json.loads(r["choices"] or "[]") for r in con.execute(
            "SELECT name, choices FROM weeks WHERE alliance = ? AND week = ?", (alliance, week))}
        for m in members:
            name = m.get("name", "").strip()
            if not name or "last_choices" not in m:
                continue
            choices = list(m.get("last_choices") or [])
            if choices != stored_last.get(name, []):
                con.execute(
                    "INSERT INTO weeks (alliance, name, week, choices, played, vs_score, mark) VALUES (?, ?, ?, ?, '', 0, NULL)"
                    " ON CONFLICT (alliance, week, name) DO UPDATE SET choices = excluded.choices",
                    (alliance, name, week, json.dumps(choices)))


def get_settings(alliance: str) -> dict:
    with connect() as con:
        row = con.execute("SELECT data FROM settings WHERE alliance = ?", (alliance,)).fetchone()
    return {**DEFAULT_SETTINGS, **(json.loads(row["data"]) if row else {})}


def save_settings(alliance: str, settings: dict) -> None:
    clean = {
        "slots": [s.strip() for s in settings.get("slots", []) if s.strip()],
        "main": max(0, int(settings.get("main", 20))),
        "sub": max(0, int(settings.get("sub", 10))),
        "mode": "power" if settings.get("mode") == "power" else "attendance",
        "sheet": str(settings.get("sheet") or "").strip()[:100],  # Google spreadsheet ID for the export
    }
    with connect() as con:
        con.execute("INSERT OR REPLACE INTO settings (alliance, data) VALUES (?, ?)", (alliance, json.dumps(clean)))


def same_name(a: str, b: str) -> bool:
    """Exact (case-insensitive) match, or a close OCR-typo match. Names that differ in their digits never match."""
    a, b = a.lower(), b.lower()
    if a == b:
        return True
    digits = lambda x: re.sub(r"\D", "", x)
    return digits(a) == digits(b) and difflib.SequenceMatcher(None, a, b).ratio() >= FUZZY_CUTOFF


def find_member(members: list[dict], name: str) -> dict | None:
    exact = next((m for m in members if m["name"].lower() == name.lower()), None)
    return exact


def dedupe_rows(kind: str, rows: list[dict]) -> list[dict]:
    """Collapse the overlap between consecutive screenshots into one row per member."""
    out: list[dict] = []
    for r in rows:
        e = find_member(out, r["name"])
        if e is None:
            out.append(r)
        elif kind == "results":
            e["points"] = max(e["points"], r["points"])
        elif kind == "applications":
            e["power"] = max(e["power"], r["power"])
            e["choices"] += [c for c in r["choices"] if c not in e["choices"]]
        else:
            e["power"] = max(e.get("power", 0), r.get("power", 0))
    return out


def new_member(name: str) -> dict:
    return {"name": name, "rank": "R1", "power": 0, "choices": []}


def _derived_free(members: list[dict]) -> list[dict]:
    """Drop fields derived from results/rosters/history before re-saving, so an import doesn't freeze them
    into stored data."""
    return [{k: v for k, v in m.items() if k not in ("points", "last_slot", "last_role", "last_choices")}
            for m in members]


def import_applications(members: list[dict], rows: list[dict]) -> list[dict]:
    """Merge reviewed application rows into the member list (exact name match, create if missing)."""
    for row in rows:
        name = (row.get("name") or "").strip()
        if not name:
            continue
        m = find_member(members, name)
        if m is None:
            m = new_member(name)
            members.append(m)
        if row.get("rank"):
            m["rank"] = row["rank"]
        if int(row.get("power") or 0) > 0:
            m["power"] = int(row["power"])
        m["choices"] += [c for c in row.get("choices") or [] if c not in m["choices"]]
    return _derived_free(members)


def import_last_week_applications(alliance: str, rows: list[dict]) -> None:
    """Record the finished week's sign-ups from a screenshot into the latest history snapshot.

    Fills the `choices` of the most recent week's rows (the snapshot may have missed the applications),
    so the rotation priority sees who applied last week but didn't play. Unknown names become members.
    """
    with connect() as con:
        week = con.execute("SELECT MAX(week) FROM weeks WHERE alliance = ?", (alliance,)).fetchone()[0]
    if not week:
        week = datetime.now().strftime("%G-W%V")
    members = get_members(alliance)
    with connect() as con:
        for row in rows:
            name = (row.get("name") or "").strip()
            if not name:
                continue
            m = find_member(members, name)
            if m is None:
                m = new_member(name)
                members.append(m)
            con.execute(
                "INSERT INTO weeks (alliance, name, week, choices, played, vs_score, mark) VALUES (?, ?, ?, ?, '', 0, NULL)"
                " ON CONFLICT (alliance, week, name) DO UPDATE SET choices = excluded.choices",
                (alliance, m["name"], week, json.dumps(row.get("choices") or [])))
    save_members(alliance, _derived_free(members))


def import_results(alliance: str, battle_time: str, rows: list[dict]) -> None:
    """Store one battle's points (re-importing updates the same battle); unknown names become members."""
    datetime.strptime(battle_time, TIME_FORMAT)  # ValueError if malformed
    members, pairs = get_members(alliance), []
    for row in rows:
        name = (row.get("name") or "").strip()
        if not name:
            continue
        m = find_member(members, name)
        if m is None:
            m = new_member(name)
            members.append(m)
        pairs.append((alliance, battle_time, m["name"], int(row.get("points") or 0)))
    save_members(alliance, _derived_free(members))
    with connect() as con:
        con.executemany("INSERT OR REPLACE INTO results VALUES (?, ?, ?, ?)", pairs)


def import_roster(alliance: str, battle_time: str, team: str, rows: list[dict]) -> None:
    """Store a team list (main/sub per member) for an already-imported battle.

    Rows with a blank role are not in the team and are skipped. Rank and power found on the list update the member.
    """
    with connect() as con:
        if not con.execute("SELECT 1 FROM results WHERE alliance = ? AND battle_time = ?",
                           (alliance, battle_time)).fetchone():
            raise LookupError(battle_time)
    members, entries = get_members(alliance), []
    for row in rows:
        name, role = (row.get("name") or "").strip(), row.get("role")
        if not name or role not in ("main", "sub"):
            continue
        m = find_member(members, name)
        if m is None:
            m = new_member(name)
            members.append(m)
        if row.get("rank"):
            m["rank"] = row["rank"]
        if not m["power"] and int(row.get("power") or 0) > 0:
            m["power"] = int(row["power"])
        entries.append((alliance, battle_time, m["name"], team, role))
    save_members(alliance, _derived_free(members))
    with connect() as con:
        con.executemany("INSERT OR REPLACE INTO rosters VALUES (?, ?, ?, ?, ?)", entries)


RANK_ORDER = ["R1", "R2", "R3", "R4", "R5"]


def merge_members(alliance: str, names: list[str], final: str) -> None:
    """Merge several members (typically one real player recognised under different names) into `final`.

    Rank and power: the highest. Applied teams: the union. Results and team lists move to `final`;
    when two of them cover the same battle, the higher points / the main role win.
    """
    names, final = list(dict.fromkeys(names)), final.strip()
    if len(names) < 2 or not final:
        raise ValueError("Select at least two members and give the final name.")
    marks = ",".join("?" * len(names))
    with connect() as con:
        found = {r["name"]: r for r in con.execute(
            f"SELECT name, rank, power, choices, last_slot, last_role, vs_score, mark FROM members"
            f" WHERE alliance = ? AND name IN ({marks})", [alliance, *names])}
        if len(found) != len(names):
            raise LookupError("Some selected members no longer exist.")
        if final not in names and con.execute(
                "SELECT 1 FROM members WHERE alliance = ? AND name = ?", (alliance, final)).fetchone():
            raise ValueError(f"'{final}' is already another member. Include that member in the selection instead.")

        rank_of = lambda r: RANK_ORDER.index(r) if r in RANK_ORDER else 0
        rank = max((found[n]["rank"] for n in names), key=rank_of)
        power = max(found[n]["power"] or 0 for n in names)
        choices: list[str] = []
        for n in sorted(names, key=lambda n: n != final):  # the kept member's own preferences come first
            choices += [c for c in json.loads(found[n]["choices"] or "[]") if c not in choices]
        # a manually saved last team survives the merge (the kept member's own wins)
        carry = lambda k: (found[final][k] if final in found and found[final][k] is not None
                           else next((found[n][k] for n in names if found[n][k] is not None), None))

        points: dict[str, int] = {}
        for r in con.execute(f"SELECT battle_time, points FROM results WHERE alliance = ? AND name IN ({marks})",
                             [alliance, *names]):
            points[r["battle_time"]] = max(points.get(r["battle_time"], 0), r["points"])
        roster: dict[str, tuple[str, str]] = {}
        for r in con.execute(f"SELECT battle_time, team, role FROM rosters WHERE alliance = ? AND name IN ({marks})",
                             [alliance, *names]):
            team, role = roster.get(r["battle_time"], (r["team"], r["role"]))
            roster[r["battle_time"]] = (team or r["team"], "main" if "main" in (role, r["role"]) else "sub")

        for table in ("results", "rosters", "members"):
            con.execute(f"DELETE FROM {table} WHERE alliance = ? AND name IN ({marks})", [alliance, *names])
        con.execute("INSERT INTO members (alliance, name, rank, power, choices, last_slot, last_role, vs_score, mark)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (alliance, final, rank, power, json.dumps(choices), carry("last_slot"), carry("last_role"),
                     max(found[n]["vs_score"] or 0 for n in names),
                     "no_show" if any(found[n]["mark"] == "no_show" for n in names)
                     else "excused" if any(found[n]["mark"] == "excused" for n in names) else None))
        # the latest week's history follows the merge too (the rotation priority)
        week = con.execute("SELECT MAX(week) FROM weeks WHERE alliance = ?", (alliance,)).fetchone()[0]
        if week:
            rows = con.execute(
                f"SELECT name, choices, played, vs_score, mark FROM weeks WHERE alliance = ? AND week = ?"
                f" AND name IN ({marks})", [alliance, week, *names]).fetchall()
            if rows:
                con.execute(f"DELETE FROM weeks WHERE alliance = ? AND week = ? AND name IN ({marks})",
                            [alliance, week, *names])
                con.execute(
                    "INSERT INTO weeks (alliance, name, week, choices, played, vs_score, mark) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (alliance, final, week,
                     json.dumps(sorted({c for r in rows for c in json.loads(r["choices"] or "[]")})),
                     "main" if any(r["played"] == "main" for r in rows)
                     else "sub" if any(r["played"] == "sub" for r in rows) else "",
                     max(r["vs_score"] or 0 for r in rows),
                     "no_show" if any(r["mark"] == "no_show" for r in rows)
                     else "excused" if any(r["mark"] == "excused" for r in rows) else None))
        con.executemany("INSERT INTO results VALUES (?, ?, ?, ?)", [(alliance, bt, final, p) for bt, p in points.items()])
        con.executemany("INSERT INTO rosters VALUES (?, ?, ?, ?, ?)",
                        [(alliance, bt, final, team, role) for bt, (team, role) in roster.items()])


def reset_week(members: list[dict]) -> list[dict]:
    for m in members:
        m["choices"] = []
    return _derived_free(members)


def _snapshot_week(alliance: str, con: sqlite3.Connection, derived: dict) -> bool:
    """Record the stored members' state into the `weeks` history, once per ISO week.

    Runs before the members table is overwritten - by the weekly rollover or by the first save of a new
    week - so last week's applications are captured even when entered by hand instead of imported.
    """
    week = datetime.now().strftime("%G-W%V")
    if con.execute("SELECT 1 FROM weeks WHERE alliance = ? AND week = ? LIMIT 1", (alliance, week)).fetchone():
        return False
    con.executemany(
        "INSERT INTO weeks (alliance, name, week, choices, played, vs_score, mark) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(alliance, r["name"], week, r["choices"],
          r["last_role"] if r["last_role"] is not None else derived.get(r["name"], ("", ""))[1],
          r["vs_score"] or 0, r["mark"])
         for r in con.execute("SELECT name, choices, last_role, vs_score, mark FROM members WHERE alliance = ?",
                              (alliance,))])
    return True


def rollover(alliance: str, members: list[dict]) -> list[dict]:
    """Snapshot the finished week into the `weeks` history and clear the weekly fields, once per ISO week.

    Called when the next week's applications are imported; the history drives the roster policy's
    rotation tiers and no-show penalties.
    """
    with connect() as con:
        if not _snapshot_week(alliance, con, _derived_teams(alliance)):
            return members
    for m in members:
        m["choices"], m["vs_score"], m["mark"] = [], 0, None
    return members


def last_week(alliance: str) -> dict[str, dict]:
    """Each member's snapshot from the most recent week: {choices, played, vs_score, mark}."""
    with connect() as con:
        week = con.execute("SELECT MAX(week) FROM weeks WHERE alliance = ?", (alliance,)).fetchone()[0]
        if not week:
            return {}
        return {r["name"]: {"choices": json.loads(r["choices"] or "[]"), "played": r["played"],
                            "vs_score": r["vs_score"] or 0, "mark": r["mark"]}
                for r in con.execute(
                    "SELECT name, choices, played, vs_score, mark FROM weeks WHERE alliance = ? AND week = ?",
                    (alliance, week))}
