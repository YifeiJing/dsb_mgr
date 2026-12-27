# Desert Storm Assignment

Local web app that OCRs game screenshots (slot applications, power, attendance) and assigns members to time slots.
Needs Python 3.11+ (the OCR runtime requires it).

    python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
    .venv/bin/uvicorn app.main:app --reload  # open http://127.0.0.1:8000 (--reload picks up code changes)
    .venv/bin/python -m pytest

OCR uses RapidOCR (see below); its models are downloaded automatically into the package on first use.

Screenshot types: (1) the member list where players have requested to fight, (2) a team's assigned list, (3) a battle's
results mail. See the sections below. OCR output is always reviewable before import.

The roster follows the alliance policy (`app/policy.py`), computed per team: 12 merit spots (R4/R5 plus the
top-6 power and top-6 last-week VS sign-ups) and 18 rotation spots (last week's priority: signed up but wasn't
selected > didn't sign up > was on a team list; VS score as the tie-break) - the subs are the tail of the
rotation, so the first rotation members join the 20-strong main roster. A team with 20 or fewer sign-ups puts
everyone on the main roster, and members who signed up for both teams are split to balance power. R4s type each member's VS score into
the Members table. The first save of a new week (or its first applications import) snapshots the finished week
(sign-ups, play status, VS scores, no-show marks) into the history and clears the weekly fields, so last week's
applications are recorded even when entered by hand. After a match, mark members on the assignment result as
no-show (rotation players are suspended for a week; leaders go to the back of the queue) or excused (keeps their
priority).

## OCR models and screenshot size

Names mix Chinese, Japanese and Latin text, so OCR uses RapidOCR's PP-OCRv6 multilingual recognition model, which
covers all three. The models come with the `rapidocr` pip package and are downloaded automatically into it on first
use (the first OCR run takes a few seconds while they load).

Recognition does not depend on the screenshot's size: every image is first resized to a fixed width, horizontal
positions are fixed fractions of the width (the game scales its UI with the screen width), and everything vertical
(rank headers, request tags, B badges, the battle time) is found from the content itself, so different resolutions and
aspect ratios give the same result. Take screenshots with some overlap so no row is only ever cut off (cut-off rows are
skipped; rows that read the same are merged automatically). Names can still be misread - fix them in the review table.

## Application list (type 1)

A member who requested to fight has a red 請求出戰 tag on their card, with a coloured banner above it showing the
battle day and time (`2026-11-21 09:00 ~ 09:30`). Members without the tag are ignored. The banner's colour changes per
slot, so only its white text is read. Of the two times in an upload, the earlier belongs to the first team in Settings
and the later to the second; the day counts, so `11-20 19:00` is earlier than `11-21 09:00`. Times on cut-off cards also
count for that comparison. If the upload only contains one time, the team picked in the "Team" box is used (otherwise the
time itself is shown for you to fix). Rank comes from the group header, as on the team list.

## Team list screenshots (type 2)

Upload one team's pages in order, choose the team and expand every rank group first (a collapsed group hides its
members). Per row the app reads: name + hero power, role (blue B badge in the first column = main,
second column = sub, neither = not in this team and skipped), and rank from the group header (R1-R5, read by voting
over several crops; check it in the review table). The rank carries over to the next page until a new header appears.
Layout constants (columns, header colour) are at the top of `app/ocr.py`.

## Battle results (type 3) and team lists (type 2)

Each results import is stored as a dated battle (`results` table: battle time, member, points). The time is read from
the footer under the list ("2026-11-14 10:30:02") and can be corrected in the review table; one upload must contain a
single battle. Importing the same battle again updates it (adds/overwrites rows), so a long list can be imported in
several batches. Battles can be deleted from the Battle history list.

A team list is stored against an existing battle (`rosters` table: battle time, member, team, main/sub), so import
the battle's results first, then pick that battle in the "Battle" dropdown when uploading the team list. The history
shows which battles have a team list and lets you clear it.

"Last week's applications" (type 1 screenshots again) records the finished week's sign-ups into the latest history
snapshot - use it when the applications arrived after the week had already rolled over, so the rotation priority
still knows who applied but didn't play.

The latest battle plus any battle within 3 days of it (`RESULT_WINDOW` in `app/store.py`) drive the Members table:
points are read-only, and "last team" is filled from those team lists. Correct it by hand - a manual value also
fills that member's row in the latest battle's team list, so a lost team-list screenshot can be entered in the
Members table and still shows up in the Battle history (clearing the cell removes the member from the list).
At the first save of a new week, the finished week is snapshotted into the history the roster policy uses, and
the applied teams are cleared. "Clear applications" clears the applied teams without snapshoting.

## Google Sheets export

The Members table can be exported to a Google spreadsheet as four tabs, each holding only the members who
applied for at least one team: the first team's exclusive sign-ups, the second team's exclusive sign-ups,
the members who applied to both teams, and everyone who was not on last week's team list. Columns: name,
rank, power (M), VS score, applied team, last applied team, last team, points ("-" when the member is not
in any battle's results). R5/R4 are always on top; the A/B tabs put the merit picks next (of the 12 merit
spots minus the leaders, half by power and half by VS - an odd spot goes to power), and the rest of every
tab follows the rotation order: applied last week without a team > no last application > on the list with
points > on the list without points, each by power. A fifth "Members (raw)" tab holds every member
unfiltered with all fields (power in M). Each export replaces the tabs' contents (the Sheets API is free -
no usage charges); members who were on last week's team list but scored nothing are marked red. After
assigning, "Export assignment to Google Sheets" adds one roster tab per team (main then sub): name, power
(M), merit/rotation/sub, last applied team, current applied team, last points.

1. Create a Google Cloud project, enable the Google Sheets API, and create a service account with a JSON key.
2. Create the spreadsheet and share it with the service account's email (Editor).
3. Run the server with `GSHEETS_CREDENTIALS` pointing at the key file (in Docker, mount the file and set the env var).
4. Paste the spreadsheet's ID (the long part of its URL) into Settings and save. Click "Export to Google Sheets"
   under Members.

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

For the Google Sheets export, mount the service-account key file and point `GSHEETS_CREDENTIALS` at it:

    docker run -d --name dsb --restart unless-stopped -p 127.0.0.1:8000:8000 -v dsb-data:/data \
      -v /path/to/gsheets-key.json:/run/secrets/gsheets.json:ro -e GSHEETS_CREDENTIALS=/run/secrets/gsheets.json \
      dsb-assistant

Run a single container (one uvicorn worker): the store is SQLite and the failed-login counter is in memory.
Back up the database while it runs:

    docker exec dsb python -c "import sqlite3; sqlite3.connect('/data/dsb.db').backup(sqlite3.connect('/data/backup.db'))"
    docker cp dsb:/data/backup.db ./dsb-backup.db

Moving an existing database into the volume (the container runs as an unprivileged user, so fix the owner):

    docker cp dsb.db dsb:/data/dsb.db && docker exec -u root dsb chown app /data/dsb.db && docker restart dsb
