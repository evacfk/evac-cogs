import random
from dataclasses import replace

import pytest

from .constants import TRAITS
from .engine import Draft, discover, make_roster


def card(card_id, name=None, series="", rarity="common", anilist_id=None):
    return dict(card_id=card_id, name=name or f"Card {card_id}", series=series,
                series_alt="", rarity=rarity, anilist_id=anilist_id)


@pytest.mark.parametrize("count,rerolls", [(10, 0), (11, 1), (12, 2)])
def test_small_collections_can_finish_after_using_all_rerolls(count, rerolls):
    roster = make_roster([card(i, rarity="legendary" if i < 3 else "common") for i in range(count)])
    draft = Draft(roster, random.Random(7))
    assert draft.rerolls == rerolls
    seen = {draft.current.key}
    for _ in range(rerolls):
        draft.reroll()
        assert draft.current.key not in seen
        seen.add(draft.current.key)
    for trait in TRAITS:
        draft.pick(trait)
        if not draft.complete:
            assert draft.current.key not in seen
            seen.add(draft.current.key)
    assert len(seen) == 10 + rerolls
    assert draft.score == sum(hero.draft_score(trait) for trait, hero in draft.picks.items()) / len(TRAITS)


def test_lore_applies_to_name_aliases_and_stats_do_not_depend_on_rarity():
    first, = make_roster([card(10, "Nami", "One Piece", anilist_id=5)])
    second, = make_roster([card(22, "Nami (Winter)", "One Piece", "legendary", 5)])
    assert first.scores == second.scores
    assert first.scores["Intelligence"] > first.scores["Strength"]
    assert first.scores["Intelligence"] >= 95
    assert len(make_roster([card(10, "Nami", "One Piece", anilist_id=5),
                            card(22, "Nami (Winter)", "One Piece", "legendary")])) == 1


def test_legendary_roll_is_rare_when_regular_cards_are_available(monkeypatch):
    rng = random.Random(7)
    chances = iter([0.01, 0.009])
    monkeypatch.setattr(rng, "random", lambda: next(chances))
    roster = make_roster([card(i, rarity="legendary" if i == 0 else "rare") for i in range(12)])
    draft = Draft(roster, rng)
    assert not draft.current.legendary
    draft.reroll()
    hero = draft.current
    assert hero.legendary
    assert hero.draft_score(hero.signature) == 100
    assert all(hero.draft_score(trait) == hero.scores[trait] for trait in TRAITS if trait != hero.signature)
    draft.reroll()
    assert not draft.current.legendary


def test_discovery_records_only_selected_traits_and_only_completed_drafts():
    roster = make_roster([card(i) for i in range(10)])
    draft = Draft(roster, random.Random(7))
    known = {draft.current.key: ["Leadership"]}
    first = draft.current.key
    draft.pick("Strength")
    with pytest.raises(ValueError):
        discover(known, draft)
    assert known == {first: ["Leadership"]}
    for trait in TRAITS[1:]:
        draft.pick(trait)
    assert discover(known, draft) == 10
    assert known[first] == ["Leadership", "Strength"]
    assert discover(known, draft) == 0


def test_early_choices_change_the_score_without_changing_the_rolls():
    roster = make_roster([card(i) for i in range(len(TRAITS))])
    game = Draft(roster, random.Random(7))
    roll_order = []
    for trait in TRAITS:
        roll_order.append(game.current.key)
        game.pick(trait)

    profiles = {roll_order[0]: {"Combat": 95, "Speed": 65},
                roll_order[-1]: {"Combat": 25, "Speed": 90}}
    roster = [
        replace(hero, scores={**hero.scores, **profiles.get(hero.key, {})})
        for hero in roster
    ]
    middle_traits = [trait for trait in TRAITS if trait not in {"Combat", "Speed"}]
    final_drafts = []
    for first, last in (("Combat", "Speed"), ("Speed", "Combat")):
        draft = Draft(roster, random.Random(7))
        for expected, trait in zip(roll_order, [first, *middle_traits, last]):
            assert draft.current.key == expected
            draft.pick(trait)
        final_drafts.append(draft)

    saved_slot, left_open = final_drafts
    assert left_open.picks["Combat"].draft_score("Combat") == 25
    assert saved_slot.score - left_open.score == pytest.approx(9.5)



def test_scarlet_witch_specializes_in_magic_even_on_legendary_printings():
    roster = make_roster([
        card(1, "Scarlet Witch", "Marvel Rivals"),
        card(2, "Wanda Maximoff", "Marvel Rivals", rarity="legendary"),
    ])
    witch, = roster
    assert witch.top_traits() == ["Abilities", "Power"]
    assert witch.signature == "Abilities"
    assert witch.scores["Power"] > witch.scores["Endurance"]
    assert "chaos magic" in witch.introduction
