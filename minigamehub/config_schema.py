"""Default Config schema for MinigameHub.

Mirrors the schema in claude/minigamehub-cog-design.md. Kept in its own module
so the shape is easy to diff against the design doc, and so games/migration
code can import DEFAULT_GUILD without pulling in the whole cog module.
"""
import copy

from .constants import DEFAULT_SPAWN_CHANNEL_ID
from .droptimer import DEFAULT_TIMER

# lootdrop's 54 scenarios are seeded in from
# scenarios.py at cog_load time (see minigamehub.py:_seed_scenarios), not
# baked into this static default, so a guild that customizes/deletes some
# doesn't get them silently re-added on every Config.register_guild call.

DEFAULT_GUILD = {
    "enabled": False,
    "spawn_channel": DEFAULT_SPAWN_CHANNEL_ID,
    # One shared clock for every game, plus the quiet-room pause (droptimer.py).
    "drop_timer": copy.deepcopy(DEFAULT_TIMER),

    "games": {
        "pet": {
            "enabled": True,
            "weight": 1,  # share of drops relative to the other games (0 = never picked)
            "reward_range": [100, 500],
            "spawn_message": "Hi! Can someone pet me?",
            "pet_reaction": "\U0001F44B",  # 👋
            "goodbye_message": "borf! (thanks h00man, have a doggocoin)",
            "window_seconds": 60,
        },
        "mathdrop": {
            "enabled": True,
            "weight": 1,
            "reward_range": [50, 550],
            "operators": ["+", "-", "*", "/"],
            "response_timeout": 10,
            "timeout_message": "Too slow!",
        },
        "hunt": {
            "enabled": True,
            "weight": 1,
            "reward_range": [50, 400],
            "response_timeout": 20,
            "trigger_mode": "both",  # "both" | "word" | "reaction"
            "shoot_word": "bang",
            "safe_word": "salute",
            "shoot_reaction": "\U0001F4A5",  # 💥
            "safe_reaction": "\U0001FAE1",   # 🫡
            # Flips to True once offerings.seed_hunt_offerings has added the
            # mouse / crow message for this guild, so admin edits stick.
            "offerings_seeded": False,
            "animals": {
                "dove": {"emoji": "\U0001F54A️", "text": "**_Coo!_**"},
                "penguin": {"emoji": "\U0001F427", "text": "**_Noot!_**"},
                "chicken": {"emoji": "\U0001F414", "text": "**_Bah-gawk!_**"},
                "duck": {"emoji": "\U0001F986", "text": "**_Quack!_**"},
                "turkey": {"emoji": "\U0001F983", "text": "**_Gobble-Gobble!_**"},
                "owl": {"emoji": "\U0001F989", "text": "**_Hoo-Hooo!_**"},
                "eagle": {"emoji": "\U0001F985", "text": "**_Caw!_**"},
                "dodo": {"emoji": "\U0001F9A4", "text": "**_Squak!_**"},
            },
            "safe_animals": {
                # key -> per-animal economy override. "safe": True means
                # shooting it costs penalty_pct of the shooter's balance and
                # reward_range is what saluting it pays instead; "safe":
                # False means it's a normal shoot target but reward_range
                # overrides the game-wide reward_range just for this animal
                # (penalty_pct is stored either way but only ever applied
                # while "safe" is True). An animal key with no entry here at
                # all just uses the game-wide reward_range, unaffected.
                # Optional "safe_word" overrides the game-wide safe_word for
                # just this animal (e.g. "caw" for a crow) -- unset means it
                # uses the game-wide word. Only meaningful while "safe": True.
                # Optional "success_text" turns it into an offering animal
                # (crow + shiny coin, mouse + cheese): that template is posted
                # on success instead of "saluted the X", and the salute
                # reaction is dropped for it. Placeholders: {user} {animal}
                # {amount} {currency}. See offerings.py.
                "eagle": {"safe": True, "penalty_pct": 8.0, "reward_range": [50, 200]},
            },
        },
        "lootdrop": {
            "enabled": True,
            "weight": 1,
            "reward_range": [100, 1000],
            "bad_outcome_chance": 30,
            "streak_bonus": 10,
            "streak_max": 5,
            "streak_timeout": 24,
            "party_drop_chance": 5,
            "party_drop_min": 50,
            "party_drop_max": 200,
            "party_drop_timeout": 30,
            "claim_timeout": 60,
            "scenarios": [],  # seeded from scenarios.SEED_LOOTDROP_SCENARIOS on first load
        },
        # Guess the card character from a pixelated picture (2026-12). Art and the card pick come from
        # cardcollect; guesses are replies to the drop; the winner gets one card pull (cardcollect.reward_card).
        "whosthat": {
            "enabled": True,
            "weight": 1,
            "rarities": ["epic", "legendary"],
            "stages": [8, 14, 24],     # blocks across at each reveal step
            "stage_seconds": 60,       # time per step; the round ends one step after the last picture
            "max_guesses": 3,          # wrong guesses per member per round
            "no_repeat": 40,           # a card can't come back for this many rounds
            "series_hint": True,       # name the series on the last step
        },
    },

    "payout_pacing": {
        "daily_cap_per_user": 15000,
        "taper_start_pct": 70,
        "taper_floor_pct": 15,
        "reset_timezone": "America/Los_Angeles",
    },

    # Adaptive spawn pacing (evac request, 2026-09-24) -- separate from
    # payout_pacing above (that's the per-user daily reward cap; this is how
    # often games spawn at all). Stretches the shared drop timer's gap
    # (drop_timer above) as chat gets quieter, so spawns thin out during dead stretches instead
    # of firing at the same rate as a busy afternoon. See
    # MinigameHub._pacing_multiplier for the exact math.
    "adaptive_pacing": {
        "enabled": True,
        # "How busy" is read as distinct people who've talked in the spawn
        # channel in the last 5 minutes (activity.py's concurrency window --
        # the same number diagnostics reports as avg_concurrency).
        "busy_threshold": 5,   # >= this many talkers = fully busy (the drop timer's gap used as-is)
        "quiet_threshold": 3,  # <= this many = slowest (gap stretched by quiet_multiplier)
        "quiet_multiplier": 3.0,
        # After every process restart/cog reload, the live "how busy" reading
        # is blank for a while (see ActivityTracker.current_concurrency) --
        # for this many seconds after startup, pacing uses a fixed
        # in-between value instead of trusting that blank reading as "dead
        # quiet". minigamehub reloads on every code deploy, so this matters
        # more here than it would for a cog that's rarely restarted.
        "startup_grace_seconds": 600,
    },

    "activity_tracking": {
        # hour-of-day (str "0".."23", America/Los_Angeles) -> stats dict
        "hourly_buckets": {},
        "sampling_since": 0,
    },

    # Observed spawn cadence (evac request, 2026-09-24: "this needs to be
    # continuous improvement") -- same hour-of-day bucket shape as
    # activity_tracking above, but for what actually spawned rather than
    # chat activity, so `.mgh diagnostics` can show whether adaptive pacing
    # is actually landing in the 5-10 min busy / 15-30 min quiet target
    # ranges, not just chat volume. Logged once per real scheduled spawn (see
    # MinigameHub._log_spawn) -- .mgh test spawns don't count. Starts empty
    # after this deploy since it's brand new; `.mgh diagnostics reset` clears
    # both this and activity_tracking to start a fresh sampling window after
    # a future tuning change.
    "spawn_pacing_tracking": {
        "hourly_buckets": {},
        "sampling_since": 0,
        "last_spawn_at": 0,  # epoch seconds of the most recent logged spawn (any game), for computing the next gap
    },

    # Member-funded coin drops (plant.py). "open" holds live drops so a restart can refund them.
    "plant": {"enabled": True, "min": 100, "max": 1000000, "drops": 0, "planted": 0, "burned": 0,
              "week": "", "week_planters": {}, "open": {}},

    "last_game": None,

    # Per-game counters for the feature review (see stats.bump_game): spawns, wins, unique winners, and for
    # whosthat also timeouts, solve time and solves by series. `.mgh diagnostics` shows them; reset clears them.
    "game_stats": {"since": 0},

}

DEFAULT_MEMBER = {
    "games": {},          # per-game-key -> {"good": int, "bad": int, "streak": int, "highest_streak": int}
    "payout_today": 0,
    "payout_day": "",     # ISO date string (America/Los_Angeles) payout_today applies to
    "lootdrop_streak": {"streak": 0, "highest_streak": 0, "last_claim": 0},  # timeout-based, ported from calamari/lootdrop
}
