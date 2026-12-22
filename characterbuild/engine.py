import json
import random
from pathlib import Path

from .constants import LEGENDARY_CHANCE, RANKS, REROLLS, ROSTER_DIR
from .models import Character, Universe


def load_universes(directory: Path = ROSTER_DIR) -> dict[str, Universe]:
    universes = {}
    for path in sorted(directory.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        traits = tuple(data["traits"])
        characters = tuple(Character(**row) for row in data["characters"])
        if not 1 <= len(traits) <= 20 or len(set(traits)) != len(traits):
            raise ValueError(f"{path.name} must define 1 to 20 distinct traits")
        names = {character.name.casefold() for character in characters}
        regular_count = sum(character.signature_trait is None for character in characters)
        if len(names) != len(characters) or regular_count < len(traits) + REROLLS:
            raise ValueError(f"{path.name} needs unique names and enough regular characters for rerolls")
        for character in characters:
            if character.scores.keys() != set(traits) or any(
                type(score) is not int or not 0 <= score <= 100
                for score in character.scores.values()
            ):
                raise ValueError(f"{path.name}: {character.name} needs a score of 0–100 for each trait")
        for character in characters:
            trait = character.signature_trait
            if trait is not None and (
                trait not in traits
                or character.scores[trait] != 100
                or any(other.scores[trait] >= 100 for other in characters if other is not character)
            ):
                raise ValueError(f"{path.name}: {character.name} must uniquely lead its signature trait")
        universes[path.stem] = Universe(data["name"], traits, characters)
    return universes


class Draft:
    def __init__(self, universe: Universe, rng: random.Random | None = None):
        self.universe = universe
        self._rng = rng or random.Random()
        self._regular = [character for character in universe.characters if character.signature_trait is None]
        self._legendary = [character for character in universe.characters if character.signature_trait is not None]
        self._rng.shuffle(self._regular)
        self._rng.shuffle(self._legendary)
        self.picks: dict[str, Character] = {}
        self.rerolls = REROLLS
        self.current = self._draw()

    def _draw(self) -> Character:
        if self._legendary and self._rng.random() < LEGENDARY_CHANCE:
            return self._legendary.pop()
        return self._regular.pop()

    @property
    def complete(self) -> bool:
        return len(self.picks) == len(self.universe.traits)

    def pick(self, trait: str) -> None:
        if self.complete or trait not in self.universe.traits or trait in self.picks:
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
        return sum(character.scores[trait] for trait, character in self.picks.items()) / len(self.picks)

    @property
    def rank(self) -> str:
        score = self.score
        return next(rank for minimum, rank in RANKS if score >= minimum)
