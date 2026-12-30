"""The `.minigamehub` control panel: spawning, per-game timing, payout pacing, adaptive pacing and coin drops.

Specs only; every change goes through the cog's `_apply_*` methods. Per-game details (messages, timeouts,
rewards) stay in `.minigamehub settings`, hunt's animals in `.minigamehub huntanimals`.
"""
from . import droptimer
from .constants import GAME_KEYS
from .settings_panel import Field, ItemAction, PanelError, Spec

INTRO = ("Pick a section, then a setting. Changes save as soon as you choose. More: `.minigamehub settings` (per-game "
         "messages, timeouts and rewards), `huntanimals`, `schedule`, `test <game>`, `diagnostics`, `stats`.")


def _fmt_secs(seconds) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds}s"
    minutes = seconds / 60
    if minutes < 120:
        return f"{minutes:g}m"
    return f"{minutes / 60:.1f}h"


def _conf(key):
    async def get(cog, guild):
        return await getattr(cog.config.guild(guild), key)()
    return get


def _channel_fmt(value, guild):
    if not value:
        return "not set"
    channel = guild.get_channel(value)
    return channel.mention if channel is not None else f"MISSING (id {value})"


def _apply(name):
    async def apply(cog, guild, member, value):
        return await getattr(cog, name)(guild, member, value)
    return apply


async def _timer_get(cog, guild):
    t = await cog.config.guild(guild).drop_timer()
    return {"gap_min": t["gap_min"] / 60, "gap_max": t["gap_max"] / 60, "talkers": t["quiet_talkers"],
            "window": t["quiet_window"] / 60, "wake": t["wake_delay"] / 60}


async def _games_get(cog, guild):
    games = await cog.config.guild(guild).games()
    shares = droptimer.chance_table(games, GAME_KEYS)
    out = []
    for key in GAME_KEYS:
        g = games[key]
        reward = "" if "reward_range" not in g else f", reward {g['reward_range'][0]:,}-{g['reward_range'][1]:,}"
        share = f"{shares[key]:.0f}% of drops" if key in shares else "never picked"
        out.append((key, f"{key} ({'on' if g['enabled'] else 'off'})", f"weight {g.get('weight', 1):g} ({share}){reward}"))
    return out


async def _game_get(cog, guild, key):
    games = await cog.config.guild(guild).games()
    if key not in games:
        raise PanelError("That game no longer exists.")
    g = games[key]
    reward = g.get("reward_range") or ["", ""]
    return {"weight": f"{g.get('weight', 1):g}", "reward_min": str(reward[0]), "reward_max": str(reward[1])}


async def _game_save(cog, guild, member, key, values, picked):
    return await cog._apply_game_save(guild, member, key, values, picked)


async def _game_toggle(cog, guild, member, key):
    return await cog._apply_game_toggle(guild, member, key)


async def _pacing_get(cog, guild):
    pc = await cog.config.guild(guild).payout_pacing()
    return {"daily_cap": pc["daily_cap_per_user"], "taper_start": pc["taper_start_pct"], "taper_floor": pc["taper_floor_pct"]}


async def _adaptive_enabled_get(cog, guild):
    return (await cog.config.guild(guild).adaptive_pacing()).get("enabled", True)


async def _adaptive_get(cog, guild):
    ap = await cog.config.guild(guild).adaptive_pacing()
    return {"busy": ap["busy_threshold"], "quiet": ap["quiet_threshold"], "multiplier": ap["quiet_multiplier"],
            "grace_minutes": ap["startup_grace_seconds"] / 60}


async def _plant_get(cog, guild):
    return await cog.config.guild(guild).plant()


async def _plant_get(cog, guild):
    return await cog.config.guild(guild).plant()


async def _plant_enabled(cog, guild):
    return (await _plant_get(cog, guild))["enabled"]


