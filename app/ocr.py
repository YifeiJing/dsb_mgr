import difflib
import io
import re
import threading
from collections import Counter

from PIL import Image, ImageChops, ImageOps, ImageStat

CANON_WIDTH = 738  # every screenshot is resized to this width first (the size OCR accuracy was tuned at)
SCALE = 2  # extra upscaling before OCR

# The game scales its UI with the screen width, so horizontal positions are fixed fractions of the width.
# Nothing here depends on the screenshot's height or aspect ratio: vertical positions are always found from content.
COLUMNS = {  # (left, right) of the name/number column; cropping out avatars, medals and icons removes OCR noise
    "applications": (0.21, 0.56),
    "last_week": (0.21, 0.56),  # last week's applications: same screen, recorded into the history instead
    "assigned": (0.21, 0.66),
    "results": (0.38, 1.0),
}
ROLE_COLUMNS = (("main", (0.60, 0.70)), ("sub", (0.75, 0.85)))  # where the blue B badge shows main / sub
HEADER_RGB = (205, 203, 216)  # flat colour of a rank group header strip
HEADER_PROBE_X = (0.27, 0.36)  # a text-free band of the strip, used to find it
RANK_BADGE_X = ((0.085, 0.15), (0.09, 0.16), (0.08, 0.145))
REQUEST_TAG_X = (0.75, 0.97)  # where the red "請求出戰" tag sits

BATTLE_TIME_RE = re.compile(r"(\d{4})\D(\d{2})\D(\d{2})\D*(\d{2})\D(\d{2})\D(\d{2})")
BANNER_RE = re.compile(r"(\d{4})\D(\d{2})\D(\d{2})\D*(\d{1,2})\D(\d{2})")  # separators vary; rec may drop spaces
BANNER_RE_LAZY = re.compile(r"(\d{4})\D(\d{1,2}?)\D(\d{1,2}?)\D*(\d{1,2})\D(\d{2})")  # a dropped space can merge day and hour
POWER_RE = re.compile(r"(?<![A-Za-z])(\d[\d,.]*)\s*([KMB])(?![A-Za-z])", re.I)  # icons after the number are OCR'd as stray characters
POWER_LABEL_RE = re.compile(r"力\s*[:：]\s*(.*)$")  # "英雄總戰鬥力: 52.7M"
DIGIT_FIXES = str.maketrans("zZOolI|S", "22001115")  # letters OCR commonly returns for digits
NUMERALS = str.maketrans("一二三四五", "12345")  # rank badges occasionally come back as CJK digits
SCORE_RE = re.compile(r"^\d[\d,\s]*$")
TAG_RE = re.compile(r"^\s*[\[\(【]\s*[A-Za-z0-9]{1,6}\s*[\]\)】][\}\]\s]*")
TAG_TEXT_RE = re.compile(r"請求出戰|請求|出戰")
SUFFIX = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}

Line = tuple[str, float | None]  # (text, y pixel in the normalised screenshot)


# ---------- RapidOCR plumbing ----------

_ocr = None
_ocr_lock = threading.Lock()  # RapidOCR keeps per-call settings on the instance, so one caller at a time


def recognize(img: Image.Image, det: bool = True):
    """One RapidOCR pass (PP-OCRv6 multilingual: Chinese, Japanese, Latin).

    With detection, every text line comes back with its box; without, the image is read as a single line.
    """
    global _ocr
    with _ocr_lock:  # also serialises the lazy first load, which downloads the models
        if _ocr is None:
            from rapidocr import RapidOCR  # imported here so the rest of the module works without it
            _ocr = RapidOCR()
        return _ocr(img, use_det=det, use_cls=False)


def texts(res) -> list[tuple[str, float]]:
    """The recognised (text, score) pairs; empty when nothing was detected."""
    return list(zip(res.txts or (), res.scores or ()))


def load_image(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data)).convert("RGB")
    if img.width != CANON_WIDTH:
        img = img.resize((CANON_WIDTH, round(img.height * CANON_WIDTH / img.width)), Image.LANCZOS)
    return img


def prep(img: Image.Image, scale: int | None = None) -> Image.Image:
    scale = scale or SCALE
    img = img.convert("L").resize((img.width * scale, img.height * scale), Image.LANCZOS)
    if ImageStat.Stat(img).mean[0] < 128:  # light-on-dark game UI
        img = ImageOps.invert(img)
    return ImageOps.autocontrast(img)


