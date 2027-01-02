import asyncio
import logging
import time

import discord
from redbot.core import Config, commands

from . import engine
from .constants import COG_VERSION, DEFAULT_GLOBAL, MAX_SERVER_MEMBERS, MAX_TITLE
from .embeds import log_line, panel_embed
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
        if interaction.user.id != await self.config.owner_id():
            await interaction.response.send_message("This isn't yours to press.", ephemeral=True)
            return
        await interaction.response.defer()
        now = int(time.time())
        async with self.lock:
            data = await self.config.all()
            change = engine.undo_press if undo else engine.add_press
            presses, changed = change(data["presses"], now)
            if not changed:
                if undo:  # also refreshes a panel still showing last year
                    await interaction.edit_original_response(embed=panel_embed(data["title"], presses, now))
                return
            if interaction.message.id != data["message_id"]:
                await interaction.followup.send("This is an old panel. Use the newest one.", ephemeral=True)
                return
            # Save first: a failed Discord call must never lose a press.
            await self.config.presses.set(presses)
            embed = panel_embed(data["title"], presses, now)
            if undo:
                await self._remove_log(data["logs"], data["presses"][-1])
                await interaction.edit_original_response(embed=embed)
                return
            try:
                line = await interaction.channel.send(log_line(engine.summary(presses, now)[1], now))
                await self.config.logs.set({**data["logs"], str(now): [interaction.channel.id, line.id]})
                # Repost below the new line so the button is always at the bottom.
                message = await interaction.channel.send(embed=embed, view=self.view)
            except discord.HTTPException:
                log.exception("Press saved, but the log line or new panel could not be posted")
                await interaction.edit_original_response(embed=embed)
                return
            await self.config.message_id.set(message.id)
            await self._delete(data["channel_id"], data["message_id"])

    @commands.command(name="evaccounter", hidden=True)
    @commands.guild_only()
    @commands.is_owner()
    async def evaccounter(self, ctx, *, title: str = None):
        """Post the counter panel here. Add a title to rename it. The count is kept."""
        async with self.lock:
            data = await self.config.all()
            home = self.bot.get_guild(data["guild_id"]) if data["guild_id"] else None
            if (home and home.id != ctx.guild.id) or (ctx.guild.member_count or 0) > MAX_SERVER_MEMBERS:
                # Stay vague: this may be a public server.
                await ctx.send("Not available in this server.")
                return
            title = data["title"] if title is None else engine.clean_title(title)[:MAX_TITLE]
            message = await ctx.send(embed=panel_embed(title, data["presses"], int(time.time())), view=self.view)
            await self.config.guild_id.set(ctx.guild.id)
            await self.config.channel_id.set(ctx.channel.id)
            await self.config.message_id.set(message.id)
            await self.config.owner_id.set(ctx.author.id)
            await self.config.title.set(title)
            await self._delete(data["channel_id"], data["message_id"])

    async def _remove_log(self, logs, ts):
        logs = dict(logs)
        where = logs.pop(str(ts), None)
        if where:
            await self.config.logs.set(logs)
            await self._delete(*where)

    async def _delete(self, channel_id, message_id):
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None or not message_id:
            return
        try:
            await channel.get_partial_message(message_id).delete()
        except discord.HTTPException:
            log.info("A message was already gone or could not be deleted")
