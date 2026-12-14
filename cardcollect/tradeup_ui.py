"""The trade-up screen (opened from `.card sell`) and the cog methods behind it."""

import asyncio
import logging
import random
from collections import Counter

import discord
from redbot.core import bank

from . import embeds, engine, tradeup, tradeup_art
from .constants import (
    ACTIVITY_TIMEZONE,
    TRADE_UP_COUNTS,
    TRADE_UP_HOLO_CHANCE,
    TRADE_UP_REVEAL_SECONDS,
)
from .views import _InvokerView, _clip

log = logging.getLogger("red.evac-cogs.cardcollect")

PAGE = 25
ALL_SERIES = "__all__"
KIND_TEXT = {"token": "duplicate token", "spare": "spare copy", "last": "⚠️ your last copy"}
KIND_ORDER = {"token": 0, "spare": 1, "last": 2}


class TradeUpActions:
    """Mixed into CardCollect."""

    async def trade_up_data(self, guild, member) -> dict:
        """Everything a contract is built from, read fresh."""
        state = await self._member_state(member)
        cards = {c.card_id: c for c in await self._pool_cards(guild)}
        rarity_of = {cid: c.rarity for cid, c in cards.items()}
        kept = engine.kept_for_upgrades(state.sell_tokens, state.finishes, state.collection)
        units = tradeup.build_units(state.collection, state.sell_tokens, state.finishes,
                                    state.showcase_card_ids, kept, rarity_of)
        conf = self.config.guild(guild)
        return {
            "state": state, "cards": cards, "rarity_of": rarity_of, "units": units,
            "rollable": await self._rollable_pool_cards(guild),
            "fees": await conf.tradeup_fees(), "caps": await conf.tradeup_caps(),
        }

    def trade_ups_left(self, state, target: str, caps: dict):
        """How many more `target` results today, or None for no limit."""
        cap = int(caps.get(target, 0))
        if not cap:
            return None
        used = state.tradeup_counts.get(target, 0) if state.tradeup_date == engine.today_str(ACTIVITY_TIMEZONE) else 0
        return max(0, cap - used)

    async def trade_up(self, guild, member, rarity: str, keys, expected_fee=None):
        """Carry out a contract. Returns an error string, or a result dict."""
        keys = set(keys)
        need = TRADE_UP_COUNTS.get(rarity)
        if need is None:
            return "That rarity can't be traded up."
        target = engine.upgrade_tier(rarity)
        async with self._get_claim_lock(guild.id):
            data = await self.trade_up_data(guild, member)
            state, units = data["state"], data["units"]
            chosen = [u for u in units if u.key in keys and u.rarity == rarity]
            if len(keys) != need or len(chosen) != need:
                return "Your cards changed while this was open. Pick again."
            if self.trade_ups_left(state, target, data["caps"]) == 0:
                return f"You've used today's {target} trade-ups. They reset at midnight Pacific."
            fee = int(data["fees"].get(target, 0))
            if expected_fee is not None and fee != expected_fee:
                return "The fee changed while this was open. Check it and confirm again."
            targets = [c for c in data["rollable"] if c.rarity == target]
            token_ids, copies = tradeup.removal(units, keys)
            series = [data["cards"][u.card_id].series if u.card_id in data["cards"] else "" for u in chosen]
            collection_after = list(state.collection)
            for cid, n in copies.items():
                for _ in range(n):
                    collection_after.remove(cid)
            rng = self._rng or random  # None on the live bot; tests seed it
            card = tradeup.pick_result(targets, series, collection_after, rng)
            if card is None:
                return f"There are no {target} cards in the pool to trade up for right now."
            lost = tradeup.lost_cards(state.collection, copies)
            try:
                if fee:
                    await bank.withdraw_credits(member, fee)
            except ValueError:
                return f"That trade-up costs **{fee:,}** wondercoin and you don't have enough."
            try:
                state.collection = collection_after
                state.sell_tokens = [t for t in state.sell_tokens if t.token_id not in set(token_ids)]
                outcome, _price = self._grant_card(state, card, await self.config.guild(guild).sell_prices())
                holo = (card.card_id in state.collection and not state.finish_of(card.card_id)
                        and rng.random() < TRADE_UP_HOLO_CHANCE)
                if holo:
                    state.finishes[card.card_id] = 1
                set_done = await self._complete_set(guild, member, state, card, outcome)
                today = engine.today_str(ACTIVITY_TIMEZONE)
                if state.tradeup_date != today:
                    state.tradeup_date, state.tradeup_counts = today, {}
                state.tradeup_counts[target] = state.tradeup_counts.get(target, 0) + 1
                await self._save_member_state(member, state)
            except Exception:
                log.exception("cardcollect: a trade-up failed for %s; refunding", member.id)
                if fee:
                    await bank.deposit_credits(member, fee)
                return "Something went wrong with that trade-up. Nothing was spent."
        await self._bump_stats(guild, trade_ups=1, **({"coin_trade_fees": fee} if fee else {}),
                               **({"legendary_trade_ups": 1} if target == "legendary" else {}))
        return {"card": card, "outcome": outcome, "holo": holo, "set_done": set_done,
                "fee": fee, "spent": need, "lost": len(lost)}

    async def announce_trade_up(self, channel, member, result: dict):
        """Spin the reel, then replace it with the card that came out."""
        card, guild = result["card"], member.guild
        text = (f"\U0001f501 {member.mention} traded up {result['spent']} cards for "
                f"{embeds.RARITY_EMOJI.get(card.rarity, '')} **{card.name}**"
                + (f" ({card.display_series})" if card.display_series else "")
                + f" · {card.rarity} · `#{card.card_id}`")
        if result["holo"]:
            text += "\n✨ **It came out Holo!**"
        if result["outcome"] == "duplicate":
            text += "\nIt's a spare copy."
        elif result["outcome"] == "sell_token":
            text += "\nThey already had 2 copies, so it became a duplicate token."
        if result["set_done"] is not None:
            text += f"\n\U0001f3c6 Set complete: **{result['set_done'][0]}**! +{result['set_done'][1]:,} wondercoin."
        none = discord.AllowedMentions.none()
        message = None
        try:
            reel = await self._trade_up_reel(guild, card)
            if reel is not None:
                message = await channel.send(content=f"\U0001f3b0 {member.mention} is trading up…",
                                             file=discord.File(reel, filename="reel.gif"), allowed_mentions=none)
                await asyncio.sleep(TRADE_UP_REVEAL_SECONDS)
        except Exception:
            log.exception("cardcollect: couldn't show the trade-up reel")
        kwargs = {"content": text, "allowed_mentions": none}
        art = self._read_card_image(guild, card.card_id)
        file = None
        if art is not None:
            finish = (await self._member_state(member)).finish_of(card.card_id)
            file = await self.render_card_file(guild, card, art, finish=finish, name="trade_up")
        try:
            if message is not None:
                await message.edit(attachments=[file] if file else [], **kwargs)
            else:
                await channel.send(**kwargs, **({"file": file} if file else {}))
        except discord.HTTPException:
            log.exception("cardcollect: couldn't post a trade-up result")

    async def _trade_up_reel(self, guild, winner):
        """The reel for `winner`, or None if its art is missing."""
        winner_art = self._read_card_image(guild, winner.card_id)
        if winner_art is None:
            return None
        fillers = [c for c in await self._rollable_pool_cards(guild) if c.rarity == winner.rarity]
        (self._rng or random).shuffle(fillers)
        drawn = [(winner, winner_art)]
        for c in fillers:
            art = self._read_card_image(guild, c.card_id) if c.card_id != winner.card_id else None
            if art is not None:
                drawn.append((c, art))
            if len(drawn) >= 12:
                break
        others = drawn[1:] or drawn
        strip = [others[i % len(others)] for i in range(tradeup_art.REEL_STOP + 3)]
        strip[tradeup_art.REEL_STOP] = drawn[0]
        return await asyncio.to_thread(tradeup_art.render_reel, strip)


