import os
import tempfile

os.environ["DSB_DB"] = os.path.join(tempfile.mkdtemp(), "test.db")

import pytest  # noqa: E402

A = "TestAlliance"

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, manage, ocr, store  # noqa: E402
from app.assign import Member, assign, attendance_score  # noqa: E402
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


def test_leaders_first_then_attendance_then_power():
    members = [Member(f"low{i}", "R1", power=i, attendance=0, choices=["A"]) for i in range(5)]
    members += [Member("att", "R2", power=1, attendance=3, choices=["A"])]
    members += [Member("boss", "R5", power=1, attendance=0, choices=["A"])]
    result, un = assign(members, ["A"], capacity=3)
    assert [m.name for m in result["A"]] == ["boss", "att", "low4"]
    assert len(un) == 4 and all(r == "all chosen slots full" for _, r in un)


def test_power_mode_and_fallback_choice():
    members = [
        Member("weak", "R1", power=1, attendance=9, choices=["A", "B"]),
        Member("strong", "R1", power=9, attendance=0, choices=["A", "B"]),
    ]
    result, _ = assign(members, ["A", "B"], capacity=1, mode="power")
    assert [m.name for m in result["A"]] == ["strong"]
    assert [m.name for m in result["B"]] == ["weak"]


def test_unknown_slot_is_unassigned():
    result, un = assign([Member("x", choices=["Z"])], ["A"])
    assert un[0][1] == "no valid slot choice"


def test_attendance_score():
    assert attendance_score("Slot 1", 500) == 2
    assert attendance_score("", 0) == 1
    assert attendance_score("Slot 1", 0) == 0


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
    assert members == [{"name": "Alexander", "rank": "R1", "power": 5, "choices": ["Team A", "Team B"]}]
    store.reset_week(members)
    assert members[0]["choices"] == []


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
    assert {m["name"]: m["points"] for m in store.get_members(A)}["Carol"] == 0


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
    assert members["Bob"]["last_slot"] == "Team B" and members["Bob"]["points"] == 0  # on the list, scored nothing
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
    store.save_members(A, members)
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
    assert [m["name"] for m in r["slots"]["A"]["main"]] == ["m2"] and r["slots"]["A"]["sub"] == []
    assert r["unassigned"][0]["name"] == "m1" and r["unassigned"][0]["attendance"] == "attended"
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
    assert state_b["settings"]["slots"] == ["Team A", "Team B"] and state_b["settings"]["main"] == 20  # defaults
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
    assert [(x["name"][:3], x["power"], x["rank"], x["choices"]) for x in rows] == [("Jin", 70_700_000, "R3", ["Team B"])]
    # importing it creates the member with the applied team
    c.post("/api/import", json={"kind": "applications", "rows": rows})
    member = next(m for m in c.get("/api/state").json()["members"] if m["name"].startswith("Jin"))
    assert (member["rank"], member["power"], member["choices"]) == ("R3", 70_700_000, ["Team B"])
    # a screenshot of the wrong kind of screen finds no applicants instead of failing
    other = ("r.png", screenshot("type3_results.png"), "image/png")
    assert c.post("/api/ocr?kind=applications", files=[("files", other)]).json()["rows"] == []
