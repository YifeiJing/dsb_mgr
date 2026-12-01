import difflib
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta

DB_PATH = os.environ.get("DSB_DB", os.path.join(os.path.dirname(__file__), "..", "dsb.db"))
DEFAULT_SETTINGS = {"slots": ["A", "B"], "main": 20, "sub": 10, "mode": "attendance"}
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


def get_members(alliance: str) -> list[dict]:
    """Members plus read-only fields derived from the current battles.

    points: their points. last_slot / last_role: the team and role they were on in a current battle's team list.
    """
    current = [b["battle_time"] for b in get_battles(alliance) if b["current"]]
    marks = ",".join("?" * len(current))
    with connect() as con:
        rows = con.execute("SELECT name, rank, power, choices FROM members WHERE alliance = ?"
                           " ORDER BY name COLLATE NOCASE", (alliance,)).fetchall()
        points = dict(con.execute(
            f"SELECT name, SUM(points) FROM results WHERE alliance = ? AND battle_time IN ({marks}) GROUP BY name",
            [alliance, *current]
        ).fetchall()) if current else {}
        roster = {
            r["name"]: (r["team"], r["role"])
            for r in con.execute(
                f"SELECT name, team, role FROM rosters WHERE alliance = ? AND battle_time IN ({marks})"
                " ORDER BY battle_time", [alliance, *current]
            )
        } if current else {}
    return [{**dict(r), "choices": json.loads(r["choices"] or "[]"), "points": points.get(r["name"], 0),
             "last_slot": roster.get(r["name"], ("", ""))[0], "last_role": roster.get(r["name"], ("", ""))[1]}
            for r in rows]


def save_members(alliance: str, members: list[dict]) -> None:
    """Replace all members. A row carrying `orig_name` that differs from `name` is a rename: keep its history."""
    with connect() as con:
        for m in members:
            orig, name = m.get("orig_name"), m.get("name", "").strip()
            if orig and name and orig != name:
                for table in ("results", "rosters"):
                    con.execute(f"UPDATE OR REPLACE {table} SET name = ? WHERE alliance = ? AND name = ?",
                                (name, alliance, orig))
        con.execute("DELETE FROM members WHERE alliance = ?", (alliance,))
        con.executemany(
            "INSERT OR REPLACE INTO members (alliance, name, rank, power, choices) VALUES (?, ?, ?, ?, ?)",
            [
                (alliance, m["name"].strip(), m.get("rank") or "R1", int(m.get("power") or 0),
                 json.dumps(m.get("choices") or []))
                for m in members if m.get("name", "").strip()
            ],
        )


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


def import_applications(members: list[dict], rows: list[dict]) -> list[dict]:
    """Merge reviewed application rows into the member list (fuzzy name match, create if missing)."""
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
    return members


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
    save_members(alliance, members)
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
    save_members(alliance, members)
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
            f"SELECT name, rank, power, choices FROM members WHERE alliance = ? AND name IN ({marks})",
            [alliance, *names])}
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
        con.execute("INSERT INTO members (alliance, name, rank, power, choices) VALUES (?, ?, ?, ?, ?)",
                    (alliance, final, rank, power, json.dumps(choices)))
        con.executemany("INSERT INTO results VALUES (?, ?, ?, ?)", [(alliance, bt, final, p) for bt, p in points.items()])
        con.executemany("INSERT INTO rosters VALUES (?, ?, ?, ?, ?)",
                        [(alliance, bt, final, team, role) for bt, (team, role) in roster.items()])


def reset_week(members: list[dict]) -> list[dict]:
    for m in members:
        m["choices"] = []
    return members
