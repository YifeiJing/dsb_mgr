import os
import tempfile

os.environ["DSB_DB"] = os.path.join(tempfile.mkdtemp(), "test.db")

import pytest  # noqa: E402

A = "TestAlliance"

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, manage, ocr, policy, sheets, store  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", str(tmp_path / "t.db"))
    auth._fails.clear()


def login_client(username="admin1", password="correct horse", is_admin=True, alliance=A):
    auth.create_user(username, password, alliance, is_admin)
    c = TestClient(app)
    assert c.post("/api/login", json={"username": username, "password": password}).status_code == 200
    return c


# ---------- roster policy ----------

SLOTS = ["A", "B"]


def mem(name, rank="R3", power=0, choices=None, vs=0):
    return {"name": name, "rank": rank, "power": power, "choices": choices or [], "vs_score": vs}


def hist(name, choices=None, played="", vs=0, mark=None):
    return {name: {"choices": choices or [], "played": played, "vs_score": vs, "mark": mark}}


def test_low_traffic_puts_everyone_on_main():
    members = [mem(f"m{i:02d}", choices=["A"]) for i in range(15)] + [mem("lead", "R4", choices=["A"])]
    result, un = policy.assign(members, SLOTS)
    assert [m["name"] for m in result["A"]["main"]] == ["lead", *[f"m{i:02d}" for i in range(15)]]
    assert result["A"]["main"][0]["spot"] == "merit"  # the leader
    assert sum(1 for m in result["A"]["main"] if m["spot"] == "merit") == 12
    assert result["A"]["sub"] == [] and un == []


def test_merit_spots_with_leaders_and_vs_pass_down():
    members = [mem("lead", "R4", power=1, choices=["A"]),
               *[mem(f"p{i}", power=100 - i, choices=["A"]) for i in range(6)],  # the top-6 power
               *[mem(f"v{i}", power=1, vs=90 - i, choices=["A"]) for i in range(7)],  # VS: 6 spots, one passes to the next
               *[mem(f"f{i:02d}", power=1, choices=["A"]) for i in range(10)]]  # rotation fodder, 24 sign-ups total
    history = {**hist("v5", [], vs=85), **hist("v6", [], vs=84)}  # the rotation tie-break uses last week's VS
    result, un = policy.assign(members, SLOTS, history)
    merit = [m["name"] for m in result["A"]["main"] if m["spot"] == "merit"]
    assert merit == ["lead", "p0", "p1", "p2", "p3", "p4", "p5", "v0", "v1", "v2", "v3", "v4"]  # 12: leader shrinks 6/6 to 6/5
    assert [m["name"] for m in result["A"]["main"][12:]] == ["v5", "v6", "f00", "f01", "f02", "f03", "f04", "f05"]
    assert [m["name"] for m in result["A"]["sub"]] == ["f06", "f07", "f08", "f09"]
    assert un == []


def test_rotation_tiers_and_vs_tiebreak():
    # 12 merit + 9 rotation candidates = 21 sign-ups: the 8 rotation spots go by tier, then previous VS
    merit = [*[mem(f"p{i}", power=100, choices=["A"]) for i in range(6)],
             *[mem(f"v{i}", vs=100, choices=["A"]) for i in range(6)]]
    history = {**hist("t1a", ["A"], vs=10), **hist("t1b", ["A"], vs=20), **hist("t2a", ["A"], vs=5),
               **hist("t2b", ["A"]), **hist("t2c", ["A"]), **hist("t2d", ["A"]), **hist("t2e", ["A"]),
               **hist("t2f", ["A"]), **hist("t3a", ["A"], played="main", vs=50)}
    members = merit + [mem(n, choices=["A"]) for n in ("t1a", "t1b", "t2a", "t2b", "t2c", "t2d", "t2e", "t2f", "t3a")]
    result, un = policy.assign(members, SLOTS, history)
    rotation = [m["name"] for m in result["A"]["main"] if m["spot"] == "rotation"]
    assert rotation == ["t1b", "t1a", "t2a", "t2b", "t2c", "t2d", "t2e", "t2f"]  # tier 3 is last despite the top VS
    assert [m["name"] for m in result["A"]["sub"]] == ["t3a"]
    assert un == []


def test_both_players_are_split_to_balance_the_teams():
    members = [mem("a1", power=50, choices=["A"]), mem("a2", power=50, choices=["A"]),
               *[mem(f"b{i}", power=50, choices=["B"]) for i in range(1, 5)],
               mem("x1", power=90, choices=["A", "B"]), mem("x2", power=80, choices=["A", "B"]),
               mem("x3", power=70, choices=["A", "B"])]
    result, un = policy.assign(members, SLOTS)
    assert [m["name"] for m in result["A"]["main"]] == ["a1", "a2", "x1", "x2"]
    assert [m["name"] for m in result["B"]["main"]] == ["b1", "b2", "b3", "b4", "x3"]
    assert result["A"]["sub"] == [] and result["B"]["sub"] == [] and un == []


def test_no_show_suspends_rotation_players_but_not_leaders():
    history = {**hist("bad", ["A"], mark="no_show"), **hist("lead", ["A"], mark="no_show")}
    members = [mem("bad", choices=["A"]), mem("lead", "R4", choices=["A"]),
               *[mem(f"m{i:02d}", choices=["A"]) for i in range(10)]]
    result, un = policy.assign(members, SLOTS, history)
    assert [m["name"] for m in result["A"]["main"]] == ["lead", *[f"m{i:02d}" for i in range(10)]]
    assert [(m["name"], m["reason"]) for m in un] == [("bad", "suspended one week for a no-show")]


def test_tier_and_excused_keep_priority():
    assert policy.tier(mem("m"), {}) == (2, 0)
    assert policy.tier(mem("m"), hist("m", ["A"], vs=7)) == (1, 7)
    assert policy.tier(mem("m"), hist("m", [], vs=7)) == (2, 7)
    assert policy.tier(mem("m"), hist("m", [], played="main", vs=7)) == (3, 7)
    assert policy.tier(mem("m"), hist("m", [], played="sub", vs=7)) == (3, 7)  # assigned as a sub: back of the queue
    assert policy.tier(mem("m"), hist("m", ["A"], vs=7, mark="no_show")) == (3, 7)
    assert policy.tier(mem("m"), hist("m", ["A"], vs=9, mark="excused")) == (1, 9)  # an excused absence keeps priority
    # a team list recorded after the snapshot still counts as being on the list
    assert policy.tier({**mem("m"), "last_role": "sub"}, {}) == (3, 0)
    assert policy.tier({**mem("m"), "last_role": "main"}, hist("m", [])) == (3, 0)


def test_merge_carries_the_last_weeks_history():
    store.save_members(A, [{"name": "xc Ip", "choices": ["B"]}, {"name": "xc lp", "choices": ["A"]}])
    store.rollover(A, store.get_members(A))
    with store.connect() as con:
        con.execute("UPDATE weeks SET played = 'sub' WHERE alliance = ? AND name = 'xc Ip'", (A,))
    store.merge_members(A, ["xc Ip", "xc lp"], "xc lp")
    week = store.last_week(A)
    assert week["xc lp"]["played"] == "sub"  # the roster role follows the merge
    assert week["xc lp"]["choices"] == ["A", "B"]
    assert policy.tier(mem("xc lp"), week) == (3, 0)  # so the merged member lands at the back of the rotation


def test_rollover_snapshots_once_per_week_and_clears():
    store.save_members(A, [{"name": "Alice", "choices": ["A"], "vs_score": 123, "mark": "no_show"}])
    cleared = store.rollover(A, store.get_members(A))
    assert (cleared[0]["choices"], cleared[0]["vs_score"], cleared[0]["mark"]) == ([], 0, None)
    assert store.last_week(A)["Alice"] == {"choices": ["A"], "played": "", "vs_score": 123, "mark": "no_show"}
    store.save_members(A, [{"name": "Alice", "choices": ["B"], "vs_score": 999}])  # a second run this week
    store.rollover(A, store.get_members(A))
    assert store.last_week(A)["Alice"]["vs_score"] == 123  # the first snapshot wins


