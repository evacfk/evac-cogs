"""Lumi speaks welcomes, questions, stories, compliments and roasts.

On member join, generates a short Fish Audio (s3-pro-free) greeting in
Lumi's voice (voice B) and posts it as an MP3 in the configured channel,
mentioning the new member when their name passes the local filter. Falls
back to a plain text welcome if speech generation fails. The welcome is
deleted after ten minutes, or as soon as the member leaves.

Fish API key, in order of preference:
  1. Red shared API token:  [p]set api fish_audio api_key <key>
  2. Environment variable:  FISH_API_KEY
Never hard-code the key in this file.
"""

import io
import logging
import os
import random
from time import monotonic, time

import aiohttp
import discord
from redbot.core import Config, commands
from redbot.core.utils.chat_formatting import pagify

from .constants import (
    COMPLIMENTS,
    DAILY_QUESTIONS,
    DEFAULT_GREETING_STATS,
    DEFAULT_GUILD_SETTINGS,
    DM_GREETINGS,
    FALLBACK_NAME,
    FISH_MODEL,
    FISH_TTS_URL,
    GREETINGS,
    GREETING_CHANNEL_ID,
    GREETING_COOLDOWN,
    LUMI_REFERENCE_ID,
    ROASTS,
    STORIES,
    WELCOME_DELETE_AFTER,
)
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
        self.config.register_member(greetings=DEFAULT_GREETING_STATS)
        # (guild_id, member_id) -> [(expiry, message)], so a welcome can be
        # deleted when its member leaves. In-memory only, like the
        # delete_after timer itself: a restart loses both.
        self._welcome_messages = {}
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=60))

    async def cog_unload(self):
        self._welcome_messages.clear()
        await self.session.close()

    async def red_delete_data_for_user(self, *, requester, user_id):
        for guild_id, members in (await self.config.all_members()).items():
            if user_id in members:
                member_config = self.config.member_from_ids(guild_id, user_id)
                async with member_config.greetings.get_lock():
                    await member_config.clear()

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
        message = await self._send_welcome(name, display, channel)
        if member.guild.get_member(member.id) is None:
            # They left while the clip was generating; don't leave it up.
            await self._delete_welcome_message(message)
            return
        self._prune_welcome_messages()
        key = (member.guild.id, member.id)
        self._welcome_messages.setdefault(key, []).append(
            (monotonic() + WELCOME_DELETE_AFTER, message)
        )

    async def _send_welcome(self, name: str, display: str, channel):
        text = random.choice(GREETINGS).format(name=name)
        _, message = await self._post_voice(
            channel,
            text,
            f"Welcome to Wonderland, {display}!",
            filename="lumi-welcome.mp3",
            delete_after=WELCOME_DELETE_AFTER,
            fallback=f"🌙 Welcome to Wonderland, {display}! I'm Lumi — make yourself at home.",
        )
        return message

    def _prune_welcome_messages(self):
        now = monotonic()
        for key, entries in list(self._welcome_messages.items()):
            live = [entry for entry in entries if entry[0] > now]
            if live:
                self._welcome_messages[key] = live
            else:
                del self._welcome_messages[key]

    async def _delete_welcome_message(self, message):
        try:
            await message.delete()
        except discord.NotFound:
            pass  # The ten-minute timer (or a mod) got there first.
        except discord.HTTPException:
            log.warning("Lumi couldn't delete a welcome message", exc_info=True)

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

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        self._prune_welcome_messages()
        entries = self._welcome_messages.pop((member.guild.id, member.id), [])
        for _, message in entries:
            await self._delete_welcome_message(message)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if (
            message.guild is None
            or message.channel.id != GREETING_CHANNEL_ID
            or message.author.bot
            or message.webhook_id is not None
        ):
            return
        greeting = message.content.strip().lower()
        if greeting not in DM_GREETINGS:
            return
        if await self.bot.cog_disabled_in_guild(self, message.guild):
            return

        # Red locks the member's greeting settings until the updated count and cooldown are saved.
        async with self.config.member(message.author).greetings() as stats:
            now = time()
            if now < stats[greeting]["next_at"]:
                return
            stats[greeting]["next_at"] = now + GREETING_COOLDOWN
            stats[greeting]["count"] += 1

        name, _ = self._member_name_and_display(message.author)
        text = random.choice(DM_GREETINGS[greeting]).format(name=name)
        title = "Good morning" if greeting == "gm" else "Good night"
        try:
            await self._post_voice(
                message.author, text, title, filename=f"lumi-{greeting}.mp3",
                fallback=text.split("] ", 1)[1],
            )
        except discord.Forbidden:
            async with self.config.member(message.author).greetings() as stats:
                if stats[greeting]["next_at"] == now + GREETING_COOLDOWN:
                    stats[greeting]["count"] -= 1
                    stats[greeting]["next_at"] = time() + 60
            return  # Never fall back to the public channel.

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
        self, channel, text: str, title: str, *,
        filename="lumi.mp3", fallback=None, delete_after: int | None = None,
    ) -> tuple[bool, discord.Message]:
        """Post a voice clip; returns (audio posted, message sent)."""
        caption = f"**Lumi** · {title}"
        try:
            audio = await self._speak(text)
        except Exception:
            log.exception("Lumi voice post failed")
            message = await channel.send(fallback or caption, delete_after=delete_after)
            return False, message

        message = await channel.send(
            caption,
            file=discord.File(io.BytesIO(audio), filename=filename),
            delete_after=delete_after,
        )
        return True, message

    @lumi.command(name="greetingstats")
    @commands.mod_or_permissions()
    async def lumi_greetingstats(self, ctx, member: discord.Member = None):
        """DM this server's greeting counts to a moderator."""
        if member is not None:
            stats = await self.config.member(member).greetings()
            records = {member.id: stats}
        else:
            members = await self.config.all_members(ctx.guild)
            records = {user_id: data["greetings"] for user_id, data in members.items()}

        lines = ["**Lumi greeting requests in this server**"]
        for user_id, stats in sorted(records.items()):
            gm = stats["gm"]["count"]
            gn = stats["gn"]["count"]
            lines.append(f"<@{user_id}> · GM **{gm}** · GN **{gn}**")
        if not records:
            lines.append("No greeting requests yet.")

        try:
            for page in pagify("\n".join(lines)):
                await ctx.author.send(page, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            await ctx.send("I couldn't DM the greeting stats. Check your DM settings.")

    @lumi.command(name="say")
    @commands.admin_or_permissions(manage_guild=True)
    async def lumi_say(self, ctx, *, text: str):
        """Have Lumi speak the text you enter."""
        if not text.startswith("["):
            text = "[warm] " + text
        if len(text) > 600:
            await ctx.send("Lumi can speak up to 600 characters, including the emotion tag.")
            return
        posted, _ = await self._post_voice(
            ctx.channel, text, "Announcement",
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
            f"A compliment for {display}",
        )

    @lumi.command(name="roast")
    async def lumi_roast(self, ctx, member: discord.Member = None):
        """Sarcastic / stern Lumi, affectionate edition."""
        name, display = self._member_name_and_display(member or ctx.author)
        await self._post_voice(
            ctx.channel,
            random.choice(ROASTS).format(name=name),
            f"A friendly roast for {display}",
        )
