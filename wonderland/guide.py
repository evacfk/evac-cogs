"""`.wonderland` / `.wld`: the member-facing guidebook.

Read-only. A curated list of pages (content.py); each command line is shown only while that command
exists on the live bot. Replies are private: ephemeral for the slash version, and for the prefix
version the reply and the invoking message clean themselves up so nothing floods the channel.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Literal, Optional

import discord
from discord import app_commands
from redbot.core import Config, commands

from . import embeds, engine
from .constants import (
    COG_VERSION, CONFIG_ID, ECONOMY_COOLDOWN, FOOTER, PUBLISH_FOOTER, SEARCH_TTL, STATS_COOLDOWN, STUB_TTL,
    VIEW_TIMEOUT,
)
from .content import HOME_KEY, MAP_KEY, PAGES
from .economy_cog import EconomyMixin
from .ledger_cog import LedgerMixin
from .nickname_cog import NicknameMixin
from .play_cog import DEFAULT_PLAY, INTRO as PLAY_INTRO, PlayMixin, build_specs as play_specs
from .roomperms_cog import RoomPermsMixin
from .settings_panel import open_panel

log = logging.getLogger("red.evac-cogs.wonderland")

Topic = Literal["start", "economy", "casino", "games", "profile", "community", "music"]
PUBLISHED_KEYS = tuple(page.key for page in PAGES if not page.mod_only) + (MAP_KEY,)
COG_REFRESH_COMMANDS = {"cog update", "cog updateallfromrepos", "cog updatetoversion", "reload"}


class TopicButton(discord.ui.Button):
    def __init__(self, cog: "Wonderland", key: str, label: str, emoji: str, row: int, current: bool):
        super().__init__(label=label, emoji=emoji, row=row,
                         style=discord.ButtonStyle.primary if current else discord.ButtonStyle.secondary)
        self.cog = cog
        self.key = key

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        embed = self.cog.render(self.key, interaction.guild, view.is_mod, member=interaction.user)
        new_view = GuideView(self.cog, view.author_id, view.is_mod, self.key)
        new_view.message = view.message
        view.stop()
        await interaction.response.edit_message(embed=embed, view=new_view)


class GuideView(discord.ui.View):
    """The topic buttons (two rows). Only the person who asked can use them."""

    def __init__(self, cog: "Wonderland", author_id: int, is_mod: bool, current: str = HOME_KEY):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.author_id = author_id
        self.is_mod = is_mod
        self.message: Optional[discord.Message] = None
        topics = [(HOME_KEY, "Home", "🐇")]
        topics += [(p.key, p.title.split(" &")[0], p.emoji) for p in engine.visible_pages(is_mod) if not p.mod_only]
        topics.append((MAP_KEY, "Channels", "🗺️"))
        if is_mod:
            mod = engine.get_page("mod", True)
            topics.append((mod.key, "Mod", mod.emoji))
        for index, (key, label, emoji) in enumerate(topics):
            self.add_item(TopicButton(cog, key, label, emoji, index // 5, key == current))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Run `.wld` to open your own copy.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message is None:
            return
        try:
            await self.message.delete()
        except Exception:
            try:
                await self.message.edit(view=None)
            except Exception:
                pass


class OpenView(discord.ui.View):
    """The one-line public stub a `.wld` prefix command leaves in the channel.

    Prefix commands can't reply privately, so the real guide only appears when someone taps the
    button, and then as an ephemeral message that only that person sees (built for them: their
    visible channels, their mod status). Anyone can tap it and gets their own copy.
    """

    def __init__(self, make):
        super().__init__(timeout=STUB_TTL)
        self.make = make
        self.message: Optional[discord.Message] = None

    @discord.ui.button(label="Open it (only you will see it)", emoji="🐇", style=discord.ButtonStyle.primary)
    async def open_button(self, interaction: discord.Interaction, button):
        await interaction.response.defer(ephemeral=True)
        try:
            embed, view = await self.make(interaction.user)
        except Exception:
            log.exception("wonderland: building the guide failed")
            await interaction.followup.send("Something went wrong. Try `/wonderland`.", ephemeral=True)
            return
        kwargs = {"embed": embed, "ephemeral": True, "wait": True}
        if view is not None:
            kwargs["view"] = view
        message = await interaction.followup.send(**kwargs)
        if view is not None:
            view.message = message

    async def on_timeout(self):
        if self.message is not None:
            try:
                await self.message.delete()
            except Exception:
                pass


class Wonderland(PlayMixin, EconomyMixin, LedgerMixin, RoomPermsMixin, NicknameMixin, commands.Cog):
    """A compact guidebook to everything Wonderland's bots can do."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=CONFIG_ID, force_registration=True)
        self.config.register_guild(publish={"channel_id": None, "messages": {}}, roomperms={"enabled": True},
                                   economy={"snapshots": []}, play=dict(DEFAULT_PLAY), play_taps={},
                                   nickname_locks={})
        self._rp_setup()
        self._ledger_setup()
        self._play_setup()
        self._nickname_setup()
        self._published_refresh_requested = asyncio.Event()
        self._published_refresh_task: Optional[asyncio.Task] = None
        self._publish_locks: dict[int, asyncio.Lock] = {}

    async def cog_load(self) -> None:
        await super().cog_load()
        self._published_refresh_requested.set()
        self._published_refresh_task = asyncio.create_task(self._published_refresh_loop())
        self._nickname_task = asyncio.create_task(self._nickname_sweep())

    def cog_unload(self) -> None:
        if self._published_refresh_task is not None:
            self._published_refresh_task.cancel()
        if self._nickname_task is not None:
            self._nickname_task.cancel()
        super().cog_unload()

    @commands.Cog.listener("on_member_update")
    async def _nickname_member_update(self, before, after):
        if before.nick != after.nick:
            await self._nickname_on_member_change(after)

    @commands.Cog.listener("on_member_join")
    async def _nickname_member_join(self, member):
        await self._nickname_on_member_change(member)

    @commands.Cog.listener("on_command_completion")
    async def _refresh_after_cog_command(self, ctx) -> None:
        if getattr(ctx.command, "qualified_name", None) in COG_REFRESH_COMMANDS:
            self._published_refresh_requested.set()

    async def _published_refresh_loop(self) -> None:
        await self.bot.wait_until_red_ready()
        while True:
            await self._published_refresh_requested.wait()
            self._published_refresh_requested.clear()
            for guild in self.bot.guilds:
                try:
                    await self._refresh_published_guide(guild)
                except Exception:
                    log.exception("wonderland: published guide refresh failed in guild %s", guild.id)

    def _published_embed(self, key, guild) -> discord.Embed:
        return self.render(key, guild, False, footer=PUBLISH_FOOTER, public=True)

    async def _refresh_published_guide(self, guild) -> None:
        async with self._publish_locks.setdefault(guild.id, asyncio.Lock()):
            stored = await self.config.guild(guild).publish()
            channel_id = stored.get("channel_id")
            channel = guild.get_channel(channel_id) if channel_id else None
            if channel is None:
                return
            messages = stored.get("messages", {})
            for key in PUBLISHED_KEYS:
                message_id = messages.get(key)
                if message_id is None:
                    continue
                try:
                    await channel.get_partial_message(message_id).edit(embed=self._published_embed(key, guild))
                except discord.NotFound:
                    continue  # A manual publish can replace a deleted page.
                except discord.HTTPException:
                    log.exception("wonderland: could not refresh guide message %s in guild %s", message_id, guild.id)

    async def red_delete_data_for_user(self, *, requester=None, user_id: int = 0):
        await self._ledger_delete_user(int(user_id))   # coin ledger history
        await self._play_delete_user(int(user_id))     # Play card tap counts
        await self._nickname_delete_user(int(user_id))

    # ------------------------------------------------------------------ helpers

    def _exists(self, name: str) -> bool:
        if name == "/daily":
            tree = getattr(self.bot, "tree", None)
            return tree is not None and tree.get_command("daily") is not None
        if name == "@play":        # a feature switch, not a command: the Play card is on
            return self._play_live
        if name.startswith("@"):   # likewise "@quests" = daily quests are on
            return name == "@quests" and bool(getattr(self.bot.get_cog("DailyQuests"), "_q_live", False))
        try:
            cmd = self.bot.get_command(name)
        except Exception:
            return False
        return cmd is not None and getattr(cmd, "enabled", True)

    def _quest_hook(self, member) -> None:
        """A real guide lookup (`.wld search` with a hit, `.wld page`): the daily quest "look something up" hook."""
        if hasattr(member, "roles") and getattr(member, "guild", None) is not None:
            self.bot.dispatch("wonderland_quest", member, "guide", 1)

    async def _is_mod(self, member) -> bool:
        try:
            return bool(await self.bot.is_mod(member))
        except Exception:
            return False

    def _resolver(self, guild: Optional[discord.Guild], member=None, public: bool = False):
        """channel -> mention / None (name only) / HIDDEN.

        member: what that member can open. A channel they can't open vanishes, unless it has an
        `unlock` hint (verified-chat, pillow-talk): then it stays as a bold name plus the hint.
        public: the copy everybody reads. Channels with public_link=False, and any @everyone can't
        open, are a bold name only, never a link that would show "no access".
        """
        channels = list(getattr(guild, "channels", [])) if guild else []
        by_id = {c.id: c for c in channels}
        names = {c.id: c.name for c in channels}
        # Voice channels and forums are included on purpose: Room Creator is a voice channel.

        def can_view(channel_id, who) -> Optional[bool]:
            try:
                return bool(by_id[channel_id].permissions_for(who).view_channel)
            except Exception:
                return None  # can't tell

        def resolve(ch):
            channel_id = engine.match_channel(ch.slug, names)
            if channel_id is None:
                return None
            if public:
                if not ch.public_link or can_view(channel_id, guild.default_role) is False:
                    return None
            elif member is not None and can_view(channel_id, member) is False:
                return None if ch.unlock else engine.HIDDEN
            return f"<#{channel_id}>"

        return resolve

    def render(self, key: str, guild: Optional[discord.Guild], is_mod: bool, footer: Optional[str] = None, member=None,
               public: bool = False):
        if key == HOME_KEY:
            return embeds.home_embed(engine.visible_pages(is_mod))
        if key == MAP_KEY:
            resolver = self._resolver(guild, member, public)
            return embeds.map_embed(resolver, footer) if footer else embeds.map_embed(resolver)
        page = engine.get_page(key, is_mod)
        if page is None:
            return embeds.home_embed(engine.visible_pages(is_mod))
        page = engine.gate_body(page, self._exists)
        lines = engine.page_lines(page, self._exists)
        resolver = self._resolver(guild, member, public)
        return embeds.page_embed(page, lines, footer or FOOTER, resolver)

    async def _deliver(self, ctx: commands.Context, make):
        """Show `make(user) -> (embed, view or None)` to the person who asked, and only them.

        Slash: an ephemeral reply, straight away. Prefix: a one-line stub with a button (see
        OpenView), because a prefix reply is visible to the whole channel."""
        if ctx.interaction is not None:
            await ctx.defer(ephemeral=True)  # also keeps slow builders (stats) inside Discord's 3s window
            embed, view = await make(ctx.author)
            kwargs = {"embed": embed, "ephemeral": True, "allowed_mentions": discord.AllowedMentions.none()}
            if view is not None:
                kwargs["view"] = view
            message = await ctx.send(**kwargs)
            if view is not None:
                view.message = message
            return
        stub = OpenView(make)
        stub.message = await ctx.send(
            "🐇 **Wonderland guide**: tap the button. Only you will see it.",
            view=stub, delete_after=STUB_TTL, allowed_mentions=discord.AllowedMentions.none())
        try:
            await ctx.message.delete()
        except Exception:
            pass  # no Manage Messages here; the stub still cleans itself up

    def _guide_maker(self, ctx: commands.Context, key: str):
        async def make(user):
            is_mod = await self._is_mod(user)
            shown = HOME_KEY if key == "mod" and not is_mod else key
            view = GuideView(self, user.id, is_mod, shown)
            return self.render(shown, ctx.guild, is_mod, member=user), view
        return make

    async def _open(self, ctx: commands.Context, key: str):
        await self._deliver(ctx, self._guide_maker(ctx, key))

    # ------------------------------------------------------------------ commands

    @app_commands.command(name="daily", description="See what you still have left to do today.")
    @app_commands.guild_only()
    async def daily(self, interaction: discord.Interaction):
        await self._play_your_day(interaction)

    @commands.hybrid_group(name="wonderland", aliases=["wld"], fallback="menu", invoke_without_command=True)
    @commands.guild_only()
    async def wonderland(self, ctx: commands.Context):
        """Your guide to everything Wonderland's bots can do."""
        await self._open(ctx, HOME_KEY)

    @wonderland.command(name="page")
    async def wonderland_page(self, ctx: commands.Context, topic: Topic):
        """Jump straight to one topic."""
        await self._open(ctx, topic)
        self._quest_hook(ctx.author)

    @wonderland.command(name="map")
    async def wonderland_map(self, ctx: commands.Context):
        """What every channel is for."""
        await self._open(ctx, MAP_KEY)

    @wonderland.command(name="mod")
    async def wonderland_mod(self, ctx: commands.Context):
        """The mod cheat sheet (mods only)."""
        await self._open(ctx, "mod")  # a non-mod just gets the normal home page

    @wonderland.group(name="nickname", invoke_without_command=True, with_app_command=False)
    @commands.mod_or_permissions(manage_nicknames=True)
    async def wonderland_nickname(self, ctx: commands.Context):
        """Apply or end an approved nickname lock."""
        await ctx.send_help()

    @wonderland_nickname.command(name="lock", with_app_command=False)
    @commands.mod_or_permissions(manage_nicknames=True)
    async def wonderland_nickname_lock(
        self, ctx: commands.Context, target: discord.Member, *, nickname: str
    ):
        """Apply an approved 24-hour nickname lock."""
        message = await self._nickname_lock(ctx.author, target, nickname)
        await ctx.send(message)

    @wonderland_nickname.command(name="unlock", with_app_command=False)
    @commands.mod_or_permissions(manage_nicknames=True)
    async def wonderland_nickname_unlock(self, ctx: commands.Context, target: discord.Member):
        """End a nickname lock early."""
        await ctx.send(await self._nickname_unlock(ctx.author, target))

    @wonderland.command(name="search")
    async def wonderland_search(self, ctx: commands.Context, *, word: str):
        """Find a command by what it does, e.g. `.wld search card`."""
        if ctx.interaction is not None:
            async def make(user):
                hits = engine.search(word, self._exists, await self._is_mod(user))
                if hits:
                    self._quest_hook(user)
                return embeds.search_embed(word, hits), None
            return await self._deliver(ctx, make)
        # Prefix: the answer is just command names and what they do, so show it straight away (no "tap to
        # open" stub, which cost every search an extra click). It is the member-level answer, since the
        # channel can see it; a mod is told when mod-only matches were left out. It cleans itself up.
        hits = engine.search(word, self._exists, False)
        if hits:
            self._quest_hook(ctx.author)
        hidden = False
        if await self._is_mod(ctx.author):
            hidden = len(engine.search(word, self._exists, True)) > len(hits)
        await ctx.send(embed=embeds.search_embed(word, hits, mod_hidden=hidden), delete_after=SEARCH_TTL,
                       allowed_mentions=discord.AllowedMentions.none())
        try:
            await ctx.message.delete()
        except Exception:
            pass  # no Manage Messages here; the reply still cleans itself up

    @wonderland.command(name="stats")
    @commands.cooldown(1, STATS_COOLDOWN, commands.BucketType.user)
    async def wonderland_stats(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        """Your record across every game (or someone else's)."""
        stats_cog = self.bot.get_cog("MyStats")
        if stats_cog is None:
            return await ctx.send("Stats aren't available right now.", ephemeral=True)

        async def make(user):
            return await stats_cog.build_embed(ctx, member or user), None
        await self._deliver(ctx, make)

    @wonderland.command(name="version")
    async def wonderland_version(self, ctx: commands.Context):
        """Show the running build (deploy probe)."""
        await ctx.send(f"Wonderland guide v{COG_VERSION}")

    @wonderland.command(name="play")
    @commands.mod_or_permissions(manage_guild=True)
    async def wonderland_play(self, ctx: commands.Context):
        """Mods: the Play card's settings. Attach images to add banners."""
        images = [a for a in ctx.message.attachments if (a.content_type or "").startswith("image/")]
        if images:
            return await ctx.send(await self._play_add_banners(images))
        await open_panel(ctx, self, play_specs(), title="Play card", intro=PLAY_INTRO)

    @wonderland.command(name="roomperms")
    @commands.mod_or_permissions(manage_guild=True)
    async def wonderland_roomperms(self, ctx: commands.Context, state: Optional[Literal["on", "off"]] = None):
        """Room owners' Manage Permissions on new voice rooms: show status, or turn it on or off."""
        if state is not None:
            await self._rp_set_enabled(ctx.guild, state == "on")
        text = await self._rp_status(ctx.guild)
        if state is not None:
            text += "\nThis only affects rooms created (or claimed) from now on; rooms that already exist keep what they have."
        await ctx.send(text, allowed_mentions=discord.AllowedMentions.none())

    @wonderland.command(name="economy")
    @commands.mod_or_permissions(manage_guild=True)
    @commands.cooldown(1, ECONOMY_COOLDOWN, commands.BucketType.user)
    async def wonderland_economy(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        """Mods: wondercoin supply and where it comes from and goes, or one member's last 25 changes."""
        async with ctx.typing():
            if member is not None:
                from redbot.core import bank
                currency = await bank.get_currency_name(ctx.guild)
                embed = await self._ledger_member(ctx.guild, member, currency)
                return await ctx.send(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            embed, currency, recon = await self._eco_report(ctx.guild)
            try:
                flow = await self._ledger_report(ctx.guild, currency, recon)
            except Exception:
                log.exception("wonderland: coin ledger report failed")
                flow = None
        await ctx.send(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if flow is not None:
            await ctx.send(embed=flow, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @wonderland.command(name="publish")
    @commands.mod_or_permissions(manage_guild=True)
    async def wonderland_publish(self, ctx: commands.Context, channel: discord.TextChannel,
                                 what: Literal["all", "map"] = "all"):
        """Post or repair the guide (`all`) or server map (`map`). Existing posts refresh after cog updates."""
        async with ctx.typing(), self._publish_locks.setdefault(ctx.guild.id, asyncio.Lock()):
            stored = await self.config.guild(ctx.guild).publish()
            old = stored.get("messages", {}) if stored.get("channel_id") == channel.id else {}
            new: dict = dict(old)  # keep earlier posts so a map-only run never orphans the other pages
            keys = (MAP_KEY,) if what == "map" else PUBLISHED_KEYS
            for key in keys:
                embed = self._published_embed(key, ctx.guild)
                message = None
                if str(key) in old:
                    try:
                        message = await channel.fetch_message(old[str(key)])
                        await message.edit(embed=embed)
                    except discord.NotFound:
                        message = None
                if message is None:
                    message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                new[str(key)] = message.id
            await self.config.guild(ctx.guild).publish.set({"channel_id": channel.id, "messages": new})
        posted = len(keys)
        await ctx.send(f"Published {posted} message{'s' if posted != 1 else ''} in {channel.mention}. Run the same command again to refresh them.")
