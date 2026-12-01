"""Buttons and forms for duels: challenges, move picks, side bets, rematch and the ladder button."""
import asyncio
from typing import Dict, List, Optional, Tuple

import discord
from redbot.core import bank
from redbot.core.utils.chat_formatting import humanize_number

from . import engine

PICK_SECONDS = 20
OPEN_CHALLENGE_SECONDS = 120
REMATCH_SECONDS = 60


async def _disable(view: discord.ui.View, message: Optional[discord.Message], content: Optional[str] = None):
    for item in view.children:
        item.disabled = True
    if message is not None:
        try:
            if content is None:
                await message.edit(view=view)
            else:
                await message.edit(content=content, view=view)
        except discord.HTTPException:
            pass


class DuelView(discord.ui.View):
    """Accept/Decline for a challenge aimed at one member. Owns the unlock when nobody fights."""

    def __init__(self, cog, challenger: discord.Member, opponent: discord.Member, amount: int, via: str = "challenge"):
        super().__init__(timeout=60)
        self.cog, self.challenger, self.opponent, self.amount, self.via = cog, challenger, opponent, amount, via
        self.responded = False
        self.message: Optional[discord.Message] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.opponent.id:
            await interaction.response.send_message("This challenge isn't addressed to you.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.responded:
            return
        self.responded = True
        self.cog._unlock(self.challenger.id, self.opponent.id)
        await _disable(self, self.message,
                       f"\N{HOURGLASS WITH FLOWING SAND} {self.opponent.mention} didn't respond in time. Duel cancelled.")

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.green)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.responded:
            return
        self.responded = True
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content=f"\N{CROSSED SWORDS} {self.opponent.mention} accepted! Duel starting...", view=self)
        self.stop()
        await self.cog.run_duel(interaction.channel, self.challenger, self.opponent, self.amount, via=self.via)

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.red)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.responded:
            return
        self.responded = True
        self.cog._unlock(self.challenger.id, self.opponent.id)
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content=f"\N{NO ENTRY SIGN} {self.opponent.mention} declined the duel.", view=self)
        self.stop()


class OpenChallengeView(discord.ui.View):
    """`.duel <bet>`: anyone but the challenger can take it. The first valid Accept wins the fight."""

    def __init__(self, cog, challenger: discord.Member, amount: int):
        super().__init__(timeout=OPEN_CHALLENGE_SECONDS)
        self.cog, self.challenger, self.amount = cog, challenger, amount
        self.taken = False
        self.message: Optional[discord.Message] = None
        self._lock = asyncio.Lock()

    async def on_timeout(self):
        async with self._lock:
            if self.taken:
                return
            self.taken = True
        self.cog._unlock(self.challenger.id)
        await _disable(self, self.message, f"\N{HOURGLASS WITH FLOWING SAND} Nobody took {self.challenger.mention}'s open challenge.")

    @discord.ui.button(label="Accept the challenge", style=discord.ButtonStyle.green)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        who = interaction.user
        if who.id == self.challenger.id:
            return await interaction.response.send_message("You can't accept your own challenge. Use Cancel to pull it.", ephemeral=True)
        async with self._lock:
            if self.taken:
                return await interaction.response.send_message("Too late, someone already took it.", ephemeral=True)
            problem = await self.cog._challenge_problem(
                interaction.guild, self.challenger, who, self.amount, ignore_lock_for=(self.challenger.id,))
            if problem:
                return await interaction.response.send_message(problem, ephemeral=True)
            self.taken = True
            self.cog._lock(who.id)
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content=f"\N{CROSSED SWORDS} {who.mention} took {self.challenger.mention}'s challenge! Duel starting...",
            embed=None, view=self)
        self.stop()
        await self.cog.run_duel(interaction.channel, self.challenger, who, self.amount, via="open")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.challenger.id:
            return await interaction.response.send_message("Only the challenger can cancel this.", ephemeral=True)
        async with self._lock:
            if self.taken:
                return await interaction.response.send_message("Too late, it was just taken.", ephemeral=True)
            self.taken = True
        self.cog._unlock(self.challenger.id)
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content=f"\N{NO ENTRY SIGN} {self.challenger.mention} pulled the open challenge.", embed=None, view=self)
        self.stop()