def test_first_manual_save_of_a_new_week_records_the_old_applications(monkeypatch):
    from datetime import datetime as RealDatetime

    class Fake(RealDatetime):
        now_week = RealDatetime(2026, 12, 8)

        @classmethod
        def now(cls, tz=None):
            return cls.now_week

    monkeypatch.setattr(store, "datetime", Fake)
    c = login_client()
    c.put("/api/members", json={"members": [{"name": "Alice", "choices": ["A"], "vs_score": 50}]})
    Fake.now_week = RealDatetime(2026, 12, 15)  # the next week: Alice re-applies by hand
    c.put("/api/members", json={"members": [{"name": "Alice", "choices": ["B"], "vs_score": 20}]})
    assert store.last_week(A)["Alice"]["choices"] == ["A"]  # last week's application is recorded
    assert store.last_week(A)["Alice"]["vs_score"] == 50
    c.put("/api/members", json={"members": [{"name": "Alice", "choices": ["A", "B"], "vs_score": 30}]})
    assert store.last_week(A)["Alice"]["choices"] == ["A"]  # a later save in the same week keeps the first snapshot


def test_last_choices_shown_and_editable():
    store.save_members(A, [{"name": "Alice", "choices": ["A"]}])
    store.rollover(A, store.get_members(A))
    m = store.get_members(A)[0]
    assert m["last_choices"] == ["A"]  # filled from the history snapshot
    store.save_members(A, [{**m, "last_choices": ["B"]}])  # corrected by hand
    assert store.last_week(A)["Alice"]["choices"] == ["B"]
    assert store.get_members(A)[0]["last_choices"] == ["B"]
    store.save_members(A, [{**m, "last_choices": []}])  # cleared by hand
    assert store.last_week(A)["Alice"]["choices"] == []


def test_untouched_last_choices_do_not_create_history_rows():
    store.save_members(A, [{"name": "Alice", "choices": ["A"]}])
    m = store.get_members(A)[0]
    assert m["last_choices"] == []  # no snapshot yet
    store.save_members(A, [m])  # the page sends the shown cell
    assert store.last_week(A) == {}  # no phantom history row


def test_import_last_week_applications_fills_the_snapshot():
    # the week rolled over without any applications recorded: everyone's snapshot has empty choices
    store.import_results(A, "2026-11-28 10:30:02", [{"name": "Alice", "points": 50}])
    store.import_roster(A, "2026-11-28 10:30:02", "A", [{"name": "Alice", "role": "main"}])
    store.save_members(A, [{"name": "Alice"}, {"name": "Bob"}])
    store.rollover(A, store.get_members(A))
    assert store.last_week(A)["Alice"]["choices"] == []
    # the finished week's applications screenshot arrives late
    store.import_last_week_applications(A, [{"name": "Alice", "choices": ["A"]},
                                            {"name": "Carole", "choices": ["B"]}])
    week = store.last_week(A)
    assert week["Alice"]["choices"] == ["A"] and week["Alice"]["played"] == "main"  # only the choices are filled
    assert week["Carole"]["choices"] == ["B"]  # a new name gets a history row and becomes a member
    assert week["Bob"]["choices"] == []  # untouched rows keep their state
    assert any(m["name"] == "Carole" for m in store.get_members(A))


def test_last_week_import_endpoint(monkeypatch):
    c = login_client()
    c.put("/api/members", json={"members": [{"name": "Alice", "choices": ["A"]}]})
    store.rollover(A, store.get_members(A))  # the snapshot already has Alice's choice, but Bob's is missing
    r = c.post("/api/import", json={"kind": "last_week", "rows": [{"name": "Bob", "choices": ["B"]}]})
    assert r.status_code == 200
    assert store.last_week(A)["Bob"]["choices"] == ["B"]


def test_assign_endpoint_and_marks_roundtrip():
    c = login_client()
    c.put("/api/settings", json={"slots": ["A", "B"]})
    c.put("/api/members", json={"members": [
        {"name": "boss", "rank": "R5", "power": 1, "choices": ["A"]},
        *[{"name": f"m{i}", "rank": "R3", "power": 1, "choices": ["A"]} for i in range(5)],
    ]})
    r = c.post("/api/assign").json()
    assert [m["name"] for m in r["slots"]["A"]["main"]] == ["boss", "m0", "m1", "m2", "m3", "m4"]
    assert r["slots"]["A"]["main"][0]["spot"] == "merit" and r["unassigned"] == []
    # marking a no-show saves through the members endpoint and survives a reload
    members = c.get("/api/state").json()["members"]
    next(m for m in members if m["name"] == "boss")["mark"] = "no_show"
    c.put("/api/members", json={"members": members})
    assert next(m for m in c.get("/api/state").json()["members"] if m["name"] == "boss")["mark"] == "no_show"


def test_policy_end_to_end_scenario():
    # last week: bob and dave played main; alice signed up but was benched; carol and dave no-showed
    store.import_results(A, "2026-11-28 10:30:02", [{"name": "bob", "points": 100}, {"name": "dave", "points": 50},
                                                     {"name": "eve", "points": 30}])
    store.import_roster(A, "2026-11-28 10:30:02", "A", [{"name": "bob", "role": "main"}, {"name": "dave", "role": "main"}])
    members = store.get_members(A)
    next(m for m in members if m["name"] == "dave")["mark"] = "no_show"
    members += [{"name": "alice", "rank": "R3", "power": 10_000_000, "choices": ["A"], "vs_score": 900},
                {"name": "carol", "rank": "R3", "power": 5_000_000, "choices": ["A"], "vs_score": 0, "mark": "no_show"}]
    store.save_members(A, members)
    store.rollover(A, store.get_members(A))  # the new week's applications import snapshots the week above
    store.save_members(A, [
        {"name": "alice", "rank": "R3", "power": 10_000_000, "choices": ["A"], "vs_score": 900},
        {"name": "bob", "rank": "R3", "power": 20_000_000, "choices": ["A"], "vs_score": 400},
        {"name": "carol", "rank": "R3", "power": 5_000_000, "choices": ["A"], "vs_score": 0},
        {"name": "dave", "rank": "R4", "power": 30_000_000, "choices": ["A"], "vs_score": 0},
        {"name": "eve", "rank": "R3", "power": 1_000_000, "choices": ["A"], "vs_score": 0},
        {"name": "finn", "rank": "R3", "power": 1_000_000, "choices": ["A", "B"], "vs_score": 700},
        *[{"name": f"f{i:02d}", "rank": "R3", "power": 2_000_000, "choices": ["A"], "vs_score": 0} for i in range(18)],
    ])
    result, un = policy.assign(store.get_members(A), ["A", "B"], store.last_week(A))
    a_main = result["A"]["main"]
    assert [(m["name"], m["reason"]) for m in un] == [("carol", "suspended one week for a no-show")]
    merit = [m["name"] for m in a_main if m["spot"] == "merit"]
    assert len(merit) == 12 and "bob" in merit and "alice" in merit and "dave" not in merit
    assert a_main[-1]["spot"] == "rotation"
    assert result["A"]["sub"][-1]["name"] == "dave"  # the no-show leader misses main and is at the back of the subs
    assert [m["name"] for m in result["B"]["main"]] == ["finn"]  # the Both sign-up fills the empty team


RESULTS_TEXT = """[DGET]猪突猛进ing
3956806
[DGET]olivia小明
2781648
[DGET]ZyCkow
2058998
[DGET]John Cena789
1537627
"""

ASSIGNED_TEXT = """pupzz

英雄總戰鬥力: 52.7M
| DP ewien Q    li
ZyCkow

英雄總戰鬥力: 52.7M
| 同iii Q    E
E Ip

英雄總戰鬥力: 37.
ane? A   AA
"""


def test_parse_results_strips_tag_and_pairs_lines():
    rows = ocr.parse_text(RESULTS_TEXT, "results")
    assert [(r["name"], r["points"]) for r in rows] == [
        ("猪突猛进ing", 3956806), ("olivia小明", 2781648), ("ZyCkow", 2058998), ("John Cena789", 1537627)]


