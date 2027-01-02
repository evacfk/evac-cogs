import asyncio
import logging
import time

import discord
from redbot.core import Config, commands

from . import engine
from .constants import COG_VERSION, DEFAULT_GLOBAL, DEFAULT_TITLE, MAX_SERVER_MEMBERS, MAX_TITLE
from .embeds import panel_embed
from .views import CounterView

log = logging.getLogger("red.evac-cogs.evaccounter")


class EvacCounter(commands.Cog):
    """A private one-button yearly counter."""

    __version__ = COG_VERSION

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=7202701011836, force_registration=True)
        self.config.register_global(**DEFAULT_GLOBAL)
        self.lock = asyncio.Lock()
        self.view = CounterView(self)

    async def cog_load(self):
        self.bot.add_view(self.view)

    async def cog_unload(self):
        self.view.stop()

    async def red_delete_data_for_user(self, *, requester, user_id):
        async with self.lock:
            if await self.config.owner_id() == user_id:
                await self.config.clear_all_globals()

    async def handle_press(self, interaction, *, undo):
        # Only the newest panel, and only for the person who set it up.
        data = await self.config.all()
        if interaction.user.id != data["owner_id"]:
            await interaction.response.send_message("This isn't yours to press.", ephemeral=True)
            return
        if interaction.message.id != data["message_id"]:
            await interaction.response.send_message("This is an old panel. Use the newest one.", ephemeral=True)
            return
        now = int(time.time())
        async with self.lock:
            change = engine.undo_press if undo else engine.add_press
            presses, changed = change(await self.config.presses(), now)
            if changed:
                await self.config.presses.set(presses)
        await interaction.response.edit_message(embed=panel_embed(data["title"], presses, now), view=self.view)

    @commands.command(name="evaccounter", hidden=True)
    @commands.guild_only()
    @commands.is_owner()
    async def evaccounter(self, ctx, *, title: str = None):
        """Post the counter panel here. Add a title to rename it. The count is kept."""
        data = await self.config.all()
        home = self.bot.get_guild(data["guild_id"]) if data["guild_id"] else None
        if (home and home.id != ctx.guild.id) or (ctx.guild.member_count or 0) > MAX_SERVER_MEMBERS:
            # Stay vague: this may be a public server.
            await ctx.send("Not available in this server.")
            return
        title = (title or data["title"] or DEFAULT_TITLE).strip()[:MAX_TITLE]
        message = await ctx.send(embed=panel_embed(title, data["presses"], int(time.time())), view=self.view)
        await self.config.guild_id.set(ctx.guild.id)
        await self.config.channel_id.set(ctx.channel.id)
        await self.config.message_id.set(message.id)
        await self.config.owner_id.set(ctx.author.id)
        await self.config.title.set(title)
        await self._remove_old_panel(data)
        try:
            await message.pin()
        except discord.HTTPException:
            log.info("Could not pin the panel (missing permission or pins full)")

    async def _remove_old_panel(self, data):
        channel = self.bot.get_channel(data["channel_id"]) if data["channel_id"] else None
        if channel is None or not data["message_id"]:
            return
        try:
            await channel.get_partial_message(data["message_id"]).delete()
        except discord.HTTPException:
            log.info("Old panel was already gone or could not be deleted")
