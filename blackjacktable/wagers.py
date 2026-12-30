"""Durable round payments. Vendored in Duel and BlackjackTable for independent Red installs.

Config and the bank cannot commit together. Persist intent before each call.
Only a known refusal is retryable. Never infer a transfer from a balance delta.
"""
import asyncio
import logging
import time
from uuid import uuid4

from redbot.core import bank
from redbot.core.errors import BalanceTooHigh

log = logging.getLogger(__name__)


class Wagers:
    def __init__(self, config, bot):
        self.config = config
        self.live = set()
        # Red bank updates are read/modify/write. Both independently installed
        # cogs share a guild lock on this bot, including during simultaneous reloads.
        self.locks = vars(bot).setdefault("_wonderland_wager_locks", {})
        self.closed = False

    def _lock(self, guild):
        return self.locks.setdefault(guild.id, asyncio.Lock())

    async def shutdown(self, guilds):
        self.closed = True
        # Drain any bank call before a new cog instance scans this Config.
        for guild in guilds:
            try:
                await self.recover(guild, draining=True)
            except Exception:
                log.exception("Wager recovery deferred until reload in %s", guild.id)

    async def open(self, guild, channel_id):
        key = uuid4().hex
        async with self._lock(guild):
            if self.closed:
                raise RuntimeError("Wager session expired")
            conf = self.config.guild(guild)
            rows = await conf.escrow()
            rows[key] = dict(channel=channel_id, stakes=[], bets=[])
            await conf.escrow.set(rows)
            self.live.add(key)
        return key

    async def take(self, guild, key, member, amount, *, side=None):
        async with self._lock(guild):
            conf = self.config.guild(guild)
            rows = await conf.escrow()
            row = rows.get(key)
            if self.closed or not row or "owed" in row or row.get("settling") or "transfer" in row:
                raise ValueError("Round no longer taking bets")
            # Refuse insufficient funds before writing intent. Even ValueError
            # from the actual bank call could follow a successful balance write.
            if not await bank.can_spend(member, amount):
                raise ValueError("Insufficient funds")
            uid = member.id
            row["transfer"] = ["debit", uid, amount]
            await conf.escrow.set(rows)
            try:
                await bank.withdraw_credits(member, amount)
            except BalanceTooHigh:
                del row["transfer"]
                await conf.escrow.set(rows)
                raise ValueError("Wager refused") from None
            del row["transfer"]
            if side is None:
                row["stakes"].append([uid, amount])
            else:
                row["bets"].append([uid, side, amount])
            await conf.escrow.set(rows)

    async def _review(self, conf, key, kind, details):
        reviews = await conf.bank_reviews()
        token = f"{key}-{kind}"
        if token not in reviews:
            reviews[token] = dict(details, ts=int(time.time()))
            await conf.bank_reviews.set(reviews)
            log.error("Manual bank review required for %s: %s", token, details)

    async def finish(self, guild, key, payouts=None):
        """Freeze results before the first credit. Aborted games refund confirmed stakes."""
        async with self._lock(guild):
            self.live.discard(key)
            if self.closed:
                return False
            return await self._pay(guild, key, payouts)

    async def _pay(self, guild, key, payouts=None):
        conf = self.config.guild(guild)
        rows = await conf.escrow()
        row = rows.get(key)
        if row is None:
            return True
        if row.get("settling"):  # legacy Duel did not record individual payout progress
            await self._review(conf, key, "legacy", row)
            del rows[key]
            await conf.escrow.set(rows)
            return False
        if "transfer" in row:
            kind, uid, coins = row.pop("transfer")
            await self._review(conf, key, f"{kind}-{uid}", dict(kind=kind, uid=uid, amount=coins,
                                                              channel=row.get("channel")))
            row["review"] = True
            await conf.escrow.set(rows)
        if "owed" not in row:
            if payouts is None:
                payouts = list(row.get("stakes", []))
                payouts.extend([uid, row["amount"]] for uid in row.get("taken", []))
                payouts.extend([uid, amt] for uid, _, amt in row.get("bets", []))
                row["kind"] = "refund"
            else:
                row["kind"] = "payout"
            # Combine initial stakes and doubles for a single refund per player.
            owed = row["owed"] = {}
            for uid, coins in payouts:
                if coins > 0:
                    owed[str(uid)] = owed.get(str(uid), 0) + coins
            await conf.escrow.set(rows)

        for user, coins in list(row["owed"].items()):
            member = guild.get_member(int(user))
            if member is None:
                continue
            # Remove only this recipient from the retry queue in the SAME write
            # that records the in-flight credit. Everyone else remains payable.
            del row["owed"][user]
            row["transfer"] = [row["kind"], member.id, coins]
            await conf.escrow.set(rows)
            try:
                await bank.deposit_credits(member, coins)
            except BalanceTooHigh:
                row["owed"][user] = coins
            except Exception:
                log.exception("Could not confirm credit for %s in %s", user, key)
                await self._review(conf, key, f"{row['kind']}-{user}",
                                   dict(kind=row["kind"], uid=member.id, amount=coins, channel=row.get("channel")))
                row["review"] = True
            del row["transfer"]
            await conf.escrow.set(rows)
        if not row["owed"]:
            del rows[key]
            await conf.escrow.set(rows)
        return not row["owed"] and not row.get("review")

    async def recover(self, guild, *, draining=False):
        async with self._lock(guild):
            if self.closed and not draining:
                return
            for key in await self.config.guild(guild).escrow():
                if draining or key not in self.live:
                    try:
                        await self._pay(guild, key)
                    except Exception:
                        log.exception("Recovery for %s in %s will resume later", key, guild.id)

    async def status(self, guild):
        async with self._lock(guild):
            conf = self.config.guild(guild)
            rows = await conf.escrow()
            pending = sum(1 for key in rows if key not in self.live)
            reviews = await conf.bank_reviews()
            if not pending and not reviews:
                return ""
            return (f"\nBank recovery: {pending} pending rounds, {len(reviews)} manual review records. "
                    "Check the bot logs before adjusting balances.")
