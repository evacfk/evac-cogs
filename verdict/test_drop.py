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
        count = r.get("pick_count", 3)
        assert len(r["items"]) == len({n for n, v in r["items"]}) == 25
        assert sum(d.remaining(r, p) == 0 for p in combinations(range(25), count)) >= 2
        heading, goal, action = d.prompt(r).splitlines()
        assert heading == d.heading(r)
        assert r["clue"] not in goal
        assert goal.endswith("without going over.")
        assert action == "Tap **Play** or type **`/rabbitdrop`** by midnight Pacific."
        picks = list(range(1, count + 1))
        assert d.record(r, "1", picks)
        assert not d.record(r, "1", list(range(5, 5 + count)))
        assert d.record(r, "2", picks[::-1])
        assert d.rank(r, "1") == d.rank(r, "2")
        assert "Curious Rabbit" in d.stats([r], "1")
        assert "2 players" in d.board(r)
        assert r["items"][1][0] in d.reveal(r)
        for bad in ([1] * count, [-1, *picks[1:]], picks[:-1], [25, *picks[1:]]):
            with pytest.raises(ValueError):
                d.record(r, "3", bad)


def test_flight_club_uses_direct_miles_and_a_single_target():
    first = d.make_round(6, "2026-12-29", random.Random(19))
    second = d.make_round(10, "2027-01-02", random.Random(19))
    assert first["title"] == second["title"] == "Flight Club"
    assert first["items"] == second["items"]
    assert first["unit"] == "mi"
    assert all(value >= 200 and value % 100 == 0 for _, value in first["items"])
    assert first["pick_count"] == second["pick_count"] == 4
    assert d.prompt(first).splitlines()[1] == (
        "Pick four destinations. Add their distances from Los Angeles and get as close to "
        f"**{first['target']:,} miles** as you can without going over."
    )
    with pytest.raises(ValueError, match="Choose four different items"):
        d.validate(first, [0, 1, 2])
    d.validate(first, [0, 1, 2, 3])

    # Saved rounds keep the pick count and target they were posted with.
    legacy = dict(first, pick_count=3, target=11_400)
    assert "Pick three destinations" in d.prompt(legacy)
    assert "**11,400 miles**" in d.prompt(legacy)
    d.validate(legacy, [0, 1, 2])


def test_age_guess_uses_age_on_the_round_date_and_varies_pick_count():
    before = d.make_round(7, "2026-12-12", random.Random(4))
    after = d.make_round(11, "2026-12-13", random.Random(4))
    assert before["title"] == after["title"] == "Age Guess"
    assert before["pick_count"] == 3 and after["pick_count"] == 4
    assert dict(before["items"])["Taylor Swift"] == 36
    assert dict(after["items"])["Taylor Swift"] == 37
    assert "Pick four people" in d.prompt(after)
    with pytest.raises(ValueError):
        d.record(after, "1", [0, 1, 2])
    assert d.record(after, "1", [0, 1, 2, 3])
    assert "Unclaimed perfect combination" in d.reveal(after)
    assert Image.open(BytesIO(animate(after, "1"))).n_frames > 36


def test_scores_and_art():
    rounds = []
    for i in range(14):
        r = d.make_round(i + 1, f"2026-12-{i + 1:02}", random.Random(i))
        r.update(items=[[str(j), j + 1] for j in range(25)], target=9, pick_count=3)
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
    assert dict(r["items"]) == {**d.DECKS[0][3], **d.EXTRA_MOVIES}
    r["items"] = [["First", 20], ["Second", 30], ["Third", 50], ["Fourth", 40], ["Fifth", 40]]
    d.record(r, "1", [0, 1, 2])
    d.record(r, "2", [0, 3, 4])
    assert animate(r, "1", public=True) == animate(r, "2", public=True)


def test_second_week_excludes_repeat_visits_in_first_week():
    rounds = [{"date": f"2026-12-{i:02}", "entries": {}} for i in range(1, 15)]
    rounds[0]["entries"] = {"1": {}, "2": {}}
    rounds[1]["entries"] = {"1": {}}
    rounds[8]["entries"] = {"2": {}, "3": {}}
    assert d.retention(rounds) == (2, 1, 1, 14)
