"""The `.gambleset` control panel: the hub channel, the thread timeouts and the hub menu.

Specs only; every change goes through the cog's `_apply_*` methods. The owner-only game registry
(`.gamblehub addgame`, `addmodalgame`, `removegame`, `notifyrecipient`), `lockdown` and `listgames` stay commands.
"""
from .settings_panel import Field, Spec

INTRO = ("Pick a setting. Changes save as soon as you choose. After changing the hub channel, press "
         "Post / refresh hub menu. The command reply channel is where hub games in `post` mode run (set it before "
         "adding one). The game registry (`.gamblehub addgame`, `removegame`, `listgames`) stays as commands.")


def _apply(name):
    async def apply(cog, guild, member, value):
        return await getattr(cog, name)(guild, member, value)
    return apply


async def _channel_get(cog, guild):
    return await cog.config.guild(guild).bot_channel_id()


def _channel_fmt(value, guild):
    if not value:
        return "not set (`.gamble` falls back to the channel it is used in)"
    channel = guild.get_channel(value)
    return channel.mention if channel is not None else f"MISSING (id {value})"


async def _post_channel_get(cog, guild):
    return await cog.config.guild(guild).post_channel_id()


def _post_channel_fmt(value, guild):
    if not value:
        return "not set (`post` mode games can't run until you pick one)"
    channel = guild.get_channel(value)
    return channel.mention if channel is not None else f"MISSING (id {value})"


async def _timeouts_get(cog, guild):
    conf = cog.config.guild(guild)
    return {"personal": await conf.timeout_minutes(), "shared": await conf.shared_timeout_minutes()}


async def _hub_only_get(cog, guild):
    return await cog.config.guild(guild).hub_only()


async def _style_get(cog, guild):
    return await cog.config.guild(guild).hub_style()


def build_specs():
    return [
        Spec("channel", "Hub channel", "Hub", "channel", get=_channel_get, apply=_apply("_apply_channel"), fmt=_channel_fmt,
             channel_types=("text",), help="Where personal and shared threads spawn from."),
        Spec("post_channel", "Command reply channel", "Hub", "channel", get=_post_channel_get,
             apply=_apply("_apply_post_channel"), fmt=_post_channel_fmt, channel_types=("text",),
             help="Where hub games in `post` mode (like Daily Cards) run, as if the player typed the command there. "
                  "Normally #bot-commands."),
        Spec("hub_menu", "Post / refresh hub menu", "Hub", "action", apply=_apply("_apply_post_hub"),
             button="Post / refresh hub menu", help="Posts the button menu in the hub channel, or updates the existing one."),
        Spec("hub_style", "Hub look", "Hub", "choice", get=_style_get, apply=_apply("_apply_hub_style"),
             fmt=lambda v, g: {"card": "card with a rotating banner", "classic": "classic embed and buttons"}.get(v, "?"),
             choices=(("Card with a rotating banner", "card"), ("Classic embed and buttons", "classic")),
             help="Switches the hub message straight away. Banners: attach images to `.gamblehub banners`."),
        Spec("hub_only", "Button-only commands", "Hub", "modal", get=_hub_only_get, apply=_apply("_apply_hub_only"),
             fmt=lambda v, g: ", ".join(f"`.{n}`" for n in v) if v else "none",
             button="Edit…",
             help="Typed outside the casino, these point the member to the hub button instead of running. "
                  "The buttons still work. Only commands that have a hub button.",
             fields=(Field("names", "Commands, one per line (blank = none)", value=lambda v: "\n".join(v or []),
                           style="long", required=False, max_length=500),)),
        Spec("timeouts", "Thread timeouts", "Hub", "modal", get=_timeouts_get, apply=_apply("_apply_timeouts"),
             fmt=lambda v, g: f"personal {v['personal']} min · shared {v['shared']} min of inactivity" if v else "?",
             button="Edit…",
             fields=(Field("personal", "Personal threads, minutes of inactivity", value=lambda v: str(v["personal"]), max_length=5),
                     Field("shared", "Shared tables, minutes of inactivity", value=lambda v: str(v["shared"]), max_length=5))),
    ]
