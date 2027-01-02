"""Pure counter logic. No discord or redbot imports."""
import re
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

from .constants import DOUBLE_TAP_SECONDS, TIMEZONE

TZ = ZoneInfo(TIMEZONE)


def clean_title(title):
    """Drop a typed year: the panel adds the current one itself."""
    return " ".join(re.sub(r"\b20\d\d\b", " ", title).split())


def year_of(ts):
    return datetime.fromtimestamp(ts, TZ).year


def add_press(presses, now):
    """Return (new list, added). A double tap is ignored."""
    if presses and 0 <= now - presses[-1] < DOUBLE_TAP_SECONDS:
        return list(presses), False
    return [*presses, now], True


def undo_press(presses, now):
    """Return (new list, removed). Never reaches back into an earlier year."""
    if not presses or year_of(presses[-1]) != year_of(now):
        return list(presses), False
    return list(presses[:-1]), True


def summary(presses, now):
    """Return (year, this year's total, [(earlier year, total), ...] newest first)."""
    year = year_of(now)
    totals = Counter(year_of(ts) for ts in presses)
    earlier = sorted(((y, n) for y, n in totals.items() if y != year), reverse=True)
    return year, totals[year], earlier
