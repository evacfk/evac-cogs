"""
The Red cog class. Wires table.py's state machine and views.py's buttons
into actual Discord commands, plus a BankAdapter implementation backed by
Red's real bank API (redbot.core.bank).

Command group is `.wonderjack` (not `.blackjack`) -- the Casino cog you
already have loaded exposes its own `.blackjack` command, and the two
collided. `.load blackjacktable` (the cog/package name) is unchanged; only
the in-Discord command prefix moved.
"""

from __future__ import annotations

import asyncio
import logging

import discord
from redbot.core import Config, bank, checks, commands
from redbot.core.bot import Red

from . import panel as panel_specs
from .constants import (
    COG_VERSION,
    BET_TIMEOUT_SECONDS,
    DEFAULT_CHANNEL_ID,
    DEFAULT_DECK_COUNT,
    DEFAULT_PENETRATION_PCT,
    DEFAULT_SHOW_COUNT,
    LOBBY_TIMEOUT_SECONDS,
    MAX_DECK_COUNT,
    MAX_PENETRATION_PCT,
    MAX_SEATS,
    MIN_DECK_COUNT,
    MIN_PENETRATION_PCT,
    MIN_SEATS,
    TURN_TIMEOUT_SECONDS,
)
from .embeds import (
    render_betting_embed,
    render_count_embed,
    render_hand_embed,
    render_lobby_embed,
    render_results_embed,
    render_session_summary_embed,
)
from .settings_panel import PanelError, open_panel
from .table import Table, TableError
from .wagers import Wagers
from .views import ActionView, BettingView, LobbyView, NextRoundView

log = logging.getLogger(__name__)

CONFIG_SCHEMA_VERSION = 1


def _channel_allowed(channel: discord.abc.Messageable) -> bool:
    """True in the home channel itself, or in any thread hanging off of
    it -- the same shape as the .gamble command's per-session threads.
    A thread's `.parent_id` points at the channel it was created under,
    so this covers both a thread made directly under the home channel and
    (since Discord only allows one level of nesting) any thread a player
    spins up from within it."""
    if channel.id == DEFAULT_CHANNEL_ID:
        return True
    return getattr(channel, "parent_id", None) == DEFAULT_CHANNEL_ID


class RedBankAdapter:
    """table.py's BankAdapter protocol, implemented against Red's real
    bank API. Table only ever deals in plain member IDs (so it stays
    testable without a bot) -- this is where an ID gets turned back into
    the discord.Member object bank.* actually wants."""

    def __init__(self, guild, bot, wagers, channel_id):
        self.wagers = wagers
        self.channel_id = channel_id
        self.key = None
        self.closed = False
        self.guild = guild
        self.bot = bot

    def hand_played(self, member_id: int) -> None:
        """A seat's hand was settled: tell daily quests (wonderland). Never raises."""
        member = self.guild.get_member(member_id)
        if member is not None and self.bot is not None:
            self.bot.dispatch("wonderland_quest", member, "blackjack", 1)

    def _member(self, member_id: int) -> discord.Member:
        member = self.guild.get_member(member_id)
        if member is None:
            # A later recovery scan can retry credits once the player returns.
            raise RuntimeError(f"Member {member_id} is no longer in this server.")
        return member

    async def can_spend(self, member_id: int, amount: int) -> bool:
        return await bank.can_spend(self._member(member_id), amount)

    async def withdraw(self, member_id: int, amount: int) -> None:
        if self.closed:
            raise TableError("This table has closed.")
        if self.key is None:
            self.key = await self.wagers.open(self.guild, self.channel_id)
        await self.wagers.take(self.guild, self.key, self._member(member_id), amount)

    async def settle_round(self, payouts):
        if self.closed or self.key is None:
            raise TableError("This round is no longer active.")
        if not await self.wagers.finish(self.guild, self.key, payouts):
            raise TableError("Some payments are pending recovery or staff review.")
        self.key = None

    async def close(self):
        self.closed = True
        if self.key:
            await self.wagers.finish(self.guild, self.key)

    async def get_balance(self, member_id: int) -> int:
        return await bank.get_balance(self._member(member_id))


