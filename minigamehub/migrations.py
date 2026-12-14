"""One-time upgrades for settings a server already has saved.

Red only applies a registered default to a key that was never set, so changing the defaults in
config_schema.py never changes a live server. These helpers move saved settings forward once.
"""

OLD_DAILY_CAP = 5000
NEW_DAILY_CAP = 15000
RETIRED_GAMES = ("reacttowin", "boss")


def retire_games(games: dict) -> bool:
    """Drop the saved config of games that no longer exist (reacttowin and boss, retired 2026-12). Returns True if any was removed.

    Members' lifetime win counts stay in their own stats; only the per-server game settings go.
    """
    gone = [key for key in RETIRED_GAMES if key in games]
    for key in gone:
        del games[key]
    return bool(gone)


def upgrade_pacing(pacing_conf: dict) -> bool:
    """Raise the shared daily cap from the old default once (a cap an admin changed is left alone)."""
    if pacing_conf.get("cap_v2"):
        return False
    if pacing_conf.get("daily_cap_per_user") == OLD_DAILY_CAP:
        pacing_conf["daily_cap_per_user"] = NEW_DAILY_CAP
    pacing_conf["cap_v2"] = True
    return True