def test_parse_results_keeps_zero_point_members():
    rows = ocr.parse_text("[DGET]Zero\n0\n[DGET]Oli\nO\n[DGET]Bob\n1000", "results")
    assert [(r["name"], r["points"]) for r in rows] == [("Zero", 0), ("Oli", 0), ("Bob", 1000)]


def test_parse_assigned_skips_cut_off_row():
    rows = ocr.parse_text(ASSIGNED_TEXT, "assigned", "Slot 2")
    assert [(r["name"], r["slot"], r["power"]) for r in rows] == [
        ("pupzz", "Slot 2", 52_700_000), ("ZyCkow", "Slot 2", 52_700_000)]


def test_assigned_restores_dropped_decimal_point():
    rows = ocr.parse_text("Bob\n英雄總戰鬥力: 819M\nCy\n英雄總戰鬥力: 79.0M", "assigned", "Team B")
    assert [r["power"] for r in rows] == [81_900_000, 79_000_000]


def test_power_line_survives_icon_noise_and_digit_misreads():
    text = "\n".join(["Bob", "英雄總戰鬥力: 79.0Mー", "Cy", "英雄總戰鬥力: 67.3M八", "Di", "英雄總戰鬥力: 5z7M・",
                      "Ed", "英雄總戰鬥力: 37."])  # the last card is cut off: no unit, no row
    rows = ocr.parse_text(text, "assigned", "T")
    assert [(r["name"], r["power"]) for r in rows] == [("Bob", 79_000_000), ("Cy", 67_300_000), ("Di", 52_700_000)]


def test_slots_are_told_apart_by_time_earlier_is_first():
    rows = lambda *labels: [{"name": f"m{i}", "slot_label": t, "power": 1} for i, t in enumerate(labels)]
    teams = ["Team A", "Team B"]
    got = ocr.resolve_slots(rows("2026-11-21 09:00", "2026-11-20 19:00", "2026-11-21 09:00"), teams)
    assert [r["choices"] for r in got] == [["Team B"], ["Team A"], ["Team B"]]  # the day counts, not just the clock time
    # a time seen only on a cut-off card still completes the pair
    got = ocr.resolve_slots(rows("2026-11-21 09:00"), teams, seen=["2026-11-20 19:00", "2026-11-21 09:00"])
    assert got[0]["choices"] == ["Team B"]
    # a misread time goes to the closest real one; a third, unrelated time is left for the user
    got = ocr.resolve_slots(rows("2026-11-21 09:00", "2026-11-20 19:00", "2026-11-20 19:00", "2026-11-2I 09:00", "1999-01-01 00:00"), teams)
    assert [r["choices"] for r in got] == [["Team B"], ["Team A"], ["Team A"], ["Team B"], []]


def test_single_slot_time_falls_back_to_the_chosen_team_or_the_time():
    teams = ["Team A", "Team B"]
    only = lambda: [{"name": "m", "slot_label": "2026-11-21 09:00", "power": 1}]
    assert ocr.resolve_slots(only(), teams, "Team B")[0]["choices"] == ["Team B"]
    assert ocr.resolve_slots(only(), teams)[0]["choices"] == ["2026-11-21 09:00"]  # visible in the review table
    assert ocr.resolve_slots([{"name": "m", "slot_label": "", "power": 1}], teams)[0]["choices"] == []


def test_dedupe_overlapping_screenshots():
    first = ocr.parse_text("[DGET]Alice\n500\n[DGET]Bob\n400\n", "results")
    second = ocr.parse_text("[DGET]alice\n500\n[DGET]Carol\n300\n", "results")
    rows = store.dedupe_rows("results", first + second)
    assert [r["name"] for r in rows] == ["Alice", "Bob", "Carol"]


def test_similar_names_differing_in_digits_stay_separate():
    assert store.same_name("Alexander", "Alexandsr")
    assert not store.same_name("Alexander1", "Alexander2")


def test_import_applications_and_reset():
    members = []
    store.import_applications(members, [{"name": "Alexander", "power": 5, "choices": ["Team A"]}])
    store.import_applications(members, [{"name": "Alexandsr", "power": 0, "choices": ["Team B", "Team A"]}])
    # names match exactly, so the typo'd name becomes a separate member (merged by hand later)
    assert members == [{"name": "Alexander", "rank": "R1", "power": 5, "choices": ["Team A"]},
                       {"name": "Alexandsr", "rank": "R1", "power": 0, "choices": ["Team B", "Team A"]}]
    store.reset_week(members)
    assert members[0]["choices"] == []


# ---------- Google Sheets export ----------

def test_sheets_tabs_filter_and_sort():
    members = [
        mem("r5", "R5", power=10_000_000, choices=["A"]),
        mem("r4", "R4", power=20_000_000, choices=["A"]),
        *[mem(f"p{i}", power=100_000_000 - i * 1_000_000, choices=["A"]) for i in range(6)],  # the power picks
        *[mem(f"v{i}", power=1_000_000, vs=90 - i, choices=["A"]) for i in range(6)],  # the VS picks
        {**mem("g1", power=50_000_000, choices=["A"]), "last_choices": ["A"]},  # applied, no team
        mem("g2", power=40_000_000, choices=["A"]),                            # no last application
        {**mem("g3", power=30_000_000, choices=["A"]), "last_slot": "B", "last_role": "main", "points": 100},
        {**mem("g4", power=20_000_000, choices=["A"]), "last_slot": "B", "last_role": "sub", "points": 0},
        mem("none", "R5", power=99_000_000, choices=[]),  # not applying: excluded everywhere
    ]
    tabs, merits = sheets.build_sheets(members, ["A", "B"], {})
    assert tabs["A only"][0] == ["Name", "Rank", "Power (M)", "VS score", "Applied team", "Last applied team",
                                 "Last team", "Points"]
    # R5/R4 on top; N = 12 - 2 = 10: the top-5 power and top-5 VS; then the rotation groups, each by power
    assert [r[0] for r in tabs["A only"][1:]] == \
        ["r5", "r4", "p0", "p1", "p2", "p3", "p4", "v0", "v1", "v2", "v3", "v4",
         "g1", "p5", "g2", "v5", "g3", "g4"]
    assert merits["A only"] == {"p0", "p1", "p2", "p3", "p4", "v0", "v1", "v2", "v3", "v4"}
    assert sheets.ranges_for(tabs["A only"], merits["A only"]) == \
        [f"A{i}:H{i}" for i in range(4, 14)]  # the merit rows (after the two leaders) get the light blue fill
    assert tabs["A only"][1] == ["r5", "R5", 10.0, 0, "A", "", "", "-"]  # the unified columns
    assert tabs["A only"][17] == ["g3", "R3", 30.0, 0, "A", "", "B (main)", 100]
    assert tabs["A only"][18] == ["g4", "R3", 20.0, 0, "A", "", "B (sub)", 0]
    assert tabs["B only"][1:] == [] and tabs["A & B"][1:] == []
    # the not-on-the-list tab: no merit split, leaders then the groups (no one has a last team here)
    assert [r[0] for r in tabs["Not on last week's list"][1:]] == \
        ["r5", "r4", "g1", "p0", "p1", "p2", "p3", "p4", "p5", "g2", "v0", "v1", "v2", "v3", "v4", "v5"]


def test_settings_keep_the_sheet_id():
    store.save_settings(A, {"slots": ["A"], "sheet": "  1Abc_123  "})
    assert store.get_settings(A)["sheet"] == "1Abc_123"


def test_sheets_endpoint(monkeypatch):
    c = login_client()
    assert c.post("/api/export-sheets").status_code == 422  # no spreadsheet configured yet
    c.put("/api/settings", json={"slots": ["A"], "sheet": "1Abc_123"})
    monkeypatch.setattr(sheets, "export_members",
                        lambda alliance: {"url": "https://docs.google.com/x", "count": 3})
    r = c.post("/api/export-sheets")
    assert r.status_code == 200 and r.json() == {"url": "https://docs.google.com/x", "count": 3}


