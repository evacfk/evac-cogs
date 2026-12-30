"""Pure parts of the Play card: posting times, the Your day text, tap counts and banner files. No discord or redbot here."""
from __future__ import annotations

import io
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Los_Angeles")

# ------------------------------------------------------------------ posting times

GRACE = timedelta(minutes=60)     # a post missed while the bot was down still goes out within this long
MAX_TIMES = 4


def local_now(ts: Optional[float] = None) -> datetime:
    return datetime.fromtimestamp(time.time() if ts is None else ts, TZ)


def parse_time(text: str) -> str:
    """"noon", "12pm", "12:15 am" or "00:15" -> "HH:MM". Raises ValueError."""
    raw = text.strip().lower().replace(" ", "").replace(".", "")
    raw = {"noon": "12:00pm", "midnight": "12:00am"}.get(raw, raw)
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(am|pm)?", raw)
    if match is None:
        raise ValueError(text.strip())
    hour, minute, half = int(match[1]), int(match[2] or 0), match[3]
    if half is None and match[2] is None:        # a bare "12" could be either
        raise ValueError(text.strip())
    if half is not None:
        if not 1 <= hour <= 12:
            raise ValueError(text.strip())
        hour = hour % 12 + (12 if half == "pm" else 0)
    if hour > 23 or minute > 59:
        raise ValueError(text.strip())
    return f"{hour:02d}:{minute:02d}"


def parse_times(text: str) -> List[str]:
    """Comma- or line-separated times, sorted, no repeats. Raises ValueError naming the first bad one."""
    out = {parse_time(part) for part in re.split(r"[,\n]", text) if part.strip()}
    return sorted(out)


def show_time(hhmm: str) -> str:
    hour, minute = map(int, hhmm.split(":"))
    if (hour, minute) == (12, 0):
        return "noon"
    return f"{hour % 12 or 12}:{minute:02d}{'am' if hour < 12 else 'pm'}"


def latest_slot(now: datetime, times: List[str]) -> Optional[Tuple[str, datetime]]:
    """The most recent posting time at or before `now`, as (id, when). Looks back to yesterday."""
    best = None
    for back in (0, 1):
        day = now.date() - timedelta(days=back)
        for hhmm in times:
            hour, minute = map(int, hhmm.split(":"))
            when = datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)
            if when <= now and (best is None or when > best[1]):
                best = (f"{day.isoformat()}T{hhmm}", when)
    return best


def due_slot(now: datetime, times: List[str], last: str) -> Optional[str]:
    """The slot to post right now, or None: nothing due, already posted, or missed by more than the grace."""
    slot = latest_slot(now, times)
    if slot is None or slot[0] == last or now - slot[1] > GRACE:
        return None
    return slot[0]


# ------------------------------------------------------------------ Your day

NAMES = {"payday": "Payday", "card": "Daily card", "quests": "Daily quests", "pet": "Pet care",
         "verdict": "Daily question", "acro": "Acrophobia"}


def _row_text(row: dict) -> str:
    key, where = row["key"], f"<#{row['channel']}>" if row.get("channel") else ""
    if key == "payday":
        return f"ready again <t:{row['next']}:R>" if row["done"] else "ready, tap Payday"
    if key == "card":
        streak = row.get("streak", 0)
        if row["done"]:
            return f"pulled · {streak}-day streak" if streak else "pulled"
        return "free card waiting, tap Daily Cards"
    if key == "quests":
        if not row["total"]:
            return "new ones waiting, tap Daily Quests"
        return f"{row['count']}/{row['total']} done" + ("" if row["done"] else ", tap Daily Quests")
    if key == "pet":
        return "done" if row["done"] else "your free care is waiting, pick one below"
    if key == "verdict":
        return "answered" if row["done"] else f"not answered yet, in {where}"
    if key == "acro":
        when = f" <t:{row['at']}:R>" if row.get("at") else ""
        if row.get("phase") == "submit":
            return f"entry in, voting starts{when}" if row["done"] else f"open in {where}, entries close{when}"
        if row.get("phase") == "vote":
            return f"voted, results{when}" if row["done"] else f"vote in {where}, closes{when}"
        return f"today's round opens{when} in {where}"
    return ""


def day_text(rows: List[dict]) -> str:
    """The body of the Your day panel: what's still open first, then what's done."""
    if not rows:
        return "Nothing to show right now. Say hi in chat, then check again."
    lines = []
    for row in sorted(rows, key=lambda r: bool(r["done"])):      # stable: keeps the display order within each half
        name = NAMES.get(row["key"], row["key"])
        mark = "✅" if row["done"] else ("🕒" if row.get("phase") == "planned" else "⬜")
        lines.append(f"{mark} **{name}** · {_row_text(row)}")
    left = sum(1 for r in rows if not r["done"] and r.get("phase") != "planned")
    lines.append("")
    lines.append("All done for now. See you tomorrow!" if not left else f"**{left}** left to do.")
    return "\n".join(lines)


# ------------------------------------------------------------------ tap counts

