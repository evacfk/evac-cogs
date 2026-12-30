"""Main cog: message listener (chance-per-message drop trigger), the pick-your-card
draw, and all `.card` commands.

Game logic lives in engine.py (pure, unit-tested standalone); this file is the
Discord-facing wiring around it -- Config I/O, the message listener, image
compositing calls into imagegen.py, and command handlers. The button/pop-up UI
itself lives in views.py.

The draw: a drop is one image of numbered cards with one button per card. Anyone
who presses a card's button before the draw closes (90s by default) is entered
for that card; they may change their pick until then, and may be in for only one
card per drop. When the window closes the bot draws a random winner per card --
members who don't own the card win before members who do, and a member who keeps
losing equal draws gets a small pity boost (engine.resolve_drop) -- then edits the
drop message in place with the results. Nothing is typed into chat. (This replaced
a CAPTCHA claim, which replaced an emoji-reaction mechanic.)
"""

import asyncio
import functools
import io
import json
import logging
import random
import re
import secrets
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from weakref import WeakSet
from zoneinfo import ZoneInfo

import aiohttp
import discord
from redbot.core import Config, bank, commands
from redbot.core.data_manager import cog_data_path

from . import curation, deletion, embeds, engine, finish_set, imagegen, import_characters, sources, storage, views, whosthat_art, winter
from . import panel as panel_specs
from .pool_cleanup import PoolCleanupView
from .settings_panel import PanelError, open_panel
from .tradeup_ui import TradeUpActions
from .constants import (
    ACTIVITY_TIMEZONE,
    ART_MAX_UPLOAD_BYTES,
    CARD_DETAIL_MAX_LENGTH,
    COG_VERSION,
    DAILY_STREAK_BONUS_EVERY,
    DUP_TIPS_SHOWN,
    DEFAULT_DAILY_WEIGHTS,
    DEFAULT_DRAW_WINDOW_SECONDS,
    DEFAULT_DROP_CHANCE,
    DEFAULT_DROP_COOLDOWN_SECONDS,
    DEFAULT_DROP_SIZE,
    DEFAULT_DROP_WEIGHTS,
    DEFAULT_EXTRA_PACK_CAP,
    DEFAULT_EXTRA_PACK_PRICE,
    DEFAULT_PACK_PRICE,
    LEGENDARY_PITY_AFTER,
    DEFAULT_SELL_PRICES,
    DEFAULT_TIER_CUTOFFS,
    DEFAULT_UPGRADE_COSTS,
    FEATURED_BOOST,
    FEATURED_HISTORY,
    FINISHES,
    GALLERY_PAGE_SIZE,
    MAX_COPIES_KEPT,
    MAX_DRAW_WINDOW_SECONDS,
    MAX_DROP_SIZE,
    MAX_SHOWCASE_SLOTS,
    TRADE_MAX_CARDS,
    DEFAULT_TRADE_UP_CAPS,
    DEFAULT_TRADE_UP_FEES,
    MIN_DRAW_WINDOW_SECONDS,
    PACK_PITY_AFTER,
    PACK_SIZE,
    REQUEST_MAX_LENGTH,
    UPLOAD_CANCEL_WORDS,
    UPLOAD_CANCELLED,
    REQUEST_MAX_PENDING,
    SERIES_IMPORT_DEFAULT,
    SERIES_IMPORT_MAX,
    SET_MIN_CARDS,
    SHEET_COLUMNS,
    TIERS,
    WISH_PING_MAX,
    WISHLIST_MAX,
    WISHLIST_NAMES_MAX,
)
from .models import ActiveDrop, Card, MemberState, SeriesPreview

log = logging.getLogger("red.evac-cogs.cardcollect")

MSG_OVER = "This drop is over — its draw has already closed."
MSG_ERROR = "Something went wrong with that -- try again."


def _secs(seconds: float) -> int:
    return max(1, int(seconds + 0.999))


def _new_stats() -> dict:
    return {"since": 0, "drops": 0, "cards_offered": 0, "picks": 0, "cards_unpicked": 0, "contested": 0, "daily_pulls": {}}


DEFAULT_GUILD = {
    "channel_id": None,
    "pool": {},
    "winter_draft": {},
    "winter_published": False,
    "next_id": 1,
    "drop_chance": DEFAULT_DROP_CHANCE,
    "drop_cooldown_seconds": DEFAULT_DROP_COOLDOWN_SECONDS,
    "drop_size": DEFAULT_DROP_SIZE,
    "drop_weights": dict(DEFAULT_DROP_WEIGHTS),
    "daily_weights": dict(DEFAULT_DAILY_WEIGHTS),
    "tier_cutoffs": dict(DEFAULT_TIER_CUTOFFS),
    "draw_window_seconds": DEFAULT_DRAW_WINDOW_SECONDS,
    "sell_prices": dict(DEFAULT_SELL_PRICES),
    "test_mode": False,
    "whosthat_recent": [],  # card ids of the last Who's that? rounds (minigamehub), newest last, for the no-repeat rule
    "activity_tracking": {"hourly_buckets": {}, "sampling_since": 0},
    "stats": _new_stats(),
    "request_channel_id": None,
    "requests": {},  # request id (str) -> {"user_id", "text", "status", "message_id", "card_id"}
    "next_request_id": 1,
    "packs_enabled": True,
    "pack_price": DEFAULT_PACK_PRICE,
    "extra_pack_price": DEFAULT_EXTRA_PACK_PRICE,
    "extra_pack_cap": DEFAULT_EXTRA_PACK_CAP,
    "upgrade_costs": {k: dict(v) for k, v in DEFAULT_UPGRADE_COSTS.items()},
    "featured_enabled": True,
    "featured": {"week": "", "series": "", "history": []},
    "legendary_ping_role_id": None,
    "drop_ping_role_id": 1573451042304299188,  # opt-in role pinged on every real drop (button under the drop toggles it)
    "tradeup_fees": dict(DEFAULT_TRADE_UP_FEES),
    "tradeup_caps": dict(DEFAULT_TRADE_UP_CAPS),
    "set_roles": {},  # sets completed (str) -> role id given on reaching that many
}

DEFAULT_MEMBER = {
    "collection": [],
    "showcase_card_ids": [],
    "sell_tokens": [],
    "daily_pull_date": "",
    "daily_streak": 0,
    "pity": 0,
    "wishlist": [],
    "wish_pings_off": False,
    "sets_claimed": [],
    "pack_date": "",
    "winter_pack_date": "",
    "pack_pity": 0,
    "legendary_pity": 0,
    "extra_pack_date": "",
    "extra_packs_today": 0,
    "extra_packs_total": 0,
    "finishes": {},
    "tradeup_date": "",
    "tradeup_counts": {},
}