def test_members_raw_sheet():
    members = [{**mem("r4a", "R4", power=81_900_000, choices=["A"]), "vs_score": 12, "points": 100,
                "last_slot": "B", "last_role": "sub", "last_choices": ["A"]},
               mem("plain", "R2", choices=[])]
    rows = sheets.build_raw_rows(members)
    assert rows[0] == ["Name", "Rank", "Power (M)", "VS score", "Applied teams", "Last applied teams",
                       "Last team", "Last role", "Points"]
    assert rows[1] == ["r4a", "R4", 81.9, 12, "A", "A", "B", "sub", 100]
    assert rows[2] == ["plain", "R2", 0.0, 0, "", "", "", "", ""]


def test_no_show_rows_are_marked_red():
    rows = [["Name", "Rank", "Power (M)", "Applied team", "Last team", "Points"],
            ["absent", "R3", 5.0, "A", "B (sub)", ""],      # on the list, no points -> red
            ["scored", "R3", 6.0, "A", "B (main)", 100],    # on the list, scored -> not red
            ["zero", "R3", 7.0, "A", "B (main)", 0],        # on the list, scored nothing -> red
            ["newbie", "R3", 8.0, "A", "", ""]]             # not on the list -> not red
    by_name = {"absent": {"last_role": "sub", "points": None},
               "scored": {"last_role": "main", "points": 100},
               "zero": {"last_role": "main", "points": 0},
               "newbie": {"last_role": "", "points": None}}
    assert sheets.no_show_ranges(rows, by_name) == ["A2:F2", "A4:F4"]


def test_assign_sheets_rows():
    history = {**hist("lead", ["A"]), **hist("sub1", ["B"])}
    group = {"main": [{**mem("lead", "R4", power=50_000_000, choices=["A"]), "spot": "merit"},
                      {**mem("rot", "R3", power=10_000_000, choices=["A"]), "spot": "rotation", "points": 100}],
             "sub": [mem("sub1", "R3", power=5_000_000, choices=["A"])]}
    rows = sheets.build_assign_rows(group, history)
    assert rows[0] == ["Name", "Power (M)", "Merit or rotation", "Last applied team", "Current applied team",
                       "Last points"]
    assert rows[1] == ["lead", 50.0, "merit", "A", "A", "-"]
    assert rows[2] == ["rot", 10.0, "rotation", "", "A", 100]
    assert rows[3] == ["sub1", 5.0, "rotation", "B", "A", "-"]  # subs are rotation spots
    assert rows[4] == ["Total (main)", 60.0, "", "", "", ""]
    assert rows[5] == ["Total (sub)", 5.0, "", "", "", ""]


def test_assign_sheets_endpoint(monkeypatch):
    c = login_client()
    assert c.post("/api/export-assign-sheets").status_code == 422  # no spreadsheet configured yet
    c.put("/api/settings", json={"slots": ["A"], "sheet": "1Abc_123"})
    monkeypatch.setattr(sheets, "export_assign",
                        lambda alliance: {"url": "https://docs.google.com/x", "count": 42})
    r = c.post("/api/export-assign-sheets")
    assert r.status_code == 200 and r.json() == {"url": "https://docs.google.com/x", "count": 42}


