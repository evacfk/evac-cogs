"""Pure decay rules: no discord or redbot imports."""
from __future__ import annotations

import math

DAY = 86_400


def decay_amount(balance: int, percent: float, floor: int) -> int:
    """Coins to remove. Never takes a balance below the floor, never touches one at or under it."""
    if balance <= floor or percent <= 0:
        return 0
    return min(math.ceil(balance * percent), balance - floor)


def days_inactive(seen: float, now: float) -> int:
    return max(int((now - seen) // DAY), 0)


def plan(balances: dict, users: dict, now: float, min_days: int, percent: float, floor: int) -> list:
    """[(user_id, balance, amount, days)] for tracked accounts inactive at least `min_days`, biggest loss first.

    An account with no record is left alone: we do not know when its owner was last here.
    """
    out = []
    for uid, balance in balances.items():
        record = users.get(str(uid))
        if record is None:
            continue
        days = days_inactive(record["seen"], now)
        if days < min_days:
            continue
        amount = decay_amount(balance, percent, floor)
        if amount:
            out.append((int(uid), balance, amount, days))
    return sorted(out, key=lambda row: row[2], reverse=True)


def needs_warning(record: dict, balance: int, now: float, inactive_days: int, warn_days: int, floor: int) -> bool:
    if record.get("warned") or balance <= floor:
        return False
    return days_inactive(record["seen"], now) >= max(inactive_days - warn_days, 0)


def backfill(account_ids, users: dict, found: dict, now: float, lookback_days: int, *, incomplete=False) -> dict:
    """New user records: the latest of what is already tracked and what history showed.

    Without full coverage, start a new observation window for unknown accounts.
    """
    ids = {str(u) for u in account_ids} | set(users) | {str(u) for u in found}
    out = {}
    for uid in ids:
        known = []
        if uid in users:
            known.append(users[uid]["seen"])
        if int(uid) in found:
            known.append(found[int(uid)])
        seen = max(known) if known else (now if incomplete else now - lookback_days * DAY)
        old = users.get(uid)
        warned = bool(old and old.get("warned"))
        out[uid] = {"seen": seen, "warned": warned}
    return out
