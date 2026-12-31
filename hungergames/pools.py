"""Group parachutes: several members chip in for one expensive item. Pure rules, no discord/redbot imports.

One open pool per tribute: ed["pools"][tribute] = {"item", "chips": {uid: coins}, "message_id", "id"}.
The target is today's price, so a pool never locks in Tuesday's.
"""
from __future__ import annotations

from . import engine
from .constants import CHIP_BACKERS, CHIP_MIN, GROUP, ITEMS, PARACHUTES_PER_DAY, POOL_MIN_PRICE


def poolable(item: str | None) -> bool:
    return item in ITEMS and ITEMS[item][2] >= POOL_MIN_PRICE


def raised(pool: dict) -> int:
    return sum(pool["chips"].values())


def share_cap(price: int) -> int:
    return -(-price // CHIP_BACKERS)


def room(pool: dict | None, uid: str, price: int) -> int:
    """The most `uid` can still add."""
    chips = pool["chips"] if pool else {}
    return max(0, min(price - sum(chips.values()), share_cap(price) - chips.get(uid, 0)))


def chip_error(ed: dict, uid: str, tribute: str, item: str, today: str) -> str | None:
    t = ed["roster"].get(tribute)
    if t is None or not t["alive"]:
        return "That tribute is no longer in the arena."
    if uid == tribute:
        return "You can't sponsor yourself."
    if not poolable(item):
        return "Group parachutes are for the bigger items."
    pool = ed["pools"].get(tribute)
    if pool and pool["item"] != item:
        return f"{t['name']} already has a group parachute going for {ITEMS[pool['item']][0]}."
    if ITEMS[item][3] == "gear" and item in t["inventory"]["gear"]:
        return f"{t['name']} already has that."
    if sum(1 for r in ed["ledger"] if r["tribute"] == tribute and r["day"] == today) >= PARACHUTES_PER_DAY:
        return f"{t['name']} already got {PARACHUTES_PER_DAY} parachutes today. Try tomorrow."
    if ed.get("predictions", {}).get("bets", {}).get(uid, {}).get("tribute") == tribute:
        return "You wagered on that tribute, so you can't sponsor them."
    return None


def amount_error(pool: dict | None, uid: str, amount: int, price: int) -> str | None:
    most = room(pool, uid, price)
    if not most:
        return f"You've put in the most one person can (a third of the price, {share_cap(price):,})."
    if amount > most:
        return f"The most you can add right now is {most:,}."
    if amount < min(CHIP_MIN, most):
        return f"The least you can add is {min(CHIP_MIN, most):,}."
    return None


def add_chip(ed: dict, uid: str, tribute: str, item: str, amount: int) -> dict:
    pool = ed["pools"].get(tribute)
    if pool is None:
        ed["pool_seq"] = ed.get("pool_seq", 0) + 1
        pool = ed["pools"][tribute] = {"id": ed["pool_seq"], "item": item, "chips": {}, "message_id": None}
    pool["chips"][uid] = pool["chips"].get(uid, 0) + amount
    return pool


def deliver(ed: dict, tribute: str, today: str, ts: float) -> dict:
    """The pool is full: the item lands and one ledger row records everyone who paid."""
    pool = ed["pools"].pop(tribute)
    engine.apply_purchase(ed, GROUP, tribute, pool["item"], raised(pool), today, ts)
    ed["ledger"][-1]["chips"] = dict(pool["chips"])
    return pool


def stranded(ed: dict, everything: bool = False) -> list:
    """Tributes whose pool can never be filled: they fell, or they already got that gear. All of them once
    the shop is shut for good."""
    out = []
    for uid, pool in ed.get("pools", {}).items():
        t = ed["roster"].get(uid)
        if everything or t is None or not t["alive"] or (
                ITEMS[pool["item"]][3] == "gear" and pool["item"] in t["inventory"]["gear"]):
            out.append(uid)
    return out