class BlackjackTable(commands.Cog):
    """A multiplayer blackjack table with a shared shoe, seated players,
    and button-based hit/stand/double play. Commands live under
    `.wonderjack` / `.wonderjackset`."""

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self.config = Config.get_conf(
            self, identifier=0xB1AC4AC7, force_registration=True
        )
        self.config.register_guild(
            payment_done={},
            escrow={}, bank_reviews={},
            enabled=True,
            min_bet=10,
            max_bet=1000,
            lobby_timeout=LOBBY_TIMEOUT_SECONDS,
            bet_timeout=BET_TIMEOUT_SECONDS,
            turn_timeout=TURN_TIMEOUT_SECONDS,
            deck_count=DEFAULT_DECK_COUNT,
            # Stored as a whole-number percent (1-99) rather than a float --
            # Red/Discord command args are cleaner as plain ints, and it
            # avoids float-precision noise round-tripping through Config.
            penetration_pct=int(DEFAULT_PENETRATION_PCT * 100),
            show_count=DEFAULT_SHOW_COUNT,
        )
        # channel_id -> Table (a thread has its own ID here too, distinct
        # from its parent channel's). The home channel and any thread
        # under it can each run one table concurrently -- this dict is
        # what makes "one table per channel/thread" hold.
        self.active_tables: dict[int, Table] = {}

        self._wagers = Wagers(self.config, bot)
        self._recovery = None
        self._views = set()

    async def cog_load(self):
        self._recovery = asyncio.create_task(self._recover_rounds())

    async def _recover_rounds(self):
        await self.bot.wait_until_red_ready()
        while True:
            for guild in self.bot.guilds:
                try:
                    await self._wagers.recover(guild)
                except Exception:
                    log.exception("Blackjack recovery failed for %s", guild.id)
            await asyncio.sleep(1800)

    async def cog_unload(self):
        if self._recovery:
            self._recovery.cancel()
        for view in list(self._views):
            view.stop()
        await self._wagers.shutdown(self.bot.guilds)
        self.active_tables.clear()

    async def _wait(self, view):
        self._views.add(view)
        try:
            if self._wagers.closed:
                raise asyncio.CancelledError
            timeout = await view.wait()
            if self._wagers.closed:
                raise asyncio.CancelledError
            return timeout
        finally:
            view.stop()
            self._views.discard(view)

    # ------------------------------------------------------------------
    # Player-facing commands
    # ------------------------------------------------------------------

    @commands.group(name="wonderjack", invoke_without_command=True)
    @commands.guild_only()
    async def wonderjack(self, ctx: commands.Context) -> None:
        """Blackjack table commands. Run `.wonderjack table` to open a lobby."""
        await ctx.send_help(ctx.command)

    @wonderjack.command(name="table")
    @commands.guild_only()
    @commands.cooldown(1, 10, commands.BucketType.channel)
    async def wonderjack_table(self, ctx: commands.Context) -> None:
        """Open a blackjack table lobby. Click Join to sit down.

        Allowed in the home channel (`constants.DEFAULT_CHANNEL_ID`) and in
        any thread created under it -- same shape as the .gamble command's
        per-session threads. `self.active_tables` is keyed by channel ID
        (a thread has its own ID, distinct from its parent), so this
        naturally means one table per channel/thread: several threads can
        each run their own table at the same time, but two tables can't
        stack in the same one (the check just below still catches that).
        """
        if not _channel_allowed(ctx.channel):
            await ctx.send(
                f"Blackjack can only be played in <#{DEFAULT_CHANNEL_ID}> or a thread under it."
            )
            return

        if not await self.config.guild(ctx.guild).enabled():
            await ctx.send("Blackjack is currently disabled on this server.")
            return

        settings = await self.config.guild(ctx.guild).all()
        if ctx.channel.id in self.active_tables:
            await ctx.send("A table is already open in this channel.")
            return

        bank_adapter = RedBankAdapter(ctx.guild, ctx.bot, self._wagers, ctx.channel.id)
        table = Table(
            guild_id=ctx.guild.id,
            channel_id=ctx.channel.id,
            host_id=ctx.author.id,
            bank=bank_adapter,
            min_bet=settings["min_bet"],
            max_bet=settings["max_bet"],
            deck_count=settings["deck_count"],
            penetration_pct=settings["penetration_pct"] / 100,
        )
        table.add_seat(ctx.author.id, ctx.author.display_name)  # host sits down automatically

        self.active_tables[ctx.channel.id] = table
        try:
            message = await ctx.send(embed=render_lobby_embed(table))
            await self._run_table_session(ctx, message, table, bank_adapter, settings)
        except Exception:
            await ctx.send("Table closed unexpectedly. Unfinished hands go to wager recovery. "
                           "Payments already in progress are checked separately.")
            raise
        finally:
            try:
                await bank_adapter.close()
            finally:
                self.active_tables.pop(ctx.channel.id, None)

    async def _run_table_session(
        self,
        ctx: commands.Context,
        message: discord.Message,
        table: Table,
        bank_adapter: RedBankAdapter,
        settings: dict,
    ) -> None:
        """Runs the table for as long as anyone keeps playing: one initial
        lobby window, then betting -> deal -> turns -> dealer -> results
        rounds, dealing from the SAME shoe (only reshuffling once it's
        dealt past the configured penetration depth -- see
        Table._ensure_shoe). This persistence across rounds is what makes
        card counting mean anything.

        Between rounds, the results stay on screen with a Next Round /
        Close Table view -- the host has to explicitly advance it. This is
        deliberate: auto-continuing straight into the next bet meant
        results flashed by before anyone could actually see who won or
        lost. Ends when the host closes it, nobody's left seated, nobody
        places a bet before the timeout, or the host doesn't respond to
        the Next Round prompt in time.
        """
        lobby_view = LobbyView(table, timeout=settings["lobby_timeout"])
        await message.edit(embed=render_lobby_embed(table), view=lobby_view)
        await self._wait(lobby_view)

        if not table.can_start():
            await message.edit(
                embed=render_session_summary_embed(table, reason="No players seated — table closed."),
                view=None,
            )
            return

        while True:
            table.open_betting()
            betting_view = BettingView(table, bank_adapter, timeout=settings["bet_timeout"])
            await message.edit(
                embed=await render_betting_embed(table, bank_adapter), view=betting_view
            )
            await self._wait(betting_view)

            table.drop_unbet_seats()
            if not table.seats:
                await message.edit(
                    embed=render_session_summary_embed(table, reason="No bets placed — table closed."),
                    view=None,
                )
                return

            reshuffled = await table.deal()
            if reshuffled:
                await ctx.send(
                    f"🔀 New {table.deck_count}-deck shoe shuffled in "
                    f"(previous shoe reached {table.penetration_pct:.0%} penetration)."
                )

            while table.state == "player_turns":
                seat = table.current_seat()
                action_view = ActionView(table, timeout=settings["turn_timeout"])
                await message.edit(embed=render_hand_embed(table), view=action_view)
                timed_out = await self._wait(action_view)
                # A Discord timeout can fire while a double or settlement is awaiting the bank.
                async with action_view.lock:
                    if action_view.error:
                        raise action_view.error
                if timed_out and table.state == "player_turns" and table.current_seat() is seat:
                    # AFK player: forced stand rather than freezing the whole
                    # table (locked decision #7).
                    await table.stand(seat.member_id)

            # --- Results: wait for the host, don't auto-continue ---
            results_embed = await render_results_embed(table, bank_adapter)
            next_view = NextRoundView(table, timeout=settings["lobby_timeout"])
            await message.edit(embed=results_embed, view=next_view)
            timed_out = await self._wait(next_view)

            if timed_out:
                await message.edit(
                    embed=render_session_summary_embed(
                        table, reason="Table closed — no response from the host."
                    ),
                    view=None,
                )
                return

            if not table.seats:
                # Host clicked Close Table (NextRoundView clears seats to signal this).
                await message.edit(
                    embed=render_session_summary_embed(table, reason="Table closed by the host."),
                    view=None,
                )
                return

            table.reopen_lobby()

    @wonderjack.command(name="count")
    @commands.guild_only()
    async def wonderjack_count(self, ctx: commands.Context) -> None:
        """Check the current running/true count -- only works if an admin
        has turned it on in the `.wonderjackset` panel."""
        if not _channel_allowed(ctx.channel):
            await ctx.send(
                f"Blackjack can only be played in <#{DEFAULT_CHANNEL_ID}> or a thread under it."
            )
            return
        if not await self.config.guild(ctx.guild).show_count():
            await ctx.send("Count checking isn't enabled on this server.")
            return
        table = self.active_tables.get(ctx.channel.id)
        if table is None:
            await ctx.send("No table is currently in progress.")
            return
        await ctx.send(embed=render_count_embed(table))

    # ------------------------------------------------------------------
    # Admin commands
    # ------------------------------------------------------------------

    # -- Changes the panel makes (each returns the message to show, or raises PanelError) -----------

    async def _apply_enabled(self, guild, member, on: bool) -> str:
        """A table already in progress finishes normally even if this is flipped off mid-round;
        this only blocks new lobbies from opening."""
        await self.config.guild(guild).enabled.set(bool(on))
        return f"Blackjack table {'enabled' if on else 'disabled'}."

    async def _apply_show_count(self, guild, member, on: bool) -> str:
        """When on, anyone can run `.wonderjack count` during an active table to check their own manual count."""
        await self.config.guild(guild).show_count.set(bool(on))
        return f"Count checking (`.wonderjack count`) {'enabled' if on else 'disabled'}."

    async def _apply_bets(self, guild, member, values: dict) -> str:
        """Minimum and maximum bet for this server's table."""
        try:
            low = int(float(values["min_bet"]))
            high = int(float(values["max_bet"]))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Both boxes need a plain number.")
        if low < 1:
            raise PanelError("Minimum bet must be at least 1.")
        if high < low:
            raise PanelError(f"Maximum bet must be at least the minimum bet ({low}).")
        await self.config.guild(guild).min_bet.set(low)
        await self.config.guild(guild).max_bet.set(high)
        return f"Bets: {low} to {high}."

    async def _apply_shoe(self, guild, member, values: dict) -> str:
        """How many decks the shoe uses and how deep to deal before reshuffling. Takes effect on the next shuffle."""
        try:
            decks = int(float(values["deck_count"]))
            pct = int(float(values["penetration_pct"]))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Both boxes need a plain number.")
        if not (MIN_DECK_COUNT <= decks <= MAX_DECK_COUNT):
            raise PanelError(f"Deck count must be between {MIN_DECK_COUNT} and {MAX_DECK_COUNT}.")
        min_pct, max_pct = int(MIN_PENETRATION_PCT * 100), int(MAX_PENETRATION_PCT * 100)
        if not (min_pct <= pct <= max_pct):
            raise PanelError(f"Penetration must be between {min_pct} and {max_pct} percent.")
        await self.config.guild(guild).deck_count.set(decks)
        await self.config.guild(guild).penetration_pct.set(pct)
        return f"Shoe: {decks} deck(s), reshuffled at {pct}% dealt. Takes effect the next time the shoe reshuffles."

    @commands.group(name="wonderjackset", invoke_without_command=True)
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def wonderjackset(self, ctx: commands.Context) -> None:
        """Open the blackjack table settings panel."""
        from .payment_review import case_id
        data = await self.config.guild(ctx.guild).all()
        closed = data.get("payment_done", {})
        count = sum(case_id(key, row) not in closed for key, row in data["bank_reviews"].items())
        intro = panel_specs.INTRO + await self._wagers.status(ctx.guild)
        if data["bank_reviews"]:
            intro += f" {count} still open. Use Payment review for a private list."
        await open_panel(ctx, self, panel_specs.build_specs(), title="Blackjack table", intro=intro)

    @wonderjackset.command(name="version")
    async def wonderjackset_version(self, ctx: commands.Context) -> None:
        """Show the running version (use it to confirm a deploy)."""
        await ctx.send(f"BlackjackTable v{COG_VERSION}")
