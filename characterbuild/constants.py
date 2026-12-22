from pathlib import Path

COG_VERSION = "1.0.0"
DEFAULT_UNIVERSE = "breaklight"
ROSTER_DIR = Path(__file__).with_name("data")
REROLLS = 2
LEGENDARY_CHANCE = 0.01
IDLE_TIMEOUT = 180
RANKS = (
    (90, "S · Iconic"),
    (80, "A · Elite"),
    (70, "B · Vanguard"),
    (60, "C · Rookie"),
    (0, "D · Underdog"),
)
