import random

import pytest

from .engine import Draft, load_universes


UNIVERSE, = load_universes().values()


def test_rolls_are_unique_and_rerolls_keep_the_same_slot_open():
    draft = Draft(UNIVERSE, random.Random(7))
    seen = {draft.current.name}
    for _ in range(2):
        draft.reroll()
        assert draft.current.name not in seen
        seen.add(draft.current.name)
    assert not draft.picks
    with pytest.raises(ValueError):
        draft.reroll()

    for trait in UNIVERSE.traits:
        draft.pick(trait)
        if not draft.complete:
            assert draft.current.name not in seen
            seen.add(draft.current.name)
    assert len(seen) == 12
    with pytest.raises(ValueError):
        draft.pick(UNIVERSE.traits[0])


def test_locked_slot_does_not_consume_a_character():
    draft = Draft(UNIVERSE, random.Random(7))
    trait = UNIVERSE.traits[0]
    draft.pick(trait)
    current = draft.current
    with pytest.raises(ValueError):
        draft.pick(trait)
    assert draft.current is current
    assert len(draft.picks) == 1


def test_result_uses_only_the_selected_trait_scores():
    draft = Draft(UNIVERSE, random.Random(7))
    expected = []
    for trait in UNIVERSE.traits:
        expected.append(draft.current.scores[trait])
        draft.pick(trait)
    assert draft.score == sum(expected) / len(expected)
    assert draft.rank == "B · Vanguard"


def test_legendary_rolls_include_rerolls_and_do_not_repeat(monkeypatch):
    rng = random.Random(7)
    chances = iter([0.01, 0.009, 0.0])
    monkeypatch.setattr(rng, "random", lambda: next(chances))
    draft = Draft(UNIVERSE, rng)
    assert draft.current.signature_trait is None
    draft.reroll()
    first_legend = draft.current
    assert first_legend.scores[first_legend.signature_trait] == 100
    draft.reroll()
    second_legend = draft.current
    assert second_legend.scores[second_legend.signature_trait] == 100
    assert first_legend != second_legend
    draft.pick(second_legend.signature_trait)
    assert draft.current.signature_trait is None
