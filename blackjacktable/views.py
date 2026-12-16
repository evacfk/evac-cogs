"""
The Discord-facing interactive pieces: the Join/Leave/Start lobby buttons,
the bet-entry modal, and the Hit/Stand/Double turn buttons.

Every view here calls straight into Table's methods and lets TableError
propagate into an ephemeral reply -- the views are intentionally thin,
all the actual game rules live in table.py/engine.py.
"""

from __future__ import annotations

import asyncio

import discord

from .constants import MAX_SEATS
from .embeds import render_betting_embed, render_hand_embed, render_lobby_embed
from .engine import can_double
from .table import Table, TableError


class LobbyView(discord.ui.View):
    """Join / Leave / Start Now. Stops itself (ending the wait() the cog
    is awaiting on) either when the host clicks Start Now or the table
    fills up -- otherwise it runs out via its own timeout."""

    def __init__(self, table: Table, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.table = table

    @discord.ui.button(label="Join", style=discord.ButtonStyle.success)
    async def join(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        try:
            self.table.add_seat(interaction.user.id, interaction.user.display_name)
        except TableError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.edit_message(embed=render_lobby_embed(self.table), view=self)
        if len(self.table.seats) >= MAX_SEATS:
            self.stop()

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.danger)
    async def leave(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        try:
            self.table.remove_seat(interaction.user.id)
        except TableError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.edit_message(embed=render_lobby_embed(self.table), view=self)

    @discord.ui.button(label="Start Now", style=discord.ButtonStyle.primary)
    async def start_now(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if interaction.user.id != self.table.host_id:
            await interaction.response.send_message(
                "Only the host who opened this table can start it early.", ephemeral=True
            )
            return
        if not self.table.can_start():
            await interaction.response.send_message(
                "Need at least one seated player first.", ephemeral=True
            )
            return
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Close Table", style=discord.ButtonStyle.danger)
    async def close_table(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if interaction.user.id != self.table.host_id:
            await interaction.response.send_message(
                "Only the host who opened this table can close it.", ephemeral=True
            )
            return
        # Clearing seats reuses the existing "no players seated" closed path
        # in _run_table_session (checked via table.can_start() right after
        # lobby_view.wait() returns) rather than needing a separate signal.
        self.table.seats = []
        await interaction.response.defer()
        self.stop()


class BetModal(discord.ui.Modal, title="Place Your Bet"):
    """Opened by BettingView's Place Bet button. Editing the underlying
    table message on submit -- and re-checking all_bets_placed() -- is
    what lets the round move on the moment everyone's in, rather than
    always waiting out the full bet timeout."""

    def __init__(self, table: Table, view: "BettingView", bank) -> None:
        super().__init__()
        self.table = table
        self.view = view
        self.bank = bank
        self.amount = discord.ui.TextInput(
            label=f"Amount ({table.min_bet}-{table.max_bet})",
            placeholder=str(table.min_bet),
            max_length=10,
        )
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if self.view.is_finished():
            return await interaction.response.send_message("That betting window closed.", ephemeral=True)
        raw = self.amount.value.strip()
        if not raw.isdigit():
            await interaction.response.send_message(
                "Enter a whole number.", ephemeral=True
            )
            return
        try:
            await self.table.place_bet(interaction.user.id, int(raw))
        except TableError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        embed = await render_betting_embed(self.table, self.bank)
        await interaction.response.edit_message(embed=embed, view=self.view)
        if self.table.all_bets_placed():
            self.view.stop()


class BettingView(discord.ui.View):
    """One shared 'Place Bet' button -- every seated player can click it
    (each gets their own private modal), so bets are entered in parallel
    rather than turn by turn. Also doubles as the between-hands lobby once
    the shoe is dealing continuously: Join/Leave stay available here too,
    so the table doesn't need to drop back to the slower full LobbyView
    every single round just to let someone sit down or cash out."""

    def __init__(self, table: Table, bank, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.table = table
        self.bank = bank

    @discord.ui.button(label="Place Bet", style=discord.ButtonStyle.primary, row=0)
    async def place_bet(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        seated = any(s.member_id == interaction.user.id for s in self.table.seats)
        if not seated:
            await interaction.response.send_message(
                "You're not seated at this table.", ephemeral=True
            )
            return
        await interaction.response.send_modal(BetModal(self.table, self, self.bank))

    @discord.ui.button(label="Join Table", style=discord.ButtonStyle.success, row=1)
    async def join(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        try:
            self.table.add_seat(interaction.user.id, interaction.user.display_name)
        except TableError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        embed = await render_betting_embed(self.table, self.bank)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Leave Table", style=discord.ButtonStyle.danger, row=1)
    async def leave(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        try:
            self.table.remove_seat(interaction.user.id)
        except TableError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        embed = await render_betting_embed(self.table, self.bank)
        await interaction.response.edit_message(embed=embed, view=self)
        if not self.table.seats:
            # Nobody left to bet -- no point waiting out the rest of the timer.
            self.stop()

    @discord.ui.button(label="Close Table", style=discord.ButtonStyle.danger, row=1)
    async def close_table(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if interaction.user.id != self.table.host_id:
            await interaction.response.send_message(
                "Only the host who opened this table can close it.", ephemeral=True
            )
            return
        if self.table.state != "betting" or self.is_finished():
            return await interaction.response.send_message("Betting has closed.", ephemeral=True)
        self.table.seats = []
        await interaction.response.defer()
        self.stop()


class NextRoundView(discord.ui.View):
    """Shown alongside the results embed instead of auto-continuing into
    another round. The host has to explicitly click Next Round -- this is
    what gives everyone a moment to actually read who won/lost/pushed
    before the table moves on, rather than results flashing by and
    immediately getting replaced by the next betting screen. Also gives
    the host an explicit way to end the session instead of only the
    implicit "nobody bets, table times out" path."""

    def __init__(self, table: Table, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.table = table

    def _is_host(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.table.host_id

    @discord.ui.button(label="Next Round", style=discord.ButtonStyle.primary)
    async def next_round(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if not self._is_host(interaction):
            await interaction.response.send_message(
                "Only the host who opened this table can start the next round.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Close Table", style=discord.ButtonStyle.danger)
    async def close_table(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if not self._is_host(interaction):
            await interaction.response.send_message(
                "Only the host who opened this table can close it.", ephemeral=True
            )
            return
        self.table.seats = []  # signals the round loop to end rather than reopen
        await interaction.response.defer()
        self.stop()


class ActionView(discord.ui.View):
    """Hit / Stand / Double for whichever seat is currently up. A fresh
    ActionView is created for every turn (including a player's own
    consecutive hits) by the cog's round loop -- this view itself never
    advances past one action before stopping."""

    def __init__(self, table: Table, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.table = table
        self.lock = asyncio.Lock()
        self.error = None
        self.seat = table.current_seat()
        if self.seat is None or not can_double(self.seat.hand):
            self.double.disabled = True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.seat is None or interaction.user.id != self.seat.member_id:
            await interaction.response.send_message("It's not your turn.", ephemeral=True)
            return False
        return True

    async def _act(self, interaction, action):
        async with self.lock:
            if self.is_finished() or self.table.current_seat() is not self.seat:
                return await interaction.response.send_message("That turn is over.", ephemeral=True)
            try:
                await interaction.response.defer()
                await action(self.seat.member_id)
            except TableError as exc:
                if self.table.state == "player_turns":
                    return await interaction.followup.send(str(exc), ephemeral=True)
                self.error = exc
                self.stop()
                return
            except BaseException as exc:
                self.error = exc
                self.stop()
                raise
            self.stop()

    @discord.ui.button(label="Hit", style=discord.ButtonStyle.success)
    async def hit(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._act(interaction, self.table.hit)

    @discord.ui.button(label="Stand", style=discord.ButtonStyle.secondary)
    async def stand(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._act(interaction, self.table.stand)

    @discord.ui.button(label="Double", style=discord.ButtonStyle.danger)
    async def double(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self._act(interaction, self.table.double)