KEEP_DAYS = 35
BUTTONS = {"day": "Your day", "quests": "Daily Quests", "cards": "Daily Cards", "payday": "Payday", "duel": "Find a duel", "pet": "Pet care (on Your day)"}


OUTCOMES = {"routed", "confirmed", "unavailable", "opened", "error", "no claim"}


def count_tap(days: Dict[str, dict], day: str, key: str, place: str, user_id: int, outcome=None) -> None:
    """Add one tap to `days` (day -> button -> {"n", "users", "places"}) and drop days past KEEP_DAYS."""
    row = days.setdefault(day, {}).setdefault(key, {"n": 0, "users": [], "places": {}})
    row["n"] += 1
    if outcome:
        outcomes = row.setdefault("outcomes", {})
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    row["places"][place] = row["places"].get(place, 0) + 1
    if user_id not in row["users"]:
        row["users"].append(user_id)
    for old in sorted(days)[:-KEEP_DAYS]:
        del days[old]


def forget_user(days: Dict[str, dict], user_id: int) -> bool:
    """Take a member out of the counts (the tap totals stay). True if anything changed."""
    changed = False
    for buttons in days.values():
        for row in buttons.values():
            if user_id in row["users"]:
                row["users"].remove(user_id)
                changed = True
    return changed


def _window(days: Dict[str, dict], now: datetime, start_back: int, length: int) -> Tuple[dict, set, dict]:
    """({button: [taps, {members}]}, all members, {place: taps}) over `length` days ending `start_back` days ago."""
    wanted = {(now.date() - timedelta(days=start_back + i)).isoformat() for i in range(length)}
    per, everyone, places = {}, set(), {}
    for day, buttons in days.items():
        if day not in wanted:
            continue
        for key, row in buttons.items():
            cell = per.setdefault(key, [0, set()])
            cell[0] += row["n"]
            cell[1].update(row["users"])
            everyone.update(row["users"])
            for place, n in row["places"].items():
                places[place] = places.get(place, 0) + n
    return per, everyone, places


def usage_text(days: Dict[str, dict], now: datetime) -> str:
    if not days:
        return "No taps counted yet."
    per, members, places = _window(days, now, 0, 7)
    _, before, _ = _window(days, now, 7, 7)
    lines = [f"**Last 7 days:** {len(members)} different members (the 7 days before: {len(before)})"]
    for key, label in BUTTONS.items():
        taps, users = per.get(key, [0, set()])
        lines.append(f"{label}: {taps} tap{'s' if taps != 1 else ''} by {len(users)}")
        totals = {}
        for i in range(7):
            day = (now.date() - timedelta(days=i)).isoformat()
            for label, count in days.get(day, {}).get(key, {}).get("outcomes", {}).items():
                totals[label] = totals.get(label, 0) + count
        if totals:
            lines[-1] += " · " + ", ".join(f"{n} {k}" for k, n in sorted(totals.items()))
    lines.append("Where: " + (", ".join(f"#{p} {n}" for p, n in sorted(places.items())) or "nowhere yet"))
    lines.append(f"-# Counting since {min(days)}. Casino card taps are separate, in `.gamblehub listgames`.")
    return "\n".join(lines)


# ------------------------------------------------------------------ banners
# Same rules as the casino card (gamble/hub_card.py). Cogs install on their own, so this can't import that file.

PLACEHOLDER = Path(__file__).with_name("play_banner.jpg")
BANNER_NAME = "play.jpg"
BANNER_SIZE = (1200, 600)
MAX_BANNERS = 50


def banner_dir(data_path: Path) -> Path:
    path = Path(data_path) / "play_banners"
    path.mkdir(parents=True, exist_ok=True)
    return path


def list_banners(data_path: Path) -> List[Path]:
    return sorted(p for p in banner_dir(data_path).iterdir() if p.suffix.lower() == ".jpg")


def pick_banner(data_path: Path, now: datetime) -> Path:
    """The banner for this half of the day (so the noon and overnight posts differ), or the bundled one."""
    banners = list_banners(data_path)
    if not banners:
        return PLACEHOLDER
    return banners[(now.date().toordinal() * 2 + (now.hour >= 12)) % len(banners)]


def prepare_banner(raw: bytes) -> bytes:
    """Centre-crop to 2:1 and shrink to at most 1200x600, as a JPEG. Raises ValueError if it isn't an image."""
    from PIL import Image, UnidentifiedImageError

    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except (UnidentifiedImageError, OSError) as e:
        raise ValueError("not an image") from e
    img = img.convert("RGB")
    w, h = img.size
    if w > h * 2:
        left = (w - h * 2) // 2
        img = img.crop((left, 0, left + h * 2, h))
    else:
        top = (h - w // 2) // 2
        img = img.crop((0, top, w, top + w // 2))
    if img.width > BANNER_SIZE[0]:
        img = img.resize(BANNER_SIZE, Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return out.getvalue()


def save_banner(data_path: Path, jpeg: bytes) -> Path:
    path = banner_dir(data_path) / f"{time.time_ns()}.jpg"
    path.write_bytes(jpeg)
    return path
