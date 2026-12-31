"""Discord, Config and bank side of the crowd vote and group parachutes. The rules live in crowd.py and pools.py."""
import logging

import discord
from redbot.core import bank

from . import crowd, embeds, engine, pools
from . import views as ui
from .constants import CHIP_MIN, FALLEN_VOTE, ITEMS, TWISTS

log = logging.getLogger("red.evac-cogs.hungergames.group")
NONE = discord.AllowedMentions.none()


class CrowdPlay:
    # ------------------------------------------------------------------------------------- the crowd vote

    async def on_vote(self, interaction):
        ed = await self.config.guild(interaction.guild).current()
        if not crowd.is_open(ed):
            return await ui.say(interaction, "There's no vote open right now. The next one opens after a broadcast.")
        if await self._is_lurker(interaction.user):
            return await ui.say(interaction, "Say hi in chat first, then come back to vote!")
        uid = str(interaction.user.id)
        points = crowd.tally(ed)
        mine = ed["vote"]["votes"].get(uid)
        options = [discord.SelectOption(label=TWISTS[k][0], value=k, emoji=TWISTS[k][1], default=k == mine,
                                        description=f"{points[k]} vote{'s' if points[k] != 1 else ''} so far")
                   for k in ed["vote"]["options"]]
        number = ed["vote"]["for"]

        async def picked(inter, twist):
            async with self._lock(inter.guild.id):
                conf = self.config.guild(inter.guild)
                now_ed = await conf.current()
                fresh = (now_ed.get("vote") or {}).get("for") == number and now_ed.get("edition") == ed["edition"]
                if not fresh or not crowd.cast(now_ed, uid, twist):
                    return await ui.say(inter, "That vote just closed.")
                self._decision(now_ed, uid)
                await conf.current.set(now_ed)
            await inter.response.edit_message(
                content=f"🗳️ You voted for {TWISTS[twist][1]} **{TWISTS[twist][0]}**. You can change it until the broadcast starts.",
                view=None)

        text = "🗳️ What should the Gamemakers throw at them next?"
        if crowd.weight(ed, uid) > 1:
            text += f" You've fallen, so your vote counts x{FALLEN_VOTE}."
        view = ui.PickView(interaction.user.id, options, picked, "Pick the next twist")
        self._shops.add(view)
        await ui.say(interaction, text, view=view)

    # ------------------------------------------------------------------------------------- group parachutes

    def _pool_price(self, s, ed, item, now):
        return engine.unit_price(s["prices"].get(item, ITEMS[item][2]), now, test=ed.get("test"))

    async def on_chip(self, interaction):
        """The button on a group parachute's own post."""
        ed = await self.config.guild(interaction.guild).current()
        for tribute, pool in (ed or {}).get("pools", {}).items():
            if pool.get("message_id") == interaction.message.id:
                return await self.open_chip(interaction, tribute, pool["item"])
        await ui.say(interaction, "This group parachute has closed.")

    async def open_chip(self, interaction, tribute: str, item: str | None):
        s = await self.config.guild(interaction.guild).all()
        ed = s["current"]
        if engine.rules(ed) < 2:
            return await ui.say(interaction, "Group parachutes start with the next edition.")
        if not engine.shop_open(ed):
            return await ui.say(interaction, "Sponsorship is paused right now. Try again after the broadcast.")
        if await self._is_lurker(interaction.user):
            return await ui.say(interaction, "Say hi in chat first, then come back to sponsor!")
        uid, now = str(interaction.user.id), self._now()
        pool = ed["pools"].get(tribute)
        item = pool["item"] if pool else item
        if error := pools.chip_error(ed, uid, tribute, item, engine.day_key(now)):
            return await ui.say(interaction, error)
        price = self._pool_price(s, ed, item, now)
        most = pools.room(pool, uid, price)
        if not most:
            return await ui.say(interaction, pools.amount_error(pool, uid, 1, price))
        edition = ed["edition"]

        async def entered(inter, raw):
            raw = raw.strip().replace(",", "")
            if not (raw.isascii() and raw.isdecimal()):
                return await ui.say(inter, "Enter a whole number of coins. Nothing was charged.")
            await self.chip(inter, edition, tribute, item, int(raw))

        await interaction.response.send_modal(ui.AnswerModal(
            f"Chip in: {ITEMS[item][0]}", f"Coins ({min(CHIP_MIN, most):,} to {most:,})", entered, max_length=12,
            placeholder=f"{pools.raised(pool) if pool else 0:,} of {price:,} so far. Refunded if it never fills."))

    async def chip(self, interaction, edition, tribute: str, item: str, amount: int):
        guild, member = interaction.guild, interaction.user
        uid = str(member.id)
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        async with self._lock(guild.id):
            conf = self.config.guild(guild)
            s = await conf.all()
            ed = s["current"]
            if (self._unloaded or ed.get("edition") != edition or engine.rules(ed) < 2 or not engine.shop_open(ed)
                    or ed.get("prediction_cancel_requested")):
                return await ui.say(interaction, "Sponsorship just closed. Nothing was charged.")
            await self._recover_purchase(guild, ed)
            await self._recover_wager(guild, ed)
            await self._recover_chip(guild, ed)
            if (uid in ed.get("predictions", {}).get("debits_under_review", []) or
                    [uid, tribute] in ed.get("held_pairs", [])):
                return await ui.say(interaction, "Your previous payment needs staff review. No new charge.")
            now = self._now()
            pool = ed["pools"].get(tribute)
            price = self._pool_price(s, ed, item, now)
            error = (pools.chip_error(ed, uid, tribute, item, engine.day_key(now))
                     or pools.amount_error(pool, uid, amount, price))
            if error:
                return await ui.say(interaction, error + " Nothing was charged.")
            if not ed.get("test"):
                ed["chip"] = dict(uid=uid, tribute=tribute, item=item, amount=amount, ts=now)
                await conf.current.set(ed)   # saved before the debit: a crash in between goes to staff review
                try:
                    await bank.withdraw_credits(member, amount)
                except ValueError:
                    del ed["chip"]
                    await conf.current.set(ed)
                    return await ui.say(interaction, f"You don't have {amount:,} coins. Nothing was charged.")
                except Exception:
                    log.exception("Hunger Games group parachute debit uncertain")
                    await self._recover_chip(guild, ed)
                    return await ui.say(interaction, "Payment could not be verified. Please contact staff.")
                del ed["chip"]
            opened = pool is None
            pool = pools.add_chip(ed, uid, tribute, item, amount)
            full = pools.raised(pool) >= price
            if full:
                pools.deliver(ed, tribute, engine.day_key(now), now)
                if not ed.get("test"):
                    totals = {}
                    for backer, coins in pool["chips"].items():
                        m = await self.config.member_from_ids(guild.id, int(backer)).all()
                        totals[backer] = [m["items_sent"] + 1, m["coins_spent"] + coins]
                    ed["chip_totals"] = totals
            self._decision(ed, uid)
            await conf.current.set(ed)
            await self._recover_chip(guild, ed)
            channel, name = self._channel(guild, s, ed), ed["roster"][tribute]["name"]
            label = f"{ITEMS[item][1]} **{ITEMS[item][0]}**"
            if opened and not full:
                msg = await self._send(channel, embeds.pool_text(ed, tribute, price), view=ui.ChipView(self))
                if msg is not None:
                    pool["message_id"] = msg.id
                    await conf.current.set(ed)
            elif full:
                await self._edit(channel, pool["message_id"], content=f"🪂 The group parachute for **{name}** is on its way!",
                                 view=None, allowed_mentions=NONE)
                backers = ", ".join(f"<@{u}>" for u in pool["chips"])
                await self._send(channel, f"🪂 A **group parachute**! {backers} send {label} to **{name}**.")
            else:
                await self._edit(channel, pool["message_id"], content=embeds.pool_text(ed, tribute, price),
                                 allowed_mentions=NONE)
        await ui.say(interaction, f"🪂 You chipped in {amount:,} for {name}'s {ITEMS[item][0]}. "
                     + ("That filled it, and it's been sent!" if full else
                        f"{pools.raised(pool):,} of {price:,} so far. You get it back if it never fills."))

    async def _recover_chip(self, guild, ed):
        """Under the guild lock. An unconfirmed debit goes to staff review and is never replayed; sponsor totals
        are absolute numbers, so writing them twice is harmless."""
        changed = False
        if tx := ed.pop("chip", None):
            await self._review(guild, ed, "group parachute debit", tx["uid"], tx["amount"], tribute=tx["tribute"],
                               item=tx["item"], ts=tx["ts"])
            ed.setdefault("held_pairs", []).append([tx["uid"], tx["tribute"]])
            changed = True
        if totals := ed.get("chip_totals"):
            for uid, (sent, spent) in totals.items():
                conf = self.config.member_from_ids(guild.id, int(uid))
                await conf.items_sent.set(sent)
                await conf.coins_spent.set(spent)
            del ed["chip_totals"]
            changed = True
        if changed:
            await self.config.guild(guild).current.set(ed)

    async def _return_pools(self, guild, s, ed, *, everything=False, quiet=False) -> int:
        """Under the guild lock: queue refunds for pools that can't fill any more. The refund rows are saved
        before the pool is removed and carry a fixed key, so a crash in between can't pay anyone twice."""
        back = pools.stranded(ed, everything)
        if not back:
            return 0
        conf = self.config.guild(guild)
        total, notes = 0, []
        if not ed.get("test"):
            async with conf.chip_refunds() as rows:
                known = {r["key"] for r in rows}
                for tribute in back:
                    pool = ed["pools"][tribute]
                    for uid, amount in pool["chips"].items():
                        key = f"{ed['edition']}:{pool['id']}:{uid}"
                        if key not in known:
                            rows.append(dict(key=key, edition=ed["edition"], uid=uid, amount=amount, status="pending"))
        channel = self._channel(guild, s, ed)
        for tribute in back:
            pool = ed["pools"].pop(tribute)
            total += pools.raised(pool)
            notes.append((pool, ed["roster"].get(tribute, {}).get("name", "a tribute")))
        await conf.current.set(ed)
        for pool, name in notes:
            await self._edit(channel, pool.get("message_id"), view=None, allowed_mentions=NONE,
                             content=f"↩️ The group parachute for **{name}** didn't fill in time.")
            if not quiet:
                n = len(pool["chips"])
                await self._send(channel, f"↩️ The group parachute for **{name}** has closed. {pools.raised(pool):,} coins "
                                 f"go back to {n} backer{'s' if n != 1 else ''}.")
        return total

    async def _pay_chip_refunds(self, guild, active_edition):
        """Under the guild lock, every tick while something is owed. An interrupted payment goes to staff review."""
        conf = self.config.guild(guild)
        rows = await conf.chip_refunds()
        for row in rows:
            if row["status"] == "pending":
                member = guild.get_member(int(row["uid"]))
                if member is None:
                    continue   # they left: it stays owed in case they come back
                try:
                    if await bank.get_max_balance(guild) - await bank.get_balance(member) < row["amount"]:
                        continue
                except Exception:
                    log.exception("Hunger Games could not check refund capacity for guild %s", guild.id)
                    continue
                row["status"] = "paying"
                await conf.chip_refunds.set(rows)
                try:
                    await bank.deposit_credits(member, row["amount"])
                except Exception:
                    log.exception("Hunger Games group parachute refund uncertain")
                else:
                    row["status"] = "paid"
                    await conf.chip_refunds.set(rows)
            if row["status"] == "paying":
                await self._review(guild, {"edition": row["edition"]}, "group parachute refund", row["uid"], row["amount"])
                row["status"] = "review"
                await conf.chip_refunds.set(rows)
        # settled rows are kept while their edition runs: they are what stops a double refund
        keep = [r for r in rows if r["status"] == "pending" or r["edition"] == active_edition]
        if keep != rows:
            await conf.chip_refunds.set(keep)
