"""The Play card's pure parts: posting times, Your day text, tap counts, banners."""
import io
from datetime import datetime

import pytest

from wonderland import play

TIMES = ["00:15", "12:00"]


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=play.TZ)


@pytest.mark.parametrize("text,want", [
    ("noon", "12:00"), ("12:15 AM", "00:15"), ("12pm", "12:00"), ("midnight", "00:00"), ("00:15", "00:15"),
    ("7:30 p.m.", "19:30"), ("23:59", "23:59")])
def test_times_people_type(text, want):
    assert play.parse_time(text) == want


@pytest.mark.parametrize("text", ["12", "25:00", "13pm", "0am", "lunch", "9:75am"])
def test_unreadable_or_ambiguous_times_are_refused(text):
    with pytest.raises(ValueError):
        play.parse_times(f"noon, {text}")


def test_times_round_trip_through_the_panel_text():
    assert play.parse_times("noon, 12:15am, 12:00") == TIMES
    assert [play.show_time(t) for t in TIMES] == ["12:15am", "noon"]
    assert play.parse_times(", ".join(play.show_time(t) for t in TIMES)) == TIMES


def test_a_slot_is_due_once_from_its_minute_until_the_grace_runs_out():
    last = "2026-12-16T00:15"
    assert play.due_slot(at("2026-12-16 11:59:59"), TIMES, last) is None
    assert play.due_slot(at("2026-12-16 12:00:00"), TIMES, last) == "2026-12-16T12:00"
    assert play.due_slot(at("2026-12-16 12:45:00"), TIMES, last) == "2026-12-16T12:00"      # the bot was down at noon
    assert play.due_slot(at("2026-12-16 13:30:00"), TIMES, last) is None                     # too late: wait for the next
    assert play.due_slot(at("2026-12-16 12:01:00"), TIMES, "2026-12-16T12:00") is None       # already posted
    assert play.due_slot(at("2026-12-17 00:15:10"), TIMES, "2026-12-16T12:00") == "2026-12-17T00:15"
    assert play.due_slot(at("2026-12-17 00:05:00"), TIMES, "2026-12-16T12:00") is None


def test_slots_hold_their_wall_clock_time_on_both_clock_changes():
    for day in ("2027-03-14", "2026-11-01"):
        assert play.due_slot(at(f"{day} 12:00:05"), TIMES, f"{day}T00:15") == f"{day}T12:00"


def test_your_day_lists_open_things_first_and_counts_them():
    text = play.day_text([
        {"key": "payday", "done": True, "channel": None, "next": 999},
        {"key": "card", "done": False, "channel": 3},
        {"key": "quests", "done": False, "channel": None, "count": 1, "total": 3},
        {"key": "verdict", "done": True, "channel": 7},
        {"key": "acro", "done": False, "channel": 7, "phase": "planned", "at": 555},
    ])
    lines = text.splitlines()
    assert lines[0].startswith("⬜ **Daily card**") and "1/3 done" in lines[1]
    assert lines[2] == "🕒 **Acrophobia** · today's round opens <t:555:R> in <#7>"
    assert lines[3] == "✅ **Payday** · ready again <t:999:R>" and lines[4] == "✅ **Daily question** · answered"
    assert lines[-1] == "**2** left to do."                      # a round that hasn't opened isn't something to do yet


def test_your_day_when_everything_is_done_or_nothing_is_available():
    assert play.day_text([{"key": "pet", "done": True, "channel": 1}]).endswith("See you tomorrow!")
    assert "Say hi" in play.day_text([])


def test_taps_count_clicks_members_and_places_and_old_days_drop():
    days = {}
    for uid, place in ((1, "cuddle"), (1, "cuddle"), (2, "server-guide")):
        play.count_tap(days, "2026-12-16", "day", place, uid)
    play.count_tap(days, "2026-12-16", "payday", "cuddle", 3)
    play.count_tap(days, "2026-12-08", "day", "cuddle", 9)
    text = play.usage_text(days, at("2026-12-17 10:00"))
    assert "3 different members (the 7 days before: 1)" in text
    assert "Your day: 3 taps by 2" in text and "Payday: 1 tap by 1" in text and "#cuddle 3, #server-guide 1" in text
    for i in range(play.KEEP_DAYS + 5):
        play.count_tap(days, f"2027-01-{i:03d}", "day", "cuddle", 1)
    assert len(days) == play.KEEP_DAYS


def test_forgetting_a_member_keeps_the_totals():
    days = {}
    play.count_tap(days, "2026-12-16", "day", "cuddle", 1)
    assert play.forget_user(days, 1) is True and days["2026-12-16"]["day"] == {"n": 1, "users": [], "places": {"cuddle": 1}}
    assert play.forget_user(days, 1) is False


def test_banners_are_cropped_and_the_two_daily_posts_differ(tmp_path):
    image = pytest.importorskip("PIL.Image")
    assert play.pick_banner(tmp_path, at("2026-12-16 12:00")) == play.PLACEHOLDER and play.PLACEHOLDER.is_file()
    for size in ((1536, 768), (900, 900), (3000, 500)):
        raw = io.BytesIO()
        image.new("RGB", size).save(raw, "PNG")
        play.save_banner(tmp_path, play.prepare_banner(raw.getvalue()))
    for path in play.list_banners(tmp_path):
        w, h = image.open(path).size
        assert w == 2 * h and w <= 1200
    night, noon = (play.pick_banner(tmp_path, at(f"2026-12-16 {t}")) for t in ("00:15", "12:00"))
    assert night != noon
    with pytest.raises(ValueError):
        play.prepare_banner(b"not an image")


def test_outcome_counts_do_not_inflate_reach():
    days = {}
    now = at("2026-12-25T11:00")
    for outcome in ("confirmed", "unavailable"):
        play.count_tap(days, "2026-12-25", "cards", "guide", 5, outcome)
    text = play.usage_text(days, now)
    assert "2 taps by 1" in text and "1 confirmed" in text and "1 unavailable" in text
