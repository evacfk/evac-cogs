"""Role pings for daily games and the Wonderland Wordle reminder."""

from uuid import NAMESPACE_URL, uuid5

import discord

from . import engine
from .constants import BOT_COMMANDS_CHANNEL_ID, DAILY_GAMES_ROLE_ID, WORDLE_REMINDER_HOUR


async def game_ping_role(guild, conf):
    role_id = await conf.ping_role_id()
    return guild.get_role(DAILY_GAMES_ROLE_ID if role_id is None else role_id)


def game_mentions(role):
    return discord.AllowedMentions(roles=[role] if role else False, users=False, everyone=False, replied_user=False)


async def wordle_tick(guild, conf, lock, now_ts):
    channel = guild.get_channel(BOT_COMMANDS_CHANNEL_ID)
    if channel is None or engine.pt_hour(now_ts) < WORDLE_REMINDER_HOUR:
        return
    today = engine.pt_date(now_ts)
    async with lock:
        if await conf.wordle_reminder_date() == today:
            return
        role = await game_ping_role(guild, conf)
        prefix = f"{role.mention} " if role else ""
        nonce = uuid5(NAMESPACE_URL, f"verdict/wordle/{guild.id}/{today}").hex[:24]
        await channel.send(f"{prefix}Play today’s Wordle with `/wordle`.", allowed_mentions=game_mentions(role), nonce=nonce)
        await conf.wordle_reminder_date.set(today)
