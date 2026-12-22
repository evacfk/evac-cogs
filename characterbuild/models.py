from dataclasses import dataclass


@dataclass(frozen=True)
class Character:
    name: str
    icon: str
    description: str
    scores: dict[str, int]
    signature_trait: str | None = None


@dataclass(frozen=True)
class Universe:
    name: str
    traits: tuple[str, ...]
    characters: tuple[Character, ...]
