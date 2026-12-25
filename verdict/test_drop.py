import random
from io import BytesIO
from itertools import combinations

import pytest
from PIL import Image

from verdict import drop_engine as d
from verdict.drop_art import animate


def test_pilot():
    for day in range(1, 15):
        r = d.make_round(day, "2026-12-01", random.Random(day))
        assert len(r["items"]) == len({n for n, v in r["items"]}) == 25
        assert sum(d.remaining(r, p) == 0 for p in combinations(range(25), 3)) >= 2
        assert "/verdict rabbitdrop" in d.prompt(r)
        assert d.record(r, "1", [1, 2, 3])
        assert not d.record(r, "1", [4, 5, 6])
        assert d.record(r, "2", [3, 2, 1])
        assert d.rank(r, "1") == d.rank(r, "2")
        assert "Curious Rabbit" in d.stats([r], "1")
        assert "2 players" in d.board(r)
        assert r["items"][1][0] in d.reveal(r)
        for p in ([1, 1, 2], [-1, 0, 1], [1, 2], [1, 2, 25]):
            with pytest.raises(ValueError):
                d.record(r, "3", p)


def test_scores_and_art():
    rounds = []
    for i in range(14):
        r = d.make_round(i + 1, f"2026-12-{i + 1:02}", random.Random(i))
        r.update(items=[[str(j), j + 1] for j in range(25)], target=9)
        rounds.append(r)
        assert "No entries" in d.reveal(r)
        for j in range(5):
            d.record(r, str(j), [0, 2, 4])
        d.record(r, "5", [0, 1, 2])
        d.record(r, "6", [0, 1, 24])
        assert d.rank(r, "5") == 6 and d.rank(r, "6") is None
    for badge in ("Mad Hatter", "Cheshire Cat", "Tea Party", "Wild Card"):
        assert badge in d.stats(rounds, "0")
    for uid in ("0", "5", "6"):
        gif = Image.open(BytesIO(animate(r, uid)))
        assert gif.n_frames >= 24
    assert "14" in d.summary(rounds)
