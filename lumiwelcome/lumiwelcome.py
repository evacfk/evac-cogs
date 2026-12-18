"""LumiWelcome: welcome new Wonderland members with a Lumi voice clip.

On member join, generates a short Fish Audio (s3-pro-free) greeting in
Lumi's voice (voice B) and posts it as an MP3 in the configured channel,
mentioning the new member. Falls back to a plain text welcome if speech
generation fails, so a join is never greeted with silence.

Fish API key, in order of preference:
  1. Red shared API token:  [p]set api fish_audio api_key <key>
  2. Environment variable:  FISH_API_KEY
Never hard-code the key in this file.
"""

import io
import logging
import os
import random

import aiohttp
import discord
from redbot.core import Config, commands

from .constants import DEFAULT_GUILD_SETTINGS, FISH_MODEL, FISH_TTS_URL, GREETINGS, LUMI_REFERENCE_ID
from .engine import preview_name, spoken_name

log = logging.getLogger("red.lumiwelcome")


class LumiWelcome(commands.Cog):
    """Welcome new members with a Lumi voice clip."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(
            self, identifier=2026121801, force_registration=True)
        self.config.register_guild(**DEFAULT_GUILD_SETTINGS)
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=60))

    async def cog_unload(self):
        await self.session.close()

    async def red_delete_data_for_user(self, *, requester, user_id):
        return

    async def _fish_key(self):
        tokens = await self.bot.get_shared_api_tokens("fish_audio")
        return (tokens or {}).get("api_key") or os.environ.get("FISH_API_KEY")

    async def _speak(self, text: str) -> bytes:
        key = await self._fish_key()
        if not key:
            raise RuntimeError(
                "No Fish API key. Set one with "
                "[p]set api fish_audio api_key <key> or FISH_API_KEY.")
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "model": FISH_MODEL,
        }
        payload = {
            "text": text,
            "reference_id": LUMI_REFERENCE_ID,
            "format": "mp3",
        }
        # One serial retry, matching the standalone Fish script.
        last_error = None
        for _ in range(2):
            try:
                async with self.session.post(
                        FISH_TTS_URL, headers=headers, json=payload) as resp:
                    data = await resp.read()
                    if resp.status != 200:
                        raise RuntimeError(
                            f"Fish HTTP {resp.status}: {data[:200]!r}")
                    if len(data) < 1024:
                        raise RuntimeError(
                            f"Fish response too small: {len(data)} bytes")
                    return data
            except Exception as e:  # noqa: BLE001 - retry once, then report
                last_error = e
        raise RuntimeError(f"Fish TTS failed: {last_error}")

    async def _welcome(self, member: discord.Member, channel):
        name = spoken_name(member.name, member.display_name)
        await self._send_welcome(name, member.mention, channel)

    async def _send_welcome(self, name: str, display: str, channel):
        text = random.choice(GREETINGS).format(name=name)
        try:
            audio = await self._speak(text)
        except Exception:
            log.exception("Lumi welcome TTS failed")
            await channel.send(
                f"🌙 Welcome to Wonderland, {display}! "
                "I'm Lumi — make yourself at home.")
            return
        await channel.send(
            f"🌙 Welcome to Wonderland, {display}!",
            file=discord.File(io.BytesIO(audio), filename="lumi-welcome.mp3"),
        )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        guild_config = self.config.guild(member.guild)
        if not await guild_config.enabled():
            return
        channel_id = await guild_config.channel_id()
        channel = member.guild.get_channel(channel_id) if channel_id else None
        if channel is None:
            log.warning("LumiWelcome enabled but no channel set in %s",
                        member.guild.id)
            return
        await self._welcome(member, channel)

    @commands.group(invoke_without_command=True)
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def lumiwelcome(self, ctx):
        """Configure Lumi's voice welcome."""
        await ctx.send_help()

    @lumiwelcome.command(name="channel")
    async def lumiwelcome_channel(self, ctx, channel: discord.TextChannel):
        """Set the channel Lumi welcomes new members in."""
        await self.config.guild(ctx.guild).channel_id.set(channel.id)
        await ctx.send(f"Lumi will welcome new members in {channel.mention}.")

    @lumiwelcome.command(name="on")
    async def lumiwelcome_on(self, ctx):
        """Turn Lumi's voice welcome on."""
        if not await self.config.guild(ctx.guild).channel_id():
            await ctx.send("Set a channel first with "
                           "`[p]lumiwelcome channel #channel`.")
            return
        await self.config.guild(ctx.guild).enabled.set(True)
        await ctx.send("Lumi's voice welcome is on. 🌙")

    @lumiwelcome.command(name="off")
    async def lumiwelcome_off(self, ctx):
        """Turn Lumi's voice welcome off."""
        await self.config.guild(ctx.guild).enabled.set(False)
        await ctx.send("Lumi's voice welcome is off.")

    @lumiwelcome.command(name="test")
    async def lumiwelcome_test(self, ctx, member: discord.Member = None):
        """Post a test welcome clip for yourself or another member."""
        member = member or ctx.author
        name = spoken_name(member.name, member.display_name)
        await self._post_test(ctx, name, member.mention)

    @lumiwelcome.command(name="testname")
    async def lumiwelcome_testname(self, ctx, *, name: str):
        """Post a test welcome speaking a name you type."""
        name = preview_name(name)
        await self._post_test(ctx, name, name)

    async def _post_test(self, ctx, name: str, display: str):
        channel_id = await self.config.guild(ctx.guild).channel_id()
        channel = ctx.guild.get_channel(channel_id) if channel_id else ctx.channel
        if channel is None:
            await ctx.send(
                "The welcome channel is unavailable. Set a new one with "
                f"`{ctx.clean_prefix}lumiwelcome channel #channel`."
            )
            return
        await self._send_welcome(name, display, channel)
        if channel != ctx.channel:
            await ctx.send(f"Test welcome posted in {channel.mention}.")
