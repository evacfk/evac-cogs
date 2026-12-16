"""The `.duelset` control panel: wager limits, house cut, side bets, season. Specs only; changes go through the cog's `_apply_*`."""
from .settings_panel import Field, Spec

INTRO = ("Wager limits and cooldown, the house cut and side bets, and where season results post. "
         "`.duelset version` confirms the build.")


async def _get(cog, guild):
    return await cog.config.guild(guild).all()


def _fmt(value, guild):
    if not value:
        return "?"
    high = value["max_bet"]
    return (f"wager {value['min_bet']:,} to {'no cap' if not high else format(high, ',')}, "
            f"cooldown {value['cooldown']}s" + ("" if value["cooldown"] else " (off)"))


def _economy_fmt(value, guild):
    if not value:
        return "?"
    rake, share = value["rake_pct"], value["pot_share"]
    return (f"house cut {rake}% (prizes {share}%, burned {100 - share}% of it), "
            f"quest floor {value['quest_min_wager']:,}")


def _channel_fmt(value, guild):
    if not value:
        return "the channel of the first duel of the month"
    channel = guild.get_channel(value)
    return channel.mention if channel is not None else f"MISSING (id {value})"


async def _channel_get(cog, guild):
    return await cog.config.guild(guild).announce_channel()


def _match_fmt(value, guild):
    return _channel_fmt(value, guild) if value else "off"


async def _match_get(cog, guild):
    return await cog.config.guild(guild).match_channel()


async def _side_get(cog, guild):
    return await cog.config.guild(guild).side_bets()


def _apply(name):
    async def apply(cog, guild, member, value):
        return await getattr(cog, name)(guild, member, value)
    return apply


def build_specs():
    return [
        Spec("limits", "Wager limits and cooldown", "Rules", "modal", get=_get, apply=_apply("_apply_limits"), fmt=_fmt,
             button="Edit…",
             fields=(
                 Field("min_bet", "Minimum wager (0 = none)", value=lambda v: str(v["min_bet"]), max_length=12),
                 Field("max_bet", "Maximum wager (0 = no cap)", value=lambda v: str(v["max_bet"]), max_length=12),
                 Field("cooldown", "Cooldown between duels, seconds (0 = off)", value=lambda v: str(v["cooldown"]), max_length=8),
             ),
             help="The cooldown starts for both players when a duel finishes."),
        Spec("side_bets", "Side bets", "Rules", "toggle", get=_side_get, apply=_apply("_apply_side_bets"),
             help="Spectators back a fighter before the first result. Off only affects new duels."),
        Spec("match", "Matchmaking channel", "Rules", "channel", get=_match_get, apply=_apply("_apply_match"),
             fmt=_match_fmt, channel_types=("text",), clearable=True,
             help="Where Find a duel (on the Play card) posts matches. Clear it to switch matchmaking off."),
        Spec("economy", "House cut and quest floor", "Economy", "modal", get=_get, apply=_apply("_apply_economy"),
             fmt=_economy_fmt, button="Edit…",
             fields=(
                 Field("rake_pct", "House cut, percent of each pot (0-20)", value=lambda v: str(v["rake_pct"]), max_length=2),
                 Field("pot_share", "Share of the cut that funds season prizes, percent (0-100)",
                       value=lambda v: str(v["pot_share"]), max_length=3),
                 Field("quest_min_wager", "Smallest wager that counts for the daily quest",
                       value=lambda v: str(v["quest_min_wager"]), max_length=12),
             ),
             help="The rest of the cut is burned. Side bets pay the same cut out of the losing pool."),
        Spec("announce", "Season results channel", "Season", "channel", get=_channel_get, apply=_apply("_apply_announce"),
             fmt=_channel_fmt, channel_types=("text",), clearable=True,
             help="Where the monthly winners are announced."),
        Spec("usage", "Show usage numbers", "Season", "action", apply=_apply("_apply_usage"), button="Show",
             help="Duels, players, matchmaking, open challenges, rematches, side bets and coins burned."),
    ]