def ocr_lines(img: Image.Image, span: tuple[float, float]) -> list[Line]:
    """OCR the full height of a vertical band: [(text, y)] in reading order."""
    w, h = img.size
    x0 = int(span[0] * w)
    res = recognize(prep(img.crop((x0, 0, int(span[1] * w), h))))
    lines: list[Line] = []
    for box, (text, score) in zip(res.boxes if res.boxes is not None else [], texts(res)):
        text = text.strip()
        if text and score >= 0.5:
            lines.append((text, float(box[:, 1].mean()) / SCALE))
    return sorted(lines, key=lambda ln: ln[1])


# ---------- Participant list: rank headers, main/sub badges, request tags ----------

def read_rank(img: Image.Image, y0: int, y1: int) -> str:
    """Vote over several crops/settings, since a single read of the badge is unreliable."""
    w = img.width
    votes: Counter = Counter()
    for x0, x1 in RANK_BADGE_X:
        crop = img.crop((int(x0 * w), y0 + 4, int(x1 * w), y1 - 4))
        crop = ImageOps.autocontrast(crop.convert("L").resize((crop.width * 4, crop.height * 4), Image.LANCZOS))
        for det in (False, True):  # the badge read as one line, and with text detection
            for text, score in texts(recognize(crop, det)):
                m = re.search(r"[1-5]", text.translate(NUMERALS))
                if m and score >= 0.5:
                    votes[m.group()] += 1
    ranked = votes.most_common()
    if not ranked or (len(ranked) > 1 and ranked[0][1] == ranked[1][1]):
        return ""
    return f"R{ranked[0][0]}"


def find_headers(img: Image.Image) -> list[tuple[float, str]]:
    """Rank group header strips (flat lavender bars): [(y_center, 'R4' | '')]."""
    w, h = img.size
    xs = [int(w * (HEADER_PROBE_X[0] + (HEADER_PROBE_X[1] - HEADER_PROBE_X[0]) * k / 9)) for k in range(10)]
    px = img.load()

    def is_strip(y: int) -> bool:
        return sum(all(abs(a - b) <= 5 for a, b in zip(px[x, y], HEADER_RGB)) for x in xs) >= 8

    headers, start = [], None
    for y in range(h + 1):
        on = y < h and is_strip(y)
        if on and start is None:
            start = y
        elif not on and start is not None:
            if y - start >= 0.05 * w:
                headers.append(((start + y) / 2, read_rank(img, start, y)))
            start = None
    return headers


def detect_role(img: Image.Image, y: float) -> str:
    """'main' / 'sub' from which column shows the blue B badge on this row; '' if neither."""
    w = img.width
    best_role, best = "", 0
    for role, (x0, x1) in ROLE_COLUMNS:
        win = img.crop((int(x0 * w), int(y - 0.045 * w), int(x1 * w), int(y + 0.045 * w)))
        raw = win.tobytes()  # R, G, B, R, G, B, ...
        n = sum(1 for i in range(0, len(raw), 3) if raw[i + 2] - raw[i] > 30 and raw[i + 2] >= raw[i + 1])
        if n > best:
            best_role, best = role, n
    return best_role if best >= 2.5e-4 * w * w else ""


def is_request_red(p: tuple) -> bool:
    return p[0] > 190 and p[1] < 90 and p[2] < 110


def _ocr_request_tags(img: Image.Image) -> list[tuple[int, int]]:
    """The 請求出戰 tags found by reading their text - the fallback for photos whose colours are washed out."""
    w = img.width
    res = recognize(prep(img))
    tags = []
    for box, (text, score) in zip(res.boxes if res.boxes is not None else [], texts(res)):
        if score < 0.5 or not TAG_TEXT_RE.search(text):
            continue
        y0, y1 = int(box[:, 1].min() / SCALE), int(box[:, 1].max() / SCALE)
        if 0.02 * w <= y1 - y0 <= 0.06 * w:  # a small box, not the big request button
            tags.append((y0, y1))
    return tags


def find_request_tags(img: Image.Image) -> list[tuple[int, int]]:
    """(top, bottom) of each red "請求出戰" tag: a wide red box on the right of a card. Round red icons don't qualify."""
    tags = []
    w, h = img.size
    x0 = int(REQUEST_TAG_X[0] * w)
    region = img.crop((x0, 0, int(REQUEST_TAG_X[1] * w), h))
    px = region.load()
    rows = []
    for y in range(region.height):
        xs = [x for x in range(0, region.width, 2) if is_request_red(px[x, y])]
        rows.append((min(xs), max(xs)) if len(xs) * 2 >= 0.01 * w else None)  # the tag is mostly white text, so only a little red per row
    start = None
    for y, row in enumerate([*rows, None]):
        if row and start is None:
            start = y
        elif not row and start is not None:
            span = rows[start:y]
            height, width = y - start, max(r[1] for r in span) - min(r[0] for r in span)
            if 0.02 * w <= height <= 0.08 * w and width >= 1.8 * height:
                tags.append((start, y))
            start = None
    return tags or _ocr_request_tags(img)  # a photo can wash the red out; the tag text survives


