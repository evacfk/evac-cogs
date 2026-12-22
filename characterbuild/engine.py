from collections import defaultdict
import random
import re

from .constants import DRAFT_COLLECTION_ALIASES, DRAFT_COLLECTIONS, LEGENDARY_CHANCE, RANKS, REROLLS, TRAITS
from .lore import INTRODUCTIONS, LORE
from .models import Character


def normalize(value: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", value.casefold()))


def base_name(name: str) -> str:
    return normalize(re.sub(r"\s*\(winter\)\s*$", "", name, flags=re.IGNORECASE))


LORE_BY_NAME = {
    (series_name, name): (f"lore:{series_names[0]}|{names[0]}", scores)
    for series_names, profiles in LORE.items()
    for series_name in (*series_names, "winter 2026")
    for names, scores in profiles.items()
    for name in names
}

INTRODUCTIONS_BY_KEY = {
    f"lore:{series}|{name}": introduction
    for series, characters in INTRODUCTIONS.items()
    for name, introduction in characters.items()
}


def character_profile(card: dict) -> tuple[str, dict]:
    name = base_name(card["name"])
    series_names = tuple(filter(None, map(normalize, (card["series_alt"], card["series"]))))
    for series in series_names:
        if (series, name) in LORE_BY_NAME:
            return LORE_BY_NAME[series, name]
    primary_series = series_names[0] if series_names else ""
    return f"name:{primary_series}|{name}", {}


def make_roster(cards: list[dict]) -> list[Character]:
    """Resolve alternate printings to one playable character."""
    profiles = [(card, *character_profile(card)) for card in cards]
    named_ids = {
        identity: card["anilist_id"] for card, identity, _ in profiles
        if card["anilist_id"] is not None
    }
    lore_ids = {
        card["anilist_id"]: (identity, lore) for card, identity, lore in profiles
        if card["anilist_id"] is not None and lore
    }
    groups = defaultdict(list)
    for card, identity, lore in profiles:
        anilist_id = card["anilist_id"] or named_ids.get(identity)
        if anilist_id in lore_ids:
            identity, lore = lore_ids[anilist_id]
        key = identity if lore or not anilist_id else f"anilist:{anilist_id}"
        groups[key].append((card, lore))

    roster = []
    for key, versions in groups.items():
        card, lore = max(versions, key=lambda entry: entry[0]["rarity"] == "legendary")
        discovery_keys = {key}
        anilist_id = card["anilist_id"]
        for version, _ in versions:
            discovery_keys.add(f"card:{version['card_id']}")
            if version["anilist_id"] is not None:
                discovery_keys.add(f"anilist:{version['anilist_id']}")
                anilist_id = anilist_id or version["anilist_id"]
        rng = random.Random(key)
        scores = {trait: rng.randint(52, 83) for trait in TRAITS}
        scores.update(lore)
        roster.append(Character(key, card["card_id"], card["name"],
                                card["series_alt"] or card["series"], card["rarity"], scores,
                                tuple(sorted(discovery_keys)), INTRODUCTIONS_BY_KEY.get(key, ""), anilist_id))
    return roster


def make_draft_roster(cards: list[dict]) -> list[Character]:
    allowed_series = {normalize(series) for series in (*DRAFT_COLLECTIONS, *DRAFT_COLLECTION_ALIASES)}
    eligible = [
        card for card in cards
        if normalize(card["series"]) in allowed_series or normalize(card["series_alt"]) in allowed_series
    ]
    return make_roster(eligible)


class Draft:
    def __init__(self, roster: list[Character], rng: random.Random | None = None):
        if len(roster) < len(TRAITS):
            raise ValueError("You need one unique character for each trait.")
        self._rng = rng or random.Random()
        self._regular = [character for character in roster if not character.legendary]
        self._legendary = [character for character in roster if character.legendary]
        self._rng.shuffle(self._regular)
        self._rng.shuffle(self._legendary)
        self.picks: dict[str, Character] = {}
        self.rerolls = min(REROLLS, len(roster) - len(TRAITS))
        self.current = self._draw()

    def _draw(self) -> Character:
        # The open traits never affect which card comes next.
        if self._legendary and (not self._regular or self._rng.random() < LEGENDARY_CHANCE):
            return self._legendary.pop()
        return self._regular.pop()

    @property
    def complete(self) -> bool:
        return len(self.picks) == len(TRAITS)

    def pick(self, trait: str) -> None:
        if self.complete or trait not in TRAITS or trait in self.picks:
            raise ValueError("That trait cannot be picked.")
        self.picks[trait] = self.current
        if not self.complete:
            self.current = self._draw()

    def reroll(self) -> None:
        if self.complete or not self.rerolls:
            raise ValueError("No rerolls are available.")
        self.rerolls -= 1
        self.current = self._draw()

    @property
    def score(self) -> float:
        if not self.complete:
            raise ValueError("Finish the draft to reveal its score.")
        return sum(character.draft_score(trait) for trait, character in self.picks.items()) / len(TRAITS)

    @property
    def rank(self) -> str:
        score = self.score
        return next(rank for minimum, rank in RANKS if score >= minimum)


def discover(known: dict[str, list[str]], draft: Draft) -> int:
    if not draft.complete:
        raise ValueError("Finish the draft to record discoveries.")
    added = 0
    for trait, hero in draft.picks.items():
        if trait not in hero.known_traits(known):
            added += 1
        for key in hero.discovery_keys:
            traits = known.setdefault(key, [])
            if trait not in traits:
                traits.append(trait)
    return added