class RoundView(discord.ui.View):
    """One round: each duelist locks in a move. Hands are per player; a spent move can't be picked again."""

    def __init__(self, players: Tuple[discord.Member, discord.Member], hands: Dict[int, Dict[str, int]],
                 seconds: float = PICK_SECONDS):
        super().__init__(timeout=seconds)
        self.ids = tuple(p.id for p in players)
        self.hands = hands
        self.picks: Dict[int, str] = {}
        for move in engine.MOVES:
            button = discord.ui.Button(label=engine.MOVE_NAME[move], emoji=engine.MOVE_ICON[move],
                                       style=discord.ButtonStyle.primary)
            button.callback = self._make_callback(move)
            self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id not in self.ids:
            await interaction.response.send_message("You're not in this duel.", ephemeral=True)
            return False
        return True

    def _make_callback(self, move: str):
        async def callback(interaction: discord.Interaction):
            await self.pick(interaction, move)
        return callback

    async def pick(self, interaction: discord.Interaction, move: str):
        uid = interaction.user.id
        if uid in self.picks:
            return await interaction.response.send_message("You're already locked in this round.", ephemeral=True)
        left = self.hands[uid][move]
        if left <= 0:
            return await interaction.response.send_message(
                f"You're out of {engine.MOVE_NAME[move]}. Pick another move.", ephemeral=True)
        self.picks[uid] = move
        await interaction.response.send_message(
            f"Locked in {engine.MOVE_ICON[move]} **{engine.MOVE_NAME[move]}** ({left - 1} left after this).", ephemeral=True)
        if len(self.picks) == 2:
            self.stop()


class BetModal(discord.ui.Modal):
    def __init__(self, view: "BetView", side: int, name: str):
        super().__init__(title=f"Back {name}"[:45])
        self.bet_view, self.side = view, side
        self.amount = discord.ui.TextInput(
            label=f"Coins to bet (1 to {humanize_number(view.cap)})"[:45], placeholder=str(view.cap), max_length=12)
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction):
        await self.bet_view.place(interaction, self.side, str(self.amount.value))


class BetView(discord.ui.View):
    """Side bets on a running duel. Pari-mutuel: backers of the winner split the losing pool (minus the house cut).

    One bet per member, capped at the duel's wager, closed before the first result is shown, and the duelists
    themselves can't bet. Stakes are taken from the bank when placed and refunded if the duel never finishes."""

    def __init__(self, cog, guild: discord.Guild, key: str, fighters: Tuple[discord.Member, discord.Member], cap: int):
        super().__init__(timeout=None)
        self.cog, self.guild, self.key, self.fighters, self.cap = cog, guild, key, fighters, cap
        self.bets: List[Tuple[int, int, int]] = []
        self.closed = False
        self.message: Optional[discord.Message] = None
        self._lock = asyncio.Lock()
        for side, member in enumerate(fighters):
            button = discord.ui.Button(label=f"Back {member.display_name}"[:80], style=discord.ButtonStyle.secondary,
                                       emoji="\N{ADMISSION TICKETS}")
            button.callback = self._make_callback(side)
            self.add_item(button)

    def pools(self) -> List[int]:
        pools = [0, 0]
        for _uid, side, amount in self.bets:
            pools[side] += amount
        return pools

    def embed(self, currency: str, state: str = "open") -> discord.Embed:
        a, b = self.fighters
        pa, pb = self.pools()
        if state == "open":
            text = (f"Back a fighter before the first result. One bet each, up to **{humanize_number(self.cap)} {currency}**. "
                    "Winners split the other side's pool.")
        else:
            text = "Betting is closed."
        e = discord.Embed(title="\N{ADMISSION TICKETS} Side bets", description=text, color=discord.Color.purple())
        e.add_field(name=a.display_name, value=f"{humanize_number(pa)} {currency}")
        e.add_field(name=b.display_name, value=f"{humanize_number(pb)} {currency}")
        return e

    def _make_callback(self, side: int):
        async def callback(interaction: discord.Interaction):
            who = interaction.user
            if who.bot or who.id in (m.id for m in self.fighters):
                return await interaction.response.send_message("The fighters can't bet on their own duel.", ephemeral=True)
            if self.closed:
                return await interaction.response.send_message("Betting is closed.", ephemeral=True)
            if any(uid == who.id for uid, _s, _a in self.bets):
                return await interaction.response.send_message("You already placed a bet on this duel.", ephemeral=True)
            await interaction.response.send_modal(BetModal(self, side, self.fighters[side].display_name))
        return callback

    async def place(self, interaction: discord.Interaction, side: int, text: str):
        who = interaction.user
        try:
            amount = int(text.replace(",", "").strip())
        except ValueError:
            return await interaction.response.send_message("That isn't a whole number.", ephemeral=True)
        async with self._lock:
            if self.closed:
                return await interaction.response.send_message("Betting just closed.", ephemeral=True)
            if any(uid == who.id for uid, _s, _a in self.bets):
                return await interaction.response.send_message("You already placed a bet on this duel.", ephemeral=True)
            if amount < 1 or amount > self.cap:
                return await interaction.response.send_message(
                    f"Bets are 1 to {humanize_number(self.cap)}.", ephemeral=True)
            if not await bank.can_spend(who, amount):
                return await interaction.response.send_message("You can't cover that.", ephemeral=True)
            try:
                await bank.withdraw_credits(who, amount)
            except ValueError:
                return await interaction.response.send_message("Couldn't take the bet.", ephemeral=True)
            self.bets.append((who.id, side, amount))
            await self.cog._escrow_bet(self.guild, self.key, who.id, side, amount)
        currency = await bank.get_currency_name(self.guild)
        await interaction.response.send_message(
            f"Bet placed: {humanize_number(amount)} {currency} on {self.fighters[side].display_name}.", ephemeral=True)
        if self.message is not None:
            try:
                await self.message.edit(embed=self.embed(currency))
            except discord.HTTPException:
                pass

    async def close(self, currency: str):
        async with self._lock:
            self.closed = True
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(embed=self.embed(currency, "closed"), view=self)
            except discord.HTTPException:
                pass