def _banner_time(t: str) -> str:
    """The banner's datetime from the recognised text, validated (a dropped space can merge the day and hour)."""
    for regex in (BANNER_RE, BANNER_RE_LAZY):
        m = regex.search(t)
        if m and 1 <= int(m[2]) <= 12 and 1 <= int(m[3]) <= 31 and int(m[4]) <= 23:
            return f"{m[1]}-{m[2]}-{m[3]} {int(m[4]):02d}:{m[5]}"
    return ""


def read_banner(img: Image.Image, tag_top: int) -> str:
    """Date and start time ('2026-11-21 09:00') from the coloured banner just above a request tag.

    Only the banner's white text pixels are kept, so the banner colour (it changes per slot) doesn't matter.
    A shadowed photo is read with the contrast stretched first.
    """
    w = img.width
    crop = img.crop((int(0.07 * w), max(0, int(tag_top - 0.052 * w)), int(0.95 * w), int(tag_top + 0.003 * w)))
    r, g, b = crop.split()
    brightest_floor = ImageChops.darker(ImageChops.darker(r, g), b)  # white stays bright, colours drop out
    for threshold in (None, 230, 215):  # None: stretch the contrast (for shadowed photos); then the fixed cuts
        text = ImageOps.autocontrast(brightest_floor) if threshold is None else \
            brightest_floor.point(lambda v: 0 if v > threshold else 255)
        text = text.resize((text.width * 3, text.height * 3), Image.LANCZOS)
        for t, _ in texts(recognize(text.convert("RGB"), det=False)):
            label = _banner_time(t.translate(DIGIT_FIXES))
            if label:
                return label
    return ""


# ---------- Text parsing ----------

def parse_number(text: str, suffix: str | None = None) -> int:
    cleaned = text.replace(",", "")
    try:
        value = float(cleaned)
    except ValueError:
        return 0
    return int(value * SUFFIX[suffix.upper()]) if suffix else int(value)


def restore_decimal(num: str) -> str:
    """The game always shows one decimal ('81.9M'); OCR sometimes drops the dot ('819M')."""
    return num if "." in num or len(num) < 2 else f"{num[:-1]}.{num[-1]}"


def strip_tag(name: str) -> str:
    """Drop the alliance tag, e.g. '[DGET]Alice' -> 'Alice'."""
    return TAG_RE.sub("", name).strip()


def tidy(name: str) -> str:
    return re.sub(r"\s+", " ", strip_tag(name)).strip(" -:.,|")


def lines_from_text(text: str) -> list[Line]:
    return [(ln.strip(), None) for ln in text.splitlines() if ln.strip()]


def parse_results(lines: list[Line]) -> list[dict]:
    """Battle result mail: a name line followed by a line holding only the score."""
    rows, prev = [], ""
    for line, _ in lines:
        if SCORE_RE.match(line.translate(DIGIT_FIXES)):  # 'O' for '0' and friends
            name = tidy(prev)
            if len(name) >= 2:
                rows.append({"raw": f"{prev} / {line}", "name": name,
                             "points": int(re.sub(r"\D", "", line.translate(DIGIT_FIXES)))})
            prev = ""
        else:
            prev = line
    return rows


def find_power(line: str):
    """The power match in a line; after the label, common digit misreads ('5z7M') are corrected first."""
    m = POWER_RE.search(line)
    label = POWER_LABEL_RE.search(line)
    if m or not label:
        return m
    return POWER_RE.search(label.group(1).translate(DIGIT_FIXES))


def member_lines(lines: list[Line]) -> list[dict]:
    """Member cards: a name line followed by '<hero power label>: 52.7M'.

    A power line without a readable value is a card cut off at the screenshot edge and is skipped.
    """
    members = []
    for i, (line, y_power) in enumerate(lines):
        m = find_power(line)
        if not m or i == 0:
            continue
        prev, y_name = lines[i - 1]
        name = tidy(prev)
        if len(name) >= 2:
            members.append({"raw": f"{prev} / {line}", "name": name, "y_name": y_name, "y_power": y_power,
                            "power": parse_number(restore_decimal(m.group(1)), m.group(2))})
    return members


