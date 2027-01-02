from datetime import datetime

from evaccounter import engine


def ts(*args):
    return int(datetime(*args, tzinfo=engine.TZ).timestamp())


def test_press_adds_one_and_double_tap_does_not():
    now = ts(2027, 1, 1, 19)
    presses, added = engine.add_press([], now)
    assert added and presses == [now]
    assert engine.add_press(presses, now + 1) == ([now], False)
    assert engine.add_press(presses, now + 3) == ([now, now + 3], True)


def test_year_starts_over_at_pacific_midnight():
    before, after = ts(2027, 12, 31, 23, 59), ts(2028, 1, 1, 0, 1)
    assert engine.summary([before], before) == (2027, 1, [])
    assert engine.summary([before], after) == (2028, 0, [(2027, 1)])


def test_undo_removes_latest_but_not_last_years():
    a, b = ts(2027, 5, 1), ts(2027, 5, 2)
    assert engine.undo_press([a, b], b) == ([a], True)
    assert engine.undo_press([a], ts(2028, 1, 1)) == ([a], False)
    assert engine.undo_press([], a) == ([], False)
