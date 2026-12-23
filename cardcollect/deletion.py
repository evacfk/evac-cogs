"""Preview and commit a staff-approved batch of permanent card deletions."""

import logging
from collections import Counter
from dataclasses import dataclass

import discord

from . import curation, engine, storage
from .constants import ACTIVITY_TIMEZONE
from .models import Card
from .settings_panel import PanelError

log = logging.getLogger("red.evac-cogs.cardcollect")
PENDING = "deletion_pending"
BATCH_LIMIT = 25


@dataclass(frozen=True)
class MemberImpact:
    card_id: int
    copies: int
    wishlisted: bool
    showcased: bool
    finish: int


@dataclass(frozen=True)
class Preview:
    cards: tuple[Card, ...]
    members: dict[int, tuple[MemberImpact, ...]]

    @property
    def impacts(self):
        return (impact for entries in self.members.values() for impact in entries)


@dataclass(frozen=True)
class DuplicateGroup:
    keep: tuple[Card, ...]
    remove: tuple[Card, ...]


@dataclass(frozen=True)
class DuplicatePlan:
    groups: tuple[DuplicateGroup, ...]

    @property
    def cards(self):
        return tuple(card for group in self.groups for card in group.remove)

    def report(self):
        lines = ["Action\tCard ID\tCharacter\tSeries\tRarity"]
        for group in self.groups:
            for action, cards in (("KEEP", group.keep), ("DELETE", group.remove)):
                for card in cards:
                    name = " ".join(card.name.split())
                    series = " ".join(card.display_series.split())
                    lines.append(f"{action}\t#{card.card_id}\t{name}\t{series}\t{card.rarity}")
            lines.append("")
        return "\n".join(lines)


async def can_delete(cog, member):
    if await cog._is_pool_admin(member):
        return True
    is_mod = getattr(cog.bot, "is_mod", None)
    return bool(is_mod is not None and await is_mod(member))


def _member_references(data):
    copies = Counter(data.get("collection", ()))
    wishes = set(data.get("wishlist", ()))
    showcase = set(data.get("showcase_card_ids") or ())
    if data.get("favorite_card_id") is not None:
        showcase.add(data["favorite_card_id"])
    finishes = {int(cid): level for cid, level in (data.get("finishes") or {}).items() if level}
    return copies, wishes, showcase, finishes


async def pool_usage(cog, guild):
    """Snapshot of owned copies and cards with a wishlist, showcase, or finish."""
    owned = Counter()
    flagged = set()
    for data in (await cog.config.all_members(guild)).values():
        copies, wishes, showcase, finishes = _member_references(data)
        owned.update(copies)
        flagged.update(wishes, showcase, finishes)
    return owned, flagged


def _member_impact(data, card_ids):
    copies, wishes, showcase, finishes = _member_references(data)
    affected = card_ids & (copies.keys() | wishes | showcase | finishes.keys())
    return tuple(
        MemberImpact(cid, copies[cid], cid in wishes, cid in showcase, finishes.get(cid, 0))
        for cid in sorted(affected)
    )


async def _preview(cog, guild, pool, card_ids):
    if not card_ids or len(card_ids) > BATCH_LIMIT:
        raise PanelError(f"Select between 1 and {BATCH_LIMIT} cards.")
    if any(not pool.get(str(cid)) or pool[str(cid)].get(PENDING) for cid in card_ids):
        raise PanelError("Some selected cards are already gone. Review your selection again.")
    today = engine.today_str(ACTIVITY_TIMEZONE)
    cards = tuple(cog._pool_card(cid, pool[str(cid)], today) for cid in sorted(card_ids))
    members = {
        member_id: impact
        for member_id, data in (await cog.config.all_members(guild)).items()
        if (impact := _member_impact(data, card_ids))
    }
    return Preview(cards, members)


async def preview(cog, guild, member, card_ids):
    async with cog._get_claim_lock(guild.id):
        if not await can_delete(cog, member):
            raise PanelError("You no longer have permission to delete cards.")
        pool = await cog.config.guild(guild).pool()
        return await _preview(cog, guild, pool, card_ids)


