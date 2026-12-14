"""The shared drop timer: one clock for every game, plus the quiet-room pause.

Replaced the old per-game timers in 2026-12. Every game used to run its own
min/max timer, so the combined rate was the sum of all of them and drops
fired whenever anyone had posted recently, even into a room with one person
in it. Now:

- One `next_drop` time per server. After a drop ends, the next one is rolled
  from `gap_min`..`gap_max`, stretched by adaptive pacing when chat is thin.
- The game is picked by weight among the enabled games, never the same game
  twice in a row (unless only one is on).
- The room is "quiet" when `quiet_talkers` or fewer distinct people posted in
  the last `quiet_window` seconds. Nothing drops while it is quiet. When it
  wakes up, the next drop waits at least `wake_delay` seconds so the first
  people back get to talk before a game lands on them.

No discord or redbot imports, so this is testable on its own.
"""
import random
from typing import Dict, Optional, Sequence

DEFAULT_TIMER = {
    "gap_min": 720,       # 12 min: busy-chat gap between drops
    "gap_max": 900,       # 15 min
    "next_drop": 0,       # epoch seconds
    "quiet_talkers": 1,   # this many talkers or fewer = quiet, no drops
    "quiet_window": 600,  # over the last 10 min
    "wake_delay": 180,    # 3 min of chat before the first drop after a quiet spell
}


def roll_gap(timer: dict, mult: float = 1.0, rng: random.Random = random) -> float:
    """Seconds until the next drop: a random point in the busy gap, stretched by the pacing multiplier."""
    lo, hi = timer["gap_min"], timer["gap_max"]
    return rng.uniform(lo, hi) * max(mult, 1.0)


def is_quiet(talkers: int, timer: dict) -> bool:
    return talkers <= timer["quiet_talkers"]


def after_wake(next_drop: float, now: float, timer: dict) -> float:
    """The next drop time once the room has just woken up: never sooner than the wake delay."""
    return max(next_drop, now + timer["wake_delay"])


def pick_game(games: Dict[str, dict], keys: Sequence[str], last: Optional[str], rng: random.Random = random) -> Optional[str]:
    """A weighted pick among enabled games, skipping the last one played when another is available."""
    enabled = [k for k in keys if games.get(k, {}).get("enabled") and games[k].get("weight", 1) > 0]
    if not enabled:
        return None
    pool = [k for k in enabled if k != last] or enabled
    weights = [games[k].get("weight", 1) for k in pool]
    return rng.choices(pool, weights=weights, k=1)[0]


def chance_table(games: Dict[str, dict], keys: Sequence[str]) -> Dict[str, float]:
    """Each enabled game's share of drops in percent, ignoring the no-repeat rule."""
    enabled = {k: games[k].get("weight", 1) for k in keys if games.get(k, {}).get("enabled") and games[k].get("weight", 1) > 0}
    total = sum(enabled.values())
    return {k: 100 * w / total for k, w in enabled.items()} if total else {}
