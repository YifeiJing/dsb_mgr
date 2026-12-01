import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from . import store

COOKIE = "session"
SESSION_TTL = 30 * 86400
MIN_PASSWORD = 8
USERNAME_RE = re.compile(r"^[\w.\-]{3,32}$")
MAX_FAILS, FAIL_WINDOW = 10, 600  # failed logins allowed per username per 10 minutes

_fails: dict[str, list[float]] = {}


# ---------- passwords ----------

def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    return f"scrypt${salt.hex()}${_scrypt(password, salt).hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt, digest = stored.split("$")
        return hmac.compare_digest(_scrypt(password, bytes.fromhex(salt)).hex(), digest)
    except ValueError:
        return False


_DUMMY_HASH = hash_password("not a real password")  # so unknown usernames cost the same as wrong passwords


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"Password must be at least {MIN_PASSWORD} characters.")


# ---------- accounts ----------

def create_user(username: str, password: str, alliance: str, is_admin: bool = False) -> None:
    if not USERNAME_RE.match(username):
        raise ValueError("Username must be 3-32 characters: letters, digits, _ . -")
    check_password(password)
    alliance = store.normalize_alliance(alliance)
    try:
        with store.connect() as con:
            existing = con.execute("SELECT alliance FROM users WHERE alliance = ? LIMIT 1", (alliance,)).fetchone()
            con.execute(
                "INSERT INTO users (username, password_hash, is_admin, created_at, alliance) VALUES (?, ?, ?, ?, ?)",
                (username, hash_password(password), int(is_admin), int(time.time()),
                 existing["alliance"] if existing else alliance))  # keep one spelling per alliance
    except sqlite3.IntegrityError:
        raise ValueError("That username already exists.")


def get_user(username: str):
    with store.connect() as con:
        return con.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()


def has_users() -> bool:
    with store.connect() as con:
        return con.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None


def list_users() -> list[dict]:
    with store.connect() as con:
        rows = con.execute("SELECT username, is_admin, created_at, alliance FROM users ORDER BY alliance, username").fetchall()
    return [{"username": r["username"], "is_admin": bool(r["is_admin"]), "created_at": r["created_at"],
             "alliance": r["alliance"]} for r in rows]


def _require_user_row(con: sqlite3.Connection, username: str):
    row = con.execute("SELECT username, is_admin FROM users WHERE username = ?", (username,)).fetchone()
    if row is None:
        raise LookupError(f"No such account: {username}")
    return row


def _is_last_admin(con: sqlite3.Connection, row) -> bool:
    return bool(row["is_admin"]) and con.execute("SELECT COUNT(*) FROM users WHERE is_admin = 1").fetchone()[0] == 1


def set_password(username: str, password: str) -> None:
    """Change a password and sign the account out everywhere."""
    check_password(password)
    with store.connect() as con:
        row = _require_user_row(con, username)
        con.execute("UPDATE users SET password_hash = ? WHERE username = ?", (hash_password(password), row["username"]))
        con.execute("DELETE FROM sessions WHERE username = ?", (row["username"],))


def set_alliance(username: str, alliance: str) -> None:
    alliance = store.normalize_alliance(alliance)
    with store.connect() as con:
        row = _require_user_row(con, username)
        existing = con.execute("SELECT alliance FROM users WHERE alliance = ? LIMIT 1", (alliance,)).fetchone()
        con.execute("UPDATE users SET alliance = ? WHERE username = ?",
                    (existing["alliance"] if existing else alliance, row["username"]))


def set_admin(username: str, is_admin: bool) -> None:
    with store.connect() as con:
        row = _require_user_row(con, username)
        if not is_admin and _is_last_admin(con, row):
            raise ValueError("There must be at least one admin.")
        con.execute("UPDATE users SET is_admin = ? WHERE username = ?", (int(is_admin), row["username"]))


def delete_user(username: str) -> None:
    with store.connect() as con:
        row = _require_user_row(con, username)
        if _is_last_admin(con, row):
            raise ValueError("There must be at least one admin.")
        con.execute("DELETE FROM users WHERE username = ?", (row["username"],))
        con.execute("DELETE FROM sessions WHERE username = ?", (row["username"],))


# ---------- sessions ----------

def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(username: str) -> str:
    token = secrets.token_urlsafe(32)
    with store.connect() as con:
        con.execute("DELETE FROM sessions WHERE expires_at < ?", (int(time.time()),))
        con.execute("INSERT INTO sessions VALUES (?, ?, ?)", (_digest(token), username, int(time.time()) + SESSION_TTL))
    return token


def delete_session(token: str) -> None:
    with store.connect() as con:
        con.execute("DELETE FROM sessions WHERE token_hash = ?", (_digest(token),))


