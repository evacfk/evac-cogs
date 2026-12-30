"""One-card gaps. Ownership is by exact pool ID, including seasonal variants."""
from . import engine
from .constants import SETS_PAGE_SIZE


def page_gaps(sets, rows, state, page):
    owned = set(state.collection)
    start = page * SETS_PAGE_SIZE
    return [card for series, have, total in rows[start:start + SETS_PAGE_SIZE]
            if total - have == 1 for card in sets[series] if card.card_id not in owned]


def gap(cards, state, wanted):
    """Recompute eligibility from the current pool, including any new or retired cards."""
    owned = set(state.collection)
    for group in engine.build_sets(cards).values():
        missing = [card for card in group if card.card_id not in owned]
        if len(missing) == 1 and missing[0].card_id == wanted:
            return missing[0], len(group)
    return None


def availability(card):
    if card.retired:
        return "Trade only · no longer drops"
    if card.limited_until:
        return f"Seasonal · drops until {card.limited_until} at midnight Pacific"
    return "In the active drop pool"