def test_battle_time_parsed_from_footer():
    from PIL import Image, ImageDraw, ImageFont
    fonts = [f for f in ("/System/Library/Fonts/Helvetica.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
             if Path(f).exists()]
    if not fonts:
        pytest.skip("no font installed")
    img = Image.new("RGB", (738, 1600), (230, 220, 210))
    font = ImageFont.truetype(fonts[0], 24)
    ImageDraw.Draw(img).text((270, 1405), "2026-11-14 10:30:02", font=font, fill=(110, 100, 95))
    assert ocr.read_battle_time(img) == "2026-11-14 10:30:02"


def test_results_are_stored_with_battle_time_and_window():
    store.import_results(A, "2026-11-14 10:30:02", [{"name": "Alice", "points": 100}, {"name": "Bob", "points": 50}])
    store.import_results(A, "2026-11-14 22:30:02", [{"name": "Carol", "points": 70}])  # other team, same event
    store.import_results(A, "2026-11-07 10:30:02", [{"name": "Alice", "points": 999}])  # a week earlier
    battles = {b["battle_time"]: b["current"] for b in store.get_battles(A)}
    assert battles == {"2026-11-14 22:30:02": True, "2026-11-14 10:30:02": True, "2026-11-07 10:30:02": False}
    points = {m["name"]: m["points"] for m in store.get_members(A)}
    assert points == {"Alice": 100, "Bob": 50, "Carol": 70}
    store.import_results(A, "2026-11-14 10:30:02", [{"name": "Alice", "points": 120}])  # re-import replaces
    assert {m["name"]: m["points"] for m in store.get_members(A)}["Alice"] == 120
    store.delete_battle(A, "2026-11-14 22:30:02")
    assert {m["name"]: m["points"] for m in store.get_members(A)}["Carol"] is None  # no longer in any battle


def test_zero_points_stay_zero_but_missing_results_are_none():
    store.import_results(A, "2026-11-14 10:30:02", [{"name": "Scored", "points": 100}, {"name": "Zero", "points": 0}])
    store.save_members(A, store.get_members(A) + [{"name": "Absent"}])
    points = {m["name"]: m["points"] for m in store.get_members(A)}
    assert points == {"Scored": 100, "Zero": 0, "Absent": None}


def test_last_team_override_wins_and_clears():
    store.import_results(A, "2026-11-14 10:30:02", [{"name": "Alice", "points": 100}])
    store.import_roster(A, "2026-11-14 10:30:02", "Team B", [{"name": "Alice", "role": "main"}])
    m = store.get_members(A)[0]
    assert (m["last_slot"], m["last_role"]) == ("Team B", "main")  # derived from the team list
    store.save_members(A, [{"name": "Alice", "last_slot": "Team A", "last_role": "sub"}])
    m = store.get_members(A)[0]
    assert (m["last_slot"], m["last_role"]) == ("Team A", "sub")  # a manual value wins
    store.save_members(A, [{"name": "Alice", "last_slot": "", "last_role": ""}])
    m = store.get_members(A)[0]
    assert (m["last_slot"], m["last_role"]) == ("", "")  # cleared by hand, not filled in again
    store.save_members(A, [{"name": "Alice"}])
    m = store.get_members(A)[0]
    assert (m["last_slot"], m["last_role"]) == ("", "")  # the manual change corrected the stored team list


def test_manual_last_team_fills_the_latest_battle_roster():
    store.import_results(A, "2026-12-05 10:30:02", [{"name": "Alice", "points": 100}])
    store.save_members(A, [{"name": "Alice", "last_slot": "Team B", "last_role": "main"},
                           {"name": "Bob", "last_slot": "Team B", "last_role": "sub"},
                           {"name": "Carol"}])  # untouched: no roster row
    assert store.get_battles(A)[0]["roster"] == {"team": "Team B", "main": 1, "sub": 1}
    store.save_members(A, store.get_members(A))  # a plain save keeps the filled-in list
    assert store.get_battles(A)[0]["roster"] == {"team": "Team B", "main": 1, "sub": 1}
    # clearing a member's team removes their row from the list
    alice = [m for m in store.get_members(A) if m["name"] == "Alice"]
    store.save_members(A, [{**alice[0], "last_slot": "", "last_role": ""}])
    assert store.get_battles(A)[0]["roster"] == {"team": "Team B", "main": 0, "sub": 1}


def test_manual_last_team_without_a_battle_is_kept_quietly():
    store.save_members(A, [{"name": "Alice", "last_slot": "X", "last_role": "main"}])
    assert store.get_battles(A) == []  # no battle to attach the list to
    m = store.get_members(A)[0]
    assert (m["last_slot"], m["last_role"]) == ("X", "main")  # the manual value itself is kept


def test_saving_shown_cells_does_not_freeze_the_derived_team():
    store.import_results(A, "2026-11-14 10:30:02", [{"name": "Alice", "points": 100}])
    store.import_roster(A, "2026-11-14 10:30:02", "Team B", [{"name": "Alice", "role": "main"}])
    store.save_members(A, store.get_members(A))  # the page sends every shown cell on each save
    store.delete_battle(A, "2026-11-14 10:30:02")
    store.import_results(A, "2026-11-14 22:30:02", [{"name": "Alice", "points": 10}])
    store.import_roster(A, "2026-11-14 22:30:02", "Team A", [{"name": "Alice", "role": "sub"}])
    m = store.get_members(A)[0]
    assert (m["last_slot"], m["last_role"]) == ("Team A", "sub")  # still derived, not frozen


def test_imports_replace_manual_last_team():
    store.import_results(A, "2026-11-14 10:30:02", [{"name": "Alice", "points": 100}])
    store.save_members(A, [{"name": "Alice", "last_slot": "Team B", "last_role": "main"}])
    store.import_roster(A, "2026-11-14 10:30:02", "Team A", [{"name": "Alice", "role": "sub"}])
    m = store.get_members(A)[0]
    assert (m["last_slot"], m["last_role"]) == ("Team A", "sub")  # the import brought fresh data


def test_merge_keeps_a_manual_last_team():
    store.save_members(A, [{"name": "a1", "last_slot": "Team B", "last_role": "main"}, {"name": "a2"}])
    store.merge_members(A, ["a1", "a2"], "a1")
    m = store.get_members(A)[0]
    assert (m["last_slot"], m["last_role"]) == ("Team B", "main")


def test_existing_members_table_gains_last_team_columns(tmp_path, monkeypatch):
    import sqlite3
    path = str(tmp_path / "old.db")
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE members (alliance TEXT COLLATE NOCASE NOT NULL, name TEXT, rank TEXT, power INTEGER,
                              choices TEXT, PRIMARY KEY (alliance, name));
        INSERT INTO members VALUES ('DGET', 'Alice', 'R1', 1, '[]');
    """)
    con.commit()
    con.close()
    monkeypatch.setattr(store, "DB_PATH", path)
    m = store.get_members("DGET")[0]
    assert (m["last_slot"], m["last_role"]) == ("", "")  # old rows derive until edited


def test_renaming_member_keeps_results():
    store.import_results(A, "2026-11-14 10:30:02", [{"name": "pR2Y", "points": 2001341}])
    members = store.get_members(A)
    members[0]["orig_name"], members[0]["name"] = "pR2Y", "ψ魔靈Ψ"
    store.save_members(A, members)
    assert [(m["name"], m["points"]) for m in store.get_members(A)] == [("ψ魔靈Ψ", 2001341)]


def test_bad_battle_time_rejected():
    with pytest.raises(ValueError):
        store.import_results(A, "yesterday", [{"name": "Alice", "points": 1}])


def test_roster_is_attached_to_an_existing_battle():
    with pytest.raises(LookupError):
        store.import_roster(A, "2026-11-14 10:30:02", "Team B", [{"name": "Bob", "role": "main"}])
    store.import_results(A, "2026-11-14 10:30:02", [{"name": "Alice", "points": 100}])
    store.import_roster(A, "2026-11-14 10:30:02", "Team B", [
        {"name": "Alice", "role": "main", "rank": "R4", "power": 5_000_000},
        {"name": "Bob", "role": "sub", "power": 3_000_000},
        {"name": "Cy", "role": ""},  # not in this team
    ])
    members = {m["name"]: m for m in store.get_members(A)}
    assert set(members) == {"Alice", "Bob"}
    assert (members["Alice"]["rank"], members["Alice"]["power"]) == ("R4", 5_000_000)
    assert (members["Alice"]["last_slot"], members["Alice"]["last_role"]) == ("Team B", "main")
    assert members["Bob"]["last_slot"] == "Team B" and members["Bob"]["points"] is None  # on the list, not in the results
    battle = store.get_battles(A)[0]
    assert battle["roster"] == {"team": "Team B", "main": 1, "sub": 1}


def test_old_battle_roster_does_not_count_and_follows_renames():
    store.import_results(A, "2026-11-07 10:30:02", [{"name": "Old", "points": 1}])
    store.import_roster(A, "2026-11-07 10:30:02", "Team A", [{"name": "Old", "role": "main"}])
    store.import_results(A, "2026-11-14 10:30:02", [{"name": "New", "points": 1}])
    assert {m["name"]: m["last_slot"] for m in store.get_members(A)} == {"Old": "", "New": ""}  # a week old
    members = store.get_members(A)
    old = next(m for m in members if m["name"] == "Old")
    old["orig_name"], old["name"] = "Old", "Older"
    store.save_members(A, members)  # the shown cells are derived, so nothing is frozen
    store.delete_battle(A, "2026-11-14 10:30:02")  # the old battle is now the latest, so its roster counts
    assert {m["name"]: m["last_slot"] for m in store.get_members(A) if m["name"] == "Older"} == {"Older": "Team A"}


def test_delete_battle_removes_roster_and_clear_roster_keeps_results():
    store.import_results(A, "2026-11-14 10:30:02", [{"name": "Alice", "points": 100}])
    store.import_roster(A, "2026-11-14 10:30:02", "Team A", [{"name": "Alice", "role": "main"}])
    store.delete_roster(A, "2026-11-14 10:30:02")
    assert store.get_battles(A)[0]["roster"] is None and store.get_members(A)[0]["points"] == 100
    store.import_roster(A, "2026-11-14 10:30:02", "Team A", [{"name": "Alice", "role": "main"}])
    store.delete_battle(A, "2026-11-14 10:30:02")
    assert store.get_battles(A) == []


def test_merge_members_moves_history_and_combines_fields():
    # One real player recognised as "pR2Y" in one place and "ψ魔靈Ψ" in another; a different member for contrast.
    store.save_members(A, [
        {"name": "pR2Y", "rank": "R1", "power": 5, "choices": ["Team A"]},
        {"name": "ψ魔靈Ψ", "rank": "R4", "power": 9, "choices": ["Team B", "Team A"]},
        {"name": "Other", "rank": "R2", "power": 1, "choices": []},
    ])
    store.import_results(A, "2026-11-14 10:30:02", [{"name": "pR2Y", "points": 2001341}])
    store.import_results(A, "2026-11-14 22:30:02", [{"name": "ψ魔靈Ψ", "points": 7}, {"name": "Other", "points": 3}])
    store.import_roster(A, "2026-11-14 10:30:02", "Team A", [{"name": "pR2Y", "role": "sub"}])
    store.import_roster(A, "2026-11-14 22:30:02", "Team B", [{"name": "ψ魔靈Ψ", "role": "main"}])

    store.merge_members(A, ["pR2Y", "ψ魔靈Ψ"], "ψ魔靈Ψ")
    members = {m["name"]: m for m in store.get_members(A)}
    assert set(members) == {"ψ魔靈Ψ", "Other"}
    merged = members["ψ魔靈Ψ"]
    assert (merged["rank"], merged["power"], merged["choices"]) == ("R4", 9, ["Team B", "Team A"])
    assert merged["points"] == 2001341 + 7 and merged["last_slot"] == "Team B"  # both battles are current
    assert {b["battle_time"]: b["roster"]["main"] for b in store.get_battles(A)} == {
        "2026-11-14 10:30:02": 0, "2026-11-14 22:30:02": 1}
    assert members["Other"]["points"] == 3


def test_merge_into_a_new_name_and_same_battle_conflict():
    store.save_members(A, [{"name": "a1", "rank": "R1", "power": 1, "choices": []},
                        {"name": "a2", "rank": "R1", "power": 1, "choices": []}])
    store.import_results(A, "2026-11-14 10:30:02", [{"name": "a1", "points": 10}, {"name": "a2", "points": 30}])
    store.import_roster(A, "2026-11-14 10:30:02", "Team A", [{"name": "a1", "role": "sub"}, {"name": "a2", "role": "main"}])
    store.merge_members(A, ["a1", "a2"], "Alice")
    assert [(m["name"], m["points"], m["last_role"]) for m in store.get_members(A)] == [("Alice", 30, "main")]


def test_merge_rejects_bad_requests():
    store.save_members(A, [{"name": "a1"}, {"name": "a2"}, {"name": "b"}])
    with pytest.raises(ValueError):
        store.merge_members(A, ["a1"], "a1")  # needs two
    with pytest.raises(ValueError):
        store.merge_members(A, ["a1", "a2"], "b")  # name belongs to an unselected member
    with pytest.raises(LookupError):
        store.merge_members(A, ["a1", "ghost"], "a1")
    assert {m["name"] for m in store.get_members(A)} == {"a1", "a2", "b"}


def test_api_roundtrip():
    c = login_client()
    c.put("/api/settings", json={"slots": ["A", "B"], "main": 1, "sub": 0, "mode": "attendance"})
    c.put("/api/members", json={"members": [
        {"name": "m1", "rank": "R1", "power": 1, "choices": ["A"]},
        {"name": "m2", "rank": "R4", "power": 1, "choices": ["A", "B"]},
    ]})
    bt = "2026-11-14 10:30:02"
    roster = {"kind": "assigned", "battle_time": bt, "team": "A", "rows": [{"name": "m1", "role": "main"}]}
    assert c.post("/api/import", json=roster).status_code == 400  # no results for that battle yet
    r = c.post("/api/import", json={"kind": "results", "battle_time": bt, "rows": [{"name": "m1", "points": 10}]}).json()
    assert r["battles"][0]["battle_time"] == bt
    assert c.post("/api/import", json={"kind": "results", "battle_time": "", "rows": []}).status_code == 400
    r = c.post("/api/import", json=roster).json()
    assert r["battles"][0]["roster"] == {"team": "A", "main": 1, "sub": 0}
    r = c.post("/api/assign").json()
    # m1 is A-only; m2 signed up for both, so the balancing puts them on the empty team B
    assert [m["name"] for m in r["slots"]["A"]["main"]] == ["m1"] and r["slots"]["A"]["sub"] == []
    assert [m["name"] for m in r["slots"]["B"]["main"]] == ["m2"] and r["slots"]["B"]["main"][0]["spot"] == "merit"
    assert r["unassigned"] == []
    assert c.get("/").status_code == 200
    assert c.delete(f"/api/battles/{bt}/roster").json()["battles"][0]["roster"] is None
    assert c.delete(f"/api/battles/{bt}").json()["battles"] == []

    c.put("/api/members", json={"members": [{"name": "x1"}, {"name": "x2"}]})
    r = c.post("/api/members/merge", json={"names": ["x1", "x2"], "final_name": "x"})
    assert [m["name"] for m in r.json()["members"]] == ["x"]
    assert c.post("/api/members/merge", json={"names": ["x", "nobody"], "final_name": "x"}).status_code == 404
    assert c.post("/api/members/merge", json={"names": ["x"], "final_name": "x"}).status_code == 400


# ---------- accounts and login ----------

def test_api_and_pages_need_login():
    c = TestClient(app)
    for method, path in (("get", "/api/state"), ("put", "/api/members"), ("post", "/api/assign"),
                         ("post", "/api/ocr?kind=results"), ("get", "/api/me"), ("get", "/api/admin/users")):
        assert getattr(c, method)(path).status_code in (401, 422), path
    assert c.get("/api/state").status_code == 401
    assert "Log in" in c.get("/").text and "Members" not in c.get("/").text
    assert c.get("/api/auth/info").json() == {"has_users": False}
    assert c.get("/admin", follow_redirects=False).status_code in (302, 307)


def test_login_logout_and_session_cookie():
    auth.create_user("Alice", "secret-pass-1", A)
    c = TestClient(app)
    assert c.post("/api/login", json={"username": "alice", "password": "wrong"}).status_code == 401
    assert c.post("/api/login", json={"username": "nobody", "password": "secret-pass-1"}).status_code == 401
    r = c.post("/api/login", json={"username": "ALICE", "password": "secret-pass-1"})  # case-insensitive name
    assert r.json() == {"username": "Alice", "is_admin": False, "alliance": A}
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" not in cookie
    assert "Members" in c.get("/").text and c.get("/api/state").status_code == 200
    token = c.cookies.get("session")
    assert c.post("/api/logout").status_code == 200
    assert c.get("/api/state").status_code == 401
    c.cookies.set("session", token)  # a stolen copy of the old cookie no longer works
    assert c.get("/api/state").status_code == 401


def test_cookie_is_secure_behind_https_proxy():
    auth.create_user("Alice", "secret-pass-1", A)
    r = TestClient(app).post("/api/login", json={"username": "Alice", "password": "secret-pass-1"},
                             headers={"x-forwarded-proto": "https"})
    assert "secure" in r.headers["set-cookie"].lower()


def test_expired_session_is_rejected():
    c = login_client()
    with store.connect() as con:
        con.execute("UPDATE sessions SET expires_at = 1")
    assert c.get("/api/state").status_code == 401


def test_login_is_throttled_after_repeated_failures():
    auth.create_user("Alice", "secret-pass-1", A)
    c = TestClient(app)
    for _ in range(auth.MAX_FAILS):
        assert c.post("/api/login", json={"username": "Alice", "password": "nope"}).status_code == 401
    assert c.post("/api/login", json={"username": "Alice", "password": "secret-pass-1"}).status_code == 429


def test_passwords_are_hashed_not_stored():
    auth.create_user("Alice", "secret-pass-1", A)
    stored = auth.get_user("Alice")["password_hash"]
    assert "secret-pass-1" not in stored and auth.verify_password("secret-pass-1", stored)
    assert not auth.verify_password("secret-pass-2", stored) and not auth.verify_password("x", "garbage")


def test_account_rules():
    for bad in ("ab", "has space", "x" * 40):
        with pytest.raises(ValueError):
            auth.create_user(bad, "longenough1", A)
    with pytest.raises(ValueError):
        auth.create_user("okname", "short", A)
    auth.create_user("okname", "longenough1", A)
    with pytest.raises(ValueError):
        auth.create_user("OKNAME", "longenough1", A)  # duplicate ignoring case


def test_members_cannot_use_admin_endpoints():
    login_client()  # an admin exists
    c = login_client("member1", "member-pass-1", is_admin=False)
    assert c.get("/api/state").status_code == 200  # a plain account can do everything in the assistant
    assert c.get("/api/admin/users").status_code == 403
    assert c.post("/api/admin/users", json={"username": "evil1", "password": "longenough1", "alliance": A}).status_code == 403
    assert c.get("/admin", follow_redirects=False).status_code in (302, 307)


def test_admin_manages_accounts():
    c = login_client()
    r = c.post("/api/admin/users", json={"username": "bob", "password": "bob-pass-123", "alliance": A})
    assert [(u["username"], u["is_admin"]) for u in r.json()] == [("admin1", True), ("bob", False)]
    assert c.post("/api/admin/users", json={"username": "BOB", "password": "bob-pass-123", "alliance": A}).status_code == 400
    assert c.post("/api/admin/users", json={"username": "carl", "password": "short", "alliance": A}).status_code == 400

    bob = TestClient(app)
    assert bob.post("/api/login", json={"username": "bob", "password": "bob-pass-123"}).status_code == 200
    c.put("/api/admin/users/bob", json={"password": "new-pass-456"})  # reset signs bob out everywhere
    assert bob.get("/api/state").status_code == 401
    assert bob.post("/api/login", json={"username": "bob", "password": "bob-pass-123"}).status_code == 401
    assert bob.post("/api/login", json={"username": "bob", "password": "new-pass-456"}).status_code == 200

    assert {u["username"]: u["is_admin"] for u in c.put("/api/admin/users/bob", json={"is_admin": True}).json()}["bob"]
    assert c.put("/api/admin/users/ghost", json={"is_admin": True}).status_code == 404
    assert c.delete("/api/admin/users/bob").status_code == 200
    assert bob.get("/api/state").status_code == 401  # deleted accounts lose their sessions
    assert [u["username"] for u in c.get("/api/admin/users").json()] == ["admin1"]


def test_admin_cannot_lock_everyone_out():
    c = login_client()
    assert c.delete("/api/admin/users/admin1").status_code == 400
    assert c.put("/api/admin/users/admin1", json={"is_admin": False}).status_code == 400
    c.post("/api/admin/users", json={"username": "second", "password": "second-pass1", "alliance": A, "is_admin": True})
    auth.set_admin("second", False)  # fine while another admin remains
    with pytest.raises(ValueError):
        auth.set_admin("admin1", False)  # would leave no admin


def test_change_own_password():
    c = login_client("alice", "old-password-1", is_admin=False)
    other_device = TestClient(app)
    other_device.post("/api/login", json={"username": "alice", "password": "old-password-1"})
    assert c.post("/api/me/password", json={"current": "bad", "new": "new-password-1"}).status_code == 400
    assert c.post("/api/me/password", json={"current": "old-password-1", "new": "short"}).status_code == 400
    assert c.post("/api/me/password", json={"current": "old-password-1", "new": "new-password-1"}).status_code == 200
    assert c.get("/api/state").status_code == 200  # this device stays signed in
    assert other_device.get("/api/state").status_code == 401  # other devices are signed out
    assert TestClient(app).post("/api/login", json={"username": "alice", "password": "old-password-1"}).status_code == 401


def test_manage_cli(monkeypatch, capsys):
    monkeypatch.setattr(manage.getpass, "getpass", lambda prompt="": "cli-password-1")
    manage.main(["add-user", "root", "--alliance", A, "--admin"])
    manage.main(["add-user", "helper", "--alliance", A])
    manage.main(["list-users"])
    assert f"root  (admin)  [{A}]" in capsys.readouterr().out
    manage.main(["set-password", "helper"])
    with pytest.raises(SystemExit):
        manage.main(["add-user", "root", "--alliance", A])  # already exists
    assert auth.verify_password("cli-password-1", auth.get_user("helper")["password_hash"])


# ---------- alliances ----------

B = "Other Alliance"


def import_battle(c, bt="2026-11-14 10:30:02", name="Alice", points=100):
    return c.post("/api/import", json={"kind": "results", "battle_time": bt, "rows": [{"name": name, "points": points}]})


def test_alliances_cannot_see_or_change_each_others_data():
    a = login_client("usera", "pass-for-a-1", is_admin=False, alliance=A)
    b = login_client("userb", "pass-for-b-1", is_admin=False, alliance=B)
    a.put("/api/members", json={"members": [{"name": "Alice", "rank": "R4", "power": 5}]})
    a.put("/api/settings", json={"slots": ["Early", "Late"], "main": 3, "sub": 1, "mode": "power"})
    import_battle(a)

    state_b = b.get("/api/state").json()
    assert state_b["members"] == [] and state_b["battles"] == []
    assert state_b["settings"]["slots"] == ["A", "B"] and state_b["settings"]["main"] == 20  # defaults
    assert a.get("/api/state").json()["settings"]["slots"] == ["Early", "Late"]

    # the same names and battle time can exist independently in both alliances
    b.put("/api/members", json={"members": [{"name": "Alice", "rank": "R1", "power": 1}]})
    import_battle(b, points=7)
    assert [(m["rank"], m["points"]) for m in a.get("/api/state").json()["members"]] == [("R4", 100)]
    assert [(m["rank"], m["points"]) for m in b.get("/api/state").json()["members"]] == [("R1", 7)]

    # B cannot delete, clear or merge A's things
    b.delete("/api/battles/2026-11-14 10:30:02")
    b.post("/api/reset-week")
    assert b.post("/api/members/merge", json={"names": ["Alice", "Bob"], "final_name": "Alice"}).status_code == 404
    assert [b_["points"] for b_ in a.get("/api/state").json()["members"]] == [100]
    assert len(a.get("/api/state").json()["battles"]) == 1 and b.get("/api/state").json()["battles"] == []
    # assignment only uses the caller's members
    assert [m["name"] for g in a.post("/api/assign").json()["slots"].values() for m in g["main"]] == []  # nobody applied


def test_alliance_names_ignore_case_and_spacing():
    assert store.normalize_alliance("  My   Alliance ") == "My Alliance"
    for bad in ("", "   ", "a/b", "x" * 41):
        with pytest.raises(ValueError):
            store.normalize_alliance(bad)
    store.save_members("DGET", [{"name": "Alice"}])
    assert [m["name"] for m in store.get_members("dget")] == ["Alice"]
    auth.create_user("first", "longenough1", "DGET")
    auth.create_user("second", "longenough1", "dget")
    assert {u["alliance"] for u in auth.list_users()} == {"DGET"}  # one spelling per alliance


def test_data_from_before_alliances_moves_to_the_default_alliance(tmp_path, monkeypatch):
    import sqlite3
    path = str(tmp_path / "legacy.db")
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE members (name TEXT PRIMARY KEY, rank TEXT, power INTEGER, choices TEXT, last_slot TEXT, points INTEGER);
        CREATE TABLE results (battle_time TEXT, name TEXT, points INTEGER, PRIMARY KEY (battle_time, name));
        CREATE TABLE rosters (battle_time TEXT, name TEXT, team TEXT, role TEXT, PRIMARY KEY (battle_time, name));
        CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT);
        CREATE TABLE users (username TEXT PRIMARY KEY COLLATE NOCASE, password_hash TEXT, is_admin INTEGER, created_at INTEGER);
        CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, username TEXT, expires_at INTEGER);
        INSERT INTO members VALUES ('Alice', 'R4', 5, '["Team A"]', '', 0);
        INSERT INTO results VALUES ('2026-11-14 10:30:02', 'Alice', 100);
        INSERT INTO rosters VALUES ('2026-11-14 10:30:02', 'Alice', 'Team A', 'main');
        INSERT INTO settings VALUES (1, '{"slots": ["Early"], "main": 5, "sub": 2, "mode": "power"}');
        INSERT INTO users VALUES ('oldadmin', 'x', 1, 1);
    """)
    con.commit()
    con.close()
    monkeypatch.setattr(store, "DB_PATH", path)

    d = store.DEFAULT_ALLIANCE
    assert [(m["name"], m["rank"], m["points"], m["last_slot"]) for m in store.get_members(d)] == [("Alice", "R4", 100, "Team A")]
    assert store.get_settings(d)["slots"] == ["Early"] and store.get_battles(d)[0]["roster"]["main"] == 1
    assert [(u["username"], u["alliance"]) for u in auth.list_users()] == [("oldadmin", d)]
    assert store.get_members("Someone else") == []
    store.rename_alliance(d, "DGET")  # how the owner gives the old data its real name
    assert [m["name"] for m in store.get_members("DGET")] == ["Alice"] and store.get_members(d) == []
    assert auth.list_users()[0]["alliance"] == "DGET"


