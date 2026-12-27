import asyncio
import os

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import auth, ocr, policy, sheets, store

app = FastAPI(title="沙漠风暴助手")
api = auth.protected  # every route on it needs a logged-in account
my_alliance = auth.require_alliance  # ...and only ever touches that account's own alliance
STATIC = os.path.join(os.path.dirname(__file__), "static")
KINDS = {"applications", "assigned", "results", "last_week"}


class MembersBody(BaseModel):
    members: list[dict]


class SettingsBody(BaseModel):
    slots: list[str]
    main: int = 20
    sub: int = 10
    mode: str = "attendance"
    sheet: str = ""  # Google spreadsheet ID for the export


class MergeBody(BaseModel):
    names: list[str]
    final_name: str


class ImportBody(BaseModel):
    kind: str
    rows: list[dict]
    battle_time: str = ""
    team: str = ""


@api.get("/state")
def state(alliance: str = Depends(my_alliance)):
    return {"members": store.get_members(alliance), "settings": store.get_settings(alliance), "battles": store.get_battles(alliance)}


@api.put("/members")
def put_members(body: MembersBody, alliance: str = Depends(my_alliance)):
    store.rollover(alliance, store.get_members(alliance))  # the first save of a new week records the old week first
    store.save_members(alliance, body.members)
    return store.get_members(alliance)


@api.post("/members/merge")
def merge_members(body: MergeBody, alliance: str = Depends(my_alliance)):
    try:
        store.merge_members(alliance, body.names, body.final_name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except LookupError as e:
        raise HTTPException(404, str(e))
    return {"members": store.get_members(alliance), "battles": store.get_battles(alliance)}


@api.put("/settings")
def put_settings(body: SettingsBody, alliance: str = Depends(my_alliance)):
    store.save_settings(alliance, body.model_dump())
    return store.get_settings(alliance)


@api.post("/ocr")
async def run_ocr(kind: str, slot: str = "", files: list[UploadFile] = File(...),
                  alliance: str = Depends(my_alliance)):
    if kind not in KINDS:
        raise HTTPException(400, f"kind must be one of {sorted(KINDS)}")
    slots = store.get_settings(alliance)["slots"]
    rows, rank, battle_times, seen = [], "", set(), []
    for f in files:
        try:
            page = await asyncio.to_thread(ocr.read_screenshot, await f.read(), kind, slot, rank)  # keep the server responsive
        except Exception as e:
            raise HTTPException(422, f"{f.filename}: {e}")
        rows += page["rows"]
        rank = page["rank"]
        seen += page["slot_labels"]
        if page["battle_time"]:
            battle_times.add(page["battle_time"])
    if len(battle_times) > 1:
        raise HTTPException(422, f"Screenshots come from different battles ({', '.join(sorted(battle_times))}); upload one battle at a time.")
    if kind in ("applications", "last_week"):
        rows = ocr.resolve_slots(rows, slots, slot, seen)
    return {"rows": store.dedupe_rows(kind, rows), "battle_time": next(iter(battle_times), "")}


@api.post("/export-sheets")
async def export_sheets(alliance: str = Depends(my_alliance)):
    try:
        return await asyncio.to_thread(sheets.export_members, alliance)  # network call, keep the server responsive
    except ValueError as e:
        raise HTTPException(422, str(e))
    except RuntimeError as e:
        raise HTTPException(502, str(e))


@api.post("/export-assign-sheets")
async def export_assign_sheets(alliance: str = Depends(my_alliance)):
    try:
        return await asyncio.to_thread(sheets.export_assign, alliance)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except RuntimeError as e:
        raise HTTPException(502, str(e))


@api.post("/import")
def import_rows(body: ImportBody, alliance: str = Depends(my_alliance)):
    if body.kind not in KINDS:
        raise HTTPException(400, "bad kind")
    battle_time = body.battle_time.strip()
    try:
        if body.kind == "results":
            store.import_results(alliance, battle_time, body.rows)
        elif body.kind == "assigned":
            store.import_roster(alliance, battle_time, body.team, body.rows)
        elif body.kind == "last_week":
            store.import_last_week_applications(alliance, body.rows)
        else:  # the new week's sign-ups: snapshot the finished week into history first
            members = store.rollover(alliance, store.get_members(alliance))
            store.save_members(alliance, store.import_applications(members, body.rows))
    except ValueError:
        raise HTTPException(400, "Battle time must look like 2026-11-14 10:30:02")
    except LookupError:
        raise HTTPException(400, f"No results stored for battle {battle_time}. Import its battle results first.")
    return {"members": store.get_members(alliance), "battles": store.get_battles(alliance)}


@api.delete("/battles/{battle_time}")
def delete_battle(battle_time: str, alliance: str = Depends(my_alliance)):
    store.delete_battle(alliance, battle_time)
    return {"members": store.get_members(alliance), "battles": store.get_battles(alliance)}


@api.delete("/battles/{battle_time}/roster")
def delete_roster(battle_time: str, alliance: str = Depends(my_alliance)):
    store.delete_roster(alliance, battle_time)
    return {"members": store.get_members(alliance), "battles": store.get_battles(alliance)}


@api.post("/reset-week")
def reset_week(alliance: str = Depends(my_alliance)):
    store.save_members(alliance, store.reset_week(store.get_members(alliance)))
    return store.get_members(alliance)


@api.post("/assign")
def run_assign(alliance: str = Depends(my_alliance)):
    result, unassigned = policy.assign(store.get_members(alliance), store.get_settings(alliance)["slots"],
                                       store.last_week(alliance))
    dump = lambda m: {"name": m["name"], "rank": m["rank"], "power": m["power"], "spot": m.get("spot", "")}
    return {
        "slots": {s: {"main": [dump(m) for m in g["main"]], "sub": [dump(m) for m in g["sub"]]}
                  for s, g in result.items()},
        "unassigned": [{**dump(m), "reason": m["reason"]} for m in unassigned],
    }


@app.get("/")
def index(request: Request):
    page = "index.html" if auth.user_from_request(request) else "login.html"
    return FileResponse(os.path.join(STATIC, page), headers={"Cache-Control": "no-store"})


@app.get("/admin")
def admin_page(request: Request):
    user = auth.user_from_request(request)
    if not (user and user["is_admin"]):
        return RedirectResponse("/")
    return FileResponse(os.path.join(STATIC, "admin.html"), headers={"Cache-Control": "no-store"})


app.include_router(auth.public)
app.include_router(auth.protected)
app.include_router(auth.admin)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
