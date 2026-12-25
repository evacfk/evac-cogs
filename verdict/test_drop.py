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
        assert "/rabbitdrop" in d.prompt(r)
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


def test_wonderland_role_theme():
    from verdict.drop_art import theme_for

    assert theme_for([])[0] == "Wonderland"
    assert theme_for([("Level 5 | 🌸 Bubble Blaster", 0)])[1] == "#ffdfeb"
    assert theme_for(
        [
            ("Level 100 | 💖 Wonderland Icon", 0xF41862),
            ("Level 5 | 🌸 Bubble Blaster", 0),
            ("Level 999 | VIP", 123),
        ]
    ) == ("Wonderland Icon", "#f41862")
    r = d.make_round(1, "2026-12-01", random.Random(3))
    d.record(r, "1", [0, 1, 2])
    pink = animate(r, "1", ("Candy Crusader", "#ff68b4"))
    blue = animate(r, "1", ("Pixel Rider", "#76ddff"))
    assert pink != blue
    for data in (pink, blue):
        im = Image.open(BytesIO(data))
        assert im.n_frames > 36 and len(data) < 8_000_000
        im.seek(im.n_frames - 1)
        assert im.info["duration"] >= 2000


def test_display_name_fits_card():
    from PIL import ImageFont

    from verdict.drop_art import fit_name

    font = ImageFont.load_default(size=19)
    assert fit_name("Fareed", font) == "Fareed"
    assert fit_name("  ", font) == "Player"
    assert font.getlength(fit_name("W" * 32, font)) <= 250
    assert "\n" not in fit_name("a\nb", font)


def test_movies_and_outcomes():
    from verdict.drop_art import ending

    r = d.make_round(1, "2027-02-02", random.Random(3))
    assert d.room_name(r) == "Rabbit Drop #1 · Movies"
    d.expand_movies(r, random.Random(4))
    assert len(r["items"]) >= 100
    saved = list(r["items"])
    d.expand_movies(r)
    assert r["items"] == saved
    picks = d.movie_picks(r, [" WALL e ", "dune", "Paddington 2"])
    assert [saved[i][0] for i in picks] == ["WALL-E", "Dune (2021)", "Paddington 2"]
    with pytest.raises(ValueError):
        d.movie_picks(r, ["unknown", "Up", "Coco"])
    assert len({ending(g, 100) for g in (0, 4, 19, -1, -40)}) == 5


def test_exact_movie_catalog_and_public_animation():
    r = d.make_round(1, "2026-12-01", random.Random(3))
    assert "trailer" not in d.prompt(r).lower()
    d.expand_movies(r)
    assert dict(r["items"]) == {**d.DECKS[0][4], **d.EXTRA_MOVIES}
    r["items"] = [["First", 20], ["Second", 30], ["Third", 50], ["Fourth", 40], ["Fifth", 40]]
    d.record(r, "1", [0, 1, 2])
    d.record(r, "2", [0, 3, 4])
    assert animate(r, "1", public=True) == animate(r, "2", public=True)