def parse_assigned(lines: list[Line], slot: str, role_at=None, rank_at=None) -> list[dict]:
    return [{
        "raw": m["raw"], "name": m["name"], "slot": slot, "power": m["power"],
        "role": role_at(m["y_power"]) if role_at and m["y_power"] is not None else "",
        "rank": rank_at(m["y_power"]) if rank_at and m["y_power"] is not None else "",
    } for m in member_lines(lines)]


def parse_requests(img: Image.Image, lines: list[Line], rank_at=None) -> tuple[list[dict], list[str]]:
    """Members who requested to fight: each red tag marks the card below it; the banner above holds the time.

    Returns (rows, every banner time seen). A card cut off at the screenshot edge gives no row, but its banner
    time still counts towards telling the two slots apart.
    """
    members = member_lines(lines)
    rows, labels = [], []
    for top, bottom in find_request_tags(img):
        centre = (top + bottom) / 2
        label = read_banner(img, top)
        if label:
            labels.append(label)
        card = next((m for m in members if m["y_name"] > centre), None)
        if card is None or card["y_name"] - centre > 0.12 * img.width:  # its card is cut off
            continue
        rows.append({"raw": f"{label or '?'} / {card['raw']}", "name": card["name"], "power": card["power"],
                     "rank": rank_at(card["y_power"]) if rank_at else "", "slot_label": label, "choices": []})
    return rows, labels


def resolve_slots(rows: list[dict], slots: list[str], default_slot: str = "", seen: list[str] = ()) -> list[dict]:
    """Turn banner times into team names: of the two times found, the earlier is slots[0], the later slots[1].

    `seen` adds banner times from cards that gave no row. With only one time in the whole upload the slots can't be
    told apart, so the team chosen on the page (or the time itself) is used.
    """
    labels = [r["slot_label"] for r in rows if r.get("slot_label")] + list(seen)
    two = sorted(label for label, _ in Counter(labels).most_common(2))
    team = dict(zip(two, slots)) if len(two) == 2 else {}
    for r in rows:
        label = r.pop("slot_label", "")
        if label in team:
            chosen = team[label]
        elif label and team:  # a misread time: take the closest of the two real ones
            close = difflib.get_close_matches(label, two, 1, 0.8)
            chosen = team[close[0]] if close else ""
        else:
            chosen = default_slot or label
        r["choices"] = [chosen] if chosen else []
    return rows


def parse_text(text: str, kind: str, default_slot: str = "") -> list[dict]:
    """Parse already-recognised text (only the kinds that need nothing but text)."""
    lines = lines_from_text(text)
    return parse_results(lines) if kind == "results" else parse_assigned(lines, default_slot)


# ---------- Entry point ----------

def read_battle_time(img: Image.Image) -> str:
    """The footer of the result mail, e.g. '2026-11-14 10:30:02', found by reading digits anywhere on the screen."""
    w, h = img.size
    band = img.crop((int(0.1 * w), 0, int(0.9 * w), h))
    for t, _ in texts(recognize(prep(band))):
        m = BATTLE_TIME_RE.search(t.translate(DIGIT_FIXES))
        if m:
            return "{}-{}-{} {}:{}:{}".format(*m.groups())
    return ""


def read_screenshot(data: bytes, kind: str, slot: str = "", carry_rank: str = "") -> dict:
    """OCR one screenshot -> {rows, rank (to carry into the next page), battle_time (results only)}.

    Application rows carry `slot_label` (the banner time); call resolve_slots with the rows and slot_labels of
    the whole upload.
    """
    img = load_image(data)
    lines = ocr_lines(img, COLUMNS[kind])
    page = {"rows": [], "rank": carry_rank, "battle_time": "", "slot_labels": []}
    if kind == "results":
        page["battle_time"] = read_battle_time(img)
        page["rows"] = parse_results(lines)
        return page

    headers = find_headers(img)

    def rank_at(y: float) -> str:
        rank = carry_rank
        for hy, hr in headers:
            if hy < y:
                rank = hr
        return rank

    if kind == "assigned":
        page["rows"] = parse_assigned(lines, slot, lambda y: detect_role(img, y), rank_at)
    else:
        page["rows"], page["slot_labels"] = parse_requests(img, lines, rank_at)
    if headers:
        page["rank"] = headers[-1][1]
    return page