class TradeUpView(_InvokerView):
    """Fill the slots, check the contract, confirm."""

    reject_text = "Only the person who ran `.card sell` can use this."

    def __init__(self, cog, member):
        super().__init__(member.id, 300)
        self.cog, self.member = cog, member
        self.rarity = "common"
        self.picks = []
        self.series = ALL_SERIES
        self.page = 0
        self.confirming = False
        self.fee = 0
        self._busy = False

    # -- drawing the screen ----------------------------------------------

    def _button(self, label, callback, row, style=discord.ButtonStyle.secondary, disabled=False):
        button = discord.ui.Button(label=label, style=style, row=row, disabled=disabled)
        button.callback = self._guarded(callback)
        self.add_item(button)
        return button

    async def build(self) -> tuple:
        """(embed, board file) for the current state; rebuilds the controls."""
        data = await self.cog.trade_up_data(self.member.guild, self.member)
        state, cards = data["state"], data["cards"]
        need, target = TRADE_UP_COUNTS[self.rarity], engine.upgrade_tier(self.rarity)
        mine = {u.key: u for u in data["units"] if u.rarity == self.rarity}
        self.picks = [k for k in self.picks if k in mine]
        left = self.cog.trade_ups_left(state, target, data["caps"])
        self.fee = int(data["fees"].get(target, 0))
        full = len(self.picks) == need
        if not full or left == 0:
            self.confirming = False

        def name(u):
            return cards[u.card_id].name if u.card_id in cards else f"card #{u.card_id}"

        def series_of(u):
            return cards[u.card_id].series if u.card_id in cards else ""

        _tokens, copies = tradeup.removal(data["units"], set(self.picks))
        lost = tradeup.lost_cards(state.collection, copies)
        chosen = [mine[k] for k in self.picks]
        shown_lost, slots, lines = set(), [], []
        for u in chosen:
            warn = u.kind != "token" and u.card_id in lost and u.card_id not in shown_lost
            if warn:
                shown_lost.add(u.card_id)
            card = cards.get(u.card_id)
            art = self.cog._read_card_image(self.member.guild, u.card_id) if card else None
            slots.append((card, art, warn))
            note = " ⚠️ **last copy**" if warn else " · token" if u.kind == "token" else ""
            lines.append(f"• {name(u)}{note}")

        embed = discord.Embed(
            title=f"{'Confirm: ' if self.confirming else 'Trade up · '}{need} {self.rarity} → 1 {target}",
            color=embeds.EMBED_COLOR,
        )
        embed.description = "\n".join(lines) or "Pick cards below, or press **Auto-fill**."
        targets = [c for c in data["rollable"] if c.rarity == target]
        series = [series_of(u) for u in chosen]
        shares, rest = tradeup.series_odds(series, targets)
        if chosen:
            odds = [f"{share:.0%} {s}" for s, share in shares[:4]]
            if rest > 0.001 or len(shares) > 4:
                odds.append(f"{rest + sum(x for _s, x in shares[4:]):.0%} any series")
            embed.add_field(name="Odds", value=_clip("\n".join(odds), 1000), inline=True)
        limit = "no daily limit" if left is None else f"{left} left today"
        embed.add_field(
            name="Contract",
            value=(f"Slots **{len(self.picks)}/{need}**\nFee **{self.fee:,}**\n{limit}\n"
                   f"Holo chance {TRADE_UP_HOLO_CHANCE:.0%}"),
            inline=True,
        )
        if full:
            low, high = tradeup.score_change(state.collection, copies, data["rarity_of"], targets, series, target)
            value = f"{low:+}" if low == high else f"{low:+} to {high:+}"
            embed.add_field(name="Leaderboard score", value=value, inline=False)
        if self.confirming:
            embed.add_field(name="⚠️ This can't be undone",
                            value="The cards above are gone once you confirm.", inline=False)

        self._rebuild(data, mine, need, left, name, series_of)
        board = await asyncio.to_thread(tradeup_art.render_board, slots, need, target)
        embed.set_image(url="attachment://tradeup.png")
        return embed, discord.File(board, filename="tradeup.png")

    def _rebuild(self, data, mine, need, left, name, series_of):
        self.clear_items()
        if self.confirming:
            self._button("Confirm trade-up", self._confirm, 0, discord.ButtonStyle.danger)
            self._button("Cancel", self._cancel, 0)
            return
        for rarity, count in TRADE_UP_COUNTS.items():
            self._button(f"{count} {embeds.plural(rarity).lower()} → {engine.upgrade_tier(rarity)}",
                         self._tier(rarity), 0,
                         discord.ButtonStyle.primary if rarity == self.rarity else discord.ButtonStyle.secondary)
        units = sorted(mine.values(), key=lambda u: (KIND_ORDER[u.kind], name(u).casefold(), u.key))
        by_series = Counter(series_of(u) for u in units if series_of(u))
        if self.series not in by_series:
            self.series = ALL_SERIES
        if self.series != ALL_SERIES:
            units = [u for u in units if series_of(u) == self.series]
        pages = max(1, (len(units) + PAGE - 1) // PAGE)
        self.page = min(self.page, pages - 1)
        shown = units[self.page * PAGE: (self.page + 1) * PAGE]
        if shown:
            options = [discord.SelectOption(
                label=_clip(name(u), 100), value=u.key, default=u.key in self.picks,
                emoji=embeds.RARITY_EMOJI[u.rarity],
                description=_clip(KIND_TEXT[u.kind] + (" · kept for upgrade" if u.kept else "")
                                  + (f" · {series_of(u)}" if series_of(u) else ""), 100),
            ) for u in shown]
            self.fodder = discord.ui.Select(
                placeholder=_clip(f"Pick cards · page {self.page + 1}/{pages}", 150), options=options,
                min_values=0, max_values=min(need, len(options)), row=1,
            )
            self.fodder.callback = self._guarded(self._picked([u.key for u in shown]))
            self.add_item(self.fodder)
        if by_series:
            options = [discord.SelectOption(label="All series", value=ALL_SERIES, default=self.series == ALL_SERIES)]
            top = [s for s, _n in by_series.most_common(24)]
            if self.series != ALL_SERIES and self.series not in top:
                top[-1] = self.series
            options += [discord.SelectOption(label=_clip(f"{s} ({by_series[s]})", 100), value=s[:100],
                                             default=s == self.series) for s in top]
            self.series_select = discord.ui.Select(placeholder="Filter by series", options=options, row=2)
            self.series_select.callback = self._guarded(self._filtered(list(by_series)))
            self.add_item(self.series_select)
        self._button("◀", self._turn(-1), 3, disabled=self.page == 0)
        self._button("▶", self._turn(1), 3, disabled=self.page >= pages - 1)
        self._button("Auto-fill", self._auto, 3, discord.ButtonStyle.success)
        self._button("Clear", self._clear, 3, disabled=not self.picks)
        self._button("Trade up", self._ask, 4, discord.ButtonStyle.danger,
                     disabled=len(self.picks) != need or left == 0)
        self._button("◀ Back to selling", self._back, 4)

    # -- presses ----------------------------------------------------------

    def _guarded(self, action):
        async def callback(interaction: discord.Interaction):
            if self._busy:
                await interaction.response.send_message("One moment.", ephemeral=True)
                return
            self._busy = True
            try:
                await action(interaction)
            finally:
                self._busy = False

        return callback

    async def _redraw(self, interaction):
        if not interaction.response.is_done():
            await interaction.response.defer()
        embed, file = await self.build()
        await interaction.edit_original_response(embed=embed, view=self, attachments=[file])

    def _tier(self, rarity):
        async def action(interaction):
            self.rarity, self.picks, self.page, self.series = rarity, [], 0, ALL_SERIES
            await self._redraw(interaction)
        return action

    def _picked(self, shown):
        async def action(interaction):
            picks = [k for k in self.picks if k not in shown] + list(self.fodder.values)
            need = TRADE_UP_COUNTS[self.rarity]
            if len(picks) > need:
                await interaction.response.send_message(
                    f"That's more than {need}. Unpick some first, or press Clear.", ephemeral=True)
                return
            self.picks = picks
            await self._redraw(interaction)
        return action

    def _filtered(self, names):
        async def action(interaction):
            value = self.series_select.values[0]
            self.series = next((s for s in names if s[:100] == value), ALL_SERIES)
            self.page = 0
            await self._redraw(interaction)
        return action

    def _turn(self, by):
        async def action(interaction):
            self.page = max(0, self.page + by)
            await self._redraw(interaction)
        return action

    async def _auto(self, interaction):
        data = await self.cog.trade_up_data(self.member.guild, self.member)
        need = TRADE_UP_COUNTS[self.rarity]
        self.picks = tradeup.auto_fill(data["units"], self.picks, self.rarity, need)
        await self._redraw(interaction)
        if len(self.picks) < need:
            await interaction.followup.send(
                "Not enough spares to fill it. Auto-fill never takes a last copy, so pick those yourself.",
                ephemeral=True)

    async def _clear(self, interaction):
        self.picks = []
        await self._redraw(interaction)

    async def _ask(self, interaction):
        self.confirming = True
        await self._redraw(interaction)

    async def _cancel(self, interaction):
        self.confirming = False
        await self._redraw(interaction)

    async def _confirm(self, interaction):
        await interaction.response.defer()
        result = await self.cog.trade_up(interaction.guild, self.member, self.rarity, self.picks,
                                         expected_fee=self.fee)
        self.confirming = False
        if not isinstance(result, str):
            self.picks = []
        await self._redraw(interaction)
        if isinstance(result, str):
            await interaction.followup.send(result, ephemeral=True)
            return
        await self.cog.announce_trade_up(interaction.channel, self.member, result)

    async def _back(self, interaction):
        from .views import SellView

        await interaction.response.defer()
        view = SellView(self.cog, self.member)
        view.message = self.message
        embed = await view._build()
        self.stop()
        await interaction.edit_original_response(embed=embed, view=view if embed else None, attachments=[])
