from cardcollect import embeds, imagegen
from cardcollect.models import Card


class FakeUser:
    def __init__(self, mention="<@123>"):
        self.mention = mention


def test_card_info_omits_the_anilist_favourites_field():
    card = Card(10, "Frieren", "Sousou no Frieren", "legendary", "10.png", favourites=1234)
    embed = embeds.card_info_embed(card, 1, ("<@123>",))
    assert "AniList favourites" not in {field.name for field in embed.fields}


def test_draw_results_embed_shows_winner_picker_count_and_outcome():
    cards = {10: Card(10, "Frieren", "Sousou no Frieren", "legendary", "10.png"), 11: Card(11, "Fern", "Sousou no Frieren", "rare", "11.png")}
    results = [
        {"position": 0, "card_id": 10, "pickers": 3, "winner": 5, "outcome": "new", "contested": True, "boosted": False},
        {"position": 1, "card_id": 11, "pickers": 0, "winner": None, "outcome": None, "contested": False, "boosted": False},
    ]
    embed = embeds.draw_results_embed(results, cards, 3, [], is_test=False, others={0: ["Ann", "Bo"]})
    text = embed.title + " " + (embed.description or "") + " ".join(f.name + f.value for f in embed.fields)
    assert "Frieren" in text and "<@5>" in text
    assert "-# also picked by Ann, Bo" in text.split("\n")
    assert "Fern" in text and embed.footer.text == "3 members picked"


def test_draw_results_embed_names_nobody_when_the_winner_was_alone():
    cards = {10: Card(10, "A", "S", "common", "10.png")}
    won = [{"position": 0, "card_id": 10, "pickers": 1, "winner": 5, "outcome": "new", "contested": False, "boosted": False}]
    text = embeds.draw_results_embed(won, cards, 1, others={0: []}).description
    assert "also picked" not in text and "1 picked" not in text


def test_draw_results_embed_caps_long_picker_lists_and_escapes_names():
    cards = {i: Card(i, "N" * 100, "S" * 100, "common", "10.png") for i in (10, 11, 12)}
    won = [{"position": p, "card_id": 10 + p, "pickers": 41, "winner": 10**18, "outcome": "sell_token", "contested": True, "boosted": False}
           for p in range(3)]
    names = ["_Romance Grinch_", "@everyone"] + ["*" * 32] * 38
    text = embeds.draw_results_embed(won, cards, 123, others={0: names, 1: names, 2: names}).description
    assert "\\_Romance Grinch\\_" in text and "@everyone" not in text
    assert f"+{40 - embeds.DRAW_NAMES_MAX} more" in text
    assert len(text) <= 4096


def test_draw_results_embed_shows_card_ids_and_showcase_hint_only_for_real_wins():
    cards = {10: Card(10, "A", "S", "common", "10.png")}
    won = [{"position": 0, "card_id": 10, "pickers": 1, "winner": 5, "outcome": "new", "contested": False, "boosted": False}]
    wasted = [dict(won[0], pickers=0, winner=None, outcome=None)]
    real = embeds.draw_results_embed(won, cards, 1).description
    assert "`#10`" in real and ".card showcase add" in real
    assert ".card showcase add" not in embeds.draw_results_embed(wasted, cards, 0).description
    assert ".card showcase add" not in embeds.draw_results_embed(won, cards, 1, is_test=True).description


def test_draw_results_embed_test_mode_is_marked_and_red():
    cards = {10: Card(10, "A", "S", "common", "10.png")}
    results = [{"position": 0, "card_id": 10, "pickers": 1, "winner": 5, "outcome": "new", "contested": False, "boosted": False}]
    embed = embeds.draw_results_embed(results, cards, 1, [], is_test=True)
    assert embed.colour == embeds.TEST_COLOR
    assert "would be" not in embed.description and "NEW" not in embed.description


def test_sets_and_wishlist_embeds_render_empty_and_full_states():
    (empty,) = embeds.sets_pages([], set(), "Your", 0)
    assert empty.description
    (full,) = embeds.sets_pages([("Frieren", 3, 3), ("Fairy Tail", 1, 4)], {"Frieren"}, "Your", 2)
    assert "Frieren" in full.description and "Fairy Tail" in full.description
    assert embeds.wishlist_embed([], False).description
    cards = [Card(1, "Fern", "Frieren", "rare", "1.png")]
    assert "Fern" in embeds.wishlist_embed(cards, True).description


def test_sets_embed_shows_the_display_title_for_a_series_key():
    from cardcollect import embeds as e
    (embed,) = e.sets_pages([("Shingeki no Kyojin", 2, 3)], set(), "Your", 1, {"Shingeki no Kyojin": "Attack on Titan"})
    assert "Attack on Titan" in embed.description and "Shingeki" not in embed.description