class CardCollect(winter.WinterActions, TradeUpActions, commands.Cog):
    """Ambient anime-character card collecting, driven by chat activity."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0xCA5DC011EC7, force_registration=True)
        self.config.register_guild(payment_done={}, payment_cases={}, **DEFAULT_GUILD)
        self.config.register_member(**DEFAULT_MEMBER)

        self.data_path: Path = cog_data_path(self)

        # in-memory only -- losing these on restart just means a drop that was
        # mid-draw never resolves (its buttons then answer "this drop is over"),
        # never touches persisted collections/tokens
        self.active_drops: Dict[int, ActiveDrop] = {}  # message_id -> ActiveDrop
        self._bg_tasks: set = set()  # fire-and-forget tasks, held so they aren't garbage-collected
        self.last_drop_time: Dict[int, float] = {}  # guild_id -> monotonic time
        self._drop_locks: Dict[int, asyncio.Lock] = {}  # guild_id -> lock (drop cooldown)
        # One lock per guild around every write that gives or takes cards
        # (resolving a draw, a daily pull, a gift, a sale), so two of them can
        # never read the same member state and overwrite each other.
        self._claim_locks: Dict[int, asyncio.Lock] = {}  # guild_id -> lock
        self._persistent_views: List[discord.ui.View] = []
        self._pack_views = WeakSet()
        self._collection_views = WeakSet()
        self._pending_deletion_guilds: set[int] = set()
        self._duplicate_previews: dict[tuple[int, int, int], tuple[float, str, deletion.DuplicatePlan]] = {}
        # AniList's public API rate-limits aggressively; without this, two imports or searches fired close
        # together multiply the request rate against the same limit and trip 429s. This lock is process-wide
        # (not per-guild) since it's AniList's own global limit being protected, not anything guild-scoped.
        self._anilist_lock = asyncio.Lock()
        self._rng: Optional[random.Random] = None  # tests inject a seeded one for the draw

        self._session: Optional[aiohttp.ClientSession] = None
        self._igdb = sources.IGDBClient()

        # Activity counts are buffered here and merged into Config every
        # ACTIVITY_FLUSH_SECONDS. Writing per message rewrote this cog's whole
        # settings file (pool + every member) on every chat message in the
        # drop channel. A crash loses at most one interval of diagnostics counts.
        self._activity_pending: Dict[int, Dict[str, int]] = {}  # guild_id -> {hour: count}
        self._activity_since: Dict[int, float] = {}  # guild_id -> first-buffered time
        self._activity_task: Optional[asyncio.Task] = None
        self._featured_locks: Dict[int, asyncio.Lock] = {}  # guild_id -> lock around picking the week's series
        self._featured_week: Dict[int, str] = {}  # guild_id -> week already checked (skip Config per message)

    async def cog_load(self):
        await deletion.resume(self, discover=True)
        # Shared, persistent views: a press of a button on a drop (or a request)
        # that predates a restart still lands here, and is answered ("this drop
        # is over") instead of Discord showing "This interaction failed".
        self._persistent_views = [
            views.DrawView(self, None), views.RequestReviewView(self), views.RequestFollowView(self),
        ]
        for view in self._persistent_views:
            self.bot.add_view(view)

        # a hung AniList request or a slow image host would otherwise leave
        # an import waiting forever -- give every request on this
        # session a ceiling
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        self._activity_task = asyncio.create_task(self._activity_flush_loop())

    async def cog_unload(self):
        if self._activity_task is not None:
            self._activity_task.cancel()
        for drop in list(self.active_drops.values()):
            if drop.task is not None:
                drop.task.cancel()
        for task in list(self._bg_tasks):
            task.cancel()
        try:
            await self._flush_activity()
        except Exception:
            log.exception("cardcollect: final activity flush failed")
        for view in self._persistent_views:
            view.stop()
        for view in list(self._pack_views) + list(self._collection_views):
            view.stop()
        if self._session is not None:
            await self._session.close()

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _pool_card(card_id: int, data: dict, today: str) -> Card:
        card = Card.from_dict(card_id, data)
        if card.season_ended(today):
            card.retired = True
        return card

    async def _pool_cards(self, guild: discord.Guild) -> List[Card]:
        pool = await self.config.guild(guild).pool()
        today = engine.today_str(ACTIVITY_TIMEZONE)
        return [self._pool_card(int(cid), data, today) for cid, data in pool.items() if not data.get(deletion.PENDING)]

    async def _rollable_pool_cards(self, guild: discord.Guild) -> List[Card]:
        """Cards eligible to actually drop: everything except retired characters. Retired cards stay in the
        pool dict (and their art stays on disk) so members who already own one still get a working gallery
        entry; retire or restore a card from `.card find`."""
        return [c for c in await self._pool_cards(guild) if not c.retired]

    async def _card_by_id(self, guild: discord.Guild, card_id: int) -> Optional[Card]:
        pool = await self.config.guild(guild).pool()
        data = pool.get(str(card_id))
        if data is None or data.get(deletion.PENDING):
            return None
        return self._pool_card(card_id, data, engine.today_str(ACTIVITY_TIMEZONE))

    async def _member_state(self, member: discord.Member) -> MemberState:
        data = await self.config.member(member).all()
        return MemberState.from_dict(data)

    async def character_build_cards(self, member: discord.Member) -> list[dict]:
        """Snapshot metadata for owned cards, including retired editions."""
        collection = await self.config.member(member).collection()
        if not collection:
            return []
        pool = await self.config.guild(member.guild).pool()
        return [
            {"card_id": int(card_id), "name": data["name"], "rarity": data["rarity"],
             "series": data.get("series") or "", "series_alt": data.get("series_alt") or "",
             "anilist_id": data.get("anilist_id")}
            for card_id in dict.fromkeys(collection)
            if (data := pool.get(str(card_id))) is not None and not data.get(deletion.PENDING)
        ]

    def character_build_art(self, guild: discord.Guild, card_id: int) -> Optional[bytes]:
        """Return locally stored artwork for a character in the snapshot."""
        return self._read_card_image(guild, card_id)

    async def _save_member_state(self, member: discord.Member, state: MemberState, *, publish=True):
        await self.config.member(member).set(state.to_dict())
        if publish:
            self._publish_collection_milestones(member.guild.id, member.id, state)

    def _publish_collection_milestones(self, guild_id, user_id, state):
        dispatch = getattr(getattr(self, "bot", None), "dispatch", None)
        if dispatch is not None:
            unique_cards = set(state.collection)
            dispatch("wonderland_badge_progress", guild_id, user_id, {
                "Unique cards": len(unique_cards),
                "Sets": len(state.sets_claimed),
                "Prismatic": sum(state.finish_of(card_id) == 2 for card_id in unique_cards),
            })

    async def _tier_breakdown_line(self, guild: discord.Guild, collection: List[int]) -> Optional[str]:
        """'Collection: N common, N rare, N epic, N legendary (N total)' for
        a member's owned card_ids -- counts every copy held (a tradeable
        spare included), same as the leaderboard's total-cards tally.
        Returns None for an empty collection rather than an all-zero line."""
        if not collection:
            return None
        by_id = {c.card_id: c for c in await self._pool_cards(guild)}
        counts: Dict[str, int] = {t: 0 for t in TIERS}
        for card_id in collection:
            card = by_id.get(card_id)
            if card is not None:
                counts[card.rarity] = counts.get(card.rarity, 0) + 1
        parts = ", ".join(f"{counts.get(t, 0)} {t}" for t in TIERS)
        return f"Collection: {parts} ({sum(counts.values())} total)"

    def _read_card_image(self, guild: discord.Guild, card_id: int) -> Optional[bytes]:
        return storage.read_card_image(self.data_path, guild.id, card_id)

    def _find_card_by_name(self, pool_cards: List[Card], name: str) -> Optional[Card]:
        name = name.strip().lower()
        for c in pool_cards:
            if c.name.strip().lower() == name:
                return c
        return None

    async def _resolve_card_arg(self, guild: discord.Guild, arg: str) -> Optional[Card]:
        if arg.isdigit():
            card = await self._card_by_id(guild, int(arg))
            if card is not None:
                return card
        pool_cards = await self._pool_cards(guild)
        return self._find_card_by_name(pool_cards, arg)

    def _get_drop_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._drop_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._drop_locks[guild_id] = lock
        return lock

    def _get_claim_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._claim_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._claim_locks[guild_id] = lock
        return lock

    def _forget_drop(self, message_id: int):
        """Drop a resolved drop's in-memory state -- without this,
        self.active_drops would grow by one entry per drop ever posted, forever."""
        drop = self.active_drops.pop(message_id, None)
        if drop is not None and drop.view is not None:
            drop.view.stop()

    # ------------------------------------------------------------------
    # drop trigger
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return

        guild = message.guild
        conf = self.config.guild(guild)
        channel_id = await conf.channel_id()
        if channel_id is None or message.channel.id != channel_id:
            return

        # The cooldown check-then-set below spans real awaits (Config reads
        # hit an actual backend in a live bot), so two messages arriving
        # close together could otherwise both pass the cooldown check
        # before either updates last_drop_time, chaining drops despite the
        # cooldown -- exactly what it's there to prevent. A per-guild lock
        # makes the whole decision atomic. _post_drop itself runs outside
        # the lock so rendering/sending one drop never blocks the next
        # message's eligibility check.
        await self._maybe_roll_featured(guild)

        test_mode = False
        should_post = False
        async with self._get_drop_lock(guild.id):
            await self._track_activity(guild)

            now = time.monotonic()
            cooldown = await conf.drop_cooldown_seconds()
            # None, not 0.0, is the "never dropped yet" sentinel --
            # time.monotonic()'s reference point is undefined (it isn't
            # process-start or epoch), so `now` can legitimately be smaller
            # than `cooldown` on a guild's very first eligible message,
            # which would wrongly block that first drop if 0.0 were used.
            last = self.last_drop_time.get(guild.id)
            if last is not None and now - last < cooldown:
                return

            drop_chance = await conf.drop_chance()
            if not engine.should_drop(drop_chance):
                return

            self.last_drop_time[guild.id] = now
            test_mode = await conf.test_mode()
            should_post = True

        if should_post:
            await self._post_drop(message.channel, guild, is_test=test_mode)

    ACTIVITY_FLUSH_SECONDS = 600

    async def _track_activity(self, guild: discord.Guild):
        """Count one message in memory; _flush_activity persists it."""
        hour = str(datetime.now(ZoneInfo(ACTIVITY_TIMEZONE)).hour)
        buckets = self._activity_pending.setdefault(guild.id, {})
        buckets[hour] = buckets.get(hour, 0) + 1
        self._activity_since.setdefault(guild.id, time.time())

    async def _flush_activity(self):
        """Merge buffered counts into Config -- one write per guild."""
        pending, since = self._activity_pending, self._activity_since
        self._activity_pending, self._activity_since = {}, {}
        for guild_id, counts in pending.items():
            try:
                async with self.config.guild_from_id(guild_id).activity_tracking() as tracking:
                    if not tracking.get("sampling_since"):
                        tracking["sampling_since"] = since.get(guild_id, time.time())
                    buckets = tracking.setdefault("hourly_buckets", {})
                    for hour, n in counts.items():
                        buckets[hour] = buckets.get(hour, 0) + n
            except Exception:
                # put the counts back so the next flush retries them
                log.exception("cardcollect: activity flush failed for guild %s", guild_id)
                back = self._activity_pending.setdefault(guild_id, {})
                for hour, n in counts.items():
                    back[hour] = back.get(hour, 0) + n
                self._activity_since.setdefault(guild_id, since.get(guild_id, time.time()))

    async def _activity_flush_loop(self):
        while True:
            await asyncio.sleep(self.ACTIVITY_FLUSH_SECONDS)
            await deletion.resume(self)
            try:
                await self._flush_activity()
            except Exception:
                log.exception("cardcollect: activity flush loop error")

    async def _post_drop(
        self, channel: discord.abc.Messageable, guild: discord.Guild, is_test: bool
    ) -> Optional[str]:
        """Attempts to post one drop. Returns None on success, or a short
        human-readable reason nothing was posted -- every silent-failure
        path used to just `return`, which made `.card testdrop` (and a
        real ambient drop) fail completely silently with zero feedback
        whenever the pool was empty or a card's art was missing. The
        ambient message-listener path ignores this return value (skipping
        a tick silently is correct there), but command call sites should
        always surface it to the admin who asked for a drop."""
        conf = self.config.guild(guild)
        weights = await conf.drop_weights()
        drop_size = max(1, min(MAX_DROP_SIZE, await conf.drop_size()))
        window = await conf.draw_window_seconds()
        pool_cards, boosts = await self._weighted_pool(guild, seasonal_boost=winter.DROP_BOOST)
        if not pool_cards:
            return "The card pool is empty. Add characters first with `.card addcard` or `.card importseries`."

        drop = engine.build_drop(
            pool_cards, weights, drop_size, guild.id, channel.id, is_test=is_test, boosts=boosts,
        )
        if drop is None:
            return "Couldn't roll a drop from the current pool (no cards available in any rarity tier)."

        entries = []  # (Card, art bytes), in button order
        for card_entry in drop.cards:
            card = await self._card_by_id(guild, card_entry["card_id"])
            image_bytes = self._read_card_image(guild, card_entry["card_id"])
            if card is None or image_bytes is None:
                continue
            entries.append((card, image_bytes))
        if not entries:
            return (
                "Rolled cards but couldn't find their art on disk -- the pool may be "
                "out of sync with the image files. Check `.card settings` and the data folder."
            )
        # a card whose art is missing can't be shown, so it isn't offered; the
        # remaining cards are renumbered 1..n to match the image and the buttons
        drop.cards = [{"card_id": card.card_id, "position": i} for i, (card, _) in enumerate(entries)]

        # Pillow work off the event loop: a 3-card composite is tens of ms of
        # CPU, which is long enough to delay gateway heartbeats if done inline
        featured_ids = {card.card_id for card, _ in entries if card.card_id in boosts}
        composite = await asyncio.get_running_loop().run_in_executor(
            None, functools.partial(imagegen.render_drop, entries, is_test=is_test, featured_ids=featured_ids)
        )
        closes_epoch = int(time.time()) + window
        if is_test:
            lead = "\U0001f9ea **Test drop** — picks here won't award anything."
        else:
            lead = "\U0001f3b4 **A drop!**"
        content = (
            f"{lead} Press the card you want. The draw closes <t:{closes_epoch}:R> — "
            "one card per person, and you can change your pick until then."
        )
        mentions = discord.AllowedMentions.none()
        ping_role = await self._drop_ping_role(guild)
        if ping_role is not None and not is_test:
            content = f"{ping_role.mention} {content}"
            mentions = discord.AllowedMentions(everyone=False, users=False, roles=[ping_role])
        legendaries = [card for card, _ in entries if card.rarity == "legendary"]
        if legendaries:
            names = ", ".join(f"**{discord.utils.escape_markdown(c.name)}**" for c in legendaries)
            hype = f"\U0001f31f\U0001f31f **LEGENDARY DROP!** {names} {'is' if len(legendaries) == 1 else 'are'} up for grabs!"
            role_id = await conf.legendary_ping_role_id()
            role = guild.get_role(role_id) if role_id and not is_test and hasattr(guild, "get_role") else None
            if role is not None:
                hype += f" {role.mention}"
                roles = [role] if ping_role is None or is_test or role.id == ping_role.id else [role, ping_role]
                mentions = discord.AllowedMentions(everyone=False, users=False, roles=roles)
            content = f"{hype}\n{content}"
        view = views.DrawView(self, [card for card, _ in entries], window, ping_button=ping_role is not None)
        sent = await channel.send(
            content=content, file=discord.File(composite, filename="drop.png"), view=view, allowed_mentions=mentions
        )

        # registered synchronously right after the send returns, before any
        # further await, so a press of a button the instant the drop appears
        # can never arrive before the drop is known
        drop.message_id = sent.id
        drop.message = sent
        drop.guild = guild
        drop.view = view
        drop.closes_epoch = closes_epoch
        drop.closes_at = time.monotonic() + window
        self.active_drops[sent.id] = drop
        drop.task = asyncio.ensure_future(self._close_drop_later(drop, window))

        if not is_test:
            await self._bump_stats(guild, drops=1, cards_offered=len(entries), legendaries_offered=len(legendaries),
                                  drops_legend_tracked=1)  # drops counted since legendaries were tracked
            ping = asyncio.ensure_future(self._post_wish_pings(drop, [card for card, _ in entries]))
            self._bg_tasks.add(ping)  # keep a reference so it can't be garbage-collected mid-run
            ping.add_done_callback(self._bg_tasks.discard)
        return None

    async def _drop_ping_role(self, guild: discord.Guild) -> Optional[discord.Role]:
        """The opt-in card-ping role, or None when unset or deleted."""
        role_id = await self.config.guild(guild).drop_ping_role_id()
        return guild.get_role(role_id) if role_id and hasattr(guild, "get_role") else None

    async def toggle_drop_ping(self, member: discord.abc.User) -> str:
        """Give the member the card-ping role, or take it back if they have it.
        Returns the private reply for the button press."""
        guild = getattr(member, "guild", None)
        role = await self._drop_ping_role(guild) if guild is not None else None
        if role is None or not hasattr(member, "add_roles"):
            return "Card pings aren't set up right now."
        try:
            if role in getattr(member, "roles", []):
                await member.remove_roles(role, reason="cardcollect: opted out of card pings")
                return "Card pings **off**. You won't be pinged when a card drops. Press the button again to turn them back on."
            await member.add_roles(role, reason="cardcollect: opted in to card pings")
            return "Card pings **on**. You'll be pinged when a card drops. Press the button again to turn them off."
        except discord.HTTPException:
            log.warning("cardcollect: couldn't toggle the card ping role for %s", member.id, exc_info=True)
            return "I couldn't change your role. Please tell a mod."

    # ------------------------------------------------------------------
    # the draw: pick -> close -> resolve
    # ------------------------------------------------------------------

    def register_pick(self, member: discord.abc.User, message_id: int, position: int):
        """Record (or change) a member's pick. Synchronous on purpose: it runs
        before the button press is even acknowledged, so a press made before the
        draw closes always counts, however slow the acknowledgement is.
        Returns (drop, previous_position); drop is None if the draw is over."""
        drop = self.active_drops.get(message_id)
        if drop is None or drop.is_closed(time.monotonic()) or drop.card_at(position) is None:
            return None, None
        previous = drop.picks.get(member.id)
        drop.picks[member.id] = position
        if previous is None and not drop.is_test:   # the first pick on a real drop; changing it doesn't count again
            self.bot.dispatch("wonderland_quest", drop.guild.get_member(member.id) or member, "pick", 1)   # daily quests (wonderland)
        return drop, previous

    async def pick_reply(self, member: discord.abc.User, drop: ActiveDrop, position: int, previous: Optional[int]) -> str:
        """The private reply to a pick: what they're in for, and any caveat."""
        card = await self._card_by_id(drop.guild, drop.card_at(position)["card_id"])
        name = "that card"
        if card is not None:
            name = f"**{card.name}**" + (f" ({card.display_series})" if card.display_series else "")
        if previous == position:
            head = f"You're already in for {name}."
        elif previous is None:
            head = f"✅ You're in the draw for {name}."
        else:
            old = await self._card_by_id(drop.guild, drop.card_at(previous)["card_id"]) if drop.card_at(previous) else None
            head = f"✅ Switched your pick{f' from **{old.name}**' if old is not None else ''} to {name}."
        lines = [head]
        state = await self._member_state_by_id(drop.guild, member.id)
        tier = engine.owner_tier(state.collection, drop.card_at(position)["card_id"], MAX_COPIES_KEPT)
        if tier == 1:
            lines.append("You already own it, so you only win a spare if nobody who doesn't own it picks it too.")
        elif tier == 2:
            lines.append(
                "You already have 2 copies, so you only win it (as a duplicate token, for upgrades or selling) "
                "if nobody else wants it."
            )
        boost = engine.pity_multiplier(state.pity)
        if tier == 0 and boost > 1.0:
            lines.append(f"\U0001f340 Pity bonus: your entry counts x{boost:g} after your recent losses.")
        lines.append(f"The draw closes <t:{drop.closes_epoch}:R>. You can change your pick until then.")
        if drop.is_test:
            lines.append("(Test drop — nothing is awarded.)")
        return "\n".join(lines)

    async def handle_pick(self, member: discord.abc.User, message_id: int, position: int) -> str:
        """register_pick + pick_reply in one call (what a button press does,
        minus the acknowledgement)."""
        drop, previous = self.register_pick(member, message_id, position)
        if drop is None:
            return MSG_OVER
        return await self.pick_reply(member, drop, position, previous)

    async def _close_drop_later(self, drop: ActiveDrop, delay: float):
        try:
            await asyncio.sleep(delay)
            await self._resolve_drop(drop)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("cardcollect: resolving a draw failed")
            self._forget_drop(drop.message_id)

    async def _member_state_by_id(self, guild: discord.Guild, user_id: int) -> MemberState:
        return MemberState.from_dict(await self.config.member_from_ids(guild.id, user_id).all())

    async def _save_member_state_by_id(self, guild: discord.Guild, user_id: int, state: MemberState):
        await self.config.member_from_ids(guild.id, user_id).set(state.to_dict())
        self._publish_collection_milestones(guild.id, user_id, state)

    def _grant_card(self, state: MemberState, card: Card, sell_prices: dict) -> Tuple[str, Optional[int]]:
        """Give a member a card they won or pulled: a new copy, a tradeable
        spare, or (at the copy limit) a sell token. Takes it off their
        wishlist once they own it. Returns (outcome, sell price or None)."""
        outcome = engine.claim_outcome(state.collection, card.card_id, MAX_COPIES_KEPT)
        price = None
        if outcome == "sell_token":
            state.sell_tokens.append(engine.make_sell_token(card.card_id, card.rarity))
            price = engine.sell_price(card.rarity, sell_prices)
        else:
            state.collection.append(card.card_id)
            if card.card_id in state.wishlist:
                state.wishlist.remove(card.card_id)
        return outcome, price

    @staticmethod
    def token_note(card: Card, price: Optional[int]) -> str:
        """What a member is told when a card turns into a duplicate token."""
        sell = f"sell it for {price:,} with `.card sell`" if price else "sell it with `.card sell`"
        return (f"You already have 2 copies, so this one became a **duplicate token**: keep it to upgrade "
                f"**{card.name}** (`.card find {card.card_id}`), or {sell}.")

    async def _take_dup_tip(self, guild: discord.Guild, member: discord.Member) -> bool:
        """True (and counted) while this member is still owed the full duplicate-token explanation on their
        daily pull; False once they've had DUP_TIPS_SHOWN of them and the reply goes down to one short line."""
        async with self._get_claim_lock(guild.id):
            state = await self._member_state(member)
            if state.dup_tips >= DUP_TIPS_SHOWN:
                return False
            state.dup_tips += 1
            await self._save_member_state(member, state)
            return True

    async def upgrade_ready(self, guild: discord.Guild, state: MemberState, card: Card) -> Optional[dict]:
        """The upgrade plan if this member now holds enough duplicates of `card`
        for its next finish (wondercoin aside), else None."""
        costs = await self.config.guild(guild).upgrade_costs()
        plan = engine.upgrade_plan(state.collection, state.sell_tokens, card.card_id, state.finish_of(card.card_id), costs)
        return plan if plan["ok"] else None

    async def upgrade_nudge(self, guild: discord.Guild, state: MemberState, card: Card, who: str = "You",
                            compact: bool = False) -> Optional[str]:
        """"✨ You have enough duplicates to upgrade X to Holo ..." or None. `compact` is the one-line form the
        daily pull uses once a member has seen the full wording."""
        plan = await self.upgrade_ready(guild, state, card)
        if plan is None:
            return None
        if compact:
            price = f" ({plan['coins']:,})" if plan["coins"] else ""
            return f"✨ {card.name} can upgrade to {plan['finish'].title()}{price}: `.card find {card.card_id}`"
        cost = f" for {plan['coins']:,} wondercoin" if plan["coins"] else ""
        have = "have" if who == "You" else "has"
        return (f"✨ {who} {have} enough duplicates to upgrade **{card.name}** to **{plan['finish'].title()}**"
                f"{cost}: `.card find {card.card_id}`")

    def _move_copy(
        self, giver: MemberState, receiver: MemberState, card: Card, sell_prices: dict
    ) -> Tuple[str, int]:
        """Hand one copy of `card` from one member's state to another's (a gift or
        part of a trade). The giver's spare goes first; their finish stays on the
        copy they keep. Giving away the last copy takes the finish along: the
        receiver ends up with the better of their own finish and that one. The
        receiver gets it the way a draw win would (new copy, spare, or a sell
        token at the copy limit). Returns (receiver's outcome, finish carried)."""
        cid = card.card_id
        giver.collection.remove(cid)  # removes exactly one copy
        carried = 0
        if not giver.owns(cid):
            carried = int(giver.finishes.pop(cid, 0))
            # only drop the showcase entry if that was the giver's last copy --
            # giving away a tradeable spare shouldn't un-showcase the one they kept
            if cid in giver.showcase_card_ids:
                giver.showcase_card_ids.remove(cid)
        # same MAX_COPIES_KEPT cap a draw win respects: a gift that would push
        # the receiver past it converts straight to a sell token instead of
        # silently discarding it or piling up a 3rd+ copy
        outcome, _price = self._grant_card(receiver, card, sell_prices)
        if carried and receiver.owns(cid) and carried > receiver.finishes.get(cid, 0):
            receiver.finishes[cid] = carried
        return outcome, carried

    async def _complete_set(
        self, guild: discord.Guild, member: Optional[discord.abc.User], state: MemberState, card: Card, outcome: str
    ) -> Optional[Tuple[str, int]]:
        """If getting `card` just finished a series set for the first time, pay
        the bonus and return (series, bonus). Only a NEW card can finish a set,
        so a member who finished one before sets existed is never paid
        retroactively for a duplicate."""
        if outcome != "new" or not card.series or card.series in state.sets_claimed:
            return None
        sets = engine.build_sets(await self._pool_cards(guild))
        members = sets.get(card.series)
        if not members or not all(c.card_id in state.collection for c in members):
            return None
        bonus = engine.set_bonus(len(members))
        if member is not None:
            try:
                await bank.deposit_credits(member, bonus)
            except Exception:
                log.exception("cardcollect: couldn't pay a set bonus to %s", getattr(member, "id", "?"))
                return None
            await self._bump_stats(guild, coin_set_bonus=bonus)
        state.sets_claimed.append(card.series)
        if member is not None:
            await self._award_set_roles(guild, member, len(state.sets_claimed))
        return card.display_series or card.series, bonus

    async def _award_set_roles(self, guild: discord.Guild, member, sets_done: int) -> int:
        """Give a member every set role they've reached and don't have yet.
        Returns how many were added; failures (missing permission, role gone)
        are logged and skipped, never raised."""
        member = guild.get_member(getattr(member, "id", 0)) or member
        if not hasattr(member, "add_roles"):
            return 0
        thresholds = await self.config.guild(guild).set_roles()
        have = {r.id for r in getattr(member, "roles", [])}
        due = []
        for count, role_id in thresholds.items():
            role = guild.get_role(int(role_id)) if hasattr(guild, "get_role") else None
            if role is not None and int(count) <= sets_done and role.id not in have:
                due.append(role)
        if not due:
            return 0
        try:
            await member.add_roles(*due, reason=f"cardcollect: completed {sets_done} card set(s)")
        except discord.HTTPException:
            log.warning("cardcollect: couldn't give set roles to %s", getattr(member, "id", "?"), exc_info=True)
            return 0
        return len(due)

    async def _bump_stats(self, guild: discord.Guild, daily_pull_date: Optional[str] = None, **counts):
        """Add to the diagnostics counters (`.card diagnostics`). Pass
        `daily_pull_date` to also count one `.card daily` pull on that day."""
        async with self.config.guild(guild).stats() as stats:
            if not stats.get("since"):
                stats["since"] = time.time()
            if any(key.startswith("coin_") for key in counts) and not stats.get("coin_since"):
                stats["coin_since"] = time.time()  # when the wondercoin counters started
            if any(key.startswith("pull_via_") for key in counts) and not stats.get("pull_via_since"):
                stats["pull_via_since"] = time.time()  # when hub-vs-typed pull counting started
            for key, value in counts.items():
                stats[key] = stats.get(key, 0) + value
            if daily_pull_date:
                daily = stats.setdefault("daily_pulls", {})
                daily[daily_pull_date] = daily.get(daily_pull_date, 0) + 1
                for old in sorted(daily)[:-30]:  # keep the last 30 days
                    daily.pop(old, None)

    async def _resolve_drop(self, drop: ActiveDrop):
        """Close a drop's draw: pick the winners, award the cards, and edit the
        drop message in place with the results. Safe to call twice; only the
        first call does anything."""
        if drop.resolved:
            return None
        drop.resolved = True  # synchronous: from here on no pick counts
        self._forget_drop(drop.message_id)
        guild = drop.guild
        conf = self.config.guild(guild)
        picks = {uid: pos for uid, pos in drop.picks.items() if guild.get_member(uid) is not None}

        async with self._get_claim_lock(guild.id):
            sell_prices = await conf.sell_prices()
            states = {uid: await self._member_state_by_id(guild, uid) for uid in picks}
            results, pity_after = engine.resolve_drop(
                drop.cards,
                picks,
                {uid: s.collection for uid, s in states.items()},
                {uid: s.pity for uid, s in states.items()},
                MAX_COPIES_KEPT,
                rng=self._rng,
            )
            cards = {c["card_id"]: await self._card_by_id(guild, c["card_id"]) for c in drop.cards}
            set_lines: List[str] = []
            upgrade_lines: List[str] = []
            failed = set()
            if not drop.is_test:
                for result in results:
                    winner, card = result["winner"], cards.get(result["card_id"])
                    if winner is None:
                        continue
                    if card is None:  # removed from the pool mid-draw
                        result["winner"], result["outcome"] = None, "error"
                        failed.add(winner)
                        continue
                    state = states[winner]
                    try:
                        outcome, price = self._grant_card(state, card, sell_prices)
                        state.pity = pity_after[winner]
                        done = await self._complete_set(guild, guild.get_member(winner), state, card, outcome)
                        await self._save_member_state_by_id(guild, winner, state)
                        result["outcome"], result["price"] = outcome, price
                        if outcome in ("duplicate", "sell_token"):
                            nudge = await self.upgrade_nudge(guild, state, card, who=f"<@{winner}>")
                            if nudge:
                                upgrade_lines.append(nudge)
                        if done is not None:
                            set_lines.append(
                                f"\U0001f3c6 <@{winner}> completed the **{done[0]}** set: +{done[1]:,} wondercoin!"
                            )
                    except Exception:
                        log.exception("cardcollect: couldn't save a draw win for %s", winner)
                        result["winner"], result["outcome"] = None, "error"
                        failed.add(winner)
                for uid, new_pity in pity_after.items():
                    state = states[uid]
                    if uid not in failed and state.pity != new_pity and not any(r["winner"] == uid for r in results):
                        state.pity = new_pity
                        try:
                            await self._save_member_state_by_id(guild, uid, state)
                        except Exception:
                            log.exception("cardcollect: couldn't save pity for %s", uid)
                unpicked = sum(1 for r in results if r["pickers"] == 0)
                await self._bump_stats(
                    guild, picks=len(picks), cards_unpicked=unpicked, contested=sum(1 for r in results if r["contested"])
                )

        others = {
            r["position"]: [
                member.display_name
                for uid, pos in picks.items()
                if pos == r["position"] and uid != r["winner"] and (member := guild.get_member(uid)) is not None
            ]
            for r in results
        }
        embed = embeds.draw_results_embed(results, cards, len(picks), set_lines, drop.is_test, upgrade_lines, others)
        await self._edit_drop_message(drop, embed)
        return results

    async def _edit_drop_message(self, drop: ActiveDrop, embed: discord.Embed):
        """Edit the drop message in place into its results; if it was deleted,
        post the results as a new message instead."""
        content = "\U0001f9ea **Test draw closed**" if drop.is_test else "\U0001f3b4 **Draw closed**"
        try:
            await drop.message.edit(
                content=content, embed=embed, view=None, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            log.warning("cardcollect: couldn't edit the drop message; posting the results instead", exc_info=True)
            channel = drop.message.channel
            await self._post_to_channel(
                channel, content=content, embed=embed, allowed_mentions=discord.AllowedMentions.none()
            )

    async def _post_to_channel(self, channel: discord.abc.Messageable, **kwargs):
        """Best-effort public post: a failed announcement must never undo or
        crash something that has already been saved."""
        try:
            await channel.send(**kwargs)
        except discord.HTTPException:
            log.exception("cardcollect: failed to post to the drop channel")

    async def _post_wish_pings(self, drop: ActiveDrop, cards: List[Card]):
        """Reply under a drop pinging the members who wished for one of its
        cards: never members who already own it or have pings off, at most
        WISH_PING_MAX named per card (the rest as "+N more")."""
        try:
            guild = drop.guild
            everyone = await self.config.all_members(guild)
            lines = []
            for card in cards:
                wishers = sorted(
                    uid
                    for uid, data in everyone.items()
                    if card.card_id in data.get("wishlist", [])
                    and card.card_id not in data.get("collection", [])
                    and not data.get("wish_pings_off")
                    and guild.get_member(uid) is not None
                )
                if not wishers:
                    continue
                shown = " ".join(f"<@{uid}>" for uid in wishers[:WISH_PING_MAX])
                more = f" +{len(wishers) - WISH_PING_MAX} more" if len(wishers) > WISH_PING_MAX else ""
                name = discord.utils.escape_markdown(card.name)[:80]
                lines.append(f"**{name}** is in this drop: {shown}{more}, it's on your wishlist!")
            if not lines:
                return
            text = "\n".join(lines) + f"\nThe draw closes <t:{drop.closes_epoch}:R>."
            await drop.message.reply(
                text[:2000], mention_author=False, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False)
            )
        except Exception:
            log.exception("cardcollect: wishlist pings failed")

    # ------------------------------------------------------------------
    # card requests: members ask for a character that isn't in the pool
    # ------------------------------------------------------------------

    async def submit_request(self, guild: discord.Guild, member: discord.Member, text: str) -> str:
        """Post a member's request for a character to the private review channel.
        Returns the reply for the member."""
        text = " ".join(str(text).split())[:REQUEST_MAX_LENGTH]
        if len(text) < 2:
            return "Tell me which character (and series) you'd like."
        conf = self.config.guild(guild)
        channel_id = await conf.request_channel_id()
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is None:
            return "Card requests aren't open on this server yet."
        folded = engine.fold_text(text)
        async with conf.all() as data:
            pending = [r for r in data["requests"].values() if r["status"] == "pending"]
            if sum(1 for r in pending if r["user_id"] == member.id) >= REQUEST_MAX_PENDING:
                return f"You already have {REQUEST_MAX_PENDING} requests waiting. Let an admin get to those first."
            if any(engine.fold_text(r["text"]) == folded for r in pending):
                return "That one is already waiting for review. It will be looked at."
            request_id = data["next_request_id"]
            data["next_request_id"] += 1
            data["requests"][str(request_id)] = {
                "user_id": member.id, "text": text, "status": "pending", "message_id": None, "card_id": None,
            }
        embed = embeds.request_embed(request_id, member, text)
        try:
            sent = await channel.send(embed=embed, view=views.RequestReviewView(self), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("cardcollect: couldn't post a card request")
            async with conf.requests() as requests:
                requests.pop(str(request_id), None)
            return "I couldn't post that request. Ask an admin to check the request channel."
        async with conf.requests() as requests:
            if str(request_id) in requests:
                requests[str(request_id)]["message_id"] = sent.id
        return "Request sent! If an admin approves it, the card goes on your wishlist once it's added."

    async def review_request(self, interaction: discord.Interaction, approve: bool):
        """An admin pressed Approve or Decline on a request message."""
        guild = interaction.guild
        if not await self._is_pool_admin(interaction.user):
            await interaction.response.send_message("Only admins can review requests.", ephemeral=True)
            return
        conf = self.config.guild(guild)
        found = None
        async with conf.requests() as requests:
            for request_id, request in requests.items():
                if request.get("message_id") == interaction.message.id:
                    if request["status"] != "pending":
                        found = (request_id, dict(request), False)
                    else:
                        request["status"] = "approved" if approve else "declined"
                        found = (request_id, dict(request), True)
                    break
        if found is None:
            await interaction.response.send_message("I can't find that request any more.", ephemeral=True)
            return
        request_id, request, changed = found
        if not changed:
            await interaction.response.send_message(f"That request was already {request['status']}.", ephemeral=True)
            return
        requester = guild.get_member(request["user_id"])
        embed = embeds.request_embed(int(request_id), requester or request["user_id"], request["text"], status=request["status"], by=interaction.user)
        await interaction.response.edit_message(embed=embed, view=views.RequestFollowView(self) if approve else None)
        if requester is not None:
            note = (
                f"Your card request **{request['text']}** was approved! When it's added to the pool it goes on your wishlist."
                if approve else f"Your card request **{request['text']}** wasn't approved this time."
            )
            try:
                await requester.send(note)
            except discord.HTTPException:
                pass  # DMs closed: nothing else to do
        if approve:
            await self.start_request_add(interaction, request_id)

    # -- adding the requested character: search, pick, add -------------------

    async def request_id_for_message(self, guild: discord.Guild, message_id: int) -> Optional[str]:
        requests = await self.config.guild(guild).requests()
        return next((rid for rid, r in requests.items() if r.get("message_id") == message_id), None)

    async def igdb_keys(self) -> Optional[Tuple[str, str]]:
        """The Twitch app keys for IGDB from Red's shared API tokens, or None."""
        getter = getattr(self.bot, "get_shared_api_tokens", None)
        if getter is None:
            return None
        tokens = await getter("igdb")
        client_id, secret = (tokens or {}).get("client_id"), (tokens or {}).get("client_secret")
        return (client_id, secret) if client_id and secret else None

    async def search_candidates(self, guild: discord.Guild, text: str):
        """Closest AniList and IGDB matches for a request's text, plus notes
        about anything that couldn't be searched."""
        cutoffs = await self.config.guild(guild).tier_cutoffs()
        return await sources.find_candidates(self._session, text, cutoffs, self._igdb, await self.igdb_keys())

    async def start_request_add(self, interaction: discord.Interaction, request_id):
        """Search for an approved request's character and show the admin the
        closest matches to choose from (privately). Used right after Approve and
        by the "Find & add card" button left on the approved request."""
        guild = interaction.guild
        requests = await self.config.guild(guild).requests()
        request = requests.get(str(request_id))
        if request is None or request["status"] not in ("approved",):
            await interaction.followup.send("That request isn't waiting to be added.", ephemeral=True)
            return
        candidates, notes = await self.search_candidates(guild, request["text"])
        view = views.CandidateView(self, interaction.user.id, str(request_id), request["text"], candidates, notes)
        view.message = await interaction.followup.send(embed=view.build_embed(), view=view, ephemeral=True)

    async def add_requested_card(
        self, guild: discord.Guild, request_id: str, candidate: dict, rarity: str, art: Optional[bytes] = None
    ) -> Tuple[Optional[Card], str]:
        """Add the chosen candidate to the pool with the chosen rarity (and the
        admin's own art if given, else the source's picture), then wishlist it
        for the requester. Returns (card or None, what to tell the admin)."""
        if rarity not in TIERS:
            return None, "Pick a rarity first."
        pool = await self._pool_cards(guild)
        key = (engine.fold_text(candidate["name"]), engine.fold_text(candidate.get("series", "")))
        for card in pool:
            if (engine.fold_text(card.name), engine.fold_text(card.series)) == key or (
                candidate.get("anilist_id") is not None and card.anilist_id == candidate["anilist_id"]
            ):
                return None, f"**{card.name}** is already in the pool as `#{card.card_id}`."
        if art is None:
            if not candidate.get("image_url"):
                return None, "That match has no picture. Press **Use my own art** and upload one."
            downloaded, failed = await self._download_images([candidate])
            if failed:
                return None, "I couldn't download that picture. Try **Use my own art**."
            art = downloaded[0][1]
        if not imagegen.valid_art(art):
            return None, "That picture isn't an image I can read. Try **Use my own art**."
        entry = {
            "anilist_id": candidate.get("anilist_id"),
            "name": candidate["name"],
            "series": candidate.get("series", ""),
            "series_alt": candidate.get("series_alt", ""),
            "favourites": candidate.get("favourites", 0),
            "rarity": rarity,
        }
        added = await self._write_pool_entries(guild, [(entry, art)])
        if not added:
            return None, "That character is already in the pool."
        card = await self._card_by_id(guild, added[0]["card_id"])
        await self._finish_request(guild, request_id, card)
        return card, f"Added **{card.name}** ({card.series or 'no series'}) as **{rarity}**, `#{card.card_id}`."

    async def _finish_request(self, guild: discord.Guild, request_id: str, card: Card):
        """Mark a request fulfilled by `card`, wishlist it for the requester and
        update the review-channel message."""
        conf = self.config.guild(guild)
        info, already = None, False
        async with conf.requests() as requests:
            request = requests.get(str(request_id))
            if request is not None:
                already = request["status"] == "fulfilled"  # the pool write may have matched it by name already
                request["status"], request["card_id"] = "fulfilled", card.card_id
                info = dict(request)
        if info is None:
            return
        if not already:
            await self._wishlist_for(guild, info["user_id"], card.card_id, card.name)
        channel_id = await conf.request_channel_id()
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is not None and info.get("message_id"):
            try:
                message = await channel.fetch_message(info["message_id"])
                requester = guild.get_member(info["user_id"]) or info["user_id"]
                await message.edit(embed=embeds.request_embed(int(request_id), requester, info["text"], status="fulfilled"), view=None)
            except (discord.HTTPException, AttributeError):
                pass  # the message is gone or unreachable: the request is still recorded as fulfilled

    async def _wishlist_for(self, guild: discord.Guild, user_id: int, card_id: int, name: str):
        """Put a card on a member's wishlist (if there's room and they don't own it) and DM them."""
        member = guild.get_member(user_id)
        if member is None:
            return
        async with self._get_claim_lock(guild.id):
            if await self._card_by_id(guild, card_id) is None:
                return
            state = await self._member_state(member)
            if not state.owns(card_id) and card_id not in state.wishlist and len(state.wishlist) < WISHLIST_MAX:
                state.wishlist.append(card_id)
                await self._save_member_state(member, state)
        try:
            await member.send(f"**{name}** is now in the card pool, and it's on your wishlist!")
        except discord.HTTPException:
            pass

    async def _fulfil_requests(self, guild: discord.Guild, added: List[Tuple[int, str]]):
        """New characters just entered the pool: any approved request whose text
        names one of them puts it on the requester's wishlist."""
        if not added:
            return
        conf = self.config.guild(guild)
        matched: List[Tuple[int, int, str, str]] = []  # (user_id, card_id, card name, request id)
        async with conf.requests() as requests:
            for request_id, request in requests.items():
                if request["status"] != "approved":
                    continue
                folded = engine.fold_text(request["text"])
                for card_id, name in added:
                    name_folded = engine.fold_text(name)
                    if len(name_folded) >= 3 and name_folded in folded:
                        request["status"], request["card_id"] = "fulfilled", card_id
                        matched.append((request["user_id"], card_id, name, request_id))
                        break
        for user_id, card_id, name, _request_id in matched:
            await self._wishlist_for(guild, user_id, card_id, name)

    # ------------------------------------------------------------------
    # commands
    # ------------------------------------------------------------------

    @commands.group(name="card", aliases=["cards"], invoke_without_command=True)
    @commands.guild_only()
    async def card(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        """Your card collection, or another member's with `.card @member`. Browse your cards, packs, wishlist, trade matches, and Character Builder."""
        target = member or ctx.author
        view = views.CollectionView(self, ctx.author.id, target, own=target.id == ctx.author.id, ctx=ctx)
        self._collection_views.add(view)
        payload = await view.render("collection")
        view.message = await ctx.send(view=view, **view.for_send(payload))

    # -- what the collection tabs show ----------------------------------

    async def collection_entries(self, guild: discord.Guild, state: MemberState) -> List[Tuple[Card, bytes]]:
        """One (Card, art) per unique card a member owns, rarest first then A-Z.
        Cards whose art has gone missing are skipped."""
        entries = []
        for card_id in dict.fromkeys(state.collection):
            card = await self._card_by_id(guild, card_id)
            image_bytes = self._read_card_image(guild, card_id)
            if card is not None and image_bytes is not None:
                entries.append((card, image_bytes))
        entries.sort(key=lambda e: engine.gallery_sort_key(e[0]))
        return entries

    async def sets_pages(self, guild: discord.Guild, state: MemberState, whose: str, *, sets=None, rows=None) -> List[discord.Embed]:
        if sets is None:
            sets = engine.build_sets(await self._pool_cards(guild))
        names = {series: members[0].display_series for series, members in sets.items()}
        featured = await self.featured_series(guild)
        if featured in names:
            names[featured] = f"\U0001f31f {names[featured] or featured}"
        if rows is None:
            rows = engine.set_progress(sets, state.collection)
        pages = embeds.sets_pages(rows, set(state.sets_claimed), whose, len(sets), names)
        winter_cards = [card for card in sets.get(winter.SERIES, ()) if card.limited_until]
        if winter_cards:
            embeds.add_winter_checklist(pages[0], winter_cards, state.collection, engine.today_str(ACTIVITY_TIMEZONE))
        return pages

    async def wishlist_cards(self, guild: discord.Guild, state: MemberState) -> List[Card]:
        cards = [await self._card_by_id(guild, cid) for cid in state.wishlist]
        return [c for c in cards if c is not None]

    async def wishlist_embed(self, guild: discord.Guild, state: MemberState) -> discord.Embed:
        return embeds.wishlist_embed(await self.wishlist_cards(guild, state), state.wish_pings_off)

    async def toggle_wish(self, guild: discord.Guild, member: discord.Member, card_id: int) -> str:
        """Add a card to (or take it off) a member's wishlist. Returns the reply."""
        async with self._get_claim_lock(guild.id):
            card = await self._card_by_id(guild, card_id)
            if card is None:
                return "That card is no longer in the pool."
            state = await self._member_state(member)
            if card_id in state.wishlist:
                state.wishlist.remove(card_id)
                message = f"Took **{card.name}** off your wishlist."
            elif state.owns(card_id):
                return f"You already own **{card.name}**."
            elif len(state.wishlist) >= WISHLIST_MAX:
                return f"Your wishlist is full ({WISHLIST_MAX}). Remove one in the Wishlist tab of `.card` first."
            else:
                state.wishlist.append(card_id)
                message = f"Added **{card.name}** to your wishlist. You'll be pinged when it drops."
            await self._save_member_state(member, state)
        return message

    async def wish_for_gap(self, member, wanted):
        """An add-only action. A stale preview must never remove an existing wish."""
        guild = member.guild
        async with self._get_claim_lock(guild.id):
            state = await self._member_state(member)
            if not finish_set.gap(await self._pool_cards(guild), state, wanted):
                return "Your set changed. Open Sets again.", False
            if wanted in state.wishlist:
                return "Already on your wishlist.", True
            if len(state.wishlist) >= WISHLIST_MAX:
                return f"Your wishlist is full ({WISHLIST_MAX}). Remove a card from Wishlist first.", False
            state.wishlist.append(wanted)
            await self._save_member_state(member, state)
            return "Added to your wishlist.", True

    async def set_wish_pings(self, member: discord.Member, off: bool) -> None:
        async with self._get_claim_lock(member.guild.id):
            state = await self._member_state(member)
            state.wish_pings_off = off
            await self._save_member_state(member, state)

    async def remove_wishes(self, member: discord.Member, card_ids) -> None:
        async with self._get_claim_lock(member.guild.id):
            state = await self._member_state(member)
            state.wishlist = [c for c in state.wishlist if c not in set(card_ids)]
            await self._save_member_state(member, state)

    async def toggle_showcase(self, guild: discord.Guild, member: discord.Member, card_id: int) -> str:
        async with self._get_claim_lock(guild.id):
            card = await self._card_by_id(guild, card_id)
            if card is None:
                return "That card is no longer in the pool."
            state = await self._member_state(member)
            if card_id in state.showcase_card_ids:
                state.showcase_card_ids.remove(card_id)
                message = f"Removed **{card.name}** from your showcase."
            elif not state.owns(card_id):
                return "You don't own that card."
            elif len(state.showcase_card_ids) >= MAX_SHOWCASE_SLOTS:
                return f"Your showcase is full ({MAX_SHOWCASE_SLOTS} slots). Remove one first."
            else:
                state.showcase_card_ids.append(card_id)
                message = f"Added **{card.name}** to your showcase ({len(state.showcase_card_ids)}/{MAX_SHOWCASE_SLOTS})."
            await self._save_member_state(member, state)
        return message

    @card.group(name="showcase", invoke_without_command=True)
    @commands.guild_only()
    async def card_showcase(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        """View your showcase slots (shown larger, up top, in your gallery),
        or another member's with `.card showcase @member`.
        Add or remove a card with `.card showcase add <id>` / `.card showcase remove <id>`,
        or the showcase button on its `.card find` page."""
        target = member or ctx.author
        state = await self._member_state(target)
        whose = "Your" if target.id == ctx.author.id else f"{target.display_name}'s"
        tier_line = await self._tier_breakdown_line(ctx.guild, state.collection)

        if not state.showcase_card_ids:
            if target.id == ctx.author.id:
                msg = f"No showcase cards set yet. Add up to {MAX_SHOWCASE_SLOTS} with the showcase button on a card's `.card find` page."
            else:
                msg = f"{whose} showcase is empty."
            if tier_line:
                msg += f"\n{tier_line}"
            await ctx.send(msg)
            return

        quantities = Counter(state.collection)
        entries = []
        for card_id in state.showcase_card_ids:
            card = await self._card_by_id(ctx.guild, card_id)
            image_bytes = self._read_card_image(ctx.guild, card_id)
            if card is None or image_bytes is None:
                continue
            entries.append((card, image_bytes))

        # list IDs/names in the caption too, not just the "#<id>" badge
        # baked into each tile -- a copy-pasteable line beats squinting at
        # the picture when all you want is the number for `.card showcase
        # add/remove` or `.card give`
        id_list = ", ".join(f"`{c.card_id}` {c.name}" for c, _ in entries)
        caption = f"{whose} showcase ({len(entries)}/{MAX_SHOWCASE_SLOTS}): {id_list}"
        if tier_line:
            caption += f"\n{tier_line}"

        if not entries:
            # every showcased card's art is missing -- fall back to the old
            # plain-text listing rather than sending nothing at all
            lines = [f"`{cid}` — (unknown)" for cid in state.showcase_card_ids]
            await ctx.send(caption + "\n" + "\n".join(lines))
            return

        finishes = {cid: state.finish_of(cid) for cid in state.showcase_card_ids}
        showcase_img = await asyncio.to_thread(
            imagegen.render_showcase, entries, quantities=quantities, finishes=finishes, animate=True
        )
        name = "showcase.gif" if imagegen.is_gif(showcase_img) else "showcase.png"
        await ctx.send(content=caption, file=discord.File(showcase_img, filename=name))

    async def _showcase_batch(self, ctx: commands.Context, raw: str, adding: bool) -> None:
        """Shared body of `.card showcase add|remove`: one or many ids, comma or space separated."""
        ids, bad = [], []
        for part in re.split(r"[,\s]+", raw.strip()):
            if not part:
                continue
            part = part.lstrip("#")
            if part.isdigit():
                if int(part) not in ids:
                    ids.append(int(part))
            else:
                bad.append(part)
        if not ids:
            verb = "add" if adding else "remove"
            await ctx.send(f"Give me card IDs, e.g. `.card showcase {verb} 111,123,167`.")
            return
        if len(ids) > 20:
            await ctx.send("That's a lot -- 20 cards at a time at most.")
            return
        lines = []
        for card_id in ids:
            state = await self._member_state(ctx.author)
            on_it = card_id in state.showcase_card_ids
            if adding and on_it:
                lines.append(f"`{card_id}`: already in your showcase.")
            elif not adding and not on_it:
                lines.append(f"`{card_id}`: isn't in your showcase.")
            else:
                lines.append(f"`{card_id}`: {await self.toggle_showcase(ctx.guild, ctx.author, card_id)}")
        if bad:
            lines.append("Skipped (not card IDs): " + ", ".join(f"`{b}`" for b in bad[:10]))
        await ctx.send("\n".join(lines)[:1900], allowed_mentions=discord.AllowedMentions.none())

    @card_showcase.command(name="add")
    @commands.guild_only()
    async def card_showcase_add(self, ctx: commands.Context, *, card_ids: str):
        """Put cards you own in your showcase: `.card showcase add 111` or `add 111,123,167`."""
        await self._showcase_batch(ctx, card_ids, adding=True)

    @card_showcase.command(name="remove")
    @commands.guild_only()
    async def card_showcase_remove(self, ctx: commands.Context, *, card_ids: str):
        """Take cards out of your showcase: `.card showcase remove 111` or `remove 111,123,167`."""
        await self._showcase_batch(ctx, card_ids, adding=False)

    # -- find: search the pool, open a card -------------------------------

    @staticmethod
    def _card_line(card: Card) -> str:
        series = f" ({card.series})" if card.series else ""
        text = f"{card.name}{series}".replace("`", "'")
        if len(text) > 100:  # keep a 15-line list safely under Discord's 2000-char message cap
            text = text[:99] + "…"
        return f"`{card.card_id}` {card.rarity} — {text}"

    async def _is_pool_admin(self, member: discord.Member) -> bool:
        perms = getattr(member, "guild_permissions", None)
        if perms is not None and (perms.manage_guild or perms.administrator):
            return True
        is_admin = getattr(self.bot, "is_admin", None)
        return bool(is_admin is not None and await is_admin(member))

    async def _is_pool_staff(self, member: discord.Member) -> bool:
        if await self._is_pool_admin(member):
            return True
        is_mod = getattr(self.bot, "is_mod", None)
        return bool(is_mod is not None and await is_mod(member))

    async def search_pool(self, guild: discord.Guild, member: discord.Member, query: str, scope: str) -> List[Card]:
        """Search the pool or the member's own collection. Seasonal cards stay
        discoverable after retirement so members can find spares to trade for.
        Other retired cards are visible only to owners and staff."""
        state = await self._member_state(member)
        owned = set(state.collection)
        pool = await self._pool_cards(guild)
        if scope == "mine":
            pool = [c for c in pool if c.card_id in owned]
        elif not await self._is_pool_staff(member):
            pool = [c for c in pool if not c.retired or c.limited_until or c.card_id in owned]
        pool = [c for c in pool if storage.card_image_exists(self.data_path, guild.id, c.card_id)]
        text = query.strip().lstrip("#").strip()
        if text.isdigit():
            by_id = [c for c in pool if c.card_id == int(text)]
            if by_id:
                return by_id
        matches = engine.search_cards(pool, text)
        exact = [c for c in matches if engine.fold_text(c.name) == engine.fold_text(text)]
        return exact if len(exact) == 1 else matches

    async def card_detail(self, guild: discord.Guild, member: discord.Member, card: Card):
        """Build the card detail and return it with art, counts and the viewer's state."""
        everyone = await self.config.all_members(guild)
        owner_ids = [mid for mid, data in everyone.items() if card.card_id in data.get("collection", [])]
        spare_ids = [mid for mid in owner_ids
                     if mid != member.id and everyone[mid].get("collection", []).count(card.card_id) >= MAX_COPIES_KEPT
                     and guild.get_member(mid) is not None]
        mentions = []
        for member_id in owner_ids[:10]:
            owner = guild.get_member(member_id)
            mentions.append(owner.mention if owner is not None else f"<@{member_id}>")
        state = await self._member_state(member)
        quantity = state.collection.count(card.card_id)
        finish = state.finish_of(card.card_id)
        embed = embeds.card_info_embed(card, len(owner_ids), mentions)
        image_bytes = self._read_card_image(guild, card.card_id)
        file = None
        if image_bytes is not None:
            file = await self.render_card_file(guild, card, image_bytes, max(1, quantity), finish, name="card_info")
            embed.set_image(url=f"attachment://{file.filename}")
        if quantity:
            owned = f"You own **{quantity}**" + (" (a tradeable spare)" if quantity > 1 else "")
            if finish:
                owned += f" · ✨ {imagegen.finish_name(finish).title()}"
            embed.add_field(name="You", value=owned, inline=True)
        elif card.card_id in state.wishlist:
            embed.add_field(name="You", value="★ On your wishlist", inline=True)
        if spare_ids and quantity < MAX_COPIES_KEPT:
            shown = ", ".join(f"<@{mid}>" for mid in spare_ids[:8])
            more = f" +{len(spare_ids) - 8} more" if len(spare_ids) > 8 else ""
            embed.add_field(name="Spares to trade for", value=f"{shown}{more}\nAsk them with `.card trade @member`.",
                            inline=False)
        wisher_ids = sorted(mid for mid, data in everyone.items()
                            if card.card_id in data.get("wishlist", []) and guild.get_member(mid) is not None)
        if wisher_ids:
            shown = ", ".join(f"<@{mid}>" for mid in wisher_ids[:WISHLIST_NAMES_MAX])
            remaining = len(wisher_ids) - WISHLIST_NAMES_MAX
            more = f" +{remaining} more" if remaining > 0 else ""
            embed.add_field(name="Wishlisted by", value=f"{shown}{more}", inline=False)
        return embed, file, quantity, len(owner_ids), state

    @card.command(name="find", aliases=["search", "info", "show", "pool", "poolsearch"])
    @commands.guild_only()
    async def card_find(self, ctx: commands.Context, *, query: str = ""):
        """Search the pool by name, series or ID to see art, rarity, owners and wishlists.

        Open a card to wishlist or showcase it, or request a card missing from the pool.
        Staff can edit a card from its page or run this without a query to review and delete cards.
        """
        if not query.strip():
            if not await self._is_pool_staff(ctx.author):
                await ctx.send("Search by name, series or ID with `.card find <query>`.")
                return
            view = PoolCleanupView(self, ctx.author)
            self._collection_views.add(view)
            await view.start(ctx.send)
            return
        await self._bump_stats(ctx.guild, find_searches=1)
        view = views.FindView(self, ctx.author, query.strip())
        self._collection_views.add(view)
        await view.start(ctx)

    @card.group(name="duplicates", invoke_without_command=True)
    @commands.guild_only()
    async def card_duplicates(self, ctx: commands.Context):
        """Staff only. Preview all zero-owned duplicate cards eligible for bulk deletion."""
        try:
            plan = await deletion.preview_unowned_duplicates(self, ctx.guild, ctx.author)
        except PanelError as exc:
            await ctx.send(str(exc))
            return

        now = time.monotonic()
        self._duplicate_previews = {key: pending for key, pending in self._duplicate_previews.items() if pending[0] > now}
        key = (ctx.guild.id, ctx.channel.id, ctx.author.id)
        self._duplicate_previews.pop(key, None)
        count = len(plan.cards)
        if not count:
            await ctx.send("No zero-owned duplicates are eligible for deletion.")
            return

        code = secrets.token_hex(4)
        self._duplicate_previews[key] = (now + 300, code, plan)
        prefix = getattr(ctx, "clean_prefix", ".")
        report = discord.File(io.BytesIO(plan.report().encode()), filename="duplicate-card-cleanup.txt")
        await ctx.send(
            f"Preview: **{count}** zero-owned duplicate card{'s' if count != 1 else ''} can be deleted. "
            "Owned, wishlisted, showcased and upgraded versions stay. If there are none, the newest active "
            "version stays, or the newest retired version if the whole group is retired.\n"
            f"Review the attached list, then run `{prefix}card duplicates confirm {code}` here within 5 minutes "
            "to delete these cards permanently.",
            file=report,
        )

    @card_duplicates.command(name="confirm")
    @commands.guild_only()
    async def card_duplicates_confirm(self, ctx: commands.Context, code: str):
        """Confirm the exact bulk deletion preview you generated in this channel."""
        key = (ctx.guild.id, ctx.channel.id, ctx.author.id)
        pending = self._duplicate_previews.get(key)
        if pending is None or pending[0] <= time.monotonic() or pending[1] != code.casefold():
            prefix = getattr(ctx, "clean_prefix", ".")
            await ctx.send(f"No valid preview for that code. Run `{prefix}card duplicates` first.")
            return
        del self._duplicate_previews[key]
        plan = pending[2]
        try:
            done = await deletion.confirm(self, ctx.guild, ctx.author, plan)
        except PanelError as exc:
            await ctx.send(str(exc))
            return
        count = len(plan.cards)
        reply = f"Deleted {count} zero-owned duplicate card{'s' if count != 1 else ''} from the pool."
        if not done:
            reply += " Some cleanup is pending and will retry automatically."
        await ctx.send(reply)

    async def pool_grid_png(self, guild: discord.Guild, cards: List[Card], owned_ids) -> bytes:
        """The picture view of a page of `.card find` results: a numbered grid of the cards' art, as PNG bytes."""
        entries = await asyncio.to_thread(lambda: [(c, self._read_card_image(guild, c.card_id)) for c in cards])
        buf = await asyncio.to_thread(imagegen.render_pool_grid, entries, list(owned_ids))
        return buf.getvalue()

    # -- daily ------------------------------------------------------------

    @card.command(name="daily", aliases=["pull"])
    @commands.guild_only()
    async def card_daily(self, ctx: commands.Context):
        """Your free card for today. Mostly commons, sometimes rares, rarely epics,
        very rarely a legendary. Every 7th day in a row is bumped up one rarity.
        The reply also has a button to buy today's pack."""
        result = await self.daily_pull(ctx.guild, ctx.author)
        ctx.play_outcome = "no claim" if isinstance(result, str) else "confirmed"
        private = getattr(ctx, "reply_privately", None)
        pack_view = await self.pack_menu(ctx.author, reveal_channel=ctx.channel if private else None)
        pack_price = pack_view.price if pack_view else None
        extra_pack = pack_view.extra if pack_view else False
        extra = {"view": pack_view} if pack_view is not None else {}
        if isinstance(result, str):
            if extra_pack and pack_price is not None:
                result += f"\nToday’s regular pack was used. Extra Regular Pack available for {pack_price:,} wondercoin."
            elif pack_price is not None:
                result += f"\nToday's regular pack is still waiting: {PACK_SIZE} cards, one guaranteed rare or better."
            sent = await (private or ctx.send)(result, **extra)
            if pack_view is not None:
                pack_view.message = sent
            return
        card, outcome, price, streak, bonus, set_done = result
        await self._bump_stats(ctx.guild, **{"pull_via_hub" if private else "pull_via_typed": 1})
        # The pull itself (and a finished set, which is worth a cheer) is the public part. Everything else is a
        # short status line and one footer line; when the hub runs this they go to the clicker privately.
        public = [f"\U0001f3b4 {ctx.author.mention} pulled **{card.name}**"
                  + (f" ({card.display_series})" if card.display_series else "") + f" · **{card.rarity}** · `#{card.card_id}`"]
        if set_done is not None:
            public.append(f"\U0001f3c6 Set complete: **{set_done[0]}**! +{set_done[1]:,} wondercoin.")
        status = []
        if outcome in ("duplicate", "sell_token"):
            full = await self._take_dup_tip(ctx.guild, ctx.author)  # the first few get the whole explanation
            if full:
                status.append("Spare copy: trade or gift it, or use it to upgrade your card." if outcome == "duplicate"
                              else self.token_note(card, price))
            elif outcome == "duplicate":
                status.append("Spare copy (tradeable)")
            else:
                status.append("Duplicate token" + (f" · sells for {price:,}" if price else ""))
            nudge = await self.upgrade_nudge(ctx.guild, await self._member_state(ctx.author), card, compact=not full)
            if nudge:
                status.append(nudge)
        footer = f"\U0001f525 {streak}-day streak"
        if bonus:
            footer += " · bonus day"
        else:
            left = DAILY_STREAK_BONUS_EVERY - (streak % DAILY_STREAK_BONUS_EVERY)
            footer += f" · bonus in {left} day{'s' if left != 1 else ''}"
        if bonus and pack_price and not extra_pack and not await self._winter_regular_pack_offer(
            ctx.guild, engine.today_str(ACTIVITY_TIMEZONE)
        ):
            footer += " · \U0001f381 pack half price"  # the button carries the price; this only flags the discount
        status.append(footer)
        rendered = None
        quantity = (await self._member_state(ctx.author)).collection.count(card.card_id)
        try:
            image_bytes = self._read_card_image(ctx.guild, card.card_id)
            if image_bytes is not None:
                rendered = await asyncio.to_thread(imagegen.render_thumb, card, image_bytes, quantity)
        except Exception:
            log.exception("cardcollect: couldn't render daily card %s in guild %s", card.card_id, ctx.guild.id)
        if private:
            try:
                await self._send_daily_post(ctx, public, rendered)
            except discord.HTTPException:
                log.warning("cardcollect: couldn't post daily pull in channel %s", ctx.channel.id, exc_info=True)
                status = public + status
            try:
                sent = await private("\n".join(status), **extra)
            except discord.HTTPException:
                log.warning("cardcollect: couldn't send %s the private pull details; posting them instead",
                            getattr(ctx.author, "id", "?"), exc_info=True)
                sent = await self._send_daily_post(ctx, status, **extra)
        else:
            sent = await self._send_daily_post(ctx, public + status, rendered, **extra)
        if pack_view is not None:
            pack_view.message = sent

    @staticmethod
    async def _send_daily_post(ctx, lines, rendered=None, **kwargs):
        content = "\n".join(lines)
        kwargs["allowed_mentions"] = discord.AllowedMentions.none()
        if rendered is not None:
            try:
                return await ctx.send(content, file=discord.File(rendered, filename="daily.png"), **kwargs)
            except discord.HTTPException as exc:
                if exc.status not in (403, 413):
                    raise
        return await ctx.send(content, **kwargs)

    async def daily_pull(self, guild: discord.Guild, member: discord.Member):
        """Do one `.card daily` pull. Returns an error string, or
        (card, outcome, sell_price_or_None, streak, was_bonus_day, set_done_or_None)."""
        async with self._get_claim_lock(guild.id):  # same lock as the draw: one write to a member at a time
            today = engine.today_str(ACTIVITY_TIMEZONE)
            state = await self._member_state(member)
            can_pull, streak = engine.daily_streak(state.daily_pull_date, state.daily_streak, today)
            if not can_pull:
                return ("You've already pulled today. Next pull at midnight Pacific "
                        f"(streak: {state.daily_streak} day{'s' if state.daily_streak != 1 else ''}).")
            conf = self.config.guild(guild)
            bonus = engine.is_bonus_day(streak, DAILY_STREAK_BONUS_EVERY)
            weights = await conf.daily_weights()
            pool, boosts = await self._weighted_pool(guild)
            card = engine.roll_daily(pool, weights, bonus, boosts=boosts)
            if card is None:
                return "The card pool is empty right now, so there's nothing to pull."
            outcome, price = self._grant_card(state, card, await conf.sell_prices())
            set_done = await self._complete_set(guild, member, state, card, outcome)
            state.daily_pull_date, state.daily_streak = today, streak
            await self._save_member_state(member, state)
        await self._bump_stats(guild, daily_pull_date=today)
        self.bot.dispatch("wonderland_quest", member, "card", 1)   # daily quests (wonderland)
        return card, outcome, price, streak, bonus, set_done

    async def reward_card(self, guild: discord.Guild, member: discord.Member, max_rarity: str = "epic"):
        """A card given as a prize by another cog (a boss kill, say). Rolled with the daily pull odds but never
        above `max_rarity`; goes through the same copy limit (a duplicate token), set bonuses and set roles as any
        other card. Returns {"card", "outcome", "price", "set_done"}, or None when nothing could be given."""
        if max_rarity not in TIERS or getattr(member, "bot", False):
            return None
        allowed = set(TIERS[:TIERS.index(max_rarity) + 1])
        async with self._get_claim_lock(guild.id):
            conf = self.config.guild(guild)
            weights = {t: w for t, w in (await conf.daily_weights()).items() if t in allowed}
            if not any(weights.values()):
                weights = {t: 1 for t in allowed}
            pool, boosts = await self._weighted_pool(guild)
            pool = [c for c in pool if c.rarity in allowed]
            card = engine.roll_daily(pool, weights, False, rng=self._rng, boosts=boosts)
            if card is None or card.rarity not in allowed:
                return None
            state = await self._member_state(member)
            outcome, price = self._grant_card(state, card, await conf.sell_prices())
            set_done = await self._complete_set(guild, member, state, card, outcome)
            await self._save_member_state(member, state)
        await self._bump_stats(guild, prize_cards=1)
        return {"card": card, "outcome": outcome, "price": price, "set_done": set_done}

    async def whosthat_round(self, guild: discord.Guild, rarities=("epic", "legendary"), widths=whosthat_art.DEFAULT_STAGES,
                             no_repeat: int = 40, record: bool = True) -> Optional[dict]:
        """A card for minigamehub's "Who's that?" drop: a random active card of these rarities that has art on disk
        and wasn't used in the last `no_repeat` rounds (the window shrinks if the pool is smaller than that).
        Returns {"card_id", "name", "series", "rarity", "stages": [png bytes], "reveal": png bytes}, or None.
        `record=False` (a `.mgh test`) leaves the no-repeat list alone."""
        cards = [c for c in await self._rollable_pool_cards(guild)
                 if c.rarity in rarities and storage.card_image_exists(self.data_path, guild.id, c.card_id)]
        if not cards:
            return None
        recent = list(await self.config.guild(guild).whosthat_recent())
        window = min(no_repeat, max(0, len(cards) - 1))
        blocked = set(recent[-window:]) if window else set()
        rng = self._rng or random
        candidates = [c for c in cards if c.card_id not in blocked] or cards
        for card in rng.sample(candidates, len(candidates)):
            art = storage.read_card_image(self.data_path, guild.id, card.card_id)
            try:
                frames = await asyncio.to_thread(whosthat_art.stages, art, widths)
                clear = await asyncio.to_thread(whosthat_art.reveal, art)
            except Exception:
                log.warning("cardcollect: Who's that? skipped card %s, its art wouldn't load", card.card_id, exc_info=True)
                continue
            if record:
                recent = [cid for cid in recent if cid != card.card_id] + [card.card_id]
                await self.config.guild(guild).whosthat_recent.set(recent[-max(no_repeat, 1):])
            return {"card_id": card.card_id, "name": card.name, "series": card.display_series, "rarity": card.rarity,
                    "stages": frames, "reveal": clear}
        return None

    # -- finishes and upgrades ------------------------------------------------

    async def render_card_file(
        self, guild: discord.Guild, card: Card, image_bytes: bytes, quantity: int = 1, finish: int = 0, name: str = "card"
    ) -> discord.File:
        """One card as an attachment: a PNG, or for an animated finish a GIF
        (rendered once, then reused from the render cache)."""
        if not imagegen.is_animated(finish):
            buf = await asyncio.to_thread(imagegen.render_single, card, image_bytes, quantity, finish)
            return discord.File(buf, filename=f"{name}.png")
        art_key = storage.art_fingerprint(image_bytes)
        # everything drawn on the card besides the art: change any of it and the render is redone
        plate = repr((card.name, card.display_series, card.rarity))
        variant = f"f{finish}-q{quantity}-{storage.art_fingerprint(plate.encode())[:6]}-{COG_VERSION}"
        data = storage.read_render_cache(self.data_path, guild.id, card.card_id, art_key, variant)
        if data is None:
            buf = await asyncio.to_thread(imagegen.render_single, card, image_bytes, quantity, finish, True)
            data = buf.getvalue()
            try:
                if storage.card_image_exists(self.data_path, guild.id, card.card_id):
                    storage.write_render_cache(self.data_path, guild.id, card.card_id, art_key, variant, data)
            except OSError:
                log.warning("cardcollect: couldn't cache an animated card render", exc_info=True)
        return discord.File(io.BytesIO(data), filename=f"{name}.gif")

    async def upgrade_preview(self, guild: discord.Guild, member: discord.Member, card_id: int) -> dict:
        """engine.upgrade_plan for this member's copy of a card, as it stands now."""
        state = await self._member_state(member)
        costs = await self.config.guild(guild).upgrade_costs()
        return engine.upgrade_plan(state.collection, state.sell_tokens, card_id, state.finish_of(card_id), costs)

    async def upgrade_card(self, guild: discord.Guild, member: discord.Member, card_id: int):
        """Upgrade a member's copy of a card to the next finish, spending the
        duplicates and wondercoin it costs. Returns an error string, or the plan
        that was carried out (see engine.upgrade_plan)."""
        async with self._get_claim_lock(guild.id):
            card = await self._card_by_id(guild, card_id)
            if card is None:
                return "That card is no longer in the pool."
            state = await self._member_state(member)
            costs = await self.config.guild(guild).upgrade_costs()
            plan = engine.upgrade_plan(state.collection, state.sell_tokens, card_id, state.finish_of(card_id), costs)
            if not plan["ok"]:
                return plan["reason"]
            coins = plan["coins"]
            try:
                if coins and not await bank.can_spend(member, coins):
                    balance = await bank.get_balance(member)
                    return f"{plan['finish'].title()} costs **{coins:,}** wondercoin and you have **{balance:,}**."
                if coins:
                    await bank.withdraw_credits(member, coins)
            except ValueError:
                return f"{plan['finish'].title()} costs **{coins:,}** wondercoin and you don't have enough."
            try:
                spend = set(plan["token_ids"])
                state.sell_tokens = [t for t in state.sell_tokens if t.token_id not in spend]
                for _ in range(plan["spares"]):
                    state.collection.remove(card_id)
                state.finishes[card_id] = plan["level"]
                await self._save_member_state(member, state)
            except Exception:
                log.exception("cardcollect: an upgrade failed for %s; refunding", member.id)
                if coins:
                    await bank.deposit_credits(member, coins)
                return "Something went wrong with that upgrade. You were refunded."
        await self._bump_stats(guild, upgrades=1, coin_upgrades=plan["coins"])
        return plan

    async def announce_upgrade(self, channel, member: discord.Member, card: Card, level: int):
        """Show off a freshly upgraded card where the upgrade was done."""
        image_bytes = self._read_card_image(member.guild, card.card_id)
        text = f"✨ {member.mention} upgraded **{card.name}** to **{imagegen.finish_name(level).title()}**!"
        kwargs = {"content": text, "allowed_mentions": discord.AllowedMentions.none()}
        if image_bytes is not None:
            state = await self._member_state(member)
            kwargs["file"] = await self.render_card_file(
                member.guild, card, image_bytes, max(1, state.collection.count(card.card_id)), level, name="upgrade"
            )
        await self._post_to_channel(channel, **kwargs)

    # -- daily pack -------------------------------------------------------

    async def _weighted_pool(
        self, guild: discord.Guild, *, seasonal_boost: float = winter.BOOST
    ) -> Tuple[List[Card], Dict[int, float]]:
        """Use one fresh pool snapshot for draw eligibility and within-tier weights."""
        featured = await self.featured_series(guild)
        pool = await self._rollable_pool_cards(guild)
        return pool, engine.roll_boosts(pool, featured, FEATURED_BOOST, seasonal_boost)

    # -- weekly featured series ------------------------------------------------

    async def featured_series(self, guild: discord.Guild, force_new: bool = False) -> Optional[str]:
        """This week's featured series (its series key), picking and announcing
        a new one the first time it's needed in a new week (Monday, Pacific).
        None when the feature is off or there are no sets."""
        conf = self.config.guild(guild)
        week = engine.week_start(engine.today_str(ACTIVITY_TIMEZONE))
        if not await conf.featured_enabled():
            self._featured_week[guild.id] = week  # nothing to pick: don't re-check on every message this week
            return None
        lock = self._featured_locks.setdefault(guild.id, asyncio.Lock())
        announce = None
        async with lock:
            featured = await conf.featured()
            if featured.get("week") == week and not force_new:
                self._featured_week[guild.id] = week
                return featured.get("series") or None
            sets = engine.build_sets([card for card in await self._rollable_pool_cards(guild) if not card.limited_until])
            history = list(featured.get("history", []))
            series = engine.pick_featured(sets, history, rng=self._rng)
            if series:
                history = (history + [series])[-FEATURED_HISTORY:]
                announce = (series, sets[series])
            await conf.featured.set({"week": week, "series": series or "", "history": history})
            self._featured_week[guild.id] = week
        if announce is not None:
            await self._announce_featured(guild, *announce)
        return announce[0] if announce else None

    async def _announce_featured(self, guild: discord.Guild, series: str, cards: List[Card]):
        channel_id = await self.config.guild(guild).channel_id()
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is None:
            return
        title = cards[0].display_series or series
        await self._post_to_channel(
            channel,
            content=(f"\U0001f31f **This week's featured series: {discord.utils.escape_markdown(title)}** "
                     f"({len(cards)} cards). Its cards are {FEATURED_BOOST:g}x as likely in drops, daily pulls "
                     "and packs until Monday."),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _maybe_roll_featured(self, guild: discord.Guild):
        """Cheap per-message check: only touches Config once the week changes."""
        week = engine.week_start(engine.today_str(ACTIVITY_TIMEZONE))
        if self._featured_week.get(guild.id) != week:
            try:
                await self.featured_series(guild)
            except Exception:
                log.exception("cardcollect: picking the featured series failed")

    async def pack_menu(self, member, *, reveal_channel=None):
        guild = member.guild
        price = await self.pack_offer(guild, member)
        extra = await self.next_pack_is_extra(guild, member)
        winter_price = await self.winter_pack_offer(guild, member)
        today = engine.today_str(ACTIVITY_TIMEZONE)
        conf = self.config.guild(guild)
        regular_status = winter_status = None
        if await self._winter_regular_pack_offer(guild, today) and await conf.packs_enabled():
            if price is None:
                regular_status = "used today"
            if winter_price is None:
                state = await self._member_state(member)
                if state.winter_pack_date == today:
                    winter_status = "used today"
                elif await conf.winter_published():
                    winter_status = "unavailable"
                else:
                    winter_status = "opens at launch"
        if price is None and winter_price is None and not regular_status and not winter_status:
            return None
        return views.PackView(self, member, price, reveal_channel=reveal_channel, extra=extra,
                              winter_price=winter_price, regular_status=regular_status,
                              winter_status=winter_status)

    async def pack_offer(self, guild: discord.Guild, member: discord.Member) -> Optional[int]:
        """The price of the next pack this member can buy (today's pack, then
        the extras), else None (packs off, or today's limit reached)."""
        conf = self.config.guild(guild)
        if not await conf.packs_enabled():
            return None
        state = await self._member_state(member)
        today = engine.today_str(ACTIVITY_TIMEZONE)
        if state.pack_date == today:
            if await self.extra_packs_left(guild, state, today) <= 0:
                return None
            return await self._extra_pack_price(guild, today)
        return await self._regular_pack_price(guild, state, today)

    async def extra_packs_left(self, guild: discord.Guild, state: MemberState, today: str) -> int:
        used = state.extra_packs_today if state.extra_pack_date == today else 0
        cap = 1 if await self._winter_regular_pack_offer(guild, today) else int(await self.config.guild(guild).extra_pack_cap())
        return max(0, cap - used)

    async def _extra_pack_price(self, guild, today: str) -> int:
        if await self._winter_regular_pack_offer(guild, today):
            return winter.EXTRA_PACK_PRICE
        return int(await self.config.guild(guild).extra_pack_price())

    async def _winter_regular_pack_offer(self, guild: discord.Guild, today: str) -> bool:
        return today < winter.RETIRE_ON and (
            guild.id == winter.WONDERLAND_GUILD_ID or await self.config.guild(guild).winter_published()
        )

    async def next_pack_is_extra(self, guild: discord.Guild, member: discord.Member) -> bool:
        state = await self._member_state(member)
        return state.pack_date == engine.today_str(ACTIVITY_TIMEZONE)

    @staticmethod
    def streak_pack_day(state: MemberState, today: str) -> bool:
        """Today's daily pull was a streak bonus day (every 7th in a row): today's pack is half price."""
        return state.daily_pull_date == today and engine.is_bonus_day(state.daily_streak, DAILY_STREAK_BONUS_EVERY)

    def _pack_price_for(self, price: int, state: MemberState, today: str) -> int:
        return price // 2 if self.streak_pack_day(state, today) else price

    async def _regular_pack_price(self, guild: discord.Guild, state: MemberState, today: str) -> int:
        if await self._winter_regular_pack_offer(guild, today):
            return winter.REGULAR_PACK_PRICE
        price = int(await self.config.guild(guild).pack_price())
        return self._pack_price_for(price, state, today)

    async def open_pack(self, guild: discord.Guild, member: discord.Member, *, expected_price: Optional[int] = None):
        """Buy and open today's pack. Returns an error string, or a dict:
        price, entries [(card, outcome, sell price or None)], set_lines, pity_used
        (the guaranteed card was epic+ because of pity), pity (packs in a row
        without an epic+ after this one)."""
        return await self._buy_pack(guild, member, member, expected_price=expected_price)

    async def winter_pack_offer(self, guild: discord.Guild, member: discord.Member) -> Optional[int]:
        if winter.ended() or not await self.config.guild(guild).packs_enabled():
            return None
        state = await self._member_state(member)
        pool = await self._rollable_pool_cards(guild)
        today = engine.today_str(ACTIVITY_TIMEZONE)
        if today < winter.RETIRE_ON and state.winter_pack_date != today and sum(map(winter.is_winter, pool)) >= PACK_SIZE:
            return winter.PACK_PRICE
        return None

    async def open_winter_pack(self, guild: discord.Guild, member: discord.Member):
        return await self._buy_pack(guild, member, member, winter_pack=True)

    async def gift_pack(self, guild: discord.Guild, buyer: discord.Member, recipient: discord.Member,
                        *, expected_price: Optional[int] = None):
        """Spend today's pack on someone else: the buyer pays (and uses up their
        pack for the day), the recipient gets the cards. Pack pity is neither's
        to use or build here. Same results as open_pack, plus "gifted_by"."""
        if recipient.id == buyer.id:
            return "That's just opening your own pack."
        if getattr(recipient, "bot", False):
            return "Bots don't collect cards."
        return await self._buy_pack(guild, buyer, recipient, expected_price=expected_price)

    async def open_bonus_pack(self, guild: discord.Guild, member: discord.Member, price: int = 0):
        """A pack that is not today's pack: another cog earned it (a daily-quest streak prize, a full set). It does
        not use up or need the daily pack slot, costs `price` (0 = free), guarantees a rare, and leaves pack pity
        alone. Same result as open_pack, plus "bonus": True."""
        return await self._buy_pack(guild, member, member, bonus_price=max(0, int(price)))

    async def _buy_pack(self, guild: discord.Guild, buyer: discord.Member, recipient: discord.Member,
                        *, bonus_price: Optional[int] = None, expected_price: Optional[int] = None,
                        winter_pack: bool = False):
        conf = self.config.guild(guild)
        if not await conf.packs_enabled():
            return "Packs are turned off right now."
        bonus = bonus_price is not None
        gift = recipient.id != buyer.id
        async with self._get_claim_lock(guild.id):
            today = engine.today_str(ACTIVITY_TIMEZONE)
            buyer_state = await self._member_state(buyer)
            if winter_pack:
                if today >= winter.RETIRE_ON:
                    return "Winter Pack sales ended at midnight Pacific on January 15."
                if buyer_state.winter_pack_date == today:
                    return "You've already opened today's Winter Pack. More at midnight Pacific."
            extra = not (bonus or winter_pack) and buyer_state.pack_date == today
            if extra:
                if gift:
                    return "You've already used today's pack. Only today's first pack can be gifted."
                if await self.extra_packs_left(guild, buyer_state, today) <= 0:
                    if await self._winter_regular_pack_offer(guild, today):
                        return "You've already used today's Extra Regular Pack. More at midnight Pacific."
                    return "You've already used today's pack and any extras. More at midnight Pacific."
            state = await self._member_state(recipient) if gift else buyer_state
            available = await self._rollable_pool_cards(guild)
            if winter_pack and sum(map(winter.is_winter, available)) < PACK_SIZE:
                return "Winter Packs are unavailable right now."
            if not available:
                return "The card pool is empty right now, so there's nothing to open."
            if winter_pack:
                price = winter.PACK_PRICE
            elif bonus:
                price = bonus_price
            elif extra:
                price = await self._extra_pack_price(guild, today)
            else:
                price = await self._regular_pack_price(guild, buyer_state, today)
            if expected_price is not None and price != expected_price:
                # an old button or confirm: never charge more than what was shown
                return f"The price changed to **{price:,}** wondercoin. Run `.card daily` again."
            try:
                if price > 0 and not await bank.can_spend(buyer, price):
                    balance = await bank.get_balance(buyer)
                    return f"A pack costs **{price:,}** wondercoin and you have **{balance:,}**."
                if winter_pack and winter.ended():
                    return "Winter Pack sales ended at midnight Pacific on January 15."
                if price > 0:
                    await bank.withdraw_credits(buyer, price)
            except ValueError:
                return f"A pack costs **{price:,}** wondercoin and you don't have enough."
            try:
                own = not (gift or bonus or winter_pack)
                floor = engine.pack_floor(state.pack_pity, PACK_PITY_AFTER) if own else "rare"
                if own and state.legendary_pity >= LEGENDARY_PITY_AFTER:
                    floor = "legendary"
                weights = await conf.daily_weights()
                if winter_pack:
                    pool = [card for card in await self._rollable_pool_cards(guild) if winter.is_winter(card)]
                    today = engine.today_str(ACTIVITY_TIMEZONE)
                    if today >= winter.RETIRE_ON or len(pool) < PACK_SIZE:
                        raise winter.SalesClosed
                    floor, boosts = "common", {}
                else:
                    pool, boosts = await self._weighted_pool(guild)
                if not pool:
                    raise RuntimeError("The card pool became empty while opening a pack")
                cards = engine.roll_pack(
                    pool, weights, PACK_SIZE, floor, rng=self._rng, boosts=boosts,
                    owned=() if winter_pack else set(state.collection),
                )
                sell_prices = await conf.sell_prices()
                entries, set_lines = [], []
                for card in cards:
                    outcome, sell = self._grant_card(state, card, sell_prices)
                    entries.append((card, outcome, sell))
                    done = await self._complete_set(guild, recipient, state, card, outcome)
                    if done is not None:
                        who = f"{recipient.mention} completed" if gift else "Set complete:"
                        set_lines.append(f"\U0001f3c6 {who} **{done[0]}**! +{done[1]:,} wondercoin.")
                if own:
                    hit = any(engine.is_epic_or_better(c.rarity) for c in cards)
                    state.pack_pity = 0 if hit else state.pack_pity + 1
                    legend = any(c.rarity == "legendary" for c in cards)
                    state.legendary_pity = 0 if legend else state.legendary_pity + 1
                if winter_pack:
                    buyer_state.winter_pack_date = today
                elif extra:
                    used = buyer_state.extra_packs_today if buyer_state.extra_pack_date == today else 0
                    buyer_state.extra_pack_date, buyer_state.extra_packs_today = today, used + 1
                    buyer_state.extra_packs_total += 1
                elif not bonus:
                    buyer_state.pack_date = today
                await self._save_member_state(buyer, buyer_state)
                if gift:
                    await self._save_member_state(recipient, state)
            except winter.SalesClosed:
                await bank.deposit_credits(buyer, price)
                return "Winter Pack sales are closed. Your wondercoin was refunded."
            except Exception:
                log.exception("cardcollect: a pack failed for %s; refunding", buyer.id)
                if price > 0:
                    await bank.deposit_credits(buyer, price)
                return "Something went wrong opening that pack. You were refunded."
        await self._bump_stats(guild, packs=1, coin_packs=price, **({"gift_packs": 1} if gift else {}),
                               **({"extra_packs": 1, "coin_extra_packs": price} if extra else {}),
                               **({"winter_packs": 1, "coin_winter_packs": price} if winter_pack else {}))
        extras_left = await self.extra_packs_left(guild, buyer_state, today)
        extra_price = await self._extra_pack_price(guild, today)
        offer_extra = extras_left and not (extra or winter_pack or bonus) and await self._winter_regular_pack_offer(guild, today)
        return {
            "price": price, "entries": entries, "set_lines": set_lines,
            "extra": extra, "extras_left": extras_left,
            "extra_price": extra_price, "next_price": extra_price if offer_extra else None,
            "legendary_pity_used": floor == "legendary", "legendary_pity": 0 if gift else state.legendary_pity,
            "pity_used": floor == "epic", "pity": 0 if gift else state.pack_pity,
            "gifted_by": buyer if gift else None, "bonus": bonus,
            "winter": winter_pack,
            "featured_ids": {card.card_id for card in cards if card.card_id in boosts},
        }

    async def pack_result_message(self, guild: discord.Guild, member: discord.Member, result: dict):
        """The public reveal for an opened pack: (text, file or None)."""
        giver = result.get("gifted_by")
        if giver is not None:
            lines = [f"\U0001f381 {giver.mention} gifted {member.mention} a pack!"]
        elif result.get("bonus"):
            lines = [f"\U0001f381 {member.mention} opened a quest pack:"]
        elif result.get("winter"):
            lines = [f"❄️ {member.mention} opened a Winter Pack:"]
        elif result.get("extra"):
            lines = [f"\U0001f381 {member.mention} opened an extra pack:"]
        else:
            lines = [f"\U0001f381 {member.mention} opened today's pack:"]
        for card, outcome, sell in result["entries"]:
            series = f" ({card.display_series})" if card.display_series else ""
            tag = {"new": " · **NEW**", "duplicate": " · spare copy",
                   "sell_token": f" · duplicate token (sells for {sell:,})" if sell else " · duplicate token"}.get(outcome, "")
            lines.append(f"{embeds.RARITY_EMOJI.get(card.rarity, '')} **{card.name}**{series} · {card.rarity}"
                         f" · `#{card.card_id}`{tag}")
        if giver is not None or result.get("bonus") or result.get("winter"):
            pass  # pity belongs to a member's own daily packs
        elif result["legendary_pity_used"]:
            lines.append(f"\U0001f340 Legendary pity: {LEGENDARY_PITY_AFTER} packs without one, so this one guaranteed it.")
        elif result["pity_used"]:
            lines.append(f"\U0001f340 Pack pity: {PACK_PITY_AFTER} packs without an epic, so this one guaranteed one.")
        elif result["pity"]:
            left = PACK_PITY_AFTER - result["pity"]
            lines.append(f"No epic this time. {left} more pack{'s' if left != 1 else ''} without one and the next is guaranteed.")
        lines.extend(result["set_lines"])
        if giver is None and not (result.get("bonus") or result.get("winter")):
            left = LEGENDARY_PITY_AFTER + 1 - result["legendary_pity"]
            if result["legendary_pity"]:
                lines.append(f"Legendary guaranteed within {left} pack{'s' if left != 1 else ''}.")
            if result["extras_left"]:
                lines.append(f"Extra packs left today: {result['extras_left']} at {result['extra_price']:,} "
                             "wondercoin (Daily Cards in #wondercasino).")
        if any(outcome in ("duplicate", "sell_token") for _c, outcome, _s in result["entries"]):
            state = await self._member_state(member)
            if any(outcome == "sell_token" for _c, outcome, _s in result["entries"]):
                lines.append("Duplicate tokens are for card upgrades (`.card find`), or sell them with `.card sell`.")
            who = member.mention if result.get("gifted_by") is not None else "You"
            for card in {c.card_id: c for c, outcome, _s in result["entries"] if outcome != "new"}.values():
                nudge = await self.upgrade_nudge(guild, state, card, who=who)
                if nudge:
                    lines.append(nudge)
        art = []
        for card, _outcome, _sell in result["entries"]:
            image_bytes = self._read_card_image(guild, card.card_id)
            if image_bytes is not None:
                art.append((card, image_bytes))
        file = None
        if art:
            composite = await asyncio.to_thread(imagegen.render_drop, art, False, False, result.get("featured_ids", ()))
            file = discord.File(composite, filename="pack.png")
        return "\n".join(lines), file

    async def announce_pack_hits(self, guild: discord.Guild, member: discord.Member, result: dict, posted_in_id: int):
        """Epic and legendary pack pulls get a line in the drop channel, unless
        the pack was opened right there already."""
        hits = [card for card, _o, _s in result["entries"] if engine.is_epic_or_better(card.rarity)]
        channel_id = await self.config.guild(guild).channel_id()
        channel = guild.get_channel(channel_id) if channel_id else None
        if not hits or channel is None or channel.id == posted_in_id:
            return
        names = ", ".join(f"{embeds.RARITY_EMOJI.get(c.rarity, '')} **{c.name}** ({c.rarity})" for c in hits)
        await self._post_to_channel(
            channel, content=f"✨ {member.mention} pulled {names} from a pack!",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # -- give / sell ------------------------------------------------------

    @card.command(name="give")
    @commands.guild_only()
    async def card_give(self, ctx: commands.Context, member: discord.Member, *, card_arg: str):
        """Give one of your cards to another member, or several at once:
        `.card give @member 810,780,819` (card numbers, up to 10). One-way, no confirmation.
        If you hold a tradeable spare (see MAX_COPIES_KEPT), giving it away
        doesn't touch your showcase as long as you still keep one copy."""
        if member.id == ctx.author.id:
            await ctx.send("You already own that one.")
            return
        if member.bot:
            await ctx.send("Bots don't collect cards.")
            return
        card = await self._resolve_card_arg(ctx.guild, card_arg)
        if card is None and "," in card_arg:  # a card name with a comma in it still counts as one card
            await self._give_many(ctx, member, card_arg)
            return
        if card is None:
            await ctx.send("No card matches that.")
            return

        async with self._get_claim_lock(ctx.guild.id):
            card = await self._card_by_id(ctx.guild, card.card_id)
            if card is None:
                await ctx.send("That card is no longer in the pool.")
                return
            giver_state = await self._member_state(ctx.author)
            if not giver_state.owns(card.card_id):
                await ctx.send("You don't own that card.")
                return
            receiver_state = await self._member_state(member)
            outcome, _finish = self._move_copy(
                giver_state, receiver_state, card, await self.config.guild(ctx.guild).sell_prices()
            )
            await self._save_member_state(ctx.author, giver_state)
            set_done = await self._complete_set(ctx.guild, member, receiver_state, card, outcome)
            await self._save_member_state(member, receiver_state)

        if outcome == "sell_token":
            await ctx.send(
                f"{member.mention} already had 2 copies of **{card.name}**, so it became a duplicate token for them: "
                "they can use it to upgrade the card, or sell it."
            )
        else:
            await ctx.send(embed=embeds.give_result_embed(card, ctx.author, member))
        if set_done is not None:
            await ctx.send(f"\U0001f3c6 {member.mention} completed the **{set_done[0]}** set: +{set_done[1]:,} wondercoin!")
        if outcome in ("duplicate", "sell_token"):
            nudge = await self.upgrade_nudge(ctx.guild, receiver_state, card, who=member.mention)
            if nudge:
                await ctx.send(nudge, allowed_mentions=discord.AllowedMentions.none())

    async def _give_many(self, ctx: commands.Context, member: discord.Member, card_arg: str) -> None:
        """`.card give @member 810,780,819`: several cards by number in one go.
        All or nothing: if any isn't yours, nothing moves."""
        async with self._get_claim_lock(ctx.guild.id):
            parts = [p.strip().lstrip("#").strip() for p in card_arg.split(",") if p.strip()]
            if not parts or not all(p.isdigit() for p in parts):
                await ctx.send("To give several cards, use their numbers: `.card give @member 810,780,819`.")
                return
            ids = [int(p) for p in parts]
            if len(ids) > TRADE_MAX_CARDS:
                await ctx.send(f"At most {TRADE_MAX_CARDS} cards at a time.")
                return
            giver_state = await self._member_state(ctx.author)
            missing = engine.missing_for_offer(giver_state.collection, ids)
            if missing:
                await ctx.send(f"You don't have enough copies of #{missing[0]}. Nothing was given.")
                return
            cards = [await self._card_by_id(ctx.guild, cid) for cid in ids]
            if any(card is None for card in cards):
                await ctx.send("A card is no longer in the pool. Nothing was given.")
                return
            receiver_state = await self._member_state(member)
            sell_prices = await self.config.guild(ctx.guild).sell_prices()
            rows, set_lines, nudge = [], [], None
            for card in cards:
                outcome, _finish = self._move_copy(giver_state, receiver_state, card, sell_prices)
                rows.append((card, outcome))
                set_done = await self._complete_set(ctx.guild, member, receiver_state, card, outcome)
                if set_done is not None:
                    set_lines.append(f"\U0001f3c6 {member.mention} completed the **{set_done[0]}** set: +{set_done[1]:,} wondercoin!")
            await self._save_member_state(ctx.author, giver_state)
            await self._save_member_state(member, receiver_state)
            for card, outcome in rows:
                if outcome in ("duplicate", "sell_token"):
                    nudge = await self.upgrade_nudge(ctx.guild, receiver_state, card, who=member.mention)
                    if nudge:
                        break
        await ctx.send(embed=embeds.give_many_embed(rows, ctx.author, member))
        for line in set_lines:
            await ctx.send(line)
        if nudge:
            await ctx.send(nudge, allowed_mentions=discord.AllowedMentions.none())

    @card.command(name="grant")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def card_grant(self, ctx: commands.Context, member: discord.Member, *, card_arg: str):
        """Admin: give a member any card from the pool, by name or by number
        (several: `.card grant @member 810,780`, up to 10). Nothing is taken
        from anyone. A card they already hold 2 of is skipped."""
        if member.bot:
            await ctx.send("Bots don't collect cards.")
            return
        card = await self._resolve_card_arg(ctx.guild, card_arg)
        if card is not None:
            cards = [card]
        else:
            parts = [p.strip().lstrip("#").strip() for p in card_arg.split(",") if p.strip()]
            if not parts or not all(p.isdigit() for p in parts):
                await ctx.send("No card matches that. For several cards, use their numbers: `.card grant @member 810,780`.")
                return
            if len(parts) > TRADE_MAX_CARDS:
                await ctx.send(f"At most {TRADE_MAX_CARDS} cards at a time.")
                return
            cards = []
            for part in parts:
                found = await self._card_by_id(ctx.guild, int(part))
                if found is None:
                    await ctx.send(f"There's no card #{part}. Nothing was granted.")
                    return
                cards.append(found)

        async with self._get_claim_lock(ctx.guild.id):
            pool = await self.config.guild(ctx.guild).pool()
            if any(not pool.get(str(card.card_id)) or pool[str(card.card_id)].get(deletion.PENDING) for card in cards):
                await ctx.send("A card is no longer in the pool. Nothing was granted.")
                return
            state = await self._member_state(member)
            sell_prices = await self.config.guild(ctx.guild).sell_prices()
            rows, skipped, set_lines = [], [], []
            for card in cards:
                # no sell tokens from a grant: that would be minting wondercoin
                if engine.claim_outcome(state.collection, card.card_id, MAX_COPIES_KEPT) == "sell_token":
                    skipped.append(card)
                    continue
                outcome, _price = self._grant_card(state, card, sell_prices)
                rows.append((card, outcome))
                set_done = await self._complete_set(ctx.guild, member, state, card, outcome)
                if set_done is not None:
                    set_lines.append(f"\U0001f3c6 {member.mention} completed the **{set_done[0]}** set: +{set_done[1]:,} wondercoin!")
            await self._save_member_state(member, state)

        if rows:
            log.info("cardcollect: %s granted cards %s to %s", ctx.author.id, [c.card_id for c, _o in rows], member.id)
            await ctx.send(embed=embeds.give_many_embed(rows, ctx.author, member, verb="granted"))
        if skipped:
            names = ", ".join(f"**{c.name}** `#{c.card_id}`" for c in skipped)
            await ctx.send(f"Skipped, {member.display_name} already has 2 copies: {names}")
        for line in set_lines:
            await ctx.send(line)

    # -- trade --------------------------------------------------------------

    @card.command(name="trade")
    @commands.guild_only()
    async def card_trade(self, ctx: commands.Context, member: discord.Member):
        """Trade cards and wondercoin with another member. Each of you sets an
        offer with the buttons; when you both press Accept, everything swaps at
        once. Changing an offer clears both accepts."""
        if member.id == ctx.author.id:
            await ctx.send("You can't trade with yourself.")
            return
        if member.bot:
            await ctx.send("Bots don't collect cards.")
            return
        await self.send_trade(ctx.send, ctx.author, member)

    async def send_trade(self, send, author, member, *, suggested=None, finish_target=None):
        view = views.TradeView(self, author, member)
        if suggested is not None:
            give, get = suggested
            view.offers[author.id].update(cards=[give], spare_only=True)
            view.offers[member.id].update(cards=[get], spare_only=True)
            if finish_target is not None:
                view.offers[author.id]["finish_target"] = finish_target
        view.message = await send(
            content=f"{member.mention}, {author.mention} wants to trade cards with you.",
            embed=await view.build_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False),
        )

    async def trade_matches(self, member, *, wanted=None, pool=None):
        guild = member.guild
        mine = await self._member_state(member)
        if wanted is not None:
            mine.wishlist = [wanted]  # transient intent, not a saved wishlist change
        if not mine.wishlist or len(set(mine.collection)) == len(mine.collection):
            return []
        if pool is None:
            pool = await self._pool_cards(guild)
        cards = {card.card_id: card for card in pool}
        pool_ids = set(cards)
        matches = []
        for member_id, data in (await self.config.all_members(guild)).items():
            other = guild.get_member(member_id)
            if other is None or other.id == member.id or other.bot:
                continue
            match = engine.wishlist_trade_match(mine, MemberState.from_dict(data), pool_ids)
            if match is not None:
                give, get = match
                matches.append((other, cards[give], cards[get]))
        matches.sort(key=lambda entry: (mine.wishlist.index(entry[2].card_id), entry[0].id))
        return matches

    async def resolve_offer(self, guild: discord.Guild, member: discord.Member, text: str) -> Tuple[List[int], Optional[str]]:
        """Turn what a member typed into an offer ("12, Rem, #40") into card ids
        from their own collection. Returns (card ids, problem or None)."""
        state = await self._member_state(member)
        owned = [c for c in await self._pool_cards(guild) if c.card_id in state.collection]
        ids: List[int] = []
        for raw in [part.strip() for part in str(text or "").replace("\n", ",").split(",")]:
            if not raw:
                continue
            bare = raw.lstrip("#").strip()
            if bare.isdigit():
                match = [c for c in owned if c.card_id == int(bare)]
            else:
                found = engine.search_cards(owned, bare)
                exact = [c for c in found if engine.fold_text(c.name) == engine.fold_text(bare)]
                match = exact if len(exact) == 1 else found
            if not match:
                return [], f"You don't have a card matching “{raw[:60]}”."
            if len(match) > 1:
                names = ", ".join(f"{c.name} (#{c.card_id})" for c in match[:5])
                return [], f"“{raw[:60]}” could be several of your cards: {names}. Use the number."
            ids.append(match[0].card_id)
        if len(ids) > TRADE_MAX_CARDS:
            return [], f"At most {TRADE_MAX_CARDS} cards at a time."
        missing = engine.missing_for_offer(state.collection, ids)
        if missing:
            return [], f"You only have so many copies of #{missing[0]}."
        return ids, None

    async def describe_offer(self, guild: discord.Guild, member: discord.Member, card_ids: List[int], coins: int) -> str:
        """The lines a trade shows for one side's offer."""
        state = await self._member_state(member)
        lines = []
        left = list(state.collection)
        for cid in card_ids:
            card = await self._card_by_id(guild, cid)
            if cid in left:
                left.remove(cid)
            finish = state.finish_of(cid) if cid not in left else 0  # the last copy carries the finish
            name = discord.utils.escape_markdown(card.name) if card is not None else f"card #{cid}"
            tag = f" · ✨ {imagegen.finish_name(finish).title()}" if finish else ""
            emoji = embeds.RARITY_EMOJI.get(card.rarity, "") if card is not None else ""
            lines.append(f"{emoji} **{name}** `#{cid}`{tag}")
        if coins:
            lines.append(f"\U0001fa99 **{coins:,}** wondercoin")
        return "\n".join(lines) or "*nothing yet*"

    async def execute_trade(self, guild: discord.Guild, a: discord.Member, a_offer: dict, b: discord.Member, b_offer: dict):
        """Swap both offers at once ({"cards": [ids], "coins": n} each). Returns
        a refusal or review notice, or on success
        {"set_lines", "token_lines"} to announce."""
        sides = ((a, a_offer, b), (b, b_offer, a))
        async with self._get_claim_lock(guild.id):
            states = {a.id: await self._member_state(a), b.id: await self._member_state(b)}
            cards = {}
            for giver, offer, receiver in sides:
                if offer.get("spare_only") and any(
                    states[giver.id].collection.count(cid) < 2 or states[receiver.id].owns(cid)
                    for cid in offer["cards"]
                ):
                    return "A suggested card is no longer a spare or its recipient already owns it. Set a new offer."
                if engine.missing_for_offer(states[giver.id].collection, offer["cards"]):
                    return f"{giver.display_name} no longer has every card in their offer."
                for cid in offer["cards"]:
                    card = await self._card_by_id(guild, cid)
                    if card is None:
                        return f"Card #{cid} is no longer in the pool."
                    cards[cid] = card
                if offer["coins"] and not await bank.can_spend(giver, offer["coins"]):
                    return f"{giver.display_name} doesn't have {offer['coins']:,} wondercoin any more."
            target = a_offer.get("finish_target") if b_offer.get("spare_only") else None
            if target is not None and (b_offer["cards"] != [target] or
                                       not finish_set.gap(await self._pool_cards(guild), states[a.id], target)):
                return "The set changed. Open Sets again for a fresh suggestion."
            from .trade_payment import settle
            import copy
            originals = copy.deepcopy(states)
            sell_prices = await self.config.guild(guild).sell_prices()
            set_lines, outcomes, bonuses = [], [], []
            for giver, offer, receiver in sides:
                for cid in offer["cards"]:
                    outcome, _ = self._move_copy(states[giver.id], states[receiver.id], cards[cid], sell_prices)
                    outcomes.append((receiver, cards[cid], outcome))
            for receiver, card, outcome in outcomes:
                # Plan the set without paying or granting roles until both collections are saved.
                done = await self._complete_set(guild, None, states[receiver.id], card, outcome)
                if done is not None:
                    bonuses.append((receiver, *done))
            problem = await settle(self, guild, sides, states, originals, bonuses)
            if problem:
                return problem
            for receiver, label, bonus in bonuses:
                set_lines.append(f"🏆 {receiver.mention} completed the **{label}** set: +{bonus:,} wondercoin!")
                await self._bump_stats(guild, coin_set_bonus=bonus)
                await self._award_set_roles(guild, receiver, len(states[receiver.id].sets_claimed))
            for member in (a, b):
                self._publish_collection_milestones(guild.id, member.id, states[member.id])
        await self._bump_stats(guild, trades=1, finish_completed=int(target is not None))
        tokens = [f"{receiver.display_name} already had 2 copies of **{card.name}**, so it became a duplicate token "
                  "(for upgrades, or `.card sell`)"
                  for receiver, card, outcome in outcomes if outcome == "sell_token"]
        seen = set()
        for receiver, card, outcome in outcomes:
            if outcome in ("duplicate", "sell_token") and (receiver.id, card.card_id) not in seen:
                seen.add((receiver.id, card.card_id))
                nudge = await self.upgrade_nudge(guild, states[receiver.id], card, who=receiver.display_name)
                if nudge:
                    tokens.append(nudge)
        return {"set_lines": set_lines, "token_lines": tokens}

    @card.command(name="sell", aliases=["tokens"])
    @commands.guild_only()
    async def card_sell(self, ctx: commands.Context):
        """Sell your duplicate tokens (copies past 2 of a card), or trade cards up:
        5 commons make a rare, 5 rares an epic, 8 epics a legendary."""
        view = views.SellView(self, ctx.author)
        await view.start(ctx)

    async def sell_tokens(
        self, guild: discord.Guild, member: discord.Member, token_ids=None, rarity: Optional[str] = None,
        keep_upgrades: bool = False,
    ) -> Tuple[int, int]:
        """Sell duplicate tokens for wondercoin: the given ones, or (token_ids
        None) all of them -- only those of `rarity` if given, and without the ones
        kept for a started upgrade if `keep_upgrades`. Returns (how many sold,
        total payout)."""
        async with self._get_claim_lock(guild.id):
            state = await self._member_state(member)
            kept = engine.kept_for_upgrades(state.sell_tokens, state.finishes, state.collection) if keep_upgrades else set()
            chosen = [
                t for t in state.sell_tokens
                if (token_ids is None or t.token_id in set(token_ids))
                and (rarity is None or t.rarity == rarity)
                and t.token_id not in kept
            ]
            if not chosen:
                return 0, 0
            prices = await self.config.guild(guild).sell_prices()
            total = sum(engine.sell_price(t.rarity, prices) for t in chosen)
            before = list(state.sell_tokens)
            state.sell_tokens = [t for t in state.sell_tokens if t not in chosen]
            await self._save_member_state(member, state)
            try:
                await bank.deposit_credits(member, total)
            except Exception:
                log.exception("cardcollect: paying %s for %s tokens failed for %s; restoring them", total, len(chosen), member.id)
                state.sell_tokens = before
                await self._save_member_state(member, state)
                raise
        await self._bump_stats(guild, coin_token_sales=total)
        return len(chosen), total

    @card.command(name="leaderboard")
    @commands.guild_only()
    async def card_leaderboard(self, ctx: commands.Context):
        """Top collectors by collection score (rarer cards and finishes count
        more), with a button to see the most cards owned instead."""
        view = views.LeaderboardView(self, ctx.author.id, ctx.guild)
        view.message = await ctx.send(embed=await view.build_embed(), view=view)

    async def standing(self, guild: discord.Guild, member) -> Optional[Tuple[int, int, int]]:
        """(score, rank by score, members ranked) for one member, or None if they own nothing."""
        rows = await self.leaderboard_rows(guild, "score", limit=None)
        for rank, (m, score, _cards) in enumerate(rows, start=1):
            if m.id == member.id:
                return score, rank, len(rows)
        return None

    async def leaderboard_rows(
        self, guild: discord.Guild, mode: str, limit: Optional[int] = 10
    ) -> List[Tuple[discord.Member, int, int]]:
        """(member, score, cards owned), best first by "score" or "cards" (top `limit`, or everyone)."""
        rarity_of = {c.card_id: c.rarity for c in await self._pool_cards(guild)}
        rows = []
        for member_id, data in (await self.config.all_members(guild)).items():
            collection = data.get("collection", [])
            if not collection:
                continue
            member = guild.get_member(member_id)
            if member is None:
                continue
            finishes = {int(k): int(v) for k, v in (data.get("finishes") or {}).items()}
            rows.append((member, engine.collection_score(collection, finishes, rarity_of), len(collection)))
        index = 1 if mode == "score" else 2
        rows.sort(key=lambda r: (-r[index], -r[3 - index], r[0].id))
        return rows if limit is None else rows[:limit]

    @card.command(name="settings")
    @commands.guild_only()
    async def card_settings(self, ctx: commands.Context):
        """Settings panel for admins; everyone else sees the current configuration."""
        perms = getattr(ctx.author, "guild_permissions", None)
        if perms is not None and (perms.administrator or perms.manage_guild):
            await open_panel(ctx, self, panel_specs.build_specs(), title=f"Card Collect v{COG_VERSION}", intro=panel_specs.INTRO)
            return
        guild_config = await self.config.guild(ctx.guild).all()
        await ctx.send(embed=embeds.settings_embed(guild_config, ctx.guild.name))

    # -- settings (the panel calls these; each returns the message to show or raises PanelError) --

    @staticmethod
    def _whole(values, key, label, minimum, hint=""):
        try:
            number = int(str((values or {}).get(key, "")).strip())
        except ValueError:
            raise PanelError(f"{label} must be a whole number.")
        if number < minimum:
            raise PanelError(f"{label} must be at least {minimum}.{hint}")
        return number

    async def _apply_channel(self, guild, member, channel) -> str:
        if channel is None:
            raise PanelError("Pick a channel for the drops.")
        await self.config.guild(guild).channel_id.set(channel.id)
        return f"Drops will post in {channel.mention}."

    async def _apply_drop_rules(self, guild, member, values) -> str:
        try:
            percent = float(str((values or {}).get("chance", "")).strip())
        except ValueError:
            raise PanelError("Drop chance must be a number, like 1.5.")
        if not 0 < percent <= 100:
            raise PanelError("Drop chance must be greater than 0 and at most 100 (percent).")
        cooldown = self._whole(values, "cooldown", "Cooldown", 0, " Use 0 for none.")
        window = self._whole(values, "window", "Draw window", MIN_DRAW_WINDOW_SECONDS, " People need time to pick.")
        if window > MAX_DRAW_WINDOW_SECONDS:
            raise PanelError(f"Draw window can be at most {MAX_DRAW_WINDOW_SECONDS} seconds.")
        conf = self.config.guild(guild)
        await conf.drop_chance.set(percent / 100)
        await conf.drop_cooldown_seconds.set(cooldown)
        await conf.draw_window_seconds.set(window)
        return (f"A qualifying message drops a card {percent:g}% of the time, at most once every {cooldown}s; "
                f"each drop's draw stays open {window}s. Takes effect on the next drop.")

    async def _apply_request_channel(self, guild, member, channel) -> str:
        conf = self.config.guild(guild)
        if channel is None:
            await conf.request_channel_id.set(None)
            return "Card requests are off."
        await conf.request_channel_id.set(channel.id)
        return f"Card requests will arrive in {channel.mention}. Keep it private: only admins should see it."

    async def _apply_test_mode(self, guild, member, value) -> str:
        await self.config.guild(guild).test_mode.set(bool(value))
        return "Test mode ON: ambient drops run but award nothing." if value else "Test mode off: drops are live again."

    async def _apply_test_drop(self, guild, member, value) -> str:
        """Panel action: post one test drop in the drop channel right now."""
        channel_id = await self.config.guild(guild).channel_id()
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is None:
            raise PanelError("Pick a drop channel first.")
        reason = await self._post_drop(channel, guild, is_test=True)
        if reason is not None:
            raise PanelError(reason)
        return f"Test drop posted in {channel.mention}. It awards nothing."

    async def _apply_packs_enabled(self, guild, member, value) -> str:
        await self.config.guild(guild).packs_enabled.set(bool(value))
        return "Daily packs are on: members see the button on `.card daily`." if value else "Daily packs are off."

    async def _apply_pack_price(self, guild, member, values) -> str:
        price = self._whole(values, "price", "Price", 0)
        await self.config.guild(guild).pack_price.set(price)
        return f"A daily pack now costs {price:,} wondercoin." if price else "Daily packs are now free."

    async def _apply_extra_packs(self, guild, member, values) -> str:
        price = self._whole(values, "price", "Price", 0)
        cap = self._whole(values, "cap", "Per day", 0)
        await self.config.guild(guild).extra_pack_price.set(price)
        await self.config.guild(guild).extra_pack_cap.set(cap)
        if not cap:
            return "Extra packs are off."
        return f"Members can buy up to {cap} extra packs a day at {price:,} wondercoin each."

    async def _apply_sell_prices(self, guild, member, values) -> str:
        prices = {t: self._whole(values, t, f"{t.title()} price", 0) for t in TIERS}
        await self.config.guild(guild).sell_prices.set(prices)
        return "Sell tokens now pay: " + ", ".join(f"{t} {v:,}" for t, v in prices.items()) + " wondercoin."

    async def _apply_upgrade_costs(self, guild, member, values) -> str:
        costs = {}
        for finish in ("holo", "prismatic"):
            label = finish.title()
            costs[finish] = {
                "dupes": self._whole(values, f"{finish}_dupes", f"{label} duplicates", 0),
                "coins": self._whole(values, f"{finish}_coins", f"{label} wondercoin", 0),
            }
        await self.config.guild(guild).upgrade_costs.set(costs)
        return (f"Holo now costs {costs['holo']['dupes']} duplicate(s) + {costs['holo']['coins']:,}; Prismatic "
                f"{costs['prismatic']['dupes']} duplicate(s) + {costs['prismatic']['coins']:,}.")

    async def _apply_trade_up(self, guild, member, values) -> str:
        fees = {t: self._whole(values, f"fee_{t}", f"{t.title()} fee", 0) for t in ("rare", "epic", "legendary")}
        caps = {t: self._whole(values, f"cap_{t}", f"{t.title()} daily limit", 0) for t in ("epic", "legendary")}
        await self.config.guild(guild).tradeup_fees.set(fees)
        await self.config.guild(guild).tradeup_caps.set(caps)
        return ("Trade-up fees: " + ", ".join(f"{t} {v:,}" for t, v in fees.items())
                + f". Daily limits: epic {caps['epic']}, legendary {caps['legendary']} (0 = none).")

    # -- featured series (panel) ----------------------------------

    async def _apply_featured_enabled(self, guild, member, value) -> str:
        await self.config.guild(guild).featured_enabled.set(bool(value))
        if not value:
            return "Weekly featured series is off."
        series = await self.featured_series(guild)
        return "Weekly featured series is on." + (f" This week: **{series}**." if series else "")

    async def _apply_featured_reroll(self, guild, member, value) -> str:
        if not await self.config.guild(guild).featured_enabled():
            raise PanelError("Turn the weekly featured series on first.")
        series = await self.featured_series(guild, force_new=True)
        if not series:
            raise PanelError(f"No series has {SET_MIN_CARDS}+ cards to feature yet.")
        return f"This week's featured series is now **{series}** (announced in the drop channel)."

    async def _apply_set_role_save(self, guild, member, item_id, values, picked) -> str:
        count = self._whole(values, "sets", "Sets completed", 1)
        if not picked:
            raise PanelError("Pick the role to give.")
        role_id = picked[0].id
        async with self.config.guild(guild).set_roles() as roles:
            if item_id is not None and item_id != str(count):
                roles.pop(item_id, None)
            roles[str(count)] = role_id
        role = guild.get_role(role_id) if hasattr(guild, "get_role") else None
        name = role.mention if role is not None else f"<@&{role_id}>"
        return (f"Completing {count} set{'s' if count != 1 else ''} now gives {name}. Use **Give set roles now** "
                "to hand it to members who already qualify. The bot needs Manage Roles, and the role must sit below its own.")

    async def _apply_set_role_remove(self, guild, member, item_id) -> str:
        async with self.config.guild(guild).set_roles() as roles:
            if roles.pop(item_id, None) is None:
                raise PanelError("That set role no longer exists.")
        return "Removed. Members who already have the role keep it."

    async def _apply_set_roles_sync(self, guild, member, value) -> str:
        if not await self.config.guild(guild).set_roles():
            raise PanelError("Add a set role first.")
        given, people = 0, 0
        for member_id, data in (await self.config.all_members(guild)).items():
            done = len(data.get("sets_claimed", []))
            target = guild.get_member(member_id)
            if not done or target is None:
                continue
            added = await self._award_set_roles(guild, target, done)
            if added:
                given += added
                people += 1
        if not given:
            return "Everyone who qualifies already has their set roles (or the bot can't give them: check Manage Roles)."
        return f"Gave {given} role{'s' if given != 1 else ''} to {people} member{'s' if people != 1 else ''}."

    async def _apply_legendary_role(self, guild, member, role) -> str:
        conf = self.config.guild(guild)
        if role is None:
            await conf.legendary_ping_role_id.set(None)
            return "Legendary drops are announced without a ping."
        await conf.legendary_ping_role_id.set(role.id)
        return f"Legendary drops will ping {role.mention}."

    async def _apply_drop_ping_role(self, guild, member, role) -> str:
        conf = self.config.guild(guild)
        if role is None:
            await conf.drop_ping_role_id.set(None)
            return "Drops no longer ping anyone, and the opt-in button is gone."
        await conf.drop_ping_role_id.set(role.id)
        return f"Drops will ping {role.mention}; members opt in with the button under each drop."

    async def _apply_daily_odds(self, guild, member, values) -> str:
        weights = {}
        for tier in ("common", "rare", "epic", "legendary"):
            try:
                weights[tier] = float(str((values or {}).get(tier, "")).strip())
            except ValueError:
                raise PanelError(f"{tier.title()} must be a number.")
        if any(v < 0 for v in weights.values()) or sum(weights.values()) <= 0:
            raise PanelError("Odds must be zero or more, and not all zero.")
        await self.config.guild(guild).daily_weights.set(weights)
        total = sum(weights.values())
        return "Daily pull odds: " + ", ".join(f"{t} {v / total * 100:g}%" for t, v in weights.items())

    @card.command(name="addcard")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def card_addcard(self, ctx: commands.Context, rarity: str, *, name_and_series: str):
        """Hand-add a character. Attach the card art to this message.
        Usage: .card addcard <rarity> <name> | <series>"""
        rarity = rarity.strip().lower()
        if rarity not in DEFAULT_TIER_CUTOFFS:
            await ctx.send(f"Rarity must be one of: {', '.join(DEFAULT_TIER_CUTOFFS)}.")
            return
        if not ctx.message.attachments:
            await ctx.send("Attach the card image to this message.")
            return

        if "|" in name_and_series:
            name, series = (part.strip() for part in name_and_series.split("|", 1))
        else:
            name, series = name_and_series.strip(), ""
        if engine.fold_text(series) == engine.fold_text(winter.SERIES):
            try:
                size = await self._stage_winter_card(ctx.guild, ctx.author, name, rarity, ctx.message.attachments[0])
            except PanelError as exc:
                await ctx.send(str(exc))
                return
            await ctx.send(f"Winter card staged ({size} in draft). Review the roster in `.card settings` → Featured.")
            return

        image_bytes = await ctx.message.attachments[0].read()

        async with self.config.guild(ctx.guild).all() as guild_data:
            card_id = guild_data["next_id"]
            guild_data["next_id"] += 1
            storage.save_card_image(self.data_path, ctx.guild.id, card_id, image_bytes)
            guild_data["pool"][str(card_id)] = Card(
                card_id=card_id,
                name=name,
                series=series,
                rarity=rarity,
                image_path=str(storage.card_image_path(self.data_path, ctx.guild.id, card_id)),
                favourites=0,
                added_by=ctx.author.id,
            ).to_dict()

        card = await self._card_by_id(ctx.guild, card_id)
        await ctx.send(embed=embeds.card_added_embed(card))
        await self._fulfil_requests(ctx.guild, [(card.card_id, card.name)])

    # -- series import helpers -----------------------------------------------

    async def _pool_card_dicts(self, guild: discord.Guild) -> List[dict]:
        """Every pool card INCLUDING retired ones, as plain dicts for the import
        dedupe. Retired cards must count: a character you pruned must not come
        back on the next import."""
        return [
            {
                "card_id": c.card_id,
                "anilist_id": c.anilist_id,
                "name": c.name,
                "series": c.series,
                "series_alt": c.series_alt,
            }
            for c in await self._pool_cards(guild)
        ]

    @staticmethod
    def _anilist_error_text(error: Exception) -> str:
        if isinstance(error, aiohttp.ClientResponseError) and error.status == 429:
            return (
                "AniList kept rate-limiting this even after retrying with backoff -- "
                "try again in a few minutes, and avoid running imports at the same time."
            )
        return f"AniList request failed: {error}"

    async def _download_images(self, entries: List[dict]) -> Tuple[List[Tuple[dict, bytes]], List[str]]:
        """Download each entry's art. Returns (downloaded, names_that_failed).
        Done before any Config write, never inside one: a long download must not hold the guild's config open."""
        downloaded: List[Tuple[dict, bytes]] = []
        failed: List[str] = []
        for entry in entries:
            try:
                async with self._session.get(entry["image_url"]) as resp:
                    resp.raise_for_status()
                    image_bytes = await resp.read()
            except (aiohttp.ClientError, asyncio.TimeoutError):
                failed.append(entry["name"])
                continue
            downloaded.append((entry, image_bytes))
        return downloaded, failed

    async def _write_pool_entries(
        self, guild: discord.Guild, downloaded: List[Tuple[dict, bytes]], links: Optional[List[dict]] = None
    ) -> List[dict]:
        """Add the downloaded characters to the pool in one quick Config write,
        and give hand-added cards that matched an AniList character their
        AniList id. Re-checks AniList ids against the pool at write time, so
        two imports (or a stale preview) can never add the same character twice.
        Returns the entries actually added."""
        added: List[dict] = []
        async with self.config.guild(guild).all() as guild_data:
            present = {d.get("anilist_id") for d in guild_data["pool"].values() if d.get("anilist_id") is not None}
            for entry, image_bytes in downloaded:
                anilist_id = entry.get("anilist_id")
                if anilist_id is not None and anilist_id in present:
                    continue
                card_id = guild_data["next_id"]
                guild_data["next_id"] += 1
                storage.save_card_image(self.data_path, guild.id, card_id, image_bytes)
                guild_data["pool"][str(card_id)] = Card(
                    card_id=card_id,
                    name=entry["name"],
                    series=entry["series"],
                    rarity=entry["rarity"],
                    image_path=str(storage.card_image_path(self.data_path, guild.id, card_id)),
                    favourites=entry["favourites"],
                    added_by=None,
                    anilist_id=anilist_id,
                    series_alt=entry.get("series_alt", ""),
                ).to_dict()
                if anilist_id is not None:
                    present.add(anilist_id)
                entry["card_id"] = card_id
                added.append(entry)
            for link in links or []:
                data = guild_data["pool"].get(str(link["card_id"]))
                if (
                    data is not None and not data.get(deletion.PENDING)
                    and data.get("anilist_id") is None and link.get("anilist_id") is not None
                ):
                    data["anilist_id"] = link["anilist_id"]
                    if not data.get("series_alt") and link.get("series_alt"):
                        data["series_alt"] = link["series_alt"]
        await self._fulfil_requests(guild, [(e["card_id"], e["name"]) for e in added])
        return added

    async def update_card_details(
        self, guild: discord.Guild, card_id: int, *, name: Optional[str] = None, series: Optional[str] = None
    ) -> Card:
        """Update the supplied fields on one pool entry. An empty series clears it."""
        if name is not None:
            name = name.strip()
            if not 1 <= len(name) <= CARD_DETAIL_MAX_LENGTH:
                raise ValueError(f"The card name must be 1–{CARD_DETAIL_MAX_LENGTH} characters.")
        if series is not None:
            series = series.strip()
            if len(series) > CARD_DETAIL_MAX_LENGTH:
                raise ValueError(f"The series must be at most {CARD_DETAIL_MAX_LENGTH} characters.")

        conf = self.config.guild(guild)
        # Use the same lock order as pool cleanup, and share the guild lock with imports.
        async with self._get_claim_lock(guild.id), conf.all(), conf.pool() as pool:
            entry = pool.get(str(card_id))
            if entry is None or entry.get(deletion.PENDING):
                raise KeyError(card_id)
            if name is not None:
                entry["name"] = name
            if series is not None and series != entry.get("series", ""):
                entry["series"] = series
                entry["series_alt"] = ""
            return self._pool_card(card_id, entry, engine.today_str(ACTIVITY_TIMEZONE))

    async def apply_card_rarity(self, guild: discord.Guild, card_id: int, tier: str) -> Card:
        """Change one pool card's rarity (the dropdown on `.card info`). Raises
        KeyError if the card isn't in the pool and ValueError for a bad tier."""
        tier = tier.strip().lower()
        if tier not in TIERS:
            raise ValueError(f"Rarity must be one of: {', '.join(TIERS)}.")
        conf = self.config.guild(guild)
        async with conf.all(), conf.pool() as pool:
            entry = pool.get(str(card_id))
            if entry is None or entry.get(deletion.PENDING):
                raise KeyError(card_id)
            entry["rarity"] = tier
            return self._pool_card(card_id, entry, engine.today_str(ACTIVITY_TIMEZONE))

    async def set_card_retired(self, guild: discord.Guild, card_id: int, retired: bool) -> Card:
        """Retire a card from future drops, or put it back (the button on a
        card's `.card find` page). Owners keep their copies either way. Raises
        KeyError if the card isn't in the pool."""
        async with self.config.guild(guild).pool() as pool:
            entry = pool.get(str(card_id))
            if entry is None or entry.get(deletion.PENDING):
                raise KeyError(card_id)
            if Card.from_dict(card_id, entry).season_ended(engine.today_str(ACTIVITY_TIMEZONE)):
                raise PanelError("This card retired when the season ended.")
            if retired:
                entry["retired"] = True
            else:
                entry.pop("retired", None)
        return await self._card_by_id(guild, card_id)

    async def build_series_preview(self, guild: discord.Guild, media: dict):
        """Fetch one AniList series' characters and work out what importing
        them would do. Returns a SeriesPreview, or a message string if it can't."""
        try:
            async with self._anilist_lock:
                info = await import_characters.fetch_series_characters(self._session, media["id"], SERIES_IMPORT_MAX)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            return self._anilist_error_text(e)
        except (KeyError, TypeError):
            return "AniList's answer wasn't in the shape I expected, so nothing was imported."
        if not info["characters"]:
            return f"AniList has no characters listed for **{media['title']}**."
        tier_cutoffs = await self.config.guild(guild).tier_cutoffs()
        built = import_characters.build_series_entries(
            info["characters"],
            info["title"] or media["title"],
            info["title_english"],
            tier_cutoffs,
            engine.bucket_tier,
            await self._pool_card_dicts(guild),
        )
        active = Counter(c.rarity for c in await self._rollable_pool_cards(guild))
        preview = SeriesPreview(
            media=media, info=info, built=built, pool_tiers={t: active.get(t, 0) for t in TIERS}
        )
        await self._prefetch_preview_art(preview, SERIES_IMPORT_DEFAULT)
        return preview

    async def _prefetch_preview_art(self, preview: SeriesPreview, limit: int) -> None:
        """Download the art of the characters the preview shows (the top
        `limit` new ones) so the contact sheet can show it, and flag the images
        that look poor. The same bytes are reused at import time."""
        shown = [e for e in preview.built["entries"] if e["rank"] < limit]
        downloaded, _failed = await self._download_images(shown)
        preview.images = {entry["rank"]: image_bytes for entry, image_bytes in downloaded}
        for entry in shown:
            reason = import_characters.art_flags(entry, preview.images.get(entry["rank"]))
            if reason:
                preview.flags[entry["rank"]] = reason

    @staticmethod
    def contact_sheet_file(preview: SeriesPreview, limit: int) -> discord.File:
        """The numbered art grid shown under the series preview."""
        numbers = import_characters.entry_numbers(preview.built)
        tiles = []
        for entry in preview.built["entries"]:
            rank = entry["rank"]
            if rank >= limit:
                continue
            tiles.append(
                {
                    "number": numbers[rank],
                    "name": entry["name"],
                    "image": preview.art.get(rank) or preview.images.get(rank),
                    "flag": None if rank in preview.art else preview.flags.get(rank),
                    "skipped": rank in preview.skips,
                    "replaced": rank in preview.art,
                }
            )
        return discord.File(imagegen.render_contact_sheet(tiles, SHEET_COLUMNS), filename="contact_sheet.png")

    async def wait_for_upload(self, channel_id: int, user_id: int, timeout: float, images_only: bool = False, cancel=None):
        """The next message from `user_id` in the channel, None if they say
        nothing for `timeout` seconds, or UPLOAD_CANCELLED.

        With `images_only`, chat that carries no image is ignored (the wait goes
        on) so ordinary conversation never ends it; typing "cancel" (or pressing
        the button that sets the `cancel` event) is the way out."""
        def check(message):
            return message.author.id == user_id and message.channel.id == channel_id

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            waiter = asyncio.ensure_future(self.bot.wait_for("message", check=check, timeout=remaining))
            watchers = [waiter]
            cancel_task = asyncio.ensure_future(cancel.wait()) if cancel is not None else None
            if cancel_task is not None:
                watchers.append(cancel_task)
            try:
                await asyncio.wait(watchers, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if cancel_task is not None and not cancel_task.done():
                    cancel_task.cancel()
            if cancel_task is not None and cancel_task.done() and not cancel_task.cancelled():
                waiter.cancel()
                return UPLOAD_CANCELLED
            try:
                message = waiter.result()
            except asyncio.TimeoutError:
                return None
            if not images_only or message.attachments:
                return message
            if (message.content or "").strip().lower() in UPLOAD_CANCEL_WORDS:
                return UPLOAD_CANCELLED

    @staticmethod
    async def read_uploaded_art(message) -> Tuple[Optional[bytes], Optional[str]]:
        """The first image attached to an admin's message as (bytes, None), or
        (None, what's wrong with it). Deletes the message afterwards if it can,
        so uploads don't clutter the channel."""
        attachment = message.attachments[0] if message.attachments else None
        if attachment is None:
            return None, "That message has no image attached."
        if getattr(attachment, "size", 0) and attachment.size > ART_MAX_UPLOAD_BYTES:
            return None, f"That image is over {ART_MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
        data = await attachment.read()
        if not imagegen.valid_art(data):
            return None, "That file isn't an image I can read (use PNG, JPG, WebP or GIF)."
        try:
            await message.delete()
        except (discord.HTTPException, AttributeError):
            pass  # no permission to delete is fine
        return data, None

    async def replace_card_art(self, guild: discord.Guild, card_id: int, image_bytes: bytes) -> Card:
        """Swap one pool card's art (the Replace art button on `.card info`).
        Same effect as `.card setimage`. KeyError if the card is gone,
        ValueError if the bytes aren't an image."""
        async with self._get_claim_lock(guild.id):
            card = await self._card_by_id(guild, card_id)
            if card is None:
                raise KeyError(card_id)
            if not imagegen.valid_art(image_bytes):
                raise ValueError("not an image")
            storage.save_card_image(self.data_path, guild.id, card_id, image_bytes)
            return card

    async def commit_series(self, guild: discord.Guild, preview: SeriesPreview, limit: int) -> discord.Embed:
        """Do the import the admin confirmed: the top `limit` characters, with
        their rarity edits. Returns the result embed."""
        selected = import_characters.select_top(preview.built, limit, preview.overrides, preview.skips)
        # art already on hand (downloaded for the contact sheet, or uploaded by
        # the admin) is reused; only the rest is downloaded now
        need = [e for e in selected["entries"] if e["rank"] not in preview.art and e["rank"] not in preview.images]
        async with self._anilist_lock:
            fetched, failed = await self._download_images(need)
            by_rank = {entry["rank"]: image_bytes for entry, image_bytes in fetched}
            downloaded = []
            for entry in selected["entries"]:
                image_bytes = preview.art.get(entry["rank"]) or preview.images.get(entry["rank"]) or by_rank.get(entry["rank"])
                if image_bytes is not None:
                    downloaded.append((entry, image_bytes))
            added = await self._write_pool_entries(guild, downloaded, selected["links"])
        already = sum(1 for x in selected["skipped"] if x["reason"] == "already in the pool")
        return embeds.series_result_embed(preview.info["title"], added, failed, len(selected["links"]), already)

    @card.command(name="importseries")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def card_importseries(self, ctx: commands.Context, *, series: str):
        """Import characters of one series from AniList (all genders). Search,
        pick the right match, review a preview, then confirm -- nothing is
        added until you press an Import button. Example: `.card importseries Frieren`"""
        query = series.strip()
        if not query:
            await ctx.send("Give a series name, like `.card importseries Frieren`.")
            return
        try:
            async with self._anilist_lock:
                results = await import_characters.search_media(self._session, query)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            await ctx.send(self._anilist_error_text(e))
            return
        except (KeyError, TypeError):
            await ctx.send("AniList's answer wasn't in the shape I expected, so nothing was imported.")
            return
        if not results:
            await ctx.send(f"AniList has no series matching **{discord.utils.escape_markdown(query)[:60]}**.")
            return

        if len(results) == 1:  # nothing to choose between -- straight to the preview
            preview = await self.build_series_preview(ctx.guild, results[0])
            if isinstance(preview, str):
                await ctx.send(preview)
                return
            view = views.SeriesPreviewView(self, ctx.author.id, preview)
            view.message = await ctx.send(view=view, **view.payload(send=True))
            return

        view = views.SeriesPickView(self, ctx.author.id, results)
        view.message = await ctx.send(embed=embeds.series_search_embed(query, results), view=view)

    @card.command(name="diagnostics")
    @commands.guild_only()
    @commands.mod_or_permissions(manage_messages=True)
    async def card_diagnostics(self, ctx: commands.Context):
        """Admin report: drop sizing suggestions, how the features are used, wondercoin paid out and taken in,
        card request counts, and a read-only shortlist for reviewing the card pool."""
        await self._flush_activity()  # include counts still buffered in memory
        tracking = await self.config.guild(ctx.guild).activity_tracking()
        buckets = tracking.get("hourly_buckets", {})
        sampling_since = tracking.get("sampling_since") or time.time()

        total = sum(buckets.values())
        if total == 0:
            suggested_chance = DEFAULT_DROP_CHANCE
            suggested_cooldown = DEFAULT_DROP_COOLDOWN_SECONDS
        else:
            peak_hour_count = max(buckets.values())
            drop_size = await self.config.guild(ctx.guild).drop_size()
            # aim for roughly one drop every ~40 qualifying messages during
            # the busiest hour, floor/ceiling'd to sane bounds
            target_drops_per_peak_hour = max(1, peak_hour_count // 40)
            suggested_chance = round(min(0.15, max(0.005, target_drops_per_peak_hour / max(peak_hour_count, 1))), 4)
            suggested_cooldown = max(180, int(3600 / max(target_drops_per_peak_hour, 1) / 2))

        stats = dict(await self.config.guild(ctx.guild).stats())
        members = await self.config.all_members(ctx.guild)
        stats["extra_buyers"] = sum(
            1 for d in members.values() if d.get("extra_packs_total")
        )

        pool_cards = sorted(await self._pool_cards(ctx.guild), key=lambda c: c.card_id)
        by_tier = {t: sum(1 for c in pool_cards if c.rarity == t) for t in TIERS}
        retired = sum(1 for c in pool_cards if c.retired)
        pool_line = (f"**{len(pool_cards)}** characters ({', '.join(f'{n} {t}' for t, n in by_tier.items())}; "
                     f"{retired} retired). Full list and rotation preview attached.")
        owners, wished, showcased = Counter(), Counter(), Counter()
        for member_id, data in members.items():
            member = ctx.guild.get_member(member_id)
            if member is None or member.bot:
                continue
            owners.update(set(data.get("collection", ())))
            wished.update(set(data.get("wishlist", ())))
            showcased.update(set(data.get("showcase_card_ids", ())))
        pool_text = "\n".join(
            f"{c.card_id}\t{c.rarity}\t{c.name}" + (f" ({c.series})" if c.series else "")
            + f"\tfavs={c.favourites}\towners={owners[c.card_id]}\twishlists={wished[c.card_id]}"
            + f"\tshowcases={showcased[c.card_id]}" + (" [retired]" if c.retired else "")
            for c in pool_cards
        )
        request_counts: Dict[str, int] = {}
        for request in (await self.config.guild(ctx.guild).requests()).values():
            request_counts[request["status"]] = request_counts.get(request["status"], 0) + 1
        requests_line = None
        if request_counts:
            requests_line = (f"**{sum(request_counts.values())}** on record: "
                             + " · ".join(f"{n} {status}" for status, n in sorted(request_counts.items())))
        embed = embeds.diagnostics_embed(
            buckets, suggested_chance, suggested_cooldown, sampling_since, ctx.guild.name, stats=stats,
            pool_line=pool_line if pool_cards else None, requests_line=requests_line,
        )

        payload = {
            "draw_stats": stats,
            "hourly_buckets": buckets,
            "sampling_since": sampling_since,
            "suggested_drop_chance": suggested_chance,
            "suggested_drop_cooldown_seconds": suggested_cooldown,
            "timezone": ACTIVITY_TIMEZONE,
        }
        files = [discord.File(io.BytesIO(json.dumps(payload, indent=2).encode("utf-8")), filename="cardcollect_diagnostics.json")]
        if pool_cards:
            files.append(discord.File(io.BytesIO(pool_text.encode("utf-8")), filename="cardcollect_pool.txt"))
            review = curation.review_report(pool_cards, owners, wished, showcased)
            files.append(discord.File(io.BytesIO(review.encode("utf-8")), filename="cardcollect_pool_review.txt"))
        await ctx.send(embed=embed, files=files)
