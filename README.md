# Desert Storm Assignment

Local web app that OCRs game screenshots (slot applications, power, attendance) and assigns members to time slots.

    python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
    .venv/bin/uvicorn app.main:app --reload  # open http://127.0.0.1:8000 (--reload picks up code changes)
    .venv/bin/python -m pytest

OCR uses RapidOCR (see below); its models are downloaded automatically into the package on first use.

Screenshot types: (1) the member list where players have requested to fight, (2) a team's assigned list, (3) a battle's
results mail. See the sections below. Attendance is derived: scored points = attended, on the team list but no points =
no-show, not on any list = neutral.

Priority: R4/R5 first, then last week attendance then power (or power then attendance, configurable). Each member gets the
first choice with room; others are listed as not assigned. OCR output is always reviewable before import.

## OCR models and screenshot size

Names mix Chinese, Japanese and Latin text, so OCR uses RapidOCR's PP-OCRv6 multilingual recognition model, which
covers all three. The models come with the `rapidocr` pip package and are downloaded automatically into it on first
use (the first OCR run takes a few seconds while they load).

Recognition does not depend on the screenshot's size: every image is first resized to a fixed width, horizontal
positions are fixed fractions of the width (the game scales its UI with the screen width), and everything vertical
(rank headers, request tags, B badges, the battle time) is found from the content itself, so different resolutions and
aspect ratios give the same result. Take screenshots with some overlap so no row is only ever cut off (cut-off rows are
skipped; overlapping rows are merged automatically). Names can still be misread - fix them in the review table.

## Application list (type 1)

A member who requested to fight has a red 請求出戰 tag on their card, with a coloured banner above it showing the
battle day and time (`2026-11-21 09:00 ~ 09:30`). Members without the tag are ignored. The banner's colour changes per
slot, so only its white text is read. Of the two times in an upload, the earlier is the first team (Team A) and the
later the second (Team B); the day counts, so `11-20 19:00` is earlier than `11-21 09:00`. Times on cut-off cards also
count for that comparison. If the upload only contains one time, the team picked in the "Team" box is used (otherwise the
time itself is shown for you to fix). Rank comes from the group header, as on the team list.

## Team list screenshots (type 2)

Upload one team's pages in order, choose the team (Team A / Team B) and expand every rank group first (a collapsed
group hides its members). Per row the app reads: name + hero power, role (blue B badge in the first column = main,
second column = sub, neither = not in this team and skipped), and rank from the group header (R1-R5, read by voting
over several crops; check it in the review table). The rank carries over to the next page until a new header appears.
Layout constants (columns, header colour) are at the top of `app/ocr.py`.

Assignment fills each team with the first `main` members in priority order as main, the next `sub` as sub.

## Battle results (type 3) and team lists (type 2)

Each results import is stored as a dated battle (`results` table: battle time, member, points). The time is read from
the footer under the list ("2026-11-14 10:30:02") and can be corrected in the review table; one upload must contain a
single battle. Importing the same battle again updates it (adds/overwrites rows), so a long list can be imported in
several batches. Battles can be deleted from the Battle history list.

A team list is stored against an existing battle (`rosters` table: battle time, member, team, main/sub), so import
the battle's results first, then pick that battle in the "Battle" dropdown when uploading the team list. The history
shows which battles have a team list and lets you clear it.

Attendance for the next assignment uses the latest battle plus any battle within 3 days of it (`RESULT_WINDOW` in
`app/store.py`), so both teams' battles of the same event count together: scored points = attended, on a team list
but no points = no-show, not on any list = neutral. A member's "last team" and points in the members table are
derived from those battles and are read-only. "Clear applications" only clears the applied teams.

## Merging duplicate members

When OCR reads one player under different names, tick them in the Members table (use the filter box to find them),
click "Merge selected" and choose the name to keep (or type a new one). The highest rank and power are kept, applied
teams are combined, and battle results and team lists move to the merged member (for a battle that has both, the
higher points and the main role win). Merging is permanent; names are not remembered, so a misread that recurs next
week has to be merged again.

## Accounts and login

Everything (the page and every `/api` endpoint) requires a login. Accounts are username + password; passwords are
stored as scrypt hashes, sessions are server-side and last 30 days (HttpOnly, SameSite=Lax cookie, `Secure` when the
request arrives over HTTPS - a reverse proxy must send `X-Forwarded-Proto`). Ten wrong passwords for a username within
10 minutes lock that username for the rest of the window.

Create the first admin on the server (there is deliberately no sign-up page):

    .venv/bin/python -m app.manage add-user YOUR_NAME --alliance "Your Alliance" --admin

Every account can do everything in the assistant; admins also get "Manage accounts" (`/admin`) to add accounts,
reset passwords, grant or remove admin rights and delete accounts. The last admin cannot be removed or demoted, and
you cannot delete yourself. If you are locked out: `python -m app.manage set-password NAME` (also `list-users`).
Resetting or changing a password signs that account out of every other device.

## Alliances (multiple alliances in one deployment)

Every account belongs to one alliance, and everything it does - members, battles, team lists, settings, OCR
imports, merges, assignment - applies only to that alliance. Accounts of different alliances never see each other's
data (the same member names and battle times can exist in both). Alliance names are case-insensitive.

Admins are global: on the Accounts page (`/admin`) they create accounts (typing a new alliance name creates the
alliance), move an account to another alliance, and rename alliances (accounts and all data follow; renaming into an
existing name is refused). An admin still only works with the data of their own alliance. CLI equivalents:
`add-user NAME --alliance X`, `rename-alliance OLD NEW`, `list-users`.

Upgrading from a single-alliance database: on first start, the existing members, battles, team lists, settings and
accounts are moved into an alliance called "Default" (back up `dsb.db` first). Rename it to the real name with
`.venv/bin/python -m app.manage rename-alliance Default "Your Alliance"` or on the Accounts page.

## Docker

    docker build -t dsb-assistant .
    docker run -d --name dsb --restart unless-stopped -p 127.0.0.1:8000:8000 -v dsb-data:/data dsb-assistant
    docker exec -it dsb python -m app.manage add-user YOUR_NAME --alliance "Your Alliance" --admin

The image contains Python and RapidOCR with its models (downloaded at build time); the SQLite database is
`/data/dsb.db` (`DSB_DB`), so keep `/data` on a volume. Publishing the port on 127.0.0.1 only is deliberate: put a reverse proxy that terminates HTTPS
(e.g. Caddy) in front of it - login cookies are marked `Secure` when the proxy sends `X-Forwarded-Proto: https`.
Building on an Apple Silicon Mac for an x86 server: `docker build --platform linux/amd64 ...`.

Run a single container (one uvicorn worker): the store is SQLite and the failed-login counter is in memory.
Back up the database while it runs:

    docker exec dsb python -c "import sqlite3; sqlite3.connect('/data/dsb.db').backup(sqlite3.connect('/data/backup.db'))"
    docker cp dsb:/data/backup.db ./dsb-backup.db

Moving an existing database into the volume (the container runs as an unprivileged user, so fix the owner):

    docker cp dsb.db dsb:/data/dsb.db && docker exec -u root dsb chown app /data/dsb.db && docker restart dsb
