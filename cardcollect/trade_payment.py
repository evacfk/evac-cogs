"""Persist each trade boundary under the guild claim lock. Never replay bank calls."""
import logging
import time
from uuid import uuid4

from redbot.core import bank

from .payment_review import case_id

log = logging.getLogger(__name__)
REVIEW = "This trade needs staff review. Do not repeat it."


class TradePayment:
    def __init__(self, conf, sides):
        self.conf = conf
        self.key = uuid4().hex
        self.row = dict(ts=int(time.time()), offers={str(m.id): offer for m, offer, _ in sides},
                        confirmed=[], step="prepare", uid=sides[0][0].id, amount=0)

    async def blocked(self):
        closed = await self.conf.payment_done()
        for key, row in (await self.conf.payment_cases()).items():
            if self.row["offers"].keys() & row["offers"].keys() and case_id(key, row) not in closed:
                return True
        return False

    async def step(self, kind, member, amount, operation):
        self.row.update(step=kind, uid=member.id, amount=amount)
        async with self.conf.payment_cases() as rows:
            rows[self.key] = self.row
        await operation()
        self.row["confirmed"].append([kind, member.id, amount])
        self.row["step"] = "between steps"
        async with self.conf.payment_cases() as rows:
            rows[self.key] = self.row

    async def close(self):
        async with self.conf.payment_cases() as rows:
            rows.pop(self.key, None)


async def settle(cog, guild, sides, states, originals, bonuses):
    payment = TradePayment(cog.config.guild(guild), sides)
    if await payment.blocked():
        return REVIEW
    payment.row["bonuses"] = [[m.id, label, n] for m, label, n in bonuses]
    # Preserve the change in collections, including finishes and converted tokens.
    for member, _, _ in sides:
        before = originals[member.id].to_dict()
        after = states[member.id].to_dict()
        payment.row.setdefault("changes", {})[str(member.id)] = {
            k: [before.get(k), v] for k, v in after.items() if before.get(k) != v}
    debits = []
    try:
        for giver, offer, _ in sides:
            n = offer["coins"]
            if n:
                await payment.step("debit", giver, n, lambda: bank.withdraw_credits(giver, n))
                debits.append((giver, n))
        try:
            for member, _, _ in sides:
                await payment.step("save collection", member, 0,
                                   lambda: cog._save_member_state(member, states[member.id], publish=False))
        except Exception:
            log.exception("Trade %s: restoring snapshots", payment.key)
            for member, _, _ in sides:
                await payment.step("restore collection", member, 0,
                                   lambda: cog._save_member_state(member, originals[member.id], publish=False))
            for giver, n in debits:
                await payment.step("refund", giver, n, lambda: bank.deposit_credits(giver, n))
            await payment.close()
            return "Trade cancelled. Both collections were restored and any coins refunded."
        for _, offer, receiver in sides:
            n = offer["coins"]
            if n:
                await payment.step("credit", receiver, n, lambda: bank.deposit_credits(receiver, n))
        for receiver, _, n in bonuses:
            await payment.step("set bonus", receiver, n, lambda: bank.deposit_credits(receiver, n))
        await payment.close()
    except Exception:
        log.exception("Trade %s stopped. Verify the recorded step before any adjustment.", payment.key)
        return REVIEW
    return None