def test_admin_assigns_alliances_and_accounts_see_only_their_own():
    admin = login_client("boss", "boss-pass-123", is_admin=True, alliance=A)
    import_battle(admin, name="Mine")
    assert admin.post("/api/admin/users", json={"username": "other1", "password": "other-pass-1", "alliance": ""}).status_code == 400
    r = admin.post("/api/admin/users", json={"username": "other1", "password": "other-pass-1", "alliance": B})
    assert {(u["username"], u["alliance"]) for u in r.json()} == {("boss", A), ("other1", B)}
    other = TestClient(app)
    assert other.post("/api/login", json={"username": "other1", "password": "other-pass-1"}).json()["alliance"] == B
    assert other.get("/api/state").json()["members"] == []
    assert other.get("/api/me").json()["alliance"] == B

    # moving the account to another alliance takes effect on its existing session
    admin.put("/api/admin/users/other1", json={"alliance": A})
    assert [m["name"] for m in other.get("/api/state").json()["members"]] == ["Mine"]
    assert admin.put("/api/admin/users/ghost", json={"alliance": A}).status_code == 404
    assert admin.put("/api/admin/users/other1", json={"alliance": "a/b"}).status_code == 400


def test_admin_lists_and_renames_alliances():
    admin = login_client("boss", "boss-pass-123", is_admin=True, alliance=A)
    admin.post("/api/admin/users", json={"username": "other1", "password": "other-pass-1", "alliance": B})
    import_battle(admin, name="Mine")
    assert [(a["name"], a["accounts"], a["members"]) for a in admin.get("/api/admin/alliances").json()] == [
        (B, 1, 0), (A, 1, 1)]

    r = admin.put(f"/api/admin/alliances/{A}", json={"new_name": "Renamed"})
    assert r.status_code == 200 and {u["alliance"] for u in r.json()["users"] if u["username"] == "boss"} == {"Renamed"}
    assert [m["name"] for m in admin.get("/api/state").json()["members"]] == ["Mine"]  # data followed the rename
    assert admin.get("/api/me").json()["alliance"] == "Renamed"
    assert admin.put("/api/admin/alliances/Renamed", json={"new_name": B.upper()}).status_code == 400  # would merge
    assert admin.put("/api/admin/alliances/Nope", json={"new_name": "X"}).status_code == 404
    assert admin.put("/api/admin/alliances/Renamed", json={"new_name": "renamed"}).status_code == 200  # case change ok


