"""RedditFeed: config-driven subreddit -> channel image feed.

Replaces the old Reddit RSS/API-based posting (both discontinued by Reddit).
Shared poll loop across all mapped subreddits, image-only posts (galleries
batched, video/RedGIFs posted as links), dedup by (channel, post id) with a
rolling TTL, per-mapping keyword filter + pause toggle, no backfill.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from typing import Optional

import discord
from redbot.core import Config, commands
from redbot.core.bot import Red

from . import constants, discovery, discovery_ui, embeds, engine, queue_ui, redgifs
from .arctic_shift import ArcticShiftSource, RedditSource, RedditSourceError
from .fallback_sources import FallbackSource, RedditRssSource
from .dashboard_integration import DashboardIntegration, dashboard_page
from .dashboard_view import PAGE_TEMPLATE
from .models import QueueEntry, SubredditMapping
from .settings_panel import PanelError, open_panel
from . import panel as panel_specs

log = logging.getLogger("red.redditfeed")


class RedditFeed(DashboardIntegration, commands.Cog):
    """Subreddit -> Discord channel image feed, Arctic Shift-backed."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0xA12DD17F, force_registration=True)
        self.config.register_global(
            mappings={},
            poll_interval_seconds=constants.DEFAULT_POLL_INTERVAL_SECONDS,
            stagger_seconds=constants.DEFAULT_STAGGER_SECONDS,
            fetch_limit=constants.DEFAULT_FETCH_LIMIT,
            dedup_store={},
            dedup_ttl_days=constants.DEFAULT_DEDUP_TTL_DAYS,
            denied_subreddits=[],   # rejected in `discover`; never suggested again
            paused_by_all=[],        # feeds the panel's "pause every feed" paused, so "resume" leaves manual pauses alone
            queue={},                # queue message id -> QueueEntry.to_dict()
            queue_channel_id=None,   # mod-only channel where manual-mode posts wait
            queue_min_score=constants.DEFAULT_QUEUE_MIN_SCORE,
            queue_min_age_minutes=constants.DEFAULT_QUEUE_MIN_AGE_MINUTES,
            queue_max_pending=constants.DEFAULT_QUEUE_MAX_PENDING,
            x_button=True,           # mod-only X under every feed post
            log_channel_id=constants.DEFAULT_LOG_CHANNEL_ID,
            posted_map={},           # feed message id -> {sub, pid, ch, ts}, for the X log line
            learned_topics={},       # topic word -> channel id, learned from approvals in `discover`
            new_channel_category_id=None,   # where `discover` may create channels (unset = never create)
            new_channel_prefix=constants.DEFAULT_CHANNEL_PREFIX,
            redgifs_mode=constants.REDGIFS_UPLOAD,   # upload the clip so it plays inline, or post the bare link
        )
        self.source: RedditSource = FallbackSource(
            [ArcticShiftSource(), RedditRssSource()],
            names=["arctic-shift", "reddit-rss"],
        )
        self._announced_source: Optional[str] = None
        self._announced_lag = False
        self.redgifs = redgifs.RedgifsResolver()
        self._redgifs_sem = asyncio.Semaphore(2)   # at most two clips downloading at once
        self._poll_task: Optional[asyncio.Task] = None
        self._cycle_lock = asyncio.Lock()
        self._discover_lock = asyncio.Lock()   # one discovery run at a time (politeness to Arctic Shift)
        self._queue_locks: dict = {}
        self._posted_buf: dict = {}
        self._last_stats: dict = {}
        self._channel_lock = asyncio.Lock()    # serialises "create the channel if it's missing" in discovery

    async def cog_load(self) -> None:
        # Fixed custom_ids: these keep working on old messages after a restart.
        self.bot.add_view(queue_ui.QueueView(self))
        self.bot.add_view(queue_ui.FeedPostView(self))
        self._poll_task = self.bot.loop.create_task(self._poll_loop())

    def cog_unload(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()

    # -- Poll loop -------------------------------------------------------------

    async def _poll_loop(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            try:
                async with self._cycle_lock:
                    await self._run_poll_cycle()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 -- never let the loop die silently
                log.exception("redditfeed poll cycle crashed; will retry next interval")
            interval = await self.config.poll_interval_seconds()
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise

    async def _run_poll_cycle(self) -> None:
        mappings_raw = await self.config.mappings()
        stagger = await self.config.stagger_seconds()
        fetch_limit = await self.config.fetch_limit()
        dedup_store = await self.config.dedup_store()
        ttl_days = await self.config.dedup_ttl_days()
        now = time.time()

        dedup_store = engine.prune_dedup_store(dedup_store, now, ttl_days)
        qcfg = await self._queue_settings()
        self._last_stats = {}

        first = True
        # Least-recently-polled first, so when a slow or rate-limited source cuts a cycle
        # short the same tail subreddits don't starve every time.
        ordered = sorted(mappings_raw.items(), key=lambda kv: (kv[1].get("last_poll_ts") or 0))
        for key, raw in ordered:
            mapping = SubredditMapping.from_dict(raw)
            if mapping.paused or not mapping.channel_ids:
                continue

            if not first:
                await asyncio.sleep(stagger)
            first = False

            poll_started = time.time()
            advance_cursor = True
            mapping.last_error = None
            try:
                if mapping.approval == constants.APPROVAL_AUTO:
                    dedup_store = await self._poll_one_subreddit(mapping, fetch_limit, dedup_store, now)
                else:
                    dedup_store = await self._queue_one_subreddit(mapping, dedup_store, now, qcfg)
            except RedditSourceError as exc:
                mapping.last_error = str(exc)
                # Fetch failed, nothing was processed: keep the cursor where it was so
                # the posts from this window are picked up on the next successful poll
                # (bounded by MAX_LOOKBACK_SECONDS; dedup prevents any double-posting).
                advance_cursor = False
                log.warning("redditfeed: fetch failed for r/%s: %s", mapping.subreddit, exc)
            except Exception as exc:  # noqa: BLE001 -- one bad subreddit must not stop the rest
                mapping.last_error = f"unexpected error: {exc}"
                log.exception("redditfeed: unexpected error polling r/%s", mapping.subreddit)

            if advance_cursor:
                # Start-of-fetch time, not end: posts created while the fetch/post loop
                # ran are re-fetched next cycle rather than missed (dedup absorbs repeats).
                mapping.last_poll_ts = poll_started
            mappings_raw[key] = mapping.to_dict()

        # Merge instead of overwriting: a mod may have changed mappings (mode, pause,
        # add/remove) while this cycle was awaiting the network.
        async with self.config.mappings() as live:
            for key, raw in mappings_raw.items():
                if key in live:
                    live[key] = self._merge_poll_state(live[key], raw)
        await self.config.dedup_store.set(dedup_store)
        await self._flush_posted()
        try:
            await self._expire_queue(time.time())
        except Exception:  # noqa: BLE001
            log.exception("redditfeed: queue expiry failed")
        await self._announce_source_change()
        await self._announce_lag_change()

    async def _persist_handled(self, keys: list, now: float, queue_entry: Optional[tuple] = None) -> None:
        """Write 'already handled' keys (and the queue record, if any) to Config right now."""
        if queue_entry is not None:
            message_id, entry = queue_entry
            async with self.config.queue() as stored:
                stored[message_id] = entry.to_dict()
        async with self.config.dedup_store() as seen:
            for key in keys:
                seen[key] = now

    async def _announce_source_change(self) -> None:
        """Tell the log channel when the feed switches between data sources."""
        active = getattr(self.source, "active_name", None)
        if active is None or active == self._announced_source:
            return
        previous, self._announced_source = self._announced_source, active
        primary = getattr(self.source, "primary_name", active)
        if previous is None and active == primary:
            return                                   # normal startup, nothing to say
        if active == primary:
            await self._log(f"\u2705 redditfeed: back on {primary}.")
        else:
            await self._log(f"\u26A0\uFE0F redditfeed: {primary} is failing, using **{active}** as a backup "
                            "(coverage may be thinner until it recovers).")

    async def _announce_lag_change(self) -> None:
        """Tell the log channel when the primary source is hours behind Reddit (it answers,
        so this isn't the failure case above), and again when it has caught up."""
        src = self.source
        if not hasattr(src, "primary_stale"):
            return
        lag = src.primary_lag
        if not self._announced_lag and src.primary_stale and lag is not None \
                and lag >= constants.PRIMARY_LAG_ANNOUNCE_SECONDS:
            self._announced_lag = True
            backup = src.supplemented_by
            await self._log(
                f"⚠️ redditfeed: {src.primary_name}'s newest post is {engine._age_text(lag)} old, so it is "
                f"behind Reddit. " + (f"Also reading **{backup}** so new posts aren't missed (it has no scores, so "
                                      "the score gate can't apply to those posts)." if backup else
                                      "The backup couldn't be read either, so new posts may be missed."))
        elif self._announced_lag and not src.primary_stale:
            self._announced_lag = False
            await self._log(f"✅ redditfeed: {src.primary_name} has caught up with Reddit.")

    @staticmethod
    def _merge_poll_state(live: dict, polled: dict) -> dict:
        """Only the poll-owned fields come from the cycle; everything a mod may
        have edited meanwhile (channels, keywords, paused, approval) stays as live."""
        merged = dict(live)
        for field_name in ("last_poll_ts", "last_post_found_ts", "last_post_id", "last_error"):
            merged[field_name] = polled.get(field_name)
        return merged

    async def _poll_one_subreddit(
        self, mapping: SubredditMapping, fetch_limit: int, dedup_store: dict, now: float
    ) -> dict:
        after_ts = engine.compute_after_ts(mapping.last_poll_ts, time.time())
        posts = await self.source.fetch_new_posts(mapping.subreddit, after_ts, fetch_limit)
        posts = engine.sort_posts_oldest_first(posts)

        newest_post = None
        for post in posts:
            if not engine.passes_keyword_filter(post, mapping.require_keywords, mapping.block_keywords):
                continue

            media_items = engine.extract_media_items(post)
            if not media_items:
                continue  # text-only / unsupported post type -- nothing to post

            for channel_id in mapping.channel_ids:
                dedup_key = engine.build_dedup_key(channel_id, post["id"])
                if dedup_key in dedup_store:
                    continue
                channel = self.bot.get_channel(channel_id)
                if channel is None:
                    continue
                await self._post_media_items(channel, post, media_items, mapping.subreddit)
                dedup_store[dedup_key] = now
                await asyncio.shield(self._persist_handled([dedup_key], now))     # see _queue_one_subreddit

            newest_post = post

        if newest_post is not None:
            mapping.last_post_found_ts = newest_post.get("created_utc")
            mapping.last_post_id = newest_post.get("id")

        return dedup_store

    async def _post_media_items(self, channel, post: dict, media_items: list, subreddit: str = "") -> None:
        """Image-only, no text, no embed title/author/footer/link anywhere.

        A single direct image posts as a bare URL (Discord unfurls it inline).
        Multiple images from one post (a gallery) are batched into ONE message
        as multiple image-only embeds sharing a grouping url -- Discord tiles
        those into a single gallery message instead of N separate ones.
        Video/RedGIFs links can't be embedded as an image and always post
        individually as a bare URL. Each message carries the mod-only X button
        (if enabled) and is remembered so a removal can be logged with its source.
        """
        track = (str(post.get("id", "")), subreddit)
        view = await self._x_view()
        image_items, link_items = engine.partition_media_items(media_items)

        if len(image_items) == 1:
            await self._send_text(channel, embeds.build_link_message(post, image_items[0]), track, view)
        elif len(image_items) > 1:
            for batch in engine.chunk_items(image_items, constants.MAX_EMBEDS_PER_MESSAGE):
                if not await self._send_embeds(channel, embeds.build_gallery_embeds(post, batch), track, view):
                    return  # no permission -- don't bother with the rest of this post
                await asyncio.sleep(0.5)

        for item in link_items:
            if item.kind == constants.MEDIA_KIND_REDGIFS_LINK and await self.config.redgifs_mode() == constants.REDGIFS_UPLOAD:
                ok = await self._send_redgifs(channel, post, item, track, view)
            else:
                ok = await self._send_text(channel, embeds.build_link_message(post, item), track, view)
            if not ok:
                return
            await asyncio.sleep(0.5)

    async def _send_redgifs(self, channel, post: dict, item, track, view) -> bool:
        """RedGifs pages don't unfurl in Discord, so upload the clip itself. Any
        problem (RedGifs refusing, clip too big for this server, upload rejected)
        falls back to the plain link, so a post is never lost over this."""
        limit = redgifs.upload_limit(getattr(getattr(channel, "guild", None), "filesize_limit", None))
        try:
            async with self._redgifs_sem:
                filename, data = await self.redgifs.fetch(item.url, limit)
        except redgifs.RedgifsError as exc:
            log.info("redditfeed: RedGifs upload skipped for %s: %s", item.url, exc)
            self._bump("redgifs_link_fallback")
            return await self._send_text(channel, embeds.build_link_message(post, item), track, view)
        kwargs = {"file": discord.File(io.BytesIO(data), filename=filename)}
        if view is not None:
            kwargs["view"] = view
        try:
            message = await channel.send(**kwargs)
            self._note_posted(message, channel, track)
        except discord.Forbidden:
            log.warning("redditfeed: missing permission to post in channel %s", channel.id)
            return False
        except discord.HTTPException as exc:
            log.warning("redditfeed: RedGifs upload rejected in channel %s: %s", channel.id, exc)
            self._bump("redgifs_link_fallback")
            return await self._send_text(channel, embeds.build_link_message(post, item), track, view)
        self._bump("redgifs_uploaded")
        return True

    async def _x_view(self):
        if not await self.config.x_button():
            return None
        return queue_ui.FeedPostView(self)

    def _note_posted(self, message, channel, track) -> None:
        if message is None or not track or getattr(message, "id", None) is None:
            return
        self._posted_buf[str(message.id)] = {
            "sub": track[1], "pid": track[0], "ch": getattr(channel, "id", None), "ts": time.time(),
        }

    async def _flush_posted(self) -> None:
        if not self._posted_buf:
            return
        pending, self._posted_buf = self._posted_buf, {}
        async with self.config.posted_map() as posted:
            posted.update(pending)
            kept = engine.prune_posted_map(posted, time.time())
            posted.clear()
            posted.update(kept)

    async def _send_text(self, channel, content: str, track=None, view=None) -> bool:
        """Returns False on a permission failure (caller should stop posting
        further items to this channel for this post); True otherwise.
        """
        try:
            message = await (channel.send(content, view=view) if view is not None else channel.send(content))
            self._note_posted(message, channel, track)
        except discord.Forbidden:
            log.warning("redditfeed: missing permission to post in channel %s", channel.id)
            return False
        except discord.HTTPException as exc:
            log.warning("redditfeed: failed to post to channel %s: %s", channel.id, exc)
        return True

    async def _send_embeds(self, channel, embed_list: list, track=None, view=None) -> bool:
        try:
            message = await (channel.send(embeds=embed_list, view=view) if view is not None
                             else channel.send(embeds=embed_list))
            self._note_posted(message, channel, track)
        except discord.Forbidden:
            log.warning("redditfeed: missing permission to post in channel %s", channel.id)
            return False
        except discord.HTTPException as exc:
            log.warning("redditfeed: failed to post gallery to channel %s: %s", channel.id, exc)
        return True

    # -- Approval queue -------------------------------------------------------------

    async def _queue_settings(self) -> dict:
        queue = await self.config.queue()
        return {
            "channel_id": await self.config.queue_channel_id(),
            "min_score": await self.config.queue_min_score(),
            "min_age": await self.config.queue_min_age_minutes() * 60,
            "max_pending": await self.config.queue_max_pending(),
            "pending": len(engine.pending_ids(queue)),
        }

    def _bump(self, key: str, n: int = 1) -> None:
        self._last_stats[key] = self._last_stats.get(key, 0) + n

    async def _queue_one_subreddit(
        self, mapping: SubredditMapping, dedup_store: dict, now: float, qcfg: dict,
        *, after: Optional[float] = None, ignore_added: bool = False,
        max_queue: Optional[int] = None, newest_first: bool = False,
    ) -> dict:
        """Manual mode: find posts that have settled (old enough, enough score),
        and put them in the mod queue instead of the public channel. Posts that
        aren't ready yet are simply looked at again next cycle until they age
        out of the lookback window. The keyword arguments are for `backfill`:
        a custom window, ignoring the "mapped after this post" rule, a bigger
        per-run cap, and newest posts first so a cap drops the oldest."""
        queue_channel = self.bot.get_channel(qcfg["channel_id"]) if qcfg["channel_id"] else None
        if queue_channel is None:
            mapping.last_error = "manual approval is on but no queue channel is set (set it in .redditfeed, Queue tab)"
            self._bump("no_queue_channel")
            return dedup_store

        if after is None:
            after = engine.queue_fetch_after(time.time(), mapping.added_ts)
        posts = await self.source.fetch_new_posts(mapping.subreddit, after, constants.QUEUE_FETCH_LIMIT)
        posts = engine.sort_posts_oldest_first(posts)
        if newest_first:
            posts.reverse()
        per_run_cap = max_queue or constants.QUEUE_MAX_PER_SUB_PER_CYCLE

        queued = 0
        newest_post = None
        for post in posts:
            if not engine.passes_keyword_filter(post, mapping.require_keywords, mapping.block_keywords):
                self._bump("keyword_filtered")
                continue
            media_items = engine.extract_media_items(post)
            if not media_items:
                self._bump("no_media")
                continue
            fresh = [c for c in mapping.channel_ids if engine.build_dedup_key(c, post["id"]) not in dedup_store]
            if not fresh:
                self._bump("already_handled")
                continue
            reason = engine.queue_skip_reason(
                post, time.time(), None if ignore_added else mapping.added_ts, qcfg["min_age"], qcfg["min_score"])
            if reason is not None:
                self._bump(reason)
                continue
            if qcfg["pending"] >= qcfg["max_pending"]:
                self._bump("queue_full")
                break
            if queued >= per_run_cap:
                self._bump("per_sub_cap")
                break

            entry = QueueEntry(
                subreddit=mapping.subreddit,
                post=engine.trim_post(post, mapping.subreddit),
                media=[m.to_dict() for m in media_items],
                channel_ids=fresh,
                created_ts=time.time(),
                queue_channel_id=queue_channel.id,
            )
            content, card_embeds = queue_ui.build_queue_message(entry)
            clip = await self._redgifs_preview(queue_channel, media_items)
            fallback_content = content
            if clip is not None:
                content = None      # the clip itself is the preview; the link stays in the card's "open" field
            try:
                message = await self._send_queue_card(queue_channel, content, card_embeds, clip, fallback_content=fallback_content)
            except discord.Forbidden:
                mapping.last_error = "I can't post in the queue channel (need Send Messages, Embed Links, Attach Files)"
                return dedup_store
            except discord.HTTPException as exc:
                log.warning("redditfeed: could not queue a post from r/%s: %s", mapping.subreddit, exc)
                continue
            keys = [engine.build_dedup_key(c, post["id"]) for c in fresh]
            for key in keys:
                dedup_store[key] = now
            # Recorded the moment the card exists, and shielded from a reload that
            # cancels this task right after the send: this used to wait for the end
            # of the whole cycle, so an interrupted cycle re-queued everything.
            await asyncio.shield(self._persist_handled(keys, now, queue_entry=(str(message.id), entry)))
            qcfg["pending"] += 1
            queued += 1
            self._bump("queued")
            newest_post = post
            await asyncio.sleep(constants.QUEUE_POST_DELAY_SECONDS)

        if newest_post is not None:
            mapping.last_post_found_ts = newest_post.get("created_utc")
            mapping.last_post_id = newest_post.get("id")
        return dedup_store

    async def _redgifs_preview(self, queue_channel, media_items: list):
        """`(filename, bytes)` of the RedGifs clip for a queue card, or None (not
        a RedGifs post, previews off, or anything failed: the card then shows the
        plain link like before). Downloaded again if the post is approved."""
        link = next((i for i in media_items if i.kind == constants.MEDIA_KIND_REDGIFS_LINK), None)
        if link is None or await self.config.redgifs_mode() != constants.REDGIFS_UPLOAD:
            return None
        limit = redgifs.upload_limit(getattr(getattr(queue_channel, "guild", None), "filesize_limit", None))
        try:
            async with self._redgifs_sem:
                clip = await self.redgifs.fetch(link.url, limit)
        except redgifs.RedgifsError as exc:
            log.info("redditfeed: no RedGifs preview for %s: %s", link.url, exc)
            self._bump("redgifs_preview_failed")
            return None
        self._bump("redgifs_preview")
        return clip

    async def _send_queue_card(self, channel, content, card_embeds: list, clip, fallback_content=None):
        """Send a queue card, with the clip attached when we have one. If Discord
        rejects the upload, send the card without it (the link is still on it)."""
        view = queue_ui.QueueView(self)
        if clip is not None:
            try:
                return await channel.send(
                    content, embeds=card_embeds, view=view,
                    file=discord.File(io.BytesIO(clip[1]), filename=clip[0]),
                )
            except discord.Forbidden:
                raise
            except discord.HTTPException as exc:
                log.warning("redditfeed: queue clip upload rejected: %s", exc)
                self._bump("redgifs_preview_failed")
                content = fallback_content
        return await channel.send(content, embeds=card_embeds, view=view)

    async def _is_moderator(self, user) -> bool:
        perms = getattr(user, "guild_permissions", None)
        if perms is not None and perms.manage_guild:
            return True
        try:
            return bool(await self.bot.is_mod(user))
        except Exception:  # noqa: BLE001 -- unknown means not allowed
            return False

    async def _log(self, text: str) -> None:
        channel_id = await self.config.log_channel_id()
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None:
            return
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            log.warning("redditfeed: could not write to the log channel")

    async def _deliver(self, entry: QueueEntry) -> int:
        """Post an approved item to its destination channel(s). Returns how many
        channels were reachable."""
        reached = 0
        items = entry.media_items()
        for channel_id in entry.channel_ids:
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                continue
            await self._post_media_items(channel, {"id": entry.post.get("id", "")}, items, entry.subreddit)
            reached += 1
        return reached

    async def handle_queue_action(self, interaction, action: str) -> None:
        """Approve / Reject / Pause on a queue card. Safe against double clicks
        and works on cards from before a restart (state is in Config)."""
        if not await self._is_moderator(interaction.user):
            await interaction.response.send_message("Only moderators can use these buttons.", ephemeral=True)
            return
        message_id = str(interaction.message.id)
        lock = self._queue_locks.setdefault(message_id, asyncio.Lock())
        async with lock:
            raw = (await self.config.queue()).get(message_id)
            if raw is None:
                await interaction.response.send_message("That item isn't in the queue any more.", ephemeral=True)
                return
            entry = QueueEntry.from_dict(raw)
            if entry.status != constants.QUEUE_PENDING:
                await interaction.response.send_message(f"Someone already decided this one ({entry.status}).", ephemeral=True)
                return
            await interaction.response.defer()

            who = interaction.user.mention
            if action == "approve":
                try:
                    reached = await self._deliver(entry)
                except Exception:  # noqa: BLE001 -- leave it pending so a mod can retry
                    log.exception("redditfeed: delivering a queued post failed")
                    await interaction.followup.send("Something went wrong posting that. It's still in the queue.", ephemeral=True)
                    return
                if reached == 0:
                    await interaction.followup.send("I couldn't reach the destination channel(s). It's still in the queue.", ephemeral=True)
                    return
                entry.status = constants.QUEUE_APPROVED
                result = f"\u2705 Approved by {who}: posted to {' '.join(f'<#{c}>' for c in entry.channel_ids)}"
            else:
                entry.status = constants.QUEUE_REJECTED
                result = f"\u274c Rejected by {who}."
                if action == "pause":
                    await self._apply_paused(entry.subreddit, True)
                    result = f"\u23f8\ufe0f Rejected by {who}, and r/{entry.subreddit} is paused (resume it in `.redditfeed`, Feeds tab)."
                    await self._log(f"\u23f8\ufe0f {interaction.user.display_name} paused r/{entry.subreddit} from the approval queue.")
            entry.resolved_ts = time.time()
            entry.resolved_by = interaction.user.id
            async with self.config.queue() as stored:
                stored[message_id] = entry.to_dict()
            await self._flush_posted()

            try:
                await interaction.message.edit(
                    content=None, embeds=queue_ui.resolved_embeds(list(interaction.message.embeds), result),
                    attachments=[], view=None,
                )
            except discord.HTTPException as exc:
                log.warning("redditfeed: could not update a queue card: %s", exc)
        self._queue_locks.pop(message_id, None)

    async def handle_feed_x(self, interaction) -> None:
        """Mod-only delete under a feed post; logs who removed what to the log channel."""
        if not await self._is_moderator(interaction.user):
            await interaction.response.send_message("Only moderators can remove feed posts.", ephemeral=True)
            return
        info = (await self.config.posted_map()).get(str(interaction.message.id)) or {}
        try:
            await interaction.message.delete()
        except discord.NotFound:
            pass
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(f"I couldn't delete it: {exc}", ephemeral=True)
            return
        await interaction.response.send_message("Removed.", ephemeral=True)
        source = f"r/{info['sub']}, https://redd.it/{info['pid']}" if info.get("sub") and info.get("pid") else "source unknown"
        where = f"<#{info['ch']}>" if info.get("ch") else "a feed channel"
        await self._log(f"\u2716\ufe0f {interaction.user.display_name} removed a feed post in {where} ({source}).")

    async def _expire_queue(self, now: float) -> None:
        """Discard undecided items after the TTL (their cards are marked, buttons
        removed) and prune old decided records."""
        expired: list = []
        async with self.config.queue() as stored:
            for message_id in engine.expired_pending_ids(stored, now):
                entry = QueueEntry.from_dict(stored[message_id])
                entry.status = constants.QUEUE_EXPIRED
                entry.resolved_ts = now
                stored[message_id] = entry.to_dict()
                expired.append((message_id, entry.queue_channel_id))
            kept = engine.prune_queue(stored, now)
            for key in [k for k in stored if k not in kept]:
                del stored[key]
        for message_id, channel_id in expired:
            channel = self.bot.get_channel(channel_id) if channel_id else None
            if channel is None:
                continue
            try:
                message = await channel.fetch_message(int(message_id))
                await message.edit(
                    content=None,
                    embeds=queue_ui.resolved_embeds(list(message.embeds), "\u23f3 Expired: nobody decided in 24 hours, discarded."),
                    attachments=[], view=None,
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

    # -- Command tree -------------------------------------------------------------

    @commands.group(name="redditfeed", aliases=["rf"], invoke_without_command=True)
    @commands.guild_only()
    @commands.mod_or_permissions(manage_guild=True)
    async def redditfeed(self, ctx: commands.Context) -> None:
        """Feed control panel (admins). Mods get the help list: status, queue, check, backfill, discover, map."""
        perms = ctx.author.guild_permissions
        if perms.administrator or perms.manage_guild:
            await open_panel(ctx, self, panel_specs.build_specs(), title="Reddit feed", intro=panel_specs.INTRO)
            return
        await ctx.send_help(ctx.command)

    @redditfeed.command(name="version")
    async def redditfeed_version(self, ctx: commands.Context) -> None:
        """Version-probe command -- confirms a deploy actually took."""
        await ctx.send("redditfeed build: source-v11 (approval queue health)")

    async def _map_subreddit(self, name: str, channel_id: int) -> bool:
        """The one place a subreddit gets mapped to a channel -- `add` and the
        discovery Approve button both go through here. True if this created a
        brand-new mapping, False if it only added a channel to an existing one.
        """
        async with self.config.mappings() as mappings:
            raw = mappings.get(name)
            mapping = SubredditMapping.from_dict(raw) if raw else SubredditMapping(subreddit=name)
            if channel_id not in mapping.channel_ids:
                mapping.channel_ids.append(channel_id)
            if raw is None:
                mapping.last_poll_ts = time.time()  # no backfill: starts polling from now
                mapping.added_ts = mapping.last_poll_ts
            mappings[name] = mapping.to_dict()
        return raw is None

    async def _apply_paused(self, name: str, paused: bool) -> bool:
        """The one place a mapping's paused flag is written -- the commands and
        the dashboard page both go through here. False if `name` isn't mapped.
        """
        async with self.config.mappings() as mappings:
            raw = mappings.get(name)
            if not raw:
                return False
            mapping = SubredditMapping.from_dict(raw)
            mapping.paused = paused
            mappings[name] = mapping.to_dict()
        return True

    # -- Changes the panel makes (each returns the message to show, or raises PanelError) -----------------

    @staticmethod
    def _text_channel(guild, channel):
        """The real guild channel for whatever the panel handed over (select values are partial channels)."""
        real = guild.get_channel(channel.id) if guild is not None else None
        real = real if real is not None else channel
        if not hasattr(real, "is_nsfw") or not hasattr(real, "send"):
            raise PanelError("Pick a text channel.")
        return real

    @staticmethod
    def _words(text) -> list:
        """Comma- or newline-separated words, lowercased and de-duplicated."""
        out = []
        for part in re.split(r"[,\n]+", text or ""):
            word = part.strip().lower()
            if word and word not in out:
                out.append(word)
        return out

    async def _mapping_or_raise(self, name: str) -> SubredditMapping:
        raw = (await self.config.mappings()).get(engine.normalize_subreddit(name))
        if not raw:
            raise PanelError(f"r/{engine.normalize_subreddit(name)} isn't mapped.")
        return SubredditMapping.from_dict(raw)

    async def _apply_add(self, guild, member, text: str, channels) -> str:
        """Map one or more subreddits (spaces or commas between them) to one or more age-restricted channels.
        Safe to repeat: it only adds the channel to a subreddit that is already mapped."""
        names = []
        for raw in re.split(r"[\s,]+", text or ""):
            name = engine.normalize_subreddit(raw)
            if name and name not in names:
                names.append(name)
        if not names:
            raise PanelError("Give me at least one subreddit name.")
        picked = list(channels or [])
        if not picked:
            raise PanelError("Pick the channel the posts should go to.")
        real = [self._text_channel(guild, c) for c in picked]
        for channel in real:
            if not channel.is_nsfw():
                raise PanelError(f"{channel.mention} isn't age-restricted. Fix that first; these feeds are NSFW.")
        new = 0
        for name in names:
            for channel in real:
                if await self._map_subreddit(name, channel.id):
                    new += 1
        where = " ".join(c.mention for c in real)
        return (f"Mapped {len(names)} subreddit(s) -> {where}: " + ", ".join(f"r/{n}" for n in names)
                + f". New mappings use **{constants.DEFAULT_APPROVAL}** approval (posts wait in the queue).")

    async def _apply_feed(self, guild, member, name: str, require_text: str, block_text: str, channels) -> str:
        """Edit one subreddit: the channels it posts to and its keyword filters."""
        name = engine.normalize_subreddit(name)
        channel_ids = []
        for channel in channels or []:
            if channel.id not in channel_ids:
                channel_ids.append(channel.id)
        if not channel_ids:
            raise PanelError("Pick at least one channel (use Remove to drop the subreddit).")
        async with self.config.mappings() as mappings:
            raw = mappings.get(name)
            if not raw:
                raise PanelError(f"r/{name} isn't mapped.")
            mapping = SubredditMapping.from_dict(raw)
            mapping.channel_ids = channel_ids
            mapping.require_keywords = self._words(require_text)
            mapping.block_keywords = self._words(block_text)
            mappings[name] = mapping.to_dict()
        return (f"r/{name} posts to {' '.join(f'<#{c}>' for c in channel_ids)}. "
                f"Must contain: {', '.join(mapping.require_keywords) or 'anything'}. "
                f"Never contain: {', '.join(mapping.block_keywords) or 'nothing'}.")

    async def _apply_remove(self, guild, member, name: str) -> str:
        """Remove a subreddit mapping entirely (all its channels)."""
        name = engine.normalize_subreddit(name)
        async with self.config.mappings() as mappings:
            if name not in mappings:
                raise PanelError(f"r/{name} isn't mapped.")
            del mappings[name]
        return f"Removed r/{name}."

    async def _apply_pause(self, guild, member, name: str, paused: bool) -> str:
        name = engine.normalize_subreddit(name)
        if not await self._apply_paused(name, paused):
            raise PanelError(f"r/{name} isn't mapped.")
        return f"r/{name} is now {'paused' if paused else 'active'}."

    async def _apply_switch_mode(self, guild, member, name: str) -> str:
        """manual <-> auto for one subreddit. `manual` = posts wait in the mod queue; `auto` = straight to the channel."""
        name = engine.normalize_subreddit(name)
        async with self.config.mappings() as mappings:
            raw = mappings.get(name)
            if not raw:
                raise PanelError(f"r/{name} isn't mapped.")
            mapping = SubredditMapping.from_dict(raw)
            mapping.approval = constants.APPROVAL_AUTO if mapping.approval == constants.APPROVAL_MANUAL else constants.APPROVAL_MANUAL
            mappings[name] = mapping.to_dict()
        return f"r/{name} is now **{mapping.approval}**."

    async def _apply_mode_all(self, guild, member, mode: str) -> str:
        """Set every mapped subreddit to `manual` or `auto` at once."""
        parsed = engine.parse_approval(mode)
        if parsed is None:
            raise PanelError("Mode must be manual or auto.")
        async with self.config.mappings() as mappings:
            for name, raw in list(mappings.items()):
                mapping = SubredditMapping.from_dict(raw)
                mapping.approval = parsed
                mappings[name] = mapping.to_dict()
            count = len(mappings)
        return f"{count} subreddit(s) are now **{parsed}**."

    async def _apply_pause_all(self, guild, member, action: str) -> str:
        """Pause every feed, or resume exactly the feeds a previous pause-all paused.
        Feeds that were already paused by hand are never touched by either, so resuming
        doesn't wake something a moderator stopped on purpose. Keywords, channels and
        approval modes are untouched: this only flips the paused flag."""
        paused = engine.parse_pause_action(action)
        if paused is None:
            raise PanelError("Pick pause or resume.")
        by_all = [str(n) for n in await self.config.paused_by_all()]
        changed = 0
        async with self.config.mappings() as mappings:
            if paused:
                for name, raw in list(mappings.items()):
                    mapping = SubredditMapping.from_dict(raw)
                    if mapping.paused:
                        continue
                    mapping.paused = True
                    mappings[name] = mapping.to_dict()
                    if name not in by_all:
                        by_all.append(name)
                    changed += 1
            else:
                for name in by_all:
                    raw = mappings.get(name)      # a feed removed since then is simply gone
                    if not raw:
                        continue
                    mapping = SubredditMapping.from_dict(raw)
                    if mapping.paused:
                        mapping.paused = False
                        mappings[name] = mapping.to_dict()
                        changed += 1
                by_all = []
            total = len(mappings)
        await self.config.paused_by_all.set(by_all)
        if paused:
            return (f"Paused {changed} of {total} feed(s); the rest were already paused. "
                    "Nothing posts until you resume them. Posts already waiting in the queue can still be approved.")
        return f"Resumed {changed} feed(s). Feeds you had paused by hand stay paused."

    async def _apply_reset_all(self, guild, member, _value=None) -> str:
        """Remove EVERY subreddit mapping and forget what was already posted. Settings, the denied list and learned topics are kept."""
        async with self.config.mappings() as mappings:
            removed = len(mappings)
            mappings.clear()
        await self.config.dedup_store.set({})
        async with self.config.queue() as stored:
            now = time.time()
            for message_id in engine.pending_ids(stored):
                stored[message_id]["status"] = constants.QUEUE_EXPIRED
                stored[message_id]["resolved_ts"] = now
        return f"Removed {removed} mapping(s) and cleared the dedup memory. Pending queue items were discarded."

    async def _apply_queue_channel(self, guild, member, channel) -> str:
        """Set the mod-only, age-restricted channel where manual-approval posts wait."""
        if channel is None:
            raise PanelError("Pick a channel.")
        real = self._text_channel(guild, channel)
        if not real.is_nsfw():
            raise PanelError(f"{real.mention} must be age-restricted (the previews are explicit).")
        if real.permissions_for(real.guild.default_role).view_channel:
            raise PanelError(f"{real.mention} is visible to @everyone. Make it mods-only first.")
        await self.config.queue_channel_id.set(real.id)
        return f"Queue channel set to {real.mention}. Manual-approval posts will appear there."

    async def _apply_queue_gates(self, guild, member, values: dict) -> str:
        """Only queue posts with at least this score and this age; stop queueing at the cap."""
        try:
            score = int(float(values["min_score"]))
            age = int(float(values["min_age"]))
            cap = int(float(values["max_pending"]))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Every box needs a plain number.")
        score, age, cap = max(0, score), max(0, age), max(1, cap)
        await self.config.queue_min_score.set(score)
        await self.config.queue_min_age_minutes.set(age)
        await self.config.queue_max_pending.set(cap)
        return f"Queue gates: score {score}+, at least {age} min old, at most {cap} waiting."

    async def _apply_queue_clear(self, guild, member, _value=None) -> str:
        """Reject everything waiting in the queue. Nothing is posted and those posts never come back (they stay deduped)."""
        stored = await self.config.queue()
        if not engine.pending_ids(stored):
            raise PanelError("Nothing is waiting.")
        now = time.time()
        cleared: list = []
        async with self.config.queue() as live:
            for message_id in engine.pending_ids(live):
                entry = QueueEntry.from_dict(live[message_id])
                entry.status = constants.QUEUE_REJECTED
                entry.resolved_ts, entry.resolved_by = now, member.id
                live[message_id] = entry.to_dict()
                cleared.append((message_id, entry.queue_channel_id))
        result = f"\u274c Cleared by {member.mention} (queue cleared, nothing posted)."
        failed = 0
        for message_id, channel_id in cleared:
            channel = self.bot.get_channel(channel_id) if channel_id else None
            try:
                message = await channel.fetch_message(int(message_id))
                await message.edit(content=None, embeds=queue_ui.resolved_embeds(list(message.embeds), result),
                                   attachments=[], view=None)
            except (AttributeError, discord.NotFound, discord.Forbidden, discord.HTTPException):
                failed += 1       # card gone or unreachable: the record is already closed either way
            await asyncio.sleep(0.3)
        await self._log(f"\U0001F9F9 {member.display_name} cleared the redditfeed queue ({len(cleared)} item(s) rejected).")
        note = f" ({failed} card(s) couldn't be edited, usually because they were already deleted.)" if failed else ""
        return f"Rejected {len(cleared)} waiting item(s). Nothing was posted.{note}"

    async def _apply_x_button(self, guild, member, on: bool) -> str:
        """The mod-only X under new feed posts (existing posts keep theirs)."""
        await self.config.x_button.set(bool(on))
        return f"X button is now {'on' if on else 'off'} for new posts."

    async def _apply_redgifs(self, guild, member, mode: str) -> str:
        """`upload`: post RedGifs clips as a playable video file. `link`: post the bare link (Discord won't embed it)."""
        value = (mode or "").strip().lower()
        if value not in (constants.REDGIFS_UPLOAD, constants.REDGIFS_LINK):
            raise PanelError("Choose upload or link.")
        await self.config.redgifs_mode.set(value)
        return f"RedGifs posts will now use **{value}**."

    async def _apply_log_channel(self, guild, member, channel) -> str:
        """Where X removals and queue pauses are logged."""
        if channel is None:
            raise PanelError("Pick a channel.")
        await self.config.log_channel_id.set(channel.id)
        return f"Logging to {getattr(channel, 'mention', channel.id)}."

    async def _apply_category(self, guild, member, category) -> str:
        """Category where `discover` may create new channels (cleared = it never creates one)."""
        if category is None:
            await self.config.new_channel_category_id.set(None)
            return "`discover` will no longer create channels."
        await self.config.new_channel_category_id.set(category.id)
        return f"`discover` may create new channels in {getattr(category, 'name', None) or category.id}."

    async def _apply_prefix(self, guild, member, prefix: str) -> str:
        """Text put in front of new channel names. Blank goes back to the default."""
        value = (prefix or "").strip() or constants.DEFAULT_CHANNEL_PREFIX
        await self.config.new_channel_prefix.set(value)
        return f"New channel names will start with `{value}`."

    async def _apply_polling(self, guild, member, values: dict) -> str:
        """The shared poll interval and the pause between individual subreddit requests."""
        try:
            interval = int(float(values["interval"]))
            stagger = float(values["stagger"])
        except (KeyError, TypeError, ValueError):
            raise PanelError("Both boxes need a plain number.")
        clamped, gap = engine.clamp_poll_interval(interval), engine.clamp_stagger(stagger)
        await self.config.poll_interval_seconds.set(clamped)
        await self.config.stagger_seconds.set(gap)
        note = f" (raised from {interval} to the {clamped}s floor)" if clamped != interval else ""
        return f"Polling every {clamped}s{note}, {gap}s between subreddits."

    async def _apply_undeny(self, guild, member, name: str) -> str:
        """Let a subreddit denied in `discover` be suggested again."""
        name = engine.normalize_subreddit(name)
        async with self.config.denied_subreddits() as denied:
            if name not in denied:
                raise PanelError(f"r/{name} isn't on the denied list.")
            denied.remove(name)
        return f"r/{name} can be suggested again."

    @redditfeed.command(name="status")
    async def redditfeed_status(self, ctx: commands.Context) -> None:
        """Per-subreddit status: channel(s), last poll, last post found, active/paused."""
        mappings_raw = await self.config.mappings()
        if not mappings_raw:
            await ctx.send("No subreddits mapped yet. Open `.redditfeed` and use Add in the Feeds tab.")
            return
        mappings = [SubredditMapping.from_dict(raw) for raw in mappings_raw.values()]
        lines = embeds.build_status_lines(mappings)
        text = "\n\n".join(lines)
        for chunk_start in range(0, len(text), 1900):
            await ctx.send(text[chunk_start : chunk_start + 1900])

    @redditfeed.command(name="source")
    async def redditfeed_source(self, ctx: commands.Context) -> None:
        """Which data source is serving the feed, and any recent source errors."""
        src = self.source
        if not hasattr(src, "active_name"):
            await ctx.send("Single data source (no fallback configured).")
            return
        lines = [f"Serving from: **{src.active_name or 'nothing yet'}** (primary: {src.primary_name}"
                 f"{', skipped for now after repeated failures' if src.primary_skipped else ''})"]
        lag = getattr(src, "primary_lag", None)
        if lag is not None:
            lines.append(f"Newest post {src.primary_name} has returned: **{engine._age_text(lag)}** old"
                         + (f" (behind Reddit; also reading **{src.supplemented_by}**)" if src.primary_stale and src.supplemented_by
                            else " (behind Reddit; no backup could be read)" if src.primary_stale else ""))
        for name, err in sorted(src.last_errors.items()):
            lines.append(f"{name}: {err[:300]}")
        await ctx.send("\n".join(lines))

    # -- Queue + feed settings ---------------------------------------------------------

    @redditfeed.command(name="queue")
    async def redditfeed_queue(self, ctx: commands.Context) -> None:
        """Show the approval queue: where it is, what's waiting, and what the last cycle did."""
        stored = await self.config.queue()
        pending = engine.pending_ids(stored)
        channel_id = await self.config.queue_channel_id()
        mappings = [SubredditMapping.from_dict(r) for r in (await self.config.mappings()).values()]
        manual = sum(1 for m in mappings if m.approval == constants.APPROVAL_MANUAL)
        stats = self._last_stats or {}
        lines = [
            f"Queue channel: {f'<#{channel_id}>' if channel_id else '**not set** (`.redditfeed` > Queue tab)'}",
            f"Waiting for a decision: **{len(pending)}** (cap {await self.config.queue_max_pending()})",
            f"Queued only when a post is at least **{await self.config.queue_min_age_minutes()} min** old "
            f"and has **{await self.config.queue_min_score()}+** score",
            f"Subreddits: {manual} manual, {len(mappings) - manual} auto. X button: "
            f"{'on' if await self.config.x_button() else 'off'}. Log: <#{await self.config.log_channel_id()}>",
        ]
        lag = getattr(self.source, "primary_lag", None)
        if lag is not None:
            lines.append(f"Newest post the source has returned: {engine._age_text(lag)} old"
                         + (" (it is behind Reddit, see `.redditfeed source`)" if getattr(self.source, "primary_stale", False) else ""))
        if stats:
            lines.append("Last cycle: " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in sorted(stats.items())))
        await ctx.send("\n".join(lines))

    @redditfeed.command(name="map")
    async def redditfeed_map(self, ctx: commands.Context, category: Optional[discord.CategoryChannel] = None) -> None:
        """Show what maps where, and which channels in a category aren't mapped.
        Uses the category from the panel's Discovery tab unless you name one."""
        guild = ctx.guild
        if category is None:
            category_id = await self.config.new_channel_category_id()
            found = guild.get_channel(category_id) if category_id else None
            category = found if hasattr(found, "text_channels") else None
        mappings = [SubredditMapping.from_dict(raw) for raw in (await self.config.mappings()).values()]
        if not mappings:
            await ctx.send("No subreddits mapped yet. Open `.redditfeed` and use Add in the Feeds tab.")
            return
        category_channels = {c.id: c.name for c in category.text_channels} if category else {}
        lines = embeds.build_mapping_overview(
            mappings, category_channels, category.name if category else None,
            {c.id for c in guild.text_channels}, telegram=await self._telegram_channels())
        for page in embeds.paginate_lines(lines):
            await ctx.send(page)

    async def _telegram_channels(self) -> dict:
        """{channel_id: label} for channels the tgfeed cog feeds, so `map` doesn't
        call them unmapped. Empty when tgfeed isn't loaded."""
        tg = self.bot.get_cog("TGFeed")
        if tg is None:
            return {}
        try:
            raw = await tg.config.mappings()
        except Exception:  # noqa: BLE001 -- a broken neighbour cog must not break this command
            log.exception("redditfeed: could not read tgfeed mappings")
            return {}
        out = {}
        for item in sorted(raw.values(), key=lambda r: (r.get("title") or "").lower()):
            channel_id = int(item.get("channel_id") or 0)
            if channel_id:
                out[channel_id] = f"TG topic \"{(item.get('title') or item.get('topic_id'))}\"" + (" (paused)" if item.get("paused") else "")
        return out

    @redditfeed.command(name="backfill")
    async def redditfeed_backfill(self, ctx: commands.Context, subreddit: str, hours: int = 24) -> None:
        """Queue older posts for approval: `.redditfeed backfill <sub> [hours]` (default 24, max 168).
        Manual-approval subreddits only. Follows the queue gates (min age / score / cap), newest
        first, at most 25 per run; posts already queued or posted are never repeated."""
        name = engine.normalize_subreddit(subreddit)
        raw = (await self.config.mappings()).get(name)
        if not raw:
            await ctx.send(f"r/{name} isn't mapped.")
            return
        mapping = SubredditMapping.from_dict(raw)
        if mapping.approval != constants.APPROVAL_MANUAL:
            await ctx.send(f"r/{name} is in auto mode, so a backfill would post straight into the channel. "
                           f"Switch it first (`.redditfeed`, Feeds tab), backfill, review, then switch back.")
            return
        if not mapping.channel_ids or mapping.paused:
            await ctx.send(f"r/{name} is paused or has no channel; fix that first.")
            return
        hours = min(max(int(hours), 1), constants.BACKFILL_MAX_HOURS)
        async with ctx.typing():
            async with self._cycle_lock:             # the poll loop also writes the dedup store
                saved_stats, self._last_stats = self._last_stats, {}
                try:
                    dedup_store = await self.config.dedup_store()
                    qcfg = await self._queue_settings()
                    now = time.time()
                    try:
                        dedup_store = await self._queue_one_subreddit(
                            mapping, dedup_store, now, qcfg, after=now - hours * 3600, ignore_added=True,
                            max_queue=constants.BACKFILL_MAX_POSTS, newest_first=True)
                    except RedditSourceError as exc:
                        await ctx.send(f"r/{name}: the source failed: {exc}")
                        return
                    await self.config.dedup_store.set(dedup_store)
                    stats = self._last_stats
                finally:
                    self._last_stats = saved_stats
        if mapping.last_error:
            await ctx.send(f"r/{name}: {mapping.last_error}")
            return
        queued = stats.get("queued", 0)
        notes = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in sorted(stats.items()) if k != "queued")
        await ctx.send(f"Backfill r/{name}, last {hours}h: **{queued}** post(s) added to the queue"
                       + (f". Not queued: {notes}." if notes else ".")
                       + (" Cap reached: run it again for more." if stats.get("per_sub_cap") else "")
                       + (" The queue is full: clear some first." if stats.get("queue_full") else ""))

    @redditfeed.command(name="check")
    async def redditfeed_check(self, ctx: commands.Context, subreddit: str) -> None:
        """Dry run for one subreddit: what the source returns right now and why each
        recent post would (or wouldn't) be queued or posted. Changes nothing."""
        name = engine.normalize_subreddit(subreddit)
        raw = (await self.config.mappings()).get(name)
        if not raw:
            await ctx.send(f"r/{name} isn't mapped.")
            return
        mapping = SubredditMapping.from_dict(raw)
        qcfg = await self._queue_settings()
        now = time.time()
        after = engine.queue_fetch_after(now, mapping.added_ts)
        async with ctx.typing():
            try:
                posts = await self.source.fetch_new_posts(name, after, constants.QUEUE_FETCH_LIMIT)
            except RedditSourceError as exc:
                await ctx.send(f"r/{name}: the source failed: {exc}")
                return
        dedup_store = await self.config.dedup_store()
        served = getattr(self.source, "active_name", None) or "source"
        if getattr(self.source, "supplemented_by", None):
            served += f" + {self.source.supplemented_by}"
        posts = sorted(posts, key=lambda p: p.get("created_utc") or 0, reverse=True)
        header = (f"**r/{name}** [{'paused, ' if mapping.paused else ''}{mapping.approval}] via **{served}**: "
                  f"{len(posts)} post(s) in the window since "
                  f"<t:{int(after)}:R>. Queue gates: {qcfg['min_age'] // 60} min old, score {qcfg['min_score']}+.")
        if mapping.added_ts:
            header += f" Mapped <t:{int(mapping.added_ts)}:R> (older posts are never backfilled)."
        if not posts:
            header += ("\nThe source returned nothing. Either nothing was posted in the window, or the source hasn't "
                       "indexed it yet (Arctic Shift can lag Reddit by a while). Compare with `.redditfeed source`.")
            await ctx.send(header)
            return
        lines = [header, ""]
        for post in posts[:10]:
            age = engine._age_text(now - float(post.get("created_utc") or now))
            score = post.get("score") if post.get("score") is not None else "?"
            verdict = engine.diagnose_post(post, now, mapping, dedup_store, qcfg["min_age"], qcfg["min_score"])
            title = (post.get("title") or "").strip().replace("\n", " ")[:50]
            lines.append(f"`{post.get('id')}` {age} ago, score {score}: {verdict} - {title}")
        if len(posts) > 10:
            lines.append(f"...and {len(posts) - 10} older post(s)")
        for page in embeds.paginate_lines(lines):
            await ctx.send(page)

    # -- Discovery: suggest subreddits, mods approve/deny with a preview ---------------

    async def _approve_suggestion(self, name: str, channel_id=None, new_name=None, guild=None, display_name: str = ""):
        """Map an approved subreddit. Creates the destination channel first when the
        proposal was a new one. Returns (created_new_mapping, channel_id)."""
        if channel_id is None:
            channel_id = await self._ensure_channel(guild, new_name)
        created = await self._map_subreddit(name, channel_id)
        async with self.config.denied_subreddits() as denied:
            if name in denied:
                denied.remove(name)
        topic = discovery.topic_of(display_name or name)
        if topic:
            async with self.config.learned_topics() as learned:
                learned[topic] = channel_id     # next time this topic is proposed straight into the same channel
        return created, channel_id

    async def _ensure_channel(self, guild, new_name):
        """Reuse a channel with this name if one exists (an earlier approval in the
        same run may have just made it), else create it in the configured category."""
        if guild is None or not new_name:
            raise discovery.DestinationError("No destination channel to create.")
        async with self._channel_lock:
            wanted = new_name.lower()
            for channel in guild.text_channels:
                if channel.name.lower() == wanted:
                    if not channel.is_nsfw():
                        raise discovery.DestinationError(f"{channel.mention} exists but isn't age-restricted. Fix that, then approve again.")
                    return channel.id
            category_id = await self.config.new_channel_category_id()
            category = guild.get_channel(category_id) if category_id else None
            if category is None:
                raise discovery.DestinationError(
                    "I'm not allowed to create channels yet. Set a category in `.redditfeed` (Discovery tab), "
                    "or pick an existing channel from the dropdown."
                )
            try:
                channel = await guild.create_text_channel(
                    new_name, category=category, nsfw=True, reason="redditfeed discover: approved subreddit"
                )
            except discord.Forbidden:
                raise discovery.DestinationError("I need Manage Channels to create that channel.")
            except discord.HTTPException as exc:
                raise discovery.DestinationError(f"Discord refused to create the channel: {exc}")
            return channel.id

    async def _deny_suggestion(self, name: str) -> None:
        async with self.config.denied_subreddits() as denied:
            if name not in denied:
                denied.append(name)

    @redditfeed.command(name="discover")
    async def redditfeed_discover(
        self,
        ctx: commands.Context,
        prefixes: str,
        channel: Optional[discord.TextChannel] = None,
        min_subscribers: int = constants.DISCOVER_DEFAULT_MIN_SUBSCRIBERS,
    ) -> None:
        """Suggest NSFW subreddits whose NAME STARTS WITH a prefix, each with a
        link, a preview of recent top posts, a PROPOSED destination channel and
        Approve/Deny buttons.

        Several prefixes: `feet,foot,sole` (max 5). Leave the channel out and each
        card proposes one (an existing channel that matches, or a new one if a
        category is set in the panel's Discovery tab); a dropdown on the card changes
        it. Give a channel to force every card to it. Run it in an age-restricted
        channel (previews are explicit). Examples:
        `.redditfeed discover feet,foot`   `.redditfeed discover feet #feet 5000`
        """
        if not ctx.channel.is_nsfw() or (channel is not None and not channel.is_nsfw()):
            await ctx.send(
                "Both this channel and the target channel must be age-restricted. "
                "Previews are explicit, and approved feeds post there."
            )
            return
        prefix_list = discovery.parse_prefixes(prefixes)
        if not prefix_list:
            await ctx.send("Give me one or more name prefixes (letters, numbers, underscores), e.g. `feet,foot`.")
            return
        if self._discover_lock.locked():
            await ctx.send("A discovery run is already in progress. Give it a minute.")
            return

        async with self._discover_lock:
            try:
                await self._run_discovery(ctx, prefix_list, channel, max(0, min_subscribers))
            except Exception:  # noqa: BLE001 -- surface it instead of dying silently
                log.exception("redditfeed: discovery run crashed")
                await ctx.send("Discovery hit an unexpected error. Check the bot logs.")

    async def _destination_inputs(self, ctx: commands.Context) -> dict:
        """What the proposal needs from the server: age-restricted channels to match
        against, topics learned from earlier approvals, and whether creating is allowed."""
        guild = getattr(ctx, "guild", None)
        skip = {ctx.channel.id, await self.config.queue_channel_id()}
        channels = [
            (c.id, c.name) for c in (guild.text_channels if guild is not None else [])
            if c.is_nsfw() and c.id not in skip
        ]
        category_id = await self.config.new_channel_category_id()
        return {
            "channels": channels,
            "learned": await self.config.learned_topics(),
            "can_create": bool(guild is not None and category_id and guild.get_channel(category_id) is not None),
            "prefix": await self.config.new_channel_prefix() or constants.DEFAULT_CHANNEL_PREFIX,
        }

    async def _run_discovery(
        self, ctx: commands.Context, prefixes: list[str], channel, min_subscribers: int
    ) -> None:
        dest_inputs = await self._destination_inputs(ctx) if channel is None else None
        raw_results: list[dict] = []
        failures: list[str] = []
        async with ctx.typing():
            for i, prefix in enumerate(prefixes):
                if i:
                    await asyncio.sleep(constants.DISCOVER_STAGGER_SECONDS)
                try:
                    raw_results.extend(
                        await self.source.search_subreddits(prefix, min_subscribers, constants.DISCOVER_SEARCH_LIMIT)
                    )
                except RedditSourceError as exc:
                    failures.append(f"`{prefix}`: {exc}")

            mapped = await self.config.mappings()
            denied = await self.config.denied_subreddits()
            suggestions, stats = discovery.filter_candidates(raw_results, mapped.keys(), denied)
            await ctx.send(discovery.format_summary(stats, len(suggestions), prefixes, min_subscribers, failures))

            for i, candidate in enumerate(suggestions):
                if i:
                    await asyncio.sleep(constants.DISCOVER_STAGGER_SECONDS)
                preview_failed = False
                try:
                    posts = await self.source.fetch_new_posts(
                        candidate.name,
                        time.time() - constants.PREVIEW_WINDOW_SECONDS,
                        constants.PREVIEW_FETCH_LIMIT,
                    )
                except RedditSourceError:
                    posts, preview_failed = [], True
                preview = discovery.pick_preview(posts)
                if channel is not None:
                    dest = discovery.Destination(channel_id=channel.id, reason="the channel you chose")
                else:
                    dest = discovery.propose_destination(candidate.display_name or candidate.name, **dest_inputs)
                suggestion_embeds = discovery_ui.build_suggestion_embeds(
                    candidate, preview, dest.channel_id or 0, preview_failed=preview_failed, destination=dest
                )
                view = discovery_ui.SuggestionView(
                    self, candidate.name, dest.channel_id, suggestion_embeds, ctx.author.id,
                    new_name=dest.new_name, guild=getattr(ctx, "guild", None),
                    display_name=candidate.display_name or candidate.name,
                )
                try:
                    view.message = await ctx.channel.send(embeds=suggestion_embeds, view=view)
                except discord.Forbidden:
                    await ctx.send("I can't post embeds here. I need Send Messages and Embed Links in this channel.")
                    return
                except discord.HTTPException as exc:
                    log.warning("redditfeed: could not post suggestion for r/%s: %s", candidate.name, exc)

    # -- Dashboard page ------------------------------------------------------------
    # Registration is handled by DashboardIntegration (dashboard_integration.py).
    # Everything the page can do is also in the `.redditfeed` panel; the page is a
    # second front end over the same config, and writes go through _apply_paused.

    async def _on_bot_loop(self, coro):
        """Run `coro` on the bot's own event loop and await its result.

        The dashboard calls page handlers from its web thread's event loop, not
        Red's. Anything that writes Red Config (asyncio locks, the JSON driver)
        or talks to Discord must run on the bot's loop; across loops it can raise
        "bound to a different event loop" or race the poll loop. If we are
        already on the bot's loop this just awaits inline.
        """
        loop = getattr(self.bot, "loop", None)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or loop is running:
            return await coro
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, loop))

    async def _dashboard_can_edit(self, user, guild: discord.Guild) -> bool:
        """Same bar as the command group: bot owner, Manage Server, or mod role."""
        if await self.bot.is_owner(user):
            return True
        member = guild.get_member(user.id)
        if member is None:
            return False
        if member.guild_permissions.manage_guild:
            return True
        return await self.bot.is_mod(member)

    async def _dashboard_apply_pause(
        self, user, guild: discord.Guild, subreddit: str, action: str
    ) -> tuple[str, str]:
        """Permission-checked pause/resume for the dashboard. Returns
        (notification category, message). Checks happen here, in the write path
        itself, not only in whether the form was shown.
        """
        paused = engine.parse_pause_action(action)
        if paused is None:
            return "error", "Unknown action."
        if not await self._dashboard_can_edit(user, guild):
            return "error", "You need the mod role or Manage Server to do that."
        name = engine.normalize_subreddit(subreddit)
        visible = engine.mappings_for_channels(
            await self.config.mappings(), {c.id for c in guild.text_channels}
        )
        if name not in {m.subreddit for m in visible}:
            return "error", f"r/{name} isn't mapped to a channel in this server."
        if not await self._on_bot_loop(self._apply_paused(name, paused)):
            return "error", f"r/{name} isn't mapped."
        return "success", f"r/{name} is now {'paused' if paused else 'active'}."

    @dashboard_page(
        name="feeds",
        description="View RedditFeed subreddit feeds and pause or resume them.",
        methods=("GET", "POST"),
    )
    async def dashboard_redditfeed(self, user: discord.User, guild: discord.Guild, **kwargs):
        can_edit = await self._dashboard_can_edit(user, guild)
        guild_channel_ids = {c.id for c in guild.text_channels}
        notifications = []
        form = None

        Form = kwargs.get("Form")
        if Form is not None and can_edit:
            import wtforms  # shipped with the dashboard; imported lazily so the cog loads without it

            class PauseForm(Form):
                def __init__(self):
                    super().__init__(prefix="redditfeed_pause_form_")

                subreddit: wtforms.SelectField = wtforms.SelectField(
                    "Subreddit", validators=[wtforms.validators.InputRequired()]
                )
                action: wtforms.SelectField = wtforms.SelectField(
                    "Action",
                    choices=[
                        (constants.DASHBOARD_ACTION_PAUSE, "Pause"),
                        (constants.DASHBOARD_ACTION_RESUME, "Resume"),
                    ],
                )
                submit: wtforms.SubmitField = wtforms.SubmitField("Apply")

            form = PauseForm()
            visible = engine.mappings_for_channels(await self.config.mappings(), guild_channel_ids)
            form.subreddit.choices = [(m.subreddit, f"r/{m.subreddit}") for m in visible]
            if form.validate_on_submit() and await form.validate_dpy_converters():
                category, message = await self._dashboard_apply_pause(
                    user, guild, form.subreddit.data, form.action.data
                )
                notifications.append({"message": message, "category": category})

        # Read after any write so the table shows the new state.
        visible = engine.mappings_for_channels(await self.config.mappings(), guild_channel_ids)
        channel_names = {c.id: f"#{c.name}" for c in guild.text_channels}
        rows = engine.build_dashboard_rows(visible, channel_names, time.time())

        health = ""
        if can_edit and hasattr(self.config, "queue"):
            queue = await self.config.queue()
            n, age, expired = engine.queue_health(queue, guild_channel_ids, time.time())
            cap = await self.config.queue_max_pending()
            health = f"{n} pending here · oldest {age} min · {expired} expired in 24h · shared limit {cap}"
            if cap and len(engine.pending_ids(queue)) >= cap:
                health += " · Queue full"
        result = {
            "status": 0,
            "web_content": {
                "source": PAGE_TEMPLATE, "health": health,
                "rows": rows,
                "form": form,
                "can_edit": can_edit,
                "guild_name": guild.name,
            },
        }
        if notifications:
            result["notifications"] = notifications
        return result
