from dataclasses import dataclass


@dataclass(frozen=True)
class Character:
    key: str
    card_id: int
    name: str
    series: str
    rarity: str
    scores: dict[str, int]
    discovery_keys: tuple[str, ...]
    introduction: str = ""
    anilist_id: int | None = None

    def known_traits(self, known: dict[str, list[str]]) -> set[str]:
        return {trait for key in self.discovery_keys for trait in known.get(key, ())}

    @property
    def legendary(self) -> bool:
        return self.rarity == "legendary"

    @property
    def signature(self) -> str | None:
        if self.legendary:
            return max(self.scores, key=self.scores.__getitem__)
        return None

    @property
    def profile_url(self) -> str | None:
        if self.anilist_id:
            return f"https://anilist.co/character/{self.anilist_id}"
        return None

    def suggested_traits(self, open_traits: list[str]) -> list[str]:
        return sorted(open_traits, key=self.draft_score, reverse=True)[:2]

    def draft_score(self, trait: str) -> int:
        return 100 if trait == self.signature else self.scores[trait]