def user_for_token(token: str | None) -> dict | None:
    if not token:
        return None
    with store.connect() as con:
        row = con.execute(
            "SELECT u.username, u.is_admin, u.alliance FROM sessions s JOIN users u ON u.username = s.username"
            " WHERE s.token_hash = ? AND s.expires_at >= ?", (_digest(token), int(time.time()))).fetchone()
    return {"username": row["username"], "is_admin": bool(row["is_admin"]), "alliance": row["alliance"]} if row else None


def _set_cookie(request: Request, response: Response, token: str) -> None:
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    response.set_cookie(COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="lax", secure=secure)


# ---------- login throttling ----------

def _recent_fails(username: str) -> list[float]:
    now = time.time()
    recent = [t for t in _fails.get(username.lower(), []) if now - t < FAIL_WINDOW]
    _fails[username.lower()] = recent
    return recent


# ---------- dependencies ----------

def user_from_request(request: Request) -> dict | None:
    return user_for_token(request.cookies.get(COOKIE))


def require_user(request: Request) -> dict:
    user = user_from_request(request)
    if user is None:
        raise HTTPException(401, "Not logged in.")
    return user


def require_alliance(user: dict = Depends(require_user)) -> str:
    return user["alliance"]


def require_admin(user: dict = Depends(require_user)) -> dict:
    if not user["is_admin"]:
        raise HTTPException(403, "Admins only.")
    return user


public = APIRouter(prefix="/api")  # no login needed
protected = APIRouter(prefix="/api", dependencies=[Depends(require_user)])  # any listed account
admin = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])


class LoginBody(BaseModel):
    username: str
    password: str


class PasswordBody(BaseModel):
    current: str
    new: str


class NewUserBody(BaseModel):
    username: str
    password: str
    alliance: str
    is_admin: bool = False


class UserUpdateBody(BaseModel):
    password: str | None = None
    is_admin: bool | None = None
    alliance: str | None = None


class RenameBody(BaseModel):
    new_name: str


@public.get("/auth/info")
def auth_info():
    return {"has_users": has_users()}


@public.post("/login")
def login(body: LoginBody, request: Request, response: Response):
    username = body.username.strip()
    if len(_recent_fails(username)) >= MAX_FAILS:
        raise HTTPException(429, "Too many failed attempts. Try again in a few minutes.")
    row = get_user(username)
    ok = verify_password(body.password, row["password_hash"] if row else _DUMMY_HASH)
    if not (row and ok):
        _fails.setdefault(username.lower(), []).append(time.time())
        raise HTTPException(401, "Wrong username or password.")
    _fails.pop(username.lower(), None)
    _set_cookie(request, response, create_session(row["username"]))
    return {"username": row["username"], "is_admin": bool(row["is_admin"]), "alliance": row["alliance"]}


@public.post("/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(COOKIE)
    if token:
        delete_session(token)
    response.delete_cookie(COOKIE)
    return {"ok": True}


@protected.get("/me")
def me(user: dict = Depends(require_user)):
    return user


@protected.post("/me/password")
def change_password(body: PasswordBody, request: Request, response: Response, user: dict = Depends(require_user)):
    row = get_user(user["username"])
    if not verify_password(body.current, row["password_hash"]):
        raise HTTPException(400, "Current password is wrong.")
    try:
        set_password(user["username"], body.new)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _set_cookie(request, response, create_session(user["username"]))  # other devices are signed out
    return {"ok": True}


@admin.get("/users")
def users():
    return list_users()


@admin.post("/users")
def add_user(body: NewUserBody):
    try:
        create_user(body.username.strip(), body.password, body.alliance, body.is_admin)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return list_users()


@admin.put("/users/{username}")
def update_user(username: str, body: UserUpdateBody, me: dict = Depends(require_admin)):
    try:
        if body.is_admin is not None:
            if username.lower() == me["username"].lower() and not body.is_admin:
                raise ValueError("You cannot remove your own admin rights.")
            set_admin(username, body.is_admin)
        if body.alliance is not None:
            set_alliance(username, body.alliance)
        if body.password is not None:
            set_password(username, body.password)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except LookupError as e:
        raise HTTPException(404, str(e))
    return list_users()


@admin.delete("/users/{username}")
def remove_user(username: str, me: dict = Depends(require_admin)):
    if username.lower() == me["username"].lower():
        raise HTTPException(400, "You cannot delete your own account.")
    try:
        delete_user(username)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except LookupError as e:
        raise HTTPException(404, str(e))
    return list_users()


@admin.get("/alliances")
def alliances():
    return store.list_alliances()


@admin.put("/alliances/{name}")
def rename_alliance(name: str, body: RenameBody):
    try:
        store.rename_alliance(name, body.new_name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except LookupError as e:
        raise HTTPException(404, str(e))
    return {"alliances": store.list_alliances(), "users": list_users()}
