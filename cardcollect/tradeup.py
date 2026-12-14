"""Trade-up rules: what can be put into a contract, what auto-fill picks, and
what comes out. Pure functions, no Discord and no Config."""

from collections import Counter
from dataclasses import dataclass
from typing import Optional

from . import engine
from .constants import MAX_COPIES_KEPT, SCORE_POINTS


@dataclass(frozen=True)
class Unit:
    """One thing that can fill one slot of a contract."""

    key: str
    card_id: int
    rarity: str
    kind: str  # "token", "spare" or "last" (the member's only remaining copy)
    token_id: str = ""
    kept: bool = False  # duplicate of a card whose upgrade is under way


def build_units(collection, sell_tokens, finishes, showcase_ids, kept_tokens, rarity_of) -> list:
    """Every unit a member could put in. A finished (Holo/Prismatic) or
    showcased card never gives up its last copy; its spare still can."""
    units = [Unit(f"t:{t.token_id}", t.card_id, t.rarity, "token", t.token_id, t.token_id in kept_tokens)
             for t in sell_tokens]
    for cid, count in Counter(collection).items():
        rarity = rarity_of.get(cid)
        if rarity is None:
            continue
        level = finishes.get(cid, 0)
        for i in range(count - 1):
            units.append(Unit(f"s:{cid}:{i}", cid, rarity, "spare", kept=level == 1))
        if not level and cid not in showcase_ids:
            units.append(Unit(f"l:{cid}", cid, rarity, "last"))
    return units


def removal(units, keys) -> tuple:
    """(token ids spent, {card_id: copies removed}) for the chosen keys."""
    chosen = [u for u in units if u.key in keys]
    return ([u.token_id for u in chosen if u.kind == "token"],
            Counter(u.card_id for u in chosen if u.kind != "token"))


def lost_cards(collection, copies) -> set:
    """Cards the member will no longer own at all."""
    return {cid for cid, n in copies.items() if n >= collection.count(cid)}


def auto_fill(units, picks, rarity: str, need: int) -> list:
    """`picks` topped up to `need`: tokens first, then spare copies, taking the
    most-duplicated cards first. Never a last copy or a kept duplicate."""
    picks = list(picks)[:need]
    pile = Counter(u.card_id for u in units if u.kind != "last")
    free = [u for u in units
            if u.rarity == rarity and u.kind != "last" and not u.kept and u.key not in picks]
    free.sort(key=lambda u: (u.kind != "token", -pile[u.card_id], u.card_id, u.key))
    return picks + [u.key for u in free[: need - len(picks)]]


def series_odds(input_series, targets) -> tuple:
    """([(series, share)], share left to the whole pool). Each input is an equal
    ticket for its series, when that series has a card to give."""
    have = {c.series for c in targets if c.series}
    counts = Counter(s for s in input_series if s in have)
    total = len(input_series) or 1
    shares = [(s, n / total) for s, n in counts.most_common()]
    return shares, 1 - sum(n for n in counts.values()) / total


def _group(targets, series) -> list:
    return [c for c in targets if series and c.series == series] or list(targets)


def pick_result(targets, input_series, collection, rng):
    """The card a contract gives: draw one input's series (or the whole pool),
    then prefer a card the member doesn't own."""
    if not targets:
        return None
    group = _group(targets, rng.choice(list(input_series)) if input_series else "")
    for rank in (0, 1, 2):
        best = [c for c in group if engine.owner_tier(collection, c.card_id, MAX_COPIES_KEPT) == rank]
        if best:
            return rng.choice(best)
    return None


def score_change(collection, copies, rarity_of, targets, input_series, target: str) -> tuple:
    """(worst, best) change to the leaderboard score, before any Holo luck."""
    lost = lost_cards(collection, copies)
    loss = sum(SCORE_POINTS.get(rarity_of.get(cid), 0) for cid in lost)
    owned = set(collection) - lost
    gains = [SCORE_POINTS[target] if any(c.card_id not in owned for c in _group(targets, s)) else 0
             for s in (input_series or [""])]
    return min(gains, default=0) - loss, max(gains, default=0) - loss