def build_specs():
    from .payment_review import review_spec
    return [
        # -- Spawning --------------------------------------------------------------------------
        Spec("enabled", "Spawning", "Spawning", "toggle", get=_conf("enabled"), apply=_apply("_apply_enabled"),
             help="Turning it on seeds the scenario pools and re-rolls every game's timer."),
        Spec("channel", "Spawn channel", "Spawning", "channel", get=_conf("spawn_channel"), apply=_apply("_apply_channel"),
             fmt=_channel_fmt, channel_types=("text",), help="Games only spawn here, and only while it is active."),
        Spec("drop_gap", "Drop timer", "Spawning", "modal", get=_timer_get, apply=_apply("_apply_drop_gap"),
             fmt=lambda v, g: f"one drop every {v['gap_min']:g}-{v['gap_max']:g} min when busy" if v else "?",
             button="Edit…",
             fields=(Field("gap_min", "Shortest gap between drops, minutes", value=lambda v: f"{v['gap_min']:g}", max_length=6),
                     Field("gap_max", "Longest gap between drops, minutes", value=lambda v: f"{v['gap_max']:g}", max_length=6)),
             help="One clock for every game. Adaptive pacing stretches the gap when chat thins out."),
        Spec("quiet_pause", "Quiet pause", "Spawning", "modal", get=_timer_get, apply=_apply("_apply_quiet_pause"),
             fmt=lambda v, g: (f"pause at {v['talkers']} talker{'s' if v['talkers'] != 1 else ''} or fewer in {v['window']:g} min, "
                               f"{v['wake']:g} min wait after" if v else "?"),
             button="Edit…",
             fields=(Field("talkers", "Pause at this many talkers or fewer", value=lambda v: str(v["talkers"]), max_length=3),
                     Field("window", "Counted over the last N minutes", value=lambda v: f"{v['window']:g}", max_length=5),
                     Field("wake", "Minutes of chat before the first drop", value=lambda v: f"{v['wake']:g}", max_length=5)),
             help="No drops at all while the room is this quiet. Puzzle and member coin drops aren't affected."),
        Spec("games", "Games", "Spawning", "collection", get=_games_get, item_get=_game_get, save=_game_save,
             can_add=False,
             fields=(Field("weight", "Weight: share of drops (0 = never)", value=lambda r: r.get("weight", "1"), max_length=6),
                     Field("reward_min", "Reward minimum (blank = unchanged)", value=lambda r: r.get("reward_min", ""),
                           required=False, max_length=9),
                     Field("reward_max", "Reward maximum (blank = unchanged)", value=lambda r: r.get("reward_max", ""),
                           required=False, max_length=9)),
             item_actions=(ItemAction("Turn on / off", _game_toggle),),
             help="Pick a game to change its share of drops and its base reward, or turn it on or off."),
        # -- Pacing ----------------------------------------------------------------------------------
        Spec("payout", "Daily payout cap", "Pacing", "modal", get=_pacing_get, apply=_apply("_apply_pacing"),
             fmt=lambda v, g: (f"{v['daily_cap']:,} per user, taper {v['taper_start']:g}% down to {v['taper_floor']:g}%" if v else "?"),
             button="Edit…",
             fields=(Field("daily_cap", "Daily cap per user, all games combined", value=lambda v: str(v["daily_cap"]), max_length=9),
                     Field("taper_start", "Taper starts at this % of the cap", value=lambda v: f"{v['taper_start']:g}", max_length=5),
                     Field("taper_floor", "Lowest reward % once at the cap", value=lambda v: f"{v['taper_floor']:g}", max_length=5)),
             help="Rewards shrink as a member nears their daily cap, down to the floor."),
        Spec("adaptive_enabled", "Adaptive pacing", "Pacing", "toggle", get=_adaptive_enabled_get,
             apply=_apply("_apply_adaptive_enabled"),
             help="On: games stretch out as chat gets quiet. Off: every game uses its own timing as-is."),
        Spec("adaptive", "Adaptive tuning", "Pacing", "modal", get=_adaptive_get, apply=_apply("_apply_adaptive"),
             fmt=lambda v, g: (f"busy {v['busy']}+, quiet {v['quiet']} or fewer, {v['multiplier']:g}x slower, "
                               f"{v['grace_minutes']:g} min grace" if v else "?"),
             button="Edit…",
             fields=(Field("busy", "Busy: talkers in the last 5 min", value=lambda v: str(v["busy"]), max_length=4),
                     Field("quiet", "Quiet: talkers in the last 5 min", value=lambda v: str(v["quiet"]), max_length=4),
                     Field("multiplier", "How many times slower when quiet", value=lambda v: f"{v['multiplier']:g}", max_length=5),
                     Field("grace_minutes", "Startup grace, minutes", value=lambda v: f"{v['grace_minutes']:g}", max_length=5)),
             help="After a reload the live reading is blank, so a fixed blend is used for the grace period."),
        # -- Coin drops ----------------------------------------------------------------------------------
        Spec("plant_enabled", "Coin drops", "Coin drops", "toggle", get=_plant_enabled, apply=_apply("_apply_plant_enabled"),
             help="Members drop their own coins in #cuddle from the #wondercasino dropdown. 10% of every drop is burned."),
        Spec("plant_limits", "Drop size limits", "Coin drops", "modal", get=_plant_get, apply=_apply("_apply_plant_limits"),
             fmt=lambda v, g: f"{v['min']:,} to {v['max']:,}" if v else "?", button="Edit…",
             fields=(Field("min", "Smallest drop", value=lambda v: str(v["min"]), max_length=9),
                     Field("max", "Largest drop", value=lambda v: str(v["max"]), max_length=9)),
             help="What one drop can hold. Each member can drop once every 10 minutes."),
        review_spec("Spawning", "plant"),
    ]
