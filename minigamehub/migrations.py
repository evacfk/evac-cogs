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


OLD_TIMER_FIELDS = ("min_frequency", "max_frequency", "next_spawn", "adaptive_pacing")
REFERENCE_GAP = 3000  # the old default per-game average (25-75 min); a game on that average gets weight 1


def move_to_shared_timer(games: dict) -> bool:
    """Swap each game's own timer for a weight on the shared drop timer (2026-12). Returns True if anything changed.

    A game's weight comes from its old average gap, so an admin's relative mix carries over: a game set to
    come round twice as often as the default gets weight 2, half as often gets 0.5. Idempotent.
    """
    changed = False
    for conf in games.values():
        if not isinstance(conf, dict) or not any(f in conf for f in OLD_TIMER_FIELDS):
            continue
        lo, hi = conf.get("min_frequency"), conf.get("max_frequency")
        if "weight" not in conf and lo and hi:
            conf["weight"] = max(0.1, round(REFERENCE_GAP / ((lo + hi) / 2), 1))
        for field in OLD_TIMER_FIELDS:
            conf.pop(field, None)
        changed = True
    return changed


def upgrade_pacing(pacing_conf: dict) -> bool:
    """Raise the shared daily cap from the old default once (a cap an admin changed is left alone)."""
    if pacing_conf.get("cap_v2"):
        return False
    if pacing_conf.get("daily_cap_per_user") == OLD_DAILY_CAP:
        pacing_conf["daily_cap_per_user"] = NEW_DAILY_CAP
    pacing_conf["cap_v2"] = True
    return True
