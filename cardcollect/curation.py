"""Read-only review of the regular card pool."""

from collections import Counter, defaultdict
from dataclasses import replace

from .constants import SET_MIN_CARDS, TIERS
from .engine import build_sets, fold_text, gallery_sort_key


def review_report(cards, owners, wished, showcased, *, limit=12):
    lines = [
        "CardCollect pool review",
        "This is a preview. No cards were changed.",
        "Shortlist: active, non-seasonal cards with zero current wishlists or showcases.",
        "Fewest owners first. AniList favourites break ties where available.",
        "Check art, recent additions and member feedback before retiring anything.",
        "Retirement stops new rolls. Owners keep their copies and can still showcase or trade them.",
        "",
    ]
    if not (owners or wished or showcased):
        return "\n".join([*lines, "No current collector activity to rank yet."])

    active = [card for card in cards if not card.retired]
    eligible = [card for card in active if not card.limited_until
                and not wished[card.card_id] and not showcased[card.card_id]]
    eligible.sort(key=lambda card: (owners[card.card_id], card.favourites, gallery_sort_key(card), card.card_id))
    tier_counts = Counter(card.rarity for card in active)
    remaining = tier_counts.copy()
    sets_before = build_sets(cards)
    set_sizes = {series: len(members) for series, members in sets_before.items()}
    selected = []
    for card in eligible:
        if remaining[card.rarity] <= 1 or set_sizes.get(card.series) == SET_MIN_CARDS:
            continue
        selected.append(card)
        remaining[card.rarity] -= 1
        if card.series in set_sizes:
            set_sizes[card.series] -= 1
        if len(selected) == limit:
            break
    if not selected:
        return "\n".join([*lines, "No candidates after keeping each rarity stocked and protecting existing series sets."])

    lines.extend(["Suggested first batch", "Card ID\tName\tSeries\tRarity\tOwners\tAniList favourites"])
    lines.extend(f"#{c.card_id}\t{c.name}\t{c.display_series}\t{c.rarity}\t{owners[c.card_id]}\t{c.favourites}"
                 for c in selected)
    lines.extend(["", "Active card counts if this batch rotates out"])
    lines.extend(f"{tier.title()}: {tier_counts[tier]} → {remaining[tier]}" for tier in TIERS)
    lines.append("Counts show pool size. Your configured rarity weights and seasonal boosts also affect pulls.")

    retired_ids = {card.card_id for card in selected}
    sets_after = build_sets([replace(c, retired=True) if c.card_id in retired_ids else c for c in cards])
    lines.extend(["", "Series set sizes that would change"])
    changes = [f"{members[0].display_series}: {len(members)} → {len(sets_after.get(series, ()))}"
               for series, members in sorted(sets_before.items())
               if len(members) != len(sets_after.get(series, ()))]
    lines.extend(changes or ["None."])
    return "\n".join(lines)


def _name_series_keys(card):
    name = fold_text(card.name)
    return {(name, series) for title in (card.series, card.series_alt) if name and (series := fold_text(title))}


def duplicate_groups(cards):
    """Group pool entries by AniList ID or a shared normalized name and series."""
    linked = defaultdict(list)
    source_ids = defaultdict(set)
    unlinked = {}
    unlinked_by_key = defaultdict(list)
    for card in cards:
        keys = _name_series_keys(card)
        if card.anilist_id is not None:
            linked[card.anilist_id].append(card)
            for key in keys:
                source_ids[key].add(card.anilist_id)
        elif keys:
            unlinked[card.card_id] = card
            for key in keys:
                unlinked_by_key[key].append(card.card_id)

    groups = []
    while unlinked:
        _, seed = unlinked.popitem()
        pending = [seed]
        group = []
        matches = set()
        while pending:
            card = pending.pop()
            group.append(card)
            for key in _name_series_keys(card):
                matches.update(source_ids.get(key, ()))
                for card_id in unlinked_by_key.pop(key, ()):
                    if card_id in unlinked:
                        pending.append(unlinked.pop(card_id))
        # An alias may match multiple distinct AniList identities. Keep those
        # identities separate and avoid assigning ambiguous unlinked cards.
        if len(matches) == 1:
            linked[matches.pop()].extend(group)
        elif not matches and len(group) > 1:
            groups.append(group)
    return groups + [group for group in linked.values() if len(group) > 1]