def test_plain_accounts_cannot_manage_alliances():
    login_client("boss", "boss-pass-123", is_admin=True)
    member = login_client("plain1", "plain-pass-12", is_admin=False)
    assert member.get("/api/admin/alliances").status_code == 403
    assert member.put(f"/api/admin/alliances/{A}", json={"new_name": "Mine now"}).status_code == 403


def test_cli_alliance_commands(monkeypatch, capsys):
    monkeypatch.setattr(manage.getpass, "getpass", lambda prompt="": "cli-password-1")
    manage.main(["add-user", "root", "--alliance", "Old Name", "--admin"])
    manage.main(["rename-alliance", "Old Name", "New Name"])
    manage.main(["list-users"])
    assert "root  (admin)  [New Name]" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        manage.main(["rename-alliance", "Nope", "X"])
    with pytest.raises(SystemExit):
        manage.main(["add-user", "x1x", "--alliance", "a/b"])


# ---------- real screenshots (need rapidocr) ----------

import importlib.util  # noqa: E402
import io  # noqa: E402
from pathlib import Path  # noqa: E402

from PIL import Image  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
needs_ocr = pytest.mark.skipif(
    importlib.util.find_spec("rapidocr") is None,
    reason="rapidocr is required")

# (width factor, vertical padding) - different phones: other resolutions and other aspect ratios
SIZES = {"as saved": None, "1.5x larger": (1.5, None), "0.75x smaller": (0.75, None),
         "taller screen": (1, "taller"), "shorter screen": (1, "shorter")}