async def _unowned_duplicate_plan(cog, guild, pool):
    today = engine.today_str(ACTIVITY_TIMEZONE)
    cards = [cog._pool_card(int(cid), entry, today) for cid, entry in pool.items() if not entry.get(PENDING)]
    owned, flagged = await pool_usage(cog, guild)
    groups = []
    for group in curation.duplicate_groups(cards):
        group.sort(key=lambda card: card.card_id)
        keep_ids = {card.card_id for card in group if owned[card.card_id] or card.card_id in flagged}
        if not keep_ids:
            # The old imports are the cleanup target. Prefer the newest card
            # still in circulation when nobody owns or has flagged a version.
            keep_ids.add(min(group, key=lambda card: (card.retired, -card.card_id)).card_id)
        keep = tuple(card for card in group if card.card_id in keep_ids)
        remove = tuple(card for card in group if card.card_id not in keep_ids)
        if remove:
            groups.append(DuplicateGroup(keep, remove))
    return DuplicatePlan(tuple(sorted(groups, key=lambda group: group.remove[0].card_id)))


async def preview_unowned_duplicates(cog, guild, member):
    async with cog._get_claim_lock(guild.id):
        if not await can_delete(cog, member):
            raise PanelError("You don't have permission to delete cards.")
        pool = await cog.config.guild(guild).pool()
        return await _unowned_duplicate_plan(cog, guild, pool)


async def confirm(cog, guild, member, expected):
    card_ids = {card.card_id for card in expected.cards}
    conf = cog.config.guild(guild)
    async with cog._get_claim_lock(guild.id):
        if not await can_delete(cog, member):
            raise PanelError("You no longer have permission to delete cards.")
        # Imports and season launches write the whole guild group. Share their
        # lock and commit only the pool field to avoid overwriting other settings.
        async with conf.all(), conf.pool() as pool:
            if isinstance(expected, DuplicatePlan):
                current = await _unowned_duplicate_plan(cog, guild, pool)
                if current != expected:
                    raise PanelError("The duplicate cleanup plan changed. Run the preview again.")
            else:
                current = await _preview(cog, guild, pool, card_ids)
                if current != expected:
                    raise PanelError("These cards or their member records changed. Review your selection again.")
            cog._pending_deletion_guilds.add(guild.id)
            for cid in card_ids:
                pool[str(cid)] = {PENDING: True}
        # The pool write removes the entire batch from circulation and also
        # records the work that must finish even if the bot restarts.
        done = await _try_cleanup(cog, guild)
    log.info("cardcollect: %s deleted cards %s in guild %s", member.id, sorted(card_ids), guild.id)
    return done


async def _try_cleanup(cog, guild):
    try:
        await _cleanup(cog, guild)
    except Exception:
        log.exception("cardcollect: card deletion cleanup failed in guild %s", guild.id)
        return False
    cog._pending_deletion_guilds.discard(guild.id)
    return True


async def _cleanup(cog, guild):
    conf = cog.config.guild(guild)
    card_ids = {int(cid) for cid, entry in (await conf.pool()).items() if entry.get(PENDING)}
    if not card_ids:
        return
    for member_id, data in (await cog.config.all_members(guild)).items():
        if not _member_impact(data, card_ids):
            continue
        member = cog.config.member_from_ids(guild.id, member_id)
        async with member.all() as records:
            for field in ("collection", "wishlist", "showcase_card_ids"):
                values = records.get(field) or ()
                if card_ids.intersection(values):
                    records[field] = [cid for cid in values if cid not in card_ids]
            if records.get("favorite_card_id") in card_ids:
                records.pop("favorite_card_id")
            records["finishes"] = {
                cid: level for cid, level in (records.get("finishes") or {}).items() if int(cid) not in card_ids
            }
    for cid in card_ids:
        storage.delete_card_image(cog.data_path, guild.id, cid)
        for rendered in storage.render_cache_dir(cog.data_path, guild.id).glob(f"{cid}-*.gif"):
            rendered.unlink(missing_ok=True)
    async with conf.all(), conf.pool() as pool:
        for cid in card_ids:
            pool.pop(str(cid), None)


async def resume(cog, *, discover=False):
    if discover:
        for guild_id, data in (await cog.config.all_guilds()).items():
            if any(entry.get(PENDING) for entry in data["pool"].values()):
                cog._pending_deletion_guilds.add(guild_id)
    for guild_id in sorted(cog._pending_deletion_guilds):
        async with cog._get_claim_lock(guild_id):
            await _try_cleanup(cog, discord.Object(id=guild_id))