class RematchView(discord.ui.View):
    """Under a finished duel: the loser can offer the same wager again. Once per pair (a rematch has no rematch)."""

    def __init__(self, cog, loser: discord.Member, winner: discord.Member, amount: int):
        super().__init__(timeout=REMATCH_SECONDS)
        self.cog, self.loser, self.winner, self.amount = cog, loser, winner, amount
        self.used = False
        self.message: Optional[discord.Message] = None

    async def on_timeout(self):
        await _disable(self, self.message)

    @discord.ui.button(label="Rematch", style=discord.ButtonStyle.primary, emoji="\N{CLOCKWISE RIGHTWARDS AND LEFTWARDS OPEN CIRCLE ARROWS}")
    async def rematch(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.loser.id:
            return await interaction.response.send_message("Only the player who lost can ask for a rematch.", ephemeral=True)
        if self.used:
            return await interaction.response.send_message("The rematch was already offered.", ephemeral=True)
        problem = await self.cog._challenge_problem(
            interaction.guild, self.loser, self.winner, self.amount, skip_cooldown=True)
        if problem:
            return await interaction.response.send_message(problem, ephemeral=True)
        self.used = True
        self.cog._lock(self.loser.id, self.winner.id)
        for item in self.children:
            item.disabled = True
        challenge = DuelView(self.cog, self.loser, self.winner, self.amount, via="rematch")
        currency = await bank.get_currency_name(interaction.guild)
        await interaction.response.send_message(
            f"\N{CLOCKWISE RIGHTWARDS AND LEFTWARDS OPEN CIRCLE ARROWS} {self.loser.mention} wants a rematch against "
            f"{self.winner.mention} for **{humanize_number(self.amount)} {currency}**! {self.winner.mention}, do you accept?",
            view=challenge)
        challenge.message = await interaction.original_response()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class StatsView(discord.ui.View):
    def __init__(self, cog, guild: discord.Guild):
        super().__init__(timeout=180)
        self.cog, self.guild = cog, guild

    @discord.ui.button(label="Season ladder", style=discord.ButtonStyle.primary, emoji="\N{TROPHY}")
    async def ladder(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(embed=await self.cog._ladder_embed(self.guild), ephemeral=True)
