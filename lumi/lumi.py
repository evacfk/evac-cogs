"""Lumi speaks welcomes, questions, stories, compliments and roasts.

On member join, generates a short Fish Audio (s3-pro-free) greeting in
Lumi's voice (voice B) and posts it as an MP3 in the configured channel,
mentioning the new member when their name passes the local filter. Falls
back to a plain text welcome if speech generation fails.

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

from .constants import (
    COMPLIMENTS,
    DAILY_QUESTIONS,
    DEFAULT_GUILD_SETTINGS,
    FALLBACK_NAME,
    FISH_MODEL,
    FISH_TTS_URL,
    GREETINGS,
    LUMI_REFERENCE_ID,
    ROASTS,
    STORIES,
)
from .embeds import voice_embed
from .engine import is_blocked_name, preview_name, spoken_name

log = logging.getLogger("red.lumi")


class Lumi(commands.Cog):
    """Lumi, Wonderland's warm regular, in voice."""

    def __init__(self, bot):
        self.bot = bot
        # Keep Red's original settings namespace across the package rename.
        self.config = Config.get_conf(
            self, identifier=2026121801, force_registration=True, cog_name="LumiWelcome"
        )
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

    def _member_name_and_display(self, member: discord.Member) -> tuple[str, str]:
        name = spoken_name(member.name, member.display_name)
        # Discord renders a mention with the member's server display name.
        if any(is_blocked_name(value) for value in (member.name, member.display_name, name)):
            return FALLBACK_NAME, FALLBACK_NAME
        return name, member.mention

    async def _welcome(self, member: discord.Member, channel):
        name, display = self._member_name_and_display(member)
        await self._send_welcome(name, display, channel)

    async def _send_welcome(self, name: str, display: str, channel):
        text = random.choice(GREETINGS).format(name=name)
        await self._post_voice(
            channel,
            text,
            "Welcome to Wonderland",
            recipient=display,
            filename="lumi-welcome.mp3",
            fallback=f"🌙 Welcome to Wonderland, {display}! I'm Lumi — make yourself at home.",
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
            log.warning("Lumi welcome enabled but no channel set in %s",
                        member.guild.id)
            return
        await self._welcome(member, channel)

    @commands.group(invoke_without_command=True)
    @commands.guild_only()
    async def lumi(self, ctx):
        """Lumi, in voice."""
        await ctx.send_help()

    @lumi.group(name="welcome", invoke_without_command=True)
    @commands.admin_or_permissions(manage_guild=True)
    async def lumi_welcome(self, ctx):
        """Configure Lumi's personalized voice welcome."""
        await ctx.send_help()

    @lumi_welcome.command(name="channel")
    async def lumi_welcome_channel(self, ctx, channel: discord.TextChannel):
        """Set the channel Lumi welcomes new members in."""
        await self.config.guild(ctx.guild).channel_id.set(channel.id)
        await ctx.send(f"Lumi will welcome new members in {channel.mention}.")

    @lumi_welcome.command(name="on")
    async def lumi_welcome_on(self, ctx):
        """Turn Lumi's voice welcome on."""
        if not await self.config.guild(ctx.guild).channel_id():
            await ctx.send("Set a channel first with "
                           f"`{ctx.clean_prefix}lumi welcome channel #channel`.")
            return
        await self.config.guild(ctx.guild).enabled.set(True)
        await ctx.send("Lumi's voice welcome is on. 🌙")

    @lumi_welcome.command(name="off")
    async def lumi_welcome_off(self, ctx):
        """Turn Lumi's voice welcome off."""
        await self.config.guild(ctx.guild).enabled.set(False)
        await ctx.send("Lumi's voice welcome is off.")

    @lumi_welcome.command(name="test")
    async def lumi_welcome_test(self, ctx, member: discord.Member = None):
        """Post a test welcome clip for yourself or another member."""
        member = member or ctx.author
        name, display = self._member_name_and_display(member)
        await self._post_test(ctx, name, display)

    @lumi_welcome.command(name="testname")
    async def lumi_welcome_testname(self, ctx, *, name: str):
        """Post a test welcome speaking a name you type."""
        name = preview_name(name)
        await self._post_test(ctx, name, name)

    async def _post_test(self, ctx, name: str, display: str):
        channel_id = await self.config.guild(ctx.guild).channel_id()
        channel = ctx.guild.get_channel(channel_id) if channel_id else ctx.channel
        if channel is None:
            await ctx.send(
                "The welcome channel is unavailable. Set a new one with "
                f"`{ctx.clean_prefix}lumi welcome channel #channel`."
            )
            return
        await self._send_welcome(name, display, channel)
        if channel != ctx.channel:
            await ctx.send(f"Test welcome posted in {channel.mention}.")

    async def _post_voice(
        self, channel, text: str, title: str, *, recipient=None,
        filename="lumi.mp3", fallback=None,
    ) -> bool:
        caption = f"Lumi · {title}"
        if recipient:
            caption += f"\nFor {recipient}"
        try:
            audio = await self._speak(text)
        except Exception:
            log.exception("Lumi voice post failed")
            await channel.send(fallback or caption)
            return False

        # Discord only notifies members mentioned in the message content.
        mention = recipient if recipient and recipient.startswith("<@") else None
        description = f"For {recipient}" if recipient and not mention else None
        try:
            await channel.send(
                mention,
                embed=voice_embed(title, description=description),
                file=discord.File(io.BytesIO(audio), filename=filename),
            )
        except discord.Forbidden as exc:
            if exc.code != 50013:
                raise
            # The audio can still be posted in channels that deny Embed Links.
            await channel.send(caption, file=discord.File(io.BytesIO(audio), filename=filename))
        return True

    @lumi.command(name="say")
    @commands.admin_or_permissions(manage_guild=True)
    async def lumi_say(self, ctx, *, text: str):
        """Have Lumi speak the text you enter."""
        if not text.startswith("["):
            text = "[warm] " + text
        if len(text) > 600:
            await ctx.send("Lumi can speak up to 600 characters, including the emotion tag.")
            return
        posted = await self._post_voice(
            ctx.channel, text, "Voice announcement",
            fallback="Lumi couldn't generate the announcement.",
        )
        if not posted:
            return
        try:
            await ctx.message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            await ctx.send("Lumi posted the audio but couldn't delete the command message.")

    @lumi.command(name="question")
    @commands.admin_or_permissions(manage_guild=True)
    async def lumi_question(self, ctx):
        """Post a conversation starter in Lumi's voice."""
        await self._post_voice(ctx.channel, random.choice(DAILY_QUESTIONS), "Daily question")

    @lumi.command(name="story")
    @commands.admin_or_permissions(manage_guild=True)
    async def lumi_story(self, ctx):
        """Post a short bedtime story in Lumi's voice."""
        title, text = random.choice(STORIES)
        await self._post_voice(ctx.channel, text, title)

    @lumi.command(name="compliment")
    async def lumi_compliment(self, ctx, member: discord.Member = None):
        """Lumi compliments you, or someone you mention."""
        name, display = self._member_name_and_display(member or ctx.author)
        await self._post_voice(
            ctx.channel,
            random.choice(COMPLIMENTS).format(name=name),
            "A compliment",
            recipient=display,
        )

    @lumi.command(name="roast")
    async def lumi_roast(self, ctx, member: discord.Member = None):
        """Sarcastic / stern Lumi, affectionate edition."""
        name, display = self._member_name_and_display(member or ctx.author)
        await self._post_voice(
            ctx.channel,
            random.choice(ROASTS).format(name=name),
            "A friendly roast",
            recipient=display,
        )