def screenshot(name, size="as saved"):
    img = Image.open(FIXTURES / name).convert("RGB")
    if SIZES[size]:
        factor, shape = SIZES[size]
        if factor != 1:
            img = img.resize((int(img.width * factor), int(img.height * factor)), Image.LANCZOS)
        if shape == "taller":
            padded = Image.new("RGB", (img.width, img.height + 500), (20, 24, 40))
            padded.paste(img, (0, 320))
            img = padded
        elif shape == "shorter":
            img = img.crop((0, 200, img.width, img.height - 160))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


@needs_ocr
@pytest.mark.parametrize("size", SIZES)
def test_results_screenshot_any_size(size):
    page = ocr.read_screenshot(screenshot("type3_results.png", size), "results")
    assert page["battle_time"] == "2026-11-14 10:30:02"
    assert [r["points"] for r in page["rows"]] == [
        3956806, 2781648, 2395428, 2260001, 2058998, 2001341, 1537627, 1350414, 1168424]
    names = [r["name"] for r in page["rows"]]
    assert names[0] == "猪突猛进ing" and "东方虎3" in names and "John Cena789" in names  # tags stripped, CJK read


@needs_ocr
@pytest.mark.parametrize("size", SIZES)
def test_team_list_screenshots_any_size(size):
    top = ocr.read_screenshot(screenshot("type2_team_list_r4_r5.png", size), "assigned", "Team B")
    rest = ocr.read_screenshot(screenshot("type2_team_list_r3.png", size), "assigned", "Team B", top["rank"])
    got = {(r["rank"], r["role"], r["power"]) for r in top["rows"] + rest["rows"]}
    # rank comes from the group header (carried onto the next page), role from the B badge column
    expected = {("R4", "main", 81_900_000), ("R4", "main", 79_000_000), ("R4", "sub", 67_300_000),
                ("R3", "main", 52_700_000), ("R3", "sub", 43_200_000)}
    assert len(expected - got) <= (1 if size == "shorter screen" else 0), got  # one digit misread is tolerated there
    assert top["rank"] == "R4" and rest["rank"] == "R3"


@needs_ocr
@pytest.mark.parametrize("size", SIZES)
def test_application_screenshot_any_size(size):
    page = ocr.read_screenshot(screenshot("type1_applications.png", size), "applications")
    # only the card with a red 請求出戰 tag is an applicant; the other applicant's card is cut off
    assert [(r["name"][:3], r["power"], r["rank"], r["slot_label"]) for r in page["rows"]] == [
        ("Jin", 70_700_000, "R3", "2026-11-21 09:00")]
    assert sorted(page["slot_labels"]) == ["2026-11-20 19:00", "2026-11-21 09:00"]
    rows = ocr.resolve_slots(page["rows"], ["Team A", "Team B"], seen=page["slot_labels"])
    assert rows[0]["choices"] == ["Team B"]  # the later of the two times


@needs_ocr
def test_japanese_names_are_read():
    from PIL import ImageDraw, ImageFont
    fonts = [f for f in ("/System/Library/Fonts/ヒラギノ角ゴシック W7.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc")
             if Path(f).exists()]
    if not fonts:
        pytest.skip("no Japanese font installed")
    big, small = ImageFont.truetype(fonts[0], 28), ImageFont.truetype(fonts[0], 22)
    img = Image.new("RGB", (738, 1600), (60, 66, 90))
    draw = ImageDraw.Draw(img)
    names = ["ゆうたろう", "サクラ", "田中たろう"]
    for i, name in enumerate(names):
        y = 470 + i * 108
        draw.rectangle((36, y - 6, 700, y + 84), fill=(228, 218, 208))
        draw.text((295, y + 6), f"[DGET]{name}", font=big, fill=(40, 40, 50))
        draw.text((295, y + 46), str(3_000_000 - i), font=small, fill=(110, 100, 95))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    assert [r["name"] for r in ocr.read_screenshot(buf.getvalue(), "results")["rows"]] == names


@needs_ocr
def test_ocr_endpoint_maps_application_times_to_teams():
    c = login_client()
    shot = ("shot.png", screenshot("type1_applications.png", "taller screen"), "image/png")
    r = c.post("/api/ocr?kind=applications", files=[("files", shot)])
    assert r.status_code == 200
    rows = r.json()["rows"]
    assert [(x["name"][:3], x["power"], x["rank"], x["choices"]) for x in rows] == [("Jin", 70_700_000, "R3", ["B"])]
    # importing it creates the member with the applied team
    c.post("/api/import", json={"kind": "applications", "rows": rows})
    member = next(m for m in c.get("/api/state").json()["members"] if m["name"].startswith("Jin"))
    assert (member["rank"], member["power"], member["choices"]) == ("R3", 70_700_000, ["B"])
    # a screenshot of the wrong kind of screen finds no applicants instead of failing
    other = ("r.png", screenshot("type3_results.png"), "image/png")
    assert c.post("/api/ocr?kind=applications", files=[("files", other)]).json()["rows"] == []


@needs_ocr
def test_last_week_ocr_kind_parses_applications():
    c = login_client()
    shot = ("shot.png", screenshot("type1_applications.png"), "image/png")
    r = c.post("/api/ocr?kind=last_week", files=[("files", shot)])
    assert r.status_code == 200
    assert [(x["name"][:3], x["choices"]) for x in r.json()["rows"]] == [("Jin", ["B"])]
