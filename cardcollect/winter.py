"""The bundled Winter 2026 collection."""

from pathlib import Path

SERIES = "Winter 2026"
RETIRE_ON = "2027-01-15"
BOOST = 3.0
CUTOFF_LABEL = "midnight Pacific at the start of January 15, 2027"

ART_DIR = Path(__file__).parent / "assets" / "winter2026"
ROSTER = (
    ("hinata", "Shoyo Hinata (Winter)", "common"),
    ("anya", "Anya Forger (Winter)", "common"),
    ("tanjiro", "Tanjiro Kamado (Winter)", "common"),
    ("nanami", "Kento Nanami (Winter)", "common"),
    ("reigen", "Reigen Arataka (Winter)", "common"),
    ("eren", "Eren Yeager (Winter)", "rare"),
    ("yor", "Yor Forger (Winter)", "rare"),
    ("frieren", "Frieren (Winter)", "epic"),
)


def read_art():
    return [(name, rarity, (ART_DIR / f"{slug}.png").read_bytes()) for slug, name, rarity in ROSTER]
