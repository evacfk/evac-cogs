"""The Hunger Games: a weekly, numbered event run by Hana.

Sunday: the Reaping (4 drawn, 8 volunteer seats, swap requests, a 9 PM top-up draw). Monday: training
challenges in public threads plus a crowd-judged interview. Tuesday noon: Training Scores and the
sponsorship shop. Tuesday-Friday 7 PM: live arena broadcasts. Saturday 7 PM: the Finale and the Crowning.

Everything lives in one Config dict per guild (`current`), advanced by a single loop, so a restart picks up
where it left off: a broadcast resumes at the next unposted line. A training challenge that was mid-run
during a restart is lost (it scores 0); that is the accepted risk.
"""
from __future__ import annotations

import asyncio
import io
import logging
import random
import time
import weakref
from datetime import timedelta

import discord
from redbot.core import Config, bank, commands

from . import content, embeds, engine, prediction_pool
from . import panel as panel_specs
from . import views as ui
from .constants import (
    BROADCAST_SECONDS, CANNON_BEAT, CANNON_BUDGET, CHALLENGES, COG_VERSION, CONFIG_IDENTIFIER, DEFAULT_GUILD,
    DEFAULT_MEMBER, DRAW_AT_REAPING, FEAST_SECONDS, FINALE_SECONDS, ITEMS, MAX_TRIBUTES, MIN_MESSAGES_7D, MIN_TRIBUTES,
    NEXT_FLAVOR, POST_GAP, REPORTS_KEPT, SCENE_GAP, STAFF_ROLE_IDS, STRATEGIES, TEST_POST_GAP, TICK_SECONDS,
    TEST_TRAINING_REMINDER_LEAD, TOPUP_TARGET, TRAINING_REMINDER_LEAD,
)
from .predictions import Predictions
from .settings_panel import PanelError, open_panel

try:   # the images need Pillow; without it the cog posts text cards only
    from . import arena_art
except ImportError:   # pragma: no cover
    arena_art = None

log = logging.getLogger("red.evac-cogs.hungergames")
_DISCORD_ERRORS = (discord.Forbidden, discord.NotFound, discord.HTTPException)
NONE = discord.AllowedMentions.none()
TEST_NAMES = ("Glimmer-bot", "Cato-tron", "Foxface 3000", "Thresh.exe", "Rue-mba", "Marvel-ous", "Clove Bot",
              "Peeta Bread", "Finnick-y", "Johanna Byte", "Beetee Beep")


class HungerGames(Predictions, commands.Cog):
    """The Hunger Games: a weekly Reaping, training challenges, live arena broadcasts and sponsorship."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=CONFIG_IDENTIFIER, force_registration=True)
        self.config.register_guild(payment_done={}, last_sunday=None, **DEFAULT_GUILD)
        self.config.register_member(**DEFAULT_MEMBER)
        self._locks: dict = {}
        self.rng = random.Random()
        self.pool = content.load_events()
        self.ciphers = content.load_ciphers()
        self._sessions: dict = {}
        self._pins: set = set()   # messages we pinned: Discord's "pinned a message" notice for them gets deleted
        self._shops = weakref.WeakSet()
        self._board_updates = {}  # guild -> (last rendered state, earliest retry time)
        self._unloaded = False
        self.views = ui.persistent_views(self)
        if hasattr(bot, "add_view"):
            for view in self.views:
                bot.add_view(view)   # buttons keep working across restarts
        self._task = self.bot.loop.create_task(self._loop())

    def cog_unload(self):
        self._unloaded = True
        self._task.cancel()
        for view in (*self.views, *self._shops):
            try:
                view.stop()
            except Exception:
                pass

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        uid = str(user_id)
        for guild in self.bot.guilds:
            async with self._lock(guild.id):
                await self.config.member_from_ids(guild.id, user_id).clear()
                conf = self.config.guild(guild)
                ed = await conf.current()
                if predictions := ed.get("predictions"):
                    predictions["free"].pop(uid, None)
                    if uid in predictions["bets"] or any(row["sponsor"] == uid for row in ed["ledger"]):
                        opted_out = predictions.setdefault("receipt_opt_out", [])
                        if uid not in opted_out:
                            opted_out.append(uid)
                    await conf.current.set(ed)
                async with conf.prediction_payments() as payments:
                    for rows in payments.values():
                        if uid in rows:
                            rows[uid]["suppress_receipt"] = True
                async with self.config.guild(guild).last_participation() as previous:
                    for field in ("members", "sponsors"):
                        if str(user_id) in previous.get(field, []):
                            previous[field].remove(str(user_id))
                hall = await self.config.guild(guild).hall()
                for h in hall:
                    if h.get("uid") == str(user_id):
                        h["uid"], h["name"] = None, "a former member"
                await self.config.guild(guild).hall.set(hall)
                async with self.config.guild(guild).bank_reviews() as rows:
                    for row in rows:
                        for field in ("uid", "tribute"):
                            if row.get(field) == str(user_id):
                                row[field] = None

    def _lock(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    @staticmethod
    def _now() -> float:
        return time.time()

    # =================================================================================================
    # small helpers
    # =================================================================================================

    async def _is_staff(self, member) -> bool:
        if any(r.id in STAFF_ROLE_IDS for r in getattr(member, "roles", [])):
            return True
        perms = getattr(member, "guild_permissions", None)
        if perms is not None and (perms.administrator or perms.manage_guild):
            return True
        try:
            return bool(await self.bot.is_owner(member))
        except Exception:
            return False

    async def _lurker_role_id(self, guild):
        cog = self.bot.get_cog("Lurker")
        if cog is None:
            return None
        try:
            return await cog.config.guild(guild).lurker_role_id()
        except Exception:
            return None

    async def _is_lurker(self, member) -> bool:
        rid = await self._lurker_role_id(member.guild)
        return bool(rid) and any(r.id == rid for r in member.roles)

    async def _messages_7d(self, guild, now: float):
        """{uid: messages in the last 7 Pacific days} from ServerPulse, or None if it can't be read."""
        pulse = self.bot.get_cog("ServerPulse")
        if pulse is None or not hasattr(pulse, "_days"):
            return None
        today = engine.local_date(now)
        try:
            days = await pulse._days(guild.id, today - timedelta(days=6), today)
        except Exception:
            log.warning("hungergames: could not read ServerPulse counts", exc_info=True)
            return None
        counts: dict = {}
        for doc in (days or {}).values():
            for src in ((doc or {}).get("u") or {}, (doc or {}).get("ub") or {}):
                for uid, n in src.items():
                    counts[str(uid)] = counts.get(str(uid), 0) + int(n)
        return counts

    def _channel(self, guild, s: dict, ed: dict | None = None):
        cid = (ed or {}).get("channel_id") or s["channel_id"]
        return guild.get_channel(cid) if cid else None

    @staticmethod
    def _mention(ed: dict, uid: str) -> str:
        t = ed["roster"].get(uid)
        if t is None:
            return f"<@{uid}>" if uid.isdigit() else uid
        return t["name"] if t.get("fake") else f"<@{uid}>"

    @staticmethod
    def _decision(ed: dict, uid) -> None:
        uid = str(uid)
        if uid not in ed.setdefault("decisions", []):
            ed["decisions"].append(uid)

    @staticmethod
    async def _ack(interaction):
        """Acknowledge a press inside 3 seconds; the real reply comes later via _done."""
        try:
            if not interaction.response.is_done():
                await interaction.response.defer()
        except _DISCORD_ERRORS:
            pass

    @staticmethod
    async def _done(interaction, **kwargs):
        try:
            await interaction.edit_original_response(**kwargs)
        except _DISCORD_ERRORS:
            pass

    async def _send(self, channel, *args, **kwargs):
        if channel is None:
            return None
        kwargs.setdefault("allowed_mentions", NONE)
        try:
            return await channel.send(*args, **kwargs)
        except _DISCORD_ERRORS:
            log.warning("hungergames: could not post in %s", getattr(channel, "id", "?"), exc_info=True)
            return None

    async def _edit(self, channel, message_id, **kwargs):
        if channel is None or not message_id:
            return
        try:
            await channel.get_partial_message(message_id).edit(**kwargs)
        except _DISCORD_ERRORS:
            log.debug("hungergames: could not edit message %s", message_id, exc_info=True)

    async def _pin(self, channel, message, ed: dict):
        if channel is None or message is None:
            return
        old = ed["messages"].get("pinned")
        if old:
            try:
                await channel.get_partial_message(old).unpin()
            except _DISCORD_ERRORS:
                pass
        self._pins.add(message.id)   # before pinning: the notice can beat the API reply
        try:
            await message.pin()
            ed["messages"]["pinned"] = message.id
        except _DISCORD_ERRORS:
            self._pins.discard(message.id)
            log.warning("hungergames: could not pin (needs Manage Messages)")

    @commands.Cog.listener()
    async def on_message(self, message):
        """Delete the system line Discord posts when we pin: "Hana pinned a message to this channel"."""
        if not self._pins or message.type != discord.MessageType.pins_add:
            return
        pinned = getattr(getattr(message, "reference", None), "message_id", None)
        if pinned not in self._pins or message.author.id != self.bot.user.id:
            return
        self._pins.discard(pinned)
        try:
            await message.delete()
        except _DISCORD_ERRORS:
            log.debug("hungergames: could not delete a pin notice", exc_info=True)

    async def _unpin_last_crown(self, guild):
        """The last edition's Victor card stays pinned all week; the next Reaping takes its place."""
        gconf = self.config.guild(guild)
        last = await gconf.last_crown()
        if not last:
            return
        channel = guild.get_channel(last.get("channel"))
        if channel is not None:
            try:
                await channel.get_partial_message(last["message"]).unpin()
            except _DISCORD_ERRORS:
                log.debug("hungergames: could not unpin the last Victor card", exc_info=True)
        await gconf.last_crown.set({})

    def _pings(self, s: dict, ed: dict, users=()) -> tuple:
        """(prefix text, allowed_mentions) for a ping of the HG role plus some tributes. Test runs never ping."""
        if ed.get("test"):
            return "", NONE
        role_id = s["ping_role_id"]
        prefix = f"<@&{role_id}> " if role_id else ""
        objs = [discord.Object(id=int(u)) for u in users if str(u).isdigit()]
        roles = [discord.Object(id=role_id)] if role_id else []
        return prefix, discord.AllowedMentions(roles=roles, users=objs, everyone=False)

    async def _teaser(self, guild, s: dict, ed: dict, text: str):
        if ed.get("test") or not s["teaser_channel_id"]:
            return
        await self._send(guild.get_channel(s["teaser_channel_id"]), text)

    async def _render_reaping(self, guild, s: dict, ed: dict):
        channel = self._channel(guild, s, ed)
        view = ui.ReapingView(self) if engine.current_phase(ed) in ("reaping", "second_reaping") else None
        await self._edit(channel, ed["messages"].get("reaping"), embed=embeds.reaping_embed(ed), view=view)

    # =================================================================================================
    # the draft
    # =================================================================================================

    async def _draft(self, guild, s: dict, ed: dict, k: int, now: float) -> list:
        """Draw k tributes (fakes in a test run). Adds them to the roster and returns their ids."""
        if k <= 0:
            return []
        if ed.get("test"):
            out = []
            for name in TEST_NAMES:
                uid = "fake" + name.split()[0].lower().replace("-", "").replace(".", "")
                if uid in ed["roster"] or uid in ed["withdrawn"]:
                    continue
                ed["roster"][uid] = engine.new_tribute(name, "drafted", fake=True)
                out.append(uid)
                if len(out) >= k:
                    break
            return out
        counts = await self._messages_7d(guild, now)
        if counts is None:
            log.warning("hungergames: ServerPulse not available, drafting with equal odds")
        lurker_id = await self._lurker_role_id(guild)
        members = await self.config.all_members(guild)
        people = []
        for m in guild.members:
            people.append({
                "uid": m.id, "bot": m.bot,
                "messages": counts.get(str(m.id), 0) if counts is not None else MIN_MESSAGES_7D,
                "lurker": bool(lurker_id) and any(r.id == lurker_id for r in m.roles),
                "opt_out": members.get(m.id, {}).get("opt_out", False),
            })
        pool = engine.draft_pool(people, ed["roster"], min_messages=MIN_MESSAGES_7D,
                                 last_tributes=s["last_tributes"], withdrawn=ed["withdrawn"])
        drawn = engine.weighted_draw(pool, k, self.rng)
        for uid in drawn:
            member = guild.get_member(int(uid))
            ed["roster"][uid] = engine.new_tribute(member.display_name if member else uid, "drafted")
        return drawn

    # =================================================================================================
    # the loop
    # =================================================================================================

    async def _loop(self):
        await self.bot.wait_until_red_ready()
        while True:
            for guild in list(self.bot.guilds):
                try:
                    await self._tick(guild)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("hungergames: tick failed for guild %s", guild.id)
            await asyncio.sleep(TICK_SECONDS)

    async def _tick(self, guild, now: float | None = None) -> None:
        now = now or self._now()
        gconf = self.config.guild(guild)
        async with self._lock(guild.id):
            s = await gconf.all()
            ed = (s["current"] or None)
            if s["prediction_payments"]:
                await self._pay_predictions(guild, ed["edition"] if ed else None, s["prediction_payments"])
            if s["enabled"]:
                sunday, sched = engine.next_reaping(now)
                due = now >= sched[0][1] and s["last_sunday"] != sunday.isoformat()
                if due and ed is not None and ed.get("test"):
                    await self._send(self._channel(guild, s, ed), "🛑 Test run stopped: the real Reaping is starting.")
                    await self._cleanup_threads(guild, ed)
                    await self._retire_board(self._channel(guild, s, ed), ed)
                    ed = None
                if due and ed is None:
                    await gconf.last_sunday.set(sunday.isoformat())
                    ed = await self._start_edition(guild, s, sched, now, test=False)
                    await gconf.current.set(ed)
                    return
            if ed is None:
                return
            await self._recover_purchase(guild, ed)
            await self._recover_wager(guild, ed)
            if ed.get("prediction_cancel_requested"):
                await self._cancel_prediction_edition(guild, s, ed)
                return
            b = ed.get("broadcast")
            if ed.get("victor") and (not b or b["pos"] >= len(b["queue"])):
                if "settlement" in ed:
                    await self._crown(guild, s, ed)
                elif not ed.get("test"):
                    # Older builds advanced the cursor before paying. No safe way to
                    # infer a partial payout or partial member stats from balances.
                    previous = next((h for h in s["hall"] if h["edition"] == ed["edition"]), None)
                    if previous:
                        ed["prize"] = previous["prize"]
                        cut, _ = engine.prize(engine.total_spend(ed), s["prize_share"], 0)
                        ed["minted"] = max(0, ed["prize"] - cut)
                    else:
                        amount, _ = engine.prize(engine.total_spend(ed), s["prize_share"], s["prize_floor"])
                        ed["prize_review"] = True
                        await self._review(guild, ed, "legacy finale and stats", ed["victor"], amount)
                await self._finish(guild, s, ed)
                return
            if engine.broadcasting(ed):
                await self._refresh_board(guild, s, ed, now)
                if now >= b["next_ts"]:
                    item = b["queue"][b["pos"]]
                    b["pos"] += 1
                    nxt = b["queue"][b["pos"]] if b["pos"] < len(b["queue"]) else None
                    slow = item["t"] == "line" and nxt is not None and nxt["t"] == "line"
                    if ed.get("test"):
                        gap = TEST_POST_GAP
                    elif not slow:
                        gap = SCENE_GAP
                    elif b.get("gap"):
                        gap = (b["gap"] * 0.8, b["gap"] * 1.2)
                    else:
                        gap = POST_GAP
                    b["next_ts"] = now + self.rng.uniform(*gap)
                    if item["t"] == "victor":
                        ed["settlement"] = {"payment": "ready"}
                    await gconf.current.set(ed)   # mark it posted first: never double-post after a crash
                    await self._post_item(guild, s, ed, item)
                    if item["t"] == "victor":
                        await self._finish(guild, s, ed)
                        return
                    await gconf.current.set(ed)
                return
            if b is not None:
                ed["broadcast"] = None
            step = engine.due_step(ed, now)
            if step is None and self._training_reminder_due(ed, now):
                ed["training_reminded"] = True
                await gconf.current.set(ed)   # mark it first: never double-ping after a crash
                await self._remind_training(guild, ed)
            if step is None:
                await self._refresh_board(guild, s, ed, now)
                if b is not None:
                    await gconf.current.set(ed)
                return
            handler = getattr(self, f"_step_{step}")
            result = await handler(guild, s, ed, now)
            if result == "cancelled":
                await gconf.current.set({})
                return
            ed["step"] += 1
            await gconf.current.set(ed)
            if step in ("broadcast", "finale"):
                await self._refresh_board(guild, s, ed, now)

    # =================================================================================================
    # steps
    # =================================================================================================

    async def _start_edition(self, guild, s: dict, sched: list, now: float, *, test: bool, admin=None) -> dict:
        number = 0 if test else s["edition_number"] + 1
        channel_id = s["test_channel_id"] if test else s["channel_id"]
        ed = engine.new_edition(number, sched, test=test, channel_id=channel_id, rng=self.rng)
        if not test and number <= s["prediction_pilot_through"]:
            ed["predictions"] = {"free": {}, "bets": {}, "debits_under_review": []}
        drawn = await self._draft(guild, s, ed, DRAW_AT_REAPING, now)
        if admin is not None:
            ed["roster"][str(admin.id)] = engine.new_tribute(admin.display_name, "volunteer")
        ed["step"] = 1   # the Reaping itself
        channel = self._channel(guild, s, ed)
        prefix, mentions = self._pings(s, ed, drawn)
        names = ", ".join(self._mention(ed, u) for u in drawn) or "nobody (no one was eligible)"
        text = (f"{prefix}🎯 **{engine.edition_title(ed)}** begins! The Reaping is open.\n"
                f"Hana reaches into the bowl and draws: {names}.\n"
                "May the odds be ever in your favor. 🙋 Volunteers, the seats are open!")
        if not test:
            await self._unpin_last_crown(guild)
        msg = await self._send(channel, text, embed=embeds.reaping_embed(ed), view=ui.ReapingView(self),
                               allowed_mentions=mentions)
        if msg is not None:
            ed["messages"]["reaping"] = msg.id
            await self._pin(channel, msg, ed)
        await self._teaser(guild, s, ed, f"🎯 **{engine.edition_title(ed)}**: the Reaping is open in {channel.mention if channel else 'the Hunger Games channel'}. Volunteer as tribute!")
        return ed

    async def _step_second_reaping(self, guild, s, ed, now):
        need = max(0, TOPUP_TARGET - len(ed["roster"]))
        drawn = await self._draft(guild, s, ed, need, now)
        channel = self._channel(guild, s, ed)
        if drawn:
            prefix, mentions = self._pings(s, ed, drawn)
            await self._send(channel, f"{prefix}🎲 **Second Reaping!** Hana draws {', '.join(self._mention(ed, u) for u in drawn)}. "
                             "Volunteers have until midnight to take a drafted tribute's place.",
                             allowed_mentions=mentions)
        else:
            await self._send(channel, "🎲 **Second Reaping:** no extra draw needed. Volunteers have until midnight to swap in.")
        await self._render_reaping(guild, s, ed)

    async def _step_lock(self, guild, s, ed, now):
        channel = self._channel(guild, s, ed)
        for target, req in ed["swap_requests"].items():
            await self._edit(channel, req.get("message_id"), content=f"⌛ The Reaping closed. {self._mention(ed, target)} keeps their seat.",
                             view=None, allowed_mentions=NONE)
        ed["swap_requests"] = {}
        await self._edit(channel, ed["messages"].get("reaping"), embed=embeds.reaping_embed(ed, closed=True), view=None)
        if len(ed["roster"]) < MIN_TRIBUTES:
            await self._send(channel, f"😶 Only {len(ed['roster'])} tributes this week, and the Games need {MIN_TRIBUTES}. "
                             "The Gamemakers cancel this one. See you next Sunday!")
            return "cancelled"
        if not ed.get("test"):
            await self.config.guild(guild).edition_number.set(ed["edition"])
            for uid, t in ed["roster"].items():
                if not uid.isdigit():
                    continue
                mconf = self.config.member_from_ids(guild.id, int(uid))
                await mconf.editions.set(await mconf.editions() + 1)
                key = "volunteered" if t["origin"] == "volunteer" else "drafted"
                await getattr(mconf, key).set(await getattr(mconf, key)() + 1)
        await self._send(channel, embed=embeds.roster_embed(
            ed, f"🔒 The tributes of {engine.edition_title(ed)}",
            f"Training opens {embeds.ts(engine.step_ts(ed['schedule'], 'training'), 'F')}."))

    async def _step_training(self, guild, s, ed, now):
        channel = self._channel(guild, s, ed)
        prefix, mentions = self._pings(s, ed, [])
        await self._send(channel, f"🏋️ **Training is open!** Each tribute has their own thread below. Everyone can watch. "
                         f"Cheer for your favorite interview answers. {embeds.challenge_menu_line()}")
        for uid, t in ed["roster"].items():
            if t.get("fake"):
                self._fake_training(ed, uid)
                continue
            starter = await self._send(channel, f"🏋️ Training Center — **{t['name']}**")
            if starter is None:
                continue
            try:
                thread = await starter.create_thread(name=f"Training — {t['name']}"[:100], auto_archive_duration=1440)
            except _DISCORD_ERRORS:
                log.warning("hungergames: could not open a training thread (needs Create Public Threads)")
                continue
            ed["threads"][str(thread.id)] = uid
            ed.setdefault("starters", {})[str(thread.id)] = starter.id
            await self._send(thread, embeds.training_intro(ed, uid), view=ui.TrainingView(self),
                             allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=int(uid))]))

    def _fake_training(self, ed: dict, uid: str) -> None:
        t = ed["roster"][uid]
        for kind in CHALLENGES:
            t["challenges"][kind] = {"acc": self.rng.uniform(20, 70), "time": self.rng.uniform(8, 40), "finished": True}
        t["interview"] = {"q": "test", "a": "beep boop", "message_id": None}
        ed["cheers"][uid] = [f"v{i}" for i in range(self.rng.randint(0, 5))]

    def _training_reminder_due(self, ed: dict, now: float) -> bool:
        if ed.get("training_reminded") or engine.current_phase(ed) != "training":
            return False
        close = engine.step_ts(ed["schedule"], "training_close")
        lead = TEST_TRAINING_REMINDER_LEAD if ed.get("test") else TRAINING_REMINDER_LEAD
        return close - lead <= now < close

    async def _remind_training(self, guild, ed: dict) -> None:
        """Ping each tribute with something left to do, in their own training thread (next to the buttons)."""
        for tid, uid in ed.get("threads", {}).items():
            t = ed["roster"].get(uid)
            if t is None or t.get("fake"):
                continue
            left = embeds.training_left(t)
            if not left:
                continue
            thread = await self._thread(guild, tid)
            if thread is None:
                continue
            await self._send(thread, embeds.training_reminder(ed, uid, left),
                             allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=int(uid))]))

    async def _step_training_close(self, guild, s, ed, now):
        engine.score_challenges(ed["roster"])
        charisma = engine.charisma_scores(ed["cheers"], list(ed["roster"]))
        for uid, t in ed["roster"].items():
            t["stats"]["charisma"] = charisma[uid]
        await self._lock_threads(guild, ed)
        await self._send(self._channel(guild, s, ed),
                         f"🔒 **Training is over.** The Gamemakers are scoring. Scores and sponsorship open "
                         f"{embeds.ts(engine.step_ts(ed['schedule'], 'scores'), 'F')}.")

    async def _thread(self, guild, tid):
        """The thread object, or None if it is gone or unreachable."""
        try:
            return guild.get_channel_or_thread(int(tid)) or await guild.fetch_channel(int(tid))
        except _DISCORD_ERRORS:
            return None

    async def _lock_threads(self, guild, ed):
        """Training is over: lock the training threads so they stay readable (everyone can see how the
        others did) but nobody can post in them. Needs Manage Threads."""
        for tid in ed.get("threads", {}):
            thread = await self._thread(guild, tid)
            if thread is None:
                continue
            try:
                await thread.edit(locked=True)
            except _DISCORD_ERRORS:
                log.warning("hungergames: could not lock thread %s (needs Manage Threads)", tid, exc_info=True)

    async def _cleanup_threads(self, guild, ed):
        """The edition is over: delete its training threads and the starter posts they hang from. The
        starter post is only deleted once its thread is gone, so a failed delete never orphans a thread."""
        for tid in list(ed.get("threads", {})):
            thread = await self._thread(guild, tid)
            if thread is not None:
                try:
                    await thread.delete()
                except _DISCORD_ERRORS:
                    log.warning("hungergames: could not delete thread %s (needs Manage Threads)", tid, exc_info=True)
                    continue
            starter = ed.get("starters", {}).get(tid)
            channel = guild.get_channel(ed.get("channel_id") or 0)
            if starter and channel is not None:
                try:
                    await channel.get_partial_message(starter).delete()
                except _DISCORD_ERRORS:
                    log.debug("hungergames: could not delete starter post %s", starter, exc_info=True)

    async def _step_scores(self, guild, s, ed, now):
        channel = self._channel(guild, s, ed)
        prefix, mentions = self._pings(s, ed, [])
        msg = await self._send(channel, f"{prefix}📊 The Training Scores are in.",
                               embed=embeds.scores_embed(ed), view=self._arena_view(ed, shop=True), allowed_mentions=mentions)
        if msg is not None:
            ed["messages"]["scores"] = msg.id
            await self._pin(channel, msg, ed)

    async def _step_broadcast(self, guild, s, ed, now):
        gone = [u for u, t in ed["roster"].items()
                if t["alive"] and not t.get("fake") and guild.get_member(int(u)) is None]
        number = ed["broadcasts_done"] + 1
        queue = engine.run_broadcast(ed, self.pool, self.rng, gone=gone)
        target = (FINALE_SECONDS if number > 4 else FEAST_SECONDS if number == ed["feast_broadcast"]
                  else BROADCAST_SECONDS)
        ed["broadcast"] = {"queue": queue, "pos": 0, "next_ts": now + 5, "gap": engine.line_gap(queue, target)}
        prefix, mentions = self._pings(s, ed, [])
        if number > 4:
            text = f"{prefix}🏟️ **The Finale of {engine.edition_title(ed)} is starting now!** Only one walks out."
        else:
            text = f"{prefix}📺 **{engine.edition_title(ed)}, broadcast {number}** is starting now! Sponsorship pauses until it ends."
        await self._send(self._channel(guild, s, ed), text, allowed_mentions=mentions)

    _step_finale = _step_broadcast

    def _avatar_for(self, guild, ed):
        def url(uid):
            t = ed["roster"].get(str(uid))
            if not t or t.get("fake") or not str(uid).isdigit():
                return None
            member = guild.get_member(int(uid))
            avatar = getattr(member, "display_avatar", None)
            return avatar.url if avatar is not None else None
        return url

    @staticmethod
    def _next_update(b: dict) -> tuple:
        """(when the next post is due, a flavour line) for the card's countdown; none after the last post."""
        if b["pos"] >= len(b["queue"]):
            return None, ""
        return b["next_ts"], NEXT_FLAVOR[b["pos"] % len(NEXT_FLAVOR)]

    async def _edit_card(self, channel, message_id, embed) -> bool:
        if channel is None or not message_id:
            return False
        try:
            await channel.get_partial_message(message_id).edit(embed=embed)
            return True
        except _DISCORD_ERRORS:
            log.debug("hungergames: could not edit scene card %s", message_id, exc_info=True)
            return False

    async def _close_card(self, guild, channel, ed):
        """The scene is over: redraw its card without the "next update" countdown, which would go stale."""
        b = ed["broadcast"]
        card = b.get("card")
        if not card or not card.get("id"):
            return
        queue = b["queue"]
        head = queue[card["head"]] if card["head"] is not None else {"title": "📺 Live from the arena", "scene": ""}
        lines = [i for i in queue[card["start"]:b["pos"] - 1] if i["t"] == "line"]
        await self._edit_card(channel, card["id"], embeds.scene_embed(head, lines))

    async def _post_scene_line(self, guild, channel, ed, item):
        """A broadcast line goes into the current scene card (one message per phase, edited as lines arrive).
        The card is rebuilt from the saved queue each time, so a restart or a deleted card never loses a line."""
        b = ed["broadcast"]
        queue, idx = b["queue"], b["pos"] - 1
        card = b.get("card")
        if card is None:
            card = {"id": None, "start": idx, "head": None}
        head = queue[card["head"]] if card["head"] is not None else {"title": "📺 Live from the arena", "scene": ""}
        lines = [i for i in queue[card["start"]:idx + 1] if i["t"] == "line"]
        if card["id"] and embeds.scene_text_len(head, lines) > embeds.CARD_LIMIT:
            card = {"id": None, "start": idx, "head": card["head"]}   # full: carry on in a fresh card, same header
            head = queue[card["head"]] if card["head"] is not None else head
            lines = [item]
        embed = embeds.scene_embed(head, lines, *self._next_update(b))
        if card["id"] and await self._edit_card(channel, card["id"], embed):
            b["card"] = card
            return
        msg = await self._send(channel, embed=embed)
        if msg is not None:
            card["id"] = msg.id
            b["card"] = card

    async def _post_item(self, guild, s, ed, item):
        channel = self._channel(guild, s, ed)
        kind = item["t"]
        b = ed["broadcast"]
        if kind != "line":
            await self._close_card(guild, channel, ed)
        if kind == "header":
            msg = await self._send(channel, embed=embeds.scene_embed(item, [], *self._next_update(b)))
            b["card"] = {"id": msg.id if msg is not None else None, "start": b["pos"], "head": b["pos"] - 1}
        elif kind == "line":
            await self._post_scene_line(guild, channel, ed, item)
        elif kind == "fallen":
            b["card"] = None
            await self._post_fallen(guild, channel, ed, item)
            if item.get("night") is not None:   # the Finale goes straight on to the Crowning
                await self._post_board(channel, ed)
        elif kind == "victor":
            b["card"] = None
            await self._crown(guild, s, ed)

    async def _art(self, fn, *args):
        """Run a Pillow render off the event loop. None if Pillow is missing or the render fails."""
        if arena_art is None:
            return None
        try:
            return await asyncio.get_running_loop().run_in_executor(None, fn, *args)
        except Exception:
            log.exception("hungergames: could not render an image")
            return None

    async def _avatar_bytes(self, guild, ed, uid):
        t = ed["roster"].get(str(uid))
        if not t or t.get("fake") or not str(uid).isdigit():
            return None
        member = guild.get_member(int(uid))
        avatar = getattr(member, "display_avatar", None)
        if avatar is None or not hasattr(avatar, "replace"):
            return None
        try:
            return await avatar.replace(size=256, format="png").read()
        except Exception:
            return None

    async def _post_fallen(self, guild, channel, ed, item):
        """The cannons, one at a time (a beat between each), then the Fallen wall once they have all sounded."""
        avatar = self._avatar_for(guild, ed)
        uids = [u for u in item["uids"] if u in ed["roster"]]
        beat = 0 if ed.get("test") else min(CANNON_BEAT, CANNON_BUDGET / max(1, len(uids)))
        reveal = len(uids) > 1 and beat > 0
        msg = await self._send(channel, embed=embeds.fallen_embed(ed, item, avatar, shown=1 if reveal else None))
        if msg is None or not uids:
            return
        if reveal:
            for k in range(2, len(uids) + 1):
                await asyncio.sleep(beat)
                try:
                    await msg.edit(embed=embeds.fallen_embed(ed, item, avatar, shown=None if k == len(uids) else k))
                except _DISCORD_ERRORS:
                    log.debug("hungergames: could not reveal a cannon", exc_info=True)
        entries = [(ed["roster"][u]["name"], await self._avatar_bytes(guild, ed, u)) for u in uids]
        png = await self._art(arena_art.render_fallen, entries, item.get("night"), len(engine.alive_ids(ed))) \
            if arena_art is not None else None
        if png:
            try:
                await msg.edit(embed=embeds.fallen_embed(ed, item, avatar, image="attachment://fallen.png"),
                               attachments=[discord.File(io.BytesIO(png), filename="fallen.png")])
            except _DISCORD_ERRORS:
                log.warning("hungergames: could not attach the Fallen wall (needs Attach Files)", exc_info=True)

    def _arena_view(self, ed, *, shop):
        predictions = "predictions" in ed
        if not shop and not predictions:
            return None
        view = ui.ArenaView(self, shop=shop, predictions=predictions)
        self._shops.add(view)  # stop message-specific callbacks on unload
        return view

    @staticmethod
    def _board_state(ed):
        board = ed["messages"].get("board")
        return (board or ed["messages"].get("scores"), ed["step"], engine.broadcasting(ed),
                len(ed["ledger"]) if board else 0, prediction_pool.pot_total(ed))

    async def _refresh_board(self, guild, s, ed, now):
        """Repaint on reload, phase changes and purchases, never on every story line."""
        state = self._board_state(ed)
        mid, _, live, _, _ = state
        previous, retry = self._board_updates.get(guild.id, (None, 0))
        if not mid or (previous == state and (not retry or now < retry)):
            return
        channel = self._channel(guild, s, ed)
        if channel is None:
            return
        board = ed["messages"].get("board")
        # A restart after the first cannon wall can leave only the scores pinned.
        if board or not ed["broadcasts_done"] or live:
            embed = embeds.board_embed(ed) if board else embeds.scores_embed(ed)
            view = self._arena_view(ed, shop=engine.shop_open(ed))
            # Older score announcements advertised an open shop in their message text.
            content = {"content": None} if not board and live else {}
            try:
                await channel.get_partial_message(mid).edit(embed=embed, view=view, allowed_mentions=NONE, **content)
            except discord.NotFound:
                pass  # replace a deleted post below
            except _DISCORD_ERRORS:
                self._board_updates[guild.id] = (state, now + 60)
                log.warning("hungergames: could not refresh spectator message %s", mid, exc_info=True)
                return
            else:
                self._board_updates[guild.id] = (state, 0)
                return
        await self._post_board(channel, ed)
        if ed["messages"].get("board") != board:
            await self.config.guild(guild).current.set(ed)
        else:
            self._board_updates[guild.id] = (state, now + 60)

    async def _retire_board(self, channel, ed):
        await self._delete_message(channel, ed["messages"].get("board"))
        if not ed["broadcasts_done"] and ed["messages"].get("scores"):
            await self._edit(channel, ed["messages"]["scores"], content="This edition was cancelled.",
                             embed=None, view=None)

    async def _post_board(self, channel, ed):
        """A fresh arena board at the bottom of the channel after each night: it is always the last thing there.
        The previous night's board is deleted and the new one pinned."""
        old = ed["messages"].get("board")
        view = self._arena_view(ed, shop=engine.shop_open(ed))
        msg = await self._send(channel, embed=embeds.board_embed(ed), view=view)
        if msg is None:
            return
        ed["messages"]["board"] = msg.id
        self._board_updates[channel.guild.id] = (self._board_state(ed), 0)
        await self._pin(channel, msg, ed)
        await self._delete_message(channel, old)

    async def _delete_message(self, channel, message_id):
        if channel is None or not message_id:
            return
        try:
            await channel.get_partial_message(message_id).delete()
        except _DISCORD_ERRORS:
            log.debug("hungergames: could not delete message %s", message_id, exc_info=True)

    async def _settle_prize(self, guild, s, ed, member):
        state = ed["settlement"]
        current = self.config.guild(guild).current
        if state["payment"] == "ready":
            amount, minted = engine.prize(engine.total_spend(ed), s["prize_share"], s["prize_floor"])
            state.update(payment="paying", amount=amount)
            await current.set(ed)
            if member is not None:
                try:
                    await bank.deposit_credits(member, amount)
                except Exception:
                    log.exception("hungergames: could not verify the victor payment")
                else:
                    ed.update(prize=amount, minted=minted)
                    state["payment"] = "paid"
                    await current.set(ed)
        if state["payment"] == "paying":
            # A crash could have occurred either side of Red's deposit.
            await self._review(guild, ed, "prize", ed["victor"], state["amount"])
            state["payment"] = "review"
            await current.set(ed)

    async def _record_results(self, guild, ed):
        conf = self.config.guild(guild)
        state = ed["settlement"]
        uid = ed["victor"]
        if "targets" not in state:
            # Snapshot all absolute results before writing the first member.
            targets = {}
            for tid, t in ed["roster"].items():
                if tid.isdigit():
                    m = await self.config.member_from_ids(guild.id, int(tid)).all()
                    targets[tid] = dict(kills=m["kills"] + t["kills"], deaths=m["deaths"] + int(not t["alive"]),
                                        best_score=max(m["best_score"], t["score"]), wins=m["wins"] + int(tid == uid))
            state["targets"] = targets
            await conf.current.set(ed)
        for tid, fields in state["targets"].items():
            member = self.config.member_from_ids(guild.id, int(tid))
            for key, value in fields.items():
                await getattr(member, key).set(value)
        hall = await conf.hall()
        if not any(h["edition"] == ed["edition"] for h in hall):
            t = ed["roster"][uid]
            hall.append({"edition": ed["edition"], "title": engine.edition_title(ed), "uid": uid, "name": t["name"],
                         "score": t["score"], "kills": t["kills"], "prize": ed["prize"], "ts": self._now()})
            await conf.hall.set(hall)
        state["recorded"] = True
        await conf.current.set(ed)
        dispatch = getattr(getattr(self, "bot", None), "dispatch", None)
        if dispatch is not None and uid in state["targets"]:
            dispatch("wonderland_badge_progress", guild.id, int(uid),
                     {"Arena wins": state["targets"][uid]["wins"]})

    async def _crown(self, guild, s, ed):
        uid = ed["victor"]
        state = ed["settlement"]
        if not ed.get("test"):
            member = guild.get_member(int(uid)) if uid.isdigit() and not ed["roster"][uid].get("fake") else None
            await self._queue_prediction_payments(guild, ed, uid)
            await self._settle_prize(guild, s, ed, member)
            if not state.get("recorded"):
                await self._record_results(guild, ed)
            role = guild.get_role(s["victor_role_id"]) if s["victor_role_id"] else None
            if member and role and role not in member.roles:
                try:
                    await member.add_roles(role, reason=f"Victor of {engine.edition_title(ed)}")
                except _DISCORD_ERRORS:
                    log.warning("hungergames: could not give the Victor role")
        if not state.get("announced"):
            # Discord posting is best effort. Never repeat the role ping after a crash.
            state["announced"] = True
            await self.config.guild(guild).current.set(ed)
            await self._announce_crown(guild, s, ed)

    async def _announce_crown(self, guild, s, ed):
        channel = self._channel(guild, s, ed)
        uid, prize = ed["victor"], ed["prize"]
        currency = "coins"
        if not ed.get("test"):
            try:
                currency = await bank.get_currency_name(guild)
            except Exception:
                pass
        wins = ed["settlement"].get("targets", {}).get(uid, {}).get("wins")
        awards = engine.awards(ed)
        prefix, mentions = self._pings(s, ed, [uid])
        text = f"{prefix}🏆 {self._mention(ed, uid)} is the Victor of **{engine.edition_title(ed)}**!"
        t = ed["roster"][uid]
        png = await self._art(
            arena_art.render_victor, t["name"], engine.edition_title(ed),
            [("score", t["score"]), ("kills", t["kills"]), ("parachutes", t["parachutes"]),
             ("sponsors", len(engine.sponsors_of(ed, uid)))], await self._avatar_bytes(guild, ed, uid),
            f"Prize {prize:,} {currency}" if prize else "") if arena_art is not None else None
        msg = None
        if png:
            msg = await self._send(channel, text, embed=embeds.crowning_embed(
                ed, guild, prize, currency, awards, wins, image="attachment://victor.png"),
                file=discord.File(io.BytesIO(png), filename="victor.png"), allowed_mentions=mentions)
        if msg is None:   # no Pillow, or the upload was refused (needs Attach Files): the text card still goes out
            msg = await self._send(channel, text, embed=embeds.crowning_embed(ed, guild, prize, currency, awards, wins),
                                   allowed_mentions=mentions)
        await self._pin(channel, msg, ed)
        if msg is not None and channel is not None and not ed.get("test"):
            await self.config.guild(guild).last_crown.set({"channel": channel.id, "message": msg.id})
        await self._send(channel, embed=embeds.recap_embed(ed, engine.recap(ed), currency, test=bool(ed.get("test"))))
        await self._teaser(guild, s, ed, f"🏆 {self._mention(ed, uid)} won **{engine.edition_title(ed)}**! "
                                         f"See the Crowning in {channel.mention if channel else 'the Hunger Games channel'}.")

    async def _finish(self, guild, s, ed):
        gconf = self.config.guild(guild)
        if not ed.get("test"):
            reports = [r for r in await gconf.reports() if not r.get("test")]
            previous = await gconf.last_participation()
            # Save the comparison before rotating its baseline. A cleanup retry must
            # preserve the original return counts even after rotation.
            if not any(r["edition"] == ed["edition"] for r in reports):
                report = engine.edition_report(ed, previous)
                if prediction_stats := prediction_pool.participation(ed):
                    report["predictions"] = prediction_stats
                if ed.get("prize_review") or ed.get("settlement", {}).get("payment") == "review":
                    report["prize_review"] = True
                reports.append(report)
                await gconf.reports.set(reports[-REPORTS_KEPT:])
            if previous.get("edition") != ed["edition"]:
                await gconf.last_participation.set(engine.participation(ed))
        await self._cleanup_threads(guild, ed)
        await self._delete_message(self._channel(guild, s, ed), ed["messages"].get("board"))
        if not ed.get("test"):
            await gconf.last_tributes.set([u for u in ed["roster"] if u.isdigit()])
            await gconf.last_puzzles.set(ed["puzzles_used"])
            await gconf.last_templates.set(ed["used"])
        await gconf.current.set({})

    # =================================================================================================
    # Reaping buttons
    # =================================================================================================

    async def _reaping_ed(self, interaction):
        """(settings, edition) if the Reaping is open, else (None, None) after telling the member."""
        s = await self.config.guild(interaction.guild).all()
        ed = (s["current"] or None)
        if not ed or engine.current_phase(ed) not in ("reaping", "second_reaping"):
            await ui.say(interaction, "The Reaping isn't open right now.")
            return None, None
        return s, ed

    async def on_volunteer(self, interaction):
        guild, member = interaction.guild, interaction.user
        uid = str(member.id)
        async with self._lock(guild.id):
            s, ed = await self._reaping_ed(interaction)
            if ed is None:
                return
            if member.bot or await self._is_lurker(member):
                await ui.say(interaction, "Say hi in chat first, then come back to volunteer!")
                return
            if uid in ed["roster"]:
                await ui.say(interaction, "You're already a tribute in these Games.")
                return
            if len(ed["roster"]) < MAX_TRIBUTES:
                ed["roster"][uid] = engine.new_tribute(member.display_name, "volunteer")
                ed["counts"]["volunteers"] += 1
                if uid in ed["withdrawn"]:
                    ed["withdrawn"].remove(uid)
                await self.config.guild(guild).current.set(ed)
                await ui.say(interaction, "🙋 You volunteered as tribute! Training opens Monday morning in your own thread.")
                await self._send(self._channel(guild, s, ed), f"🙋 {member.mention} volunteers as tribute!")
                await self._render_reaping(guild, s, ed)
                return
            if uid in ed["swap_used"]:
                await ui.say(interaction, "Every seat is taken, and you've already used your one swap request this Games.")
                return
            targets = [u for u, t in ed["roster"].items() if t["origin"] == "drafted" and t.get("tag")]
        if not targets:
            await ui.say(interaction, "Every seat is taken by volunteers or drafted tributes who chose to keep their spot.")
            return
        options = [discord.SelectOption(label=ed["roster"][u]["name"][:100], value=u) for u in targets]

        async def picked(inter, target):
            await self._swap_request(inter, target)

        await ui.say(interaction, "All 12 seats are full. Pick **one** drafted tribute to ask for their seat. "
                     "You only get one request this Games, so choose wisely:",
                     view=ui.PickView(member.id, options, picked, "Ask a drafted tribute"))

    async def _swap_request(self, interaction, target: str):
        guild, member = interaction.guild, interaction.user
        uid = str(member.id)
        await self._ack(interaction)
        async with self._lock(guild.id):
            s, ed = await self._reaping_ed(interaction)
            if ed is None:
                return
            t = ed["roster"].get(target)
            if uid in ed["roster"] or uid in ed["swap_used"]:
                await ui.say(interaction, "You can't send a swap request now.")
                return
            if t is None or t["origin"] != "drafted" or not t.get("tag"):
                await ui.say(interaction, "That tribute isn't open to swaps any more.")
                return
            ed["swap_used"].append(uid)
            req = ed["swap_requests"].setdefault(target, {"volunteers": [], "message_id": None})
            req["volunteers"].append(uid)
            ed["counts"]["swap_requests"] += 1
            channel = self._channel(guild, s, ed)
            asks = ", ".join(f"<@{v}>" for v in req["volunteers"])
            text = (f"🤝 {self._mention(ed, target)}, {asks} would take your seat in {engine.edition_title(ed)}. "
                    "Accept one of them, or keep your spot. No answer means you stay in.")
            if req["message_id"] is None:   # the drafted tribute is pinged once, on the first request only
                users = [discord.Object(id=int(target))] if target.isdigit() else []
                msg = await self._send(channel, text, view=ui.SwapView(self),
                                       allowed_mentions=discord.AllowedMentions(users=users, roles=False, everyone=False))
                req["message_id"] = msg.id if msg else None
            else:
                await self._edit(channel, req["message_id"], content=text, allowed_mentions=NONE)
            await self.config.guild(guild).current.set(ed)
        await self._done(interaction, content="✅ Swap request sent. If they accept, you're in.", view=None)

    def _target_for_message(self, ed: dict, message_id: int):
        for target, req in ed["swap_requests"].items():
            if req.get("message_id") == message_id:
                return target
        return None

    async def on_swap_accept(self, interaction):
        guild = interaction.guild
        async with self._lock(guild.id):
            s, ed = await self._reaping_ed(interaction)
            if ed is None:
                return
            target = self._target_for_message(ed, interaction.message.id)
            if target != str(interaction.user.id):
                await ui.say(interaction, "Only the drafted tribute can answer this.")
                return
            vols = [v for v in ed["swap_requests"][target]["volunteers"]
                    if v not in ed["roster"] and guild.get_member(int(v)) is not None]
        if not vols:
            await ui.say(interaction, "None of those volunteers can take your seat any more.")
            return
        options = [discord.SelectOption(label=guild.get_member(int(v)).display_name[:100], value=v) for v in vols]

        async def picked(inter, vol):
            await self._do_swap(inter, target, vol)

        await ui.say(interaction, "Who gets your seat?", view=ui.PickView(interaction.user.id, options, picked, "Pick a volunteer"))

    async def _do_swap(self, interaction, target: str, vol: str):
        guild = interaction.guild
        await self._ack(interaction)
        async with self._lock(guild.id):
            s, ed = await self._reaping_ed(interaction)
            if ed is None:
                return
            member = guild.get_member(int(vol))
            if target not in ed["roster"] or vol in ed["roster"] or member is None:
                await ui.say(interaction, "That swap can't happen any more.")
                return
            req = ed["swap_requests"].pop(target, {})
            del ed["roster"][target]
            ed["withdrawn"].append(target)
            ed["roster"][vol] = engine.new_tribute(member.display_name, "volunteer")
            ed["counts"]["swaps"] += 1
            await self.config.guild(guild).current.set(ed)
            channel = self._channel(guild, s, ed)
            await self._edit(channel, req.get("message_id"), content=f"🤝 <@{target}> handed their seat to <@{vol}>.",
                             view=None, allowed_mentions=NONE)
            await self._send(channel, f"🙋 <@{vol}> takes <@{target}>'s place! *I volunteer as tribute!*")
            await self._render_reaping(guild, s, ed)
        await self._done(interaction, content="Done. Thanks for being a good sport!", view=None)

    async def on_withdraw(self, interaction):
        uid = str(interaction.user.id)
        s, ed = await self._reaping_ed(interaction)
        if ed is None:
            return
        t = ed["roster"].get(uid)
        if t is None or t["origin"] != "drafted":
            await ui.say(interaction, "Only drafted tributes can withdraw. (Volunteers chose this!)")
            return

        async def chosen(inter, value):
            if value == "stay":
                await inter.response.edit_message(content="You're staying in. Good luck! ✊", view=None)
                return
            await self._do_withdraw(inter, value == "never")

        await ui.say(interaction, "Withdraw from these Games? Your seat goes to a volunteer who asked for it, "
                     "or to a fresh draw.", view=ui.ConfirmView(interaction.user.id, [
                         ("Withdraw", "danger", "once"), ("Withdraw and never draft me", "danger", "never"),
                         ("Stay in", "secondary", "stay")], chosen))

    async def _do_withdraw(self, interaction, never: bool):
        guild, member = interaction.guild, interaction.user
        uid = str(member.id)
        now = self._now()
        await self._ack(interaction)
        async with self._lock(guild.id):
            s, ed = await self._reaping_ed(interaction)
            if ed is None:
                return
            if uid not in ed["roster"] or ed["roster"][uid]["origin"] != "drafted":
                await ui.say(interaction, "You're not a drafted tribute any more.")
                return
            seat = engine.seat_for_withdrawal(ed, uid)
            req = ed["swap_requests"].pop(uid, {})
            del ed["roster"][uid]
            ed["withdrawn"].append(uid)
            ed["counts"]["withdrawals"] += 1
            channel = self._channel(guild, s, ed)
            note = f"🏳️ {member.mention} withdraws from {engine.edition_title(ed)}."
            mentions = NONE
            if seat is not None and guild.get_member(int(seat)) is not None:
                ed["roster"][seat] = engine.new_tribute(guild.get_member(int(seat)).display_name, "volunteer")
                note += f" <@{seat}>, who asked for the seat, takes it! 🙋"
                mentions = discord.AllowedMentions(users=[discord.Object(id=int(seat))])
            elif engine.current_phase(ed) == "reaping":
                drawn = await self._draft(guild, s, ed, 1, now)
                if drawn:
                    note += f" Hana draws a replacement: {self._mention(ed, drawn[0])}."
                    mentions = discord.AllowedMentions(users=[discord.Object(id=int(d)) for d in drawn if d.isdigit()])
            else:
                note += " The seat is open for a volunteer."
            if never:
                await self.config.member(member).opt_out.set(True)
            await self.config.guild(guild).current.set(ed)
            await self._edit(channel, req.get("message_id"), content=f"🏳️ {member.mention} withdrew.", view=None,
                             allowed_mentions=NONE)
            await self._send(channel, note, allowed_mentions=mentions)
            await self._render_reaping(guild, s, ed)
        extra = " You won't be drafted again until you press **Never draft me / Draft me again**." if never else ""
        await self._done(interaction, content="You've withdrawn." + extra, view=None)

    async def on_keep(self, interaction):
        guild = interaction.guild
        uid = str(interaction.user.id)
        async with self._lock(guild.id):
            s, ed = await self._reaping_ed(interaction)
            if ed is None:
                return
            t = ed["roster"].get(uid)
            if t is None or t["origin"] != "drafted":
                await ui.say(interaction, "That's only for drafted tributes.")
                return
            t["tag"] = False
            req = ed["swap_requests"].pop(uid, {})
            await self.config.guild(guild).current.set(ed)
            channel = self._channel(guild, s, ed)
            await self._edit(channel, req.get("message_id"), content=f"✊ <@{uid}> is keeping their spot.", view=None,
                             allowed_mentions=NONE)
            await self._render_reaping(guild, s, ed)
        await ui.say(interaction, "✊ You're keeping your spot. The drafted tag is gone and nobody can ask for your seat now.")

    async def on_optout(self, interaction):
        mconf = self.config.member(interaction.user)
        now_out = not await mconf.opt_out()
        await mconf.opt_out.set(now_out)
        await ui.say(interaction, "🚫 You won't be drafted any more. You can still volunteer any time."
                     if now_out else "✅ You can be drafted again. May the odds be ever in your favor!")

    async def on_pings(self, interaction):
        s = await self.config.guild(interaction.guild).all()
        role = interaction.guild.get_role(s["ping_role_id"]) if s["ping_role_id"] else None
        if role is None:
            await ui.say(interaction, "The ping role isn't set up yet.")
            return
        member = interaction.user
        try:
            if role in member.roles:
                await member.remove_roles(role, reason="Hunger Games pings off")
                await ui.say(interaction, "🔕 You won't get Hunger Games pings any more.")
            else:
                await member.add_roles(role, reason="Hunger Games pings on")
                await ui.say(interaction, "🔔 You'll be pinged for the Reaping, broadcasts and the Crowning.")
        except _DISCORD_ERRORS:
            await ui.say(interaction, "I couldn't change your roles. Ask a mod.")

    # =================================================================================================
    # training
    # =================================================================================================

    async def on_train(self, interaction, kind: str):
        guild = interaction.guild
        uid = str(interaction.user.id)
        async with self._lock(guild.id):
            s = await self.config.guild(guild).all()
            ed = (s["current"] or None)
            if not ed or engine.current_phase(ed) != "training":
                await ui.say(interaction, "Training isn't open right now.")
                return
            if ed["threads"].get(str(interaction.channel.id)) != uid:
                await ui.say(interaction, "Use the buttons in your own training thread.")
                return
            t = ed["roster"][uid]
            if kind == "interview":
                if t.get("interview"):
                    await ui.say(interaction, "You've already given your interview.")
                    return
                question = self.rng.choice(content.INTERVIEW_QUESTIONS)
                await ui.say(interaction, f"🎤 {question}\n(Up to 300 characters. It's posted publicly for cheers.)",
                             view=ui.InterviewView(self, interaction.user.id, question))
                return
            if kind in t["challenges"]:
                await ui.say(interaction, "One attempt per challenge, and you've used this one.")
                return
            t["challenges"][kind] = {"started": self._now()}
            puzzles = None
            if kind == "intellect":
                puzzles = engine.pick_puzzles(self.ciphers, self.rng, ed["puzzles_used"] + s["last_puzzles"])
                ed["puzzles_used"] += [p["id"] for p in puzzles]
            await self.config.guild(guild).current.set(ed)
        thread, member = interaction.channel, interaction.user
        if kind == "agility":
            session = ui.SprintChallenge(self, guild, member.id, thread, self.rng)
        elif kind == "strength":
            session = ui.CombatChallenge(self, guild, member.id, thread, self.rng)
        elif kind == "endurance":
            session = ui.MarchChallenge(self, guild, member.id, thread, self.rng)
        else:
            session = ui.CipherChallenge(self, guild, member.id, thread, self.rng, puzzles)
        self._sessions[(guild.id, member.id, kind)] = session
        if kind == "endurance":
            await session.start(interaction)
        else:
            await interaction.response.send_message(session.prompt(), view=session, ephemeral=True)

    async def finish_challenge(self, guild, user_id: int, kind: str, result: dict):
        self._sessions.pop((guild.id, user_id, kind), None)
        async with self._lock(guild.id):
            ed = (await self.config.guild(guild).current() or None)
            uid = str(user_id)
            if not ed or uid not in ed["roster"] or engine.current_phase(ed) != "training":
                return   # finished after training closed: the attempt doesn't count
            ed["roster"][uid]["challenges"][kind] = {"acc": round(result["acc"], 2), "time": round(result["time"], 2),
                                                     "finished": bool(result["finished"])}
            await self.config.guild(guild).current.set(ed)

    async def submit_interview(self, interaction, question: str, answer: str):
        guild = interaction.guild
        uid = str(interaction.user.id)
        async with self._lock(guild.id):
            s = await self.config.guild(guild).all()
            ed = (s["current"] or None)
            if not ed or engine.current_phase(ed) != "training" or uid not in ed["roster"]:
                await ui.say(interaction, "Training is over, so the interview is closed.")
                return
            t = ed["roster"][uid]
            if t.get("interview"):
                await ui.say(interaction, "You've already given your interview.")
                return
            if not answer:
                await ui.say(interaction, "Caesar waits... but you didn't say anything. Try again.")
                return
            e = discord.Embed(title=f"🎤 {t['name']} talks to Caesar Flickerman", color=discord.Color(0xD4A017),
                              description=f"*{question}*\n\n> {answer}")
            e.set_footer(text="Cheer once for each tribute you like. Cheers become their Charisma score.")
            msg = await self._send(self._channel(guild, s, ed), embed=e, view=ui.CheerView(self))
            t["interview"] = {"q": question, "a": answer, "message_id": msg.id if msg else None}
            if msg is not None:
                ed["interview_msgs"][str(msg.id)] = uid
            await self.config.guild(guild).current.set(ed)
        await ui.say(interaction, "🎤 Your interview is live in the channel. Go collect some cheers!")

    async def on_cheer(self, interaction):
        guild = interaction.guild
        voter = str(interaction.user.id)
        async with self._lock(guild.id):
            ed = (await self.config.guild(guild).current() or None)
            uid = (ed or {}).get("interview_msgs", {}).get(str(interaction.message.id))
            if not ed or uid is None or engine.current_phase(ed) != "training":
                await ui.say(interaction, "Cheering for this interview has closed.")
                return
            if voter == uid:
                await ui.say(interaction, "Cheering for yourself? The Capitol saw that. 👀")
                return
            cheers = ed["cheers"].setdefault(uid, [])
            if voter in cheers:
                await ui.say(interaction, "You've already cheered for this tribute.")
                return
            cheers.append(voter)
            ed["counts"]["cheers"] += 1
            await self.config.guild(guild).current.set(ed)
            count = len(cheers)
        try:
            await interaction.response.edit_message(view=ui.CheerView(self, count))
        except _DISCORD_ERRORS:
            pass
        await ui.say(interaction, f"👏 Cheered for {ed['roster'][uid]['name']}!")

    # =================================================================================================
    # the arena: sponsorship and plans
    # =================================================================================================

    async def on_sponsor(self, interaction):
        s = await self.config.guild(interaction.guild).all()
        if not engine.shop_open((s["current"] or None)):
            await ui.say(interaction, "The sponsorship shop is closed right now. It opens with the Training Scores "
                         "on Tuesday and pauses during each broadcast.")
            return
        if await self._is_lurker(interaction.user):
            await ui.say(interaction, "Say hi in chat first, then come back to sponsor!")
            return
        await self.render_shop(interaction, None, None)

    def _shop_state(self, s: dict, ed: dict, sponsor: str, tribute: str | None, now: float):
        today = engine.day_key(now)
        prices = {k: engine.unit_price(s["prices"].get(k, ITEMS[k][2]), now, test=ed.get("test")) for k in ITEMS}
        tributes = []
        for uid in engine.ranking(ed["roster"]):
            t = ed["roster"][uid]
            if t["alive"] and uid != sponsor:
                held = len(t["inventory"]["gear"]) + len(t["inventory"]["consumables"])
                tributes.append((uid, t["name"], f"score {t['score']} · holding {held} item(s)"))
        blocked, items = {}, []
        if tribute:
            for key in ITEMS:
                err = engine.purchase_error(ed, sponsor, tribute, key, today)
                if err:
                    blocked[key] = err
                else:
                    items.append((key, f"{ITEMS[key][0]} — {prices[key]:,}", ITEMS[key][4]))
        return prices, tributes, blocked, items

    async def render_shop(self, interaction, tribute, item):
        s = await self.config.guild(interaction.guild).all()
        ed = (s["current"] or None)
        if not engine.shop_open(ed):
            await ui.say(interaction, "The shop just closed. Try again after the broadcast.")
            return
        sponsor = str(interaction.user.id)
        prices, tributes, blocked, items = self._shop_state(s, ed, sponsor, tribute, self._now())
        if item is not None and item not in {k for k, _l, _d in items}:
            item = None
        embed = embeds.shop_embed(ed, tribute, prices, blocked)
        quote = (ed["edition"], prices.get(item))
        view = ui.ShopView(self, interaction.user.id, tributes, items, tribute, item, quote)
        self._shops.add(view)
        if tribute is None:   # opened from a Sponsor button: a fresh private shop
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        else:                 # a choice inside the shop: redraw it
            await interaction.response.edit_message(embed=embed, view=view)

    async def _review(self, guild, ed, kind, uid, amount, **details):
        """A bank mutation and a Config write cannot commit atomically."""
        row = dict(edition=ed["edition"], kind=kind, uid=uid, amount=amount, **details)
        async with self.config.guild(guild).bank_reviews() as rows:
            if not any({k: v for k, v in old.items() if k != "ts"} == row for old in rows):
                rows.append(dict(row, ts=int(time.time())))
                log.error("Hunger Games guild %s needs manual reconciliation: %s", guild.id, row)

    async def _recover_purchase(self, guild, ed):
        """Under the guild lock, finish confirmed deliveries or quarantine uncertain debits."""
        tx = ed.get("purchase")
        if not tx:
            return
        uid = tx["uid"]
        if tx["state"] == "charging":
            await self._review(guild, ed, "debit", uid, tx["price"], tribute=tx["tribute"],
                               item=tx["item"], ts=tx["ts"])
            ed.setdefault("held_pairs", []).append([uid, tx["tribute"]])
        else:
            # Ledger and inventory were saved with these absolute targets.
            member_conf = self.config.member_from_ids(guild.id, int(uid))
            await member_conf.items_sent.set(tx["items_sent"])
            await member_conf.coins_spent.set(tx["coins_spent"])
        del ed["purchase"]
        await self.config.guild(guild).current.set(ed)
        if tx["state"] == "delivered":
            member = guild.get_member(int(uid))
            if member and engine.day_key(tx["ts"]) == engine.day_key(self._now()):
                self.bot.dispatch("wonderland_quest", member, "sponsor", 1)

    async def buy(self, interaction, tribute: str, item: str, *, quote=None):
        guild, member = interaction.guild, interaction.user
        sponsor = str(member.id)
        await self._ack(interaction)
        async with self._lock(guild.id):
            if self._unloaded:
                return await ui.say(interaction, "Please reopen Sponsor. Nothing was charged.")
            s = await self.config.guild(guild).all()
            ed = s["current"]
            if not engine.shop_open(ed) or ed.get("prediction_cancel_requested"):
                return await ui.say(interaction, "The shop just closed. Nothing was charged.")
            await self._recover_purchase(guild, ed)
            await self._recover_wager(guild, ed)
            if sponsor in ed.get("predictions", {}).get("debits_under_review", []):
                return await ui.say(interaction, "Your wager needs a bank review before you can sponsor. No charge.")
            if ed.get("predictions", {}).get("bets", {}).get(sponsor, {}).get("tribute") == tribute:
                return await ui.say(interaction, "You wagered on that tribute, so you can't sponsor them. No charge.")
            if [sponsor, tribute] in ed.get("held_pairs", []):
                return await ui.say(interaction, "Your previous payment needs staff review. No new charge.")
            now = self._now()
            err = engine.purchase_error(ed, sponsor, tribute, item, engine.day_key(now))
            if err:
                return await ui.say(interaction, err + " Nothing was charged.")
            price = engine.unit_price(s["prices"].get(item, ITEMS[item][2]), now, test=ed.get("test"))
            if quote is not None and quote != (ed["edition"], price):
                return await ui.say(interaction, f"The price or edition changed. The price is now {price:,}. "
                                    "Nothing was charged. Reopen Sponsor to confirm.")
            conf = self.config.guild(guild)
            if not ed.get("test"):
                totals = await self.config.member(member).all()
                ed["purchase"] = dict(state="charging", uid=sponsor, tribute=tribute, item=item, price=price,
                                      ts=now, items_sent=totals["items_sent"] + 1,
                                      coins_spent=totals["coins_spent"] + price)
                await conf.current.set(ed)
                try:
                    await bank.withdraw_credits(member, price)
                except ValueError:
                    del ed["purchase"]
                    await conf.current.set(ed)
                    currency = await bank.get_currency_name(guild)
                    return await ui.say(interaction, f"You need {price:,} {currency} for that parachute.")
                except Exception:
                    log.exception("Hunger Games debit uncertain")
                    await self._recover_purchase(guild, ed)
                    return await ui.say(interaction, "Payment could not be verified. Please contact staff.")
                ed["purchase"]["state"] = "delivered"
            engine.apply_purchase(ed, sponsor, tribute, item, price, engine.day_key(now), now)
            await conf.current.set(ed)
            await self._recover_purchase(guild, ed)
            name, emoji = ITEMS[item][0], ITEMS[item][1]
            await self._send(self._channel(guild, s, ed),
                             f"🪂 A silver parachute! {member.mention} sends {emoji} **{name}** to **{ed['roster'][tribute]['name']}**.")
        await self._done(interaction, content=f"🪂 Sent! {emoji} {name} is on its way to {ed['roster'][tribute]['name']} (-{price:,}).",
                         embed=None, view=None)

    async def on_plan(self, interaction):
        guild = interaction.guild
        uid = str(interaction.user.id)
        s = await self.config.guild(guild).all()
        ed = (s["current"] or None)
        phase = engine.current_phase(ed)
        if not ed or uid not in ed["roster"] or phase not in ("scores", "broadcast"):
            await ui.say(interaction, "Plans are for living tributes, between the Training Scores and the Finale.")
            return
        t = ed["roster"][uid]
        if not t["alive"] and uid not in engine.pending_deaths(ed):
            await ui.say(interaction, "You've fallen. Watch the rest from the stands. 🍿")
            return
        arena = engine.Arena(ed, {"templates": [], "lines": {}}, self.rng)
        possible = len(arena.allies_of(uid)) + 1 < 3 and len(engine.alive_ids(ed)) > 2

        async def picked(inter, value):
            if value == "ally":
                await self._pick_ally(inter)
                return
            await self._set_strategy(inter, value)

        await ui.say(interaction, embeds.plan_text(t) + " Choose your plan for the next broadcast:",
                     view=ui.PickView(interaction.user.id, ui.strategy_options(t["strategy"], possible), picked, "Your plan"))

    async def _set_strategy(self, interaction, value: str):
        guild = interaction.guild
        uid = str(interaction.user.id)
        async with self._lock(guild.id):
            ed = (await self.config.guild(guild).current() or None)
            if not ed or uid not in ed["roster"] or not ed["roster"][uid]["alive"] or value not in STRATEGIES:
                await ui.say(interaction, "That plan can't be set now.")
                return
            ed["roster"][uid]["strategy"] = value
            self._decision(ed, uid)
            await self.config.guild(guild).current.set(ed)
            t = ed["roster"][uid]
        await interaction.response.edit_message(content=embeds.plan_text(t) + " Saved.", view=None)

    async def _pick_ally(self, interaction):
        guild = interaction.guild
        uid = str(interaction.user.id)
        ed = (await self.config.guild(guild).current() or None)
        arena = engine.Arena(ed, {"templates": [], "lines": {}}, self.rng)
        mine = arena.allies_of(uid)
        cands = [u for u in engine.alive_ids(ed) if u != uid and u not in mine and not ed["roster"][u].get("fake")]
        if not cands:
            await interaction.response.edit_message(content="There's nobody left to ally with.", view=None)
            return
        options = [discord.SelectOption(label=ed["roster"][u]["name"][:100], value=u) for u in cands]

        async def picked(inter, other):
            await self._ally_request(inter, other)

        await interaction.response.edit_message(content="Who do you want to team up with? They have to accept.",
                                                view=ui.PickView(interaction.user.id, options, picked, "Pick a tribute"))

    async def _ally_request(self, interaction, other: str):
        guild = interaction.guild
        uid = str(interaction.user.id)
        async with self._lock(guild.id):
            s = await self.config.guild(guild).all()
            ed = (s["current"] or None)
            if not ed or not ed["roster"].get(uid, {}).get("alive") or not ed["roster"].get(other, {}).get("alive"):
                await ui.say(interaction, "That alliance can't happen now.")
                return
            if any(req[0] == uid for req in ed["ally_requests"].values()):
                await ui.say(interaction, "You already have an alliance request waiting for an answer.")
                return
            msg = await self._send(self._channel(guild, s, ed),
                                   f"🤝 <@{other}>, **{ed['roster'][uid]['name']}** wants to form an alliance with you. "
                                   "Allies spend time together and won't attack each other until the final four.",
                                   view=ui.AllyView(self),
                                   allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=int(other))]))
            if msg is not None:
                ed["ally_requests"][str(msg.id)] = [uid, other]
                self._decision(ed, uid)
            await self.config.guild(guild).current.set(ed)
        await interaction.response.edit_message(content="🤝 Alliance request sent.", view=None)

    async def on_ally_answer(self, interaction, accept: bool):
        guild = interaction.guild
        async with self._lock(guild.id):
            ed = (await self.config.guild(guild).current() or None)
            req = (ed or {}).get("ally_requests", {}).get(str(interaction.message.id))
            if not ed or req is None:
                await ui.say(interaction, "This alliance request has expired.")
                return
            a, b = req
            if str(interaction.user.id) != b:
                await ui.say(interaction, "Only the invited tribute can answer.")
                return
            del ed["ally_requests"][str(interaction.message.id)]
            err = engine.form_alliance(ed, a, b) if accept else None
            if not err:
                self._decision(ed, b)
            await self.config.guild(guild).current.set(ed)
            names = (ed["roster"][a]["name"], ed["roster"][b]["name"])
        if not accept:
            text = f"🙅 {names[1]} turns down {names[0]}'s alliance."
        elif err:
            text = f"🤝 {names[0]} and {names[1]} can't ally: {err}"
        else:
            text = f"🤝 **{names[0]}** and **{names[1]}** are now allies!"
        try:
            await interaction.response.edit_message(content=text, view=None, allowed_mentions=NONE)
        except _DISCORD_ERRORS:
            pass

    # =================================================================================================
    # member commands
    # =================================================================================================

    @commands.group(name="hg", aliases=["hungergames"], invoke_without_command=True)
    @commands.guild_only()
    async def hg(self, ctx: commands.Context):
        """The Hunger Games: status, sponsorship, your stats and the Hall of Victors."""
        s = await self.config.guild(ctx.guild).all()
        now = self._now()
        nxt = engine.next_reaping(now)[1][0][1] if s["enabled"] else None
        embed = embeds.status_embed((s["current"] or None), s["hall"], now, nxt, engine.shop_open((s["current"] or None)))
        await ctx.send(embed=embed, view=ui.PlayerView(self, ctx.author.id, engine.shop_open((s["current"] or None))),
                       allowed_mentions=NONE)

    @hg.command(name="version")
    async def hg_version(self, ctx: commands.Context):
        """Version probe."""
        await ctx.send(f"hungergames v{COG_VERSION}")

    @hg.command(name="wager")
    async def hg_wager(self, ctx: commands.Context):
        """Open your private Hunger Games wager panel or receipt."""
        await self._wager_launcher(ctx)

    @hg.command(name="admin")
    async def hg_admin(self, ctx: commands.Context):
        """Mods: the Hunger Games control panel."""
        if not await self._is_staff(ctx.author):
            await ctx.send("Only Staff and Moderators can open the Hunger Games panel.")
            return
        await open_panel(ctx, self, panel_specs.build_specs(), title="Hunger Games", intro=panel_specs.INTRO)

    async def on_my_stats(self, interaction):
        m = await self.config.member(interaction.user).all()
        await ui.say(interaction, None, embed=embeds.stats_embed(interaction.user.display_name, m))

    async def on_leaderboard(self, interaction):
        members = await self.config.all_members(interaction.guild)
        rows = []
        for mid, m in members.items():
            if m.get("wins") or m.get("kills"):
                member = interaction.guild.get_member(mid)
                rows.append((member.display_name if member else f"User {mid}", m.get("wins", 0), m.get("kills", 0)))
        rows.sort(key=lambda r: (-r[1], -r[2], r[0]))
        await ui.say(interaction, None, embed=embeds.leaderboard_embed(rows[:15]))

    async def on_hall(self, interaction):
        hall = await self.config.guild(interaction.guild).hall()
        await ui.say(interaction, None, embed=embeds.hall_embed(hall))

    # =================================================================================================
    # the admin panel calls these
    # =================================================================================================

    async def _apply_enabled(self, guild, member, value) -> str:
        s = await self.config.guild(guild).all()
        if value and not self._channel(guild, s):
            raise PanelError("Pick the Hunger Games channel first.")
        await self.config.guild(guild).enabled.set(bool(value))
        if not value:
            return "Turned off. A running edition finishes; no new Reaping starts."
        sunday, sched = engine.next_reaping(self._now())
        return f"Turned on. The next Reaping opens {embeds.ts(sched[0][1], 'F')}."

    async def _set_id(self, guild, key: str, value) -> None:
        await getattr(self.config.guild(guild), key).set(value.id if value is not None else None)

    async def _apply_channel(self, guild, member, value) -> str:
        if value is None:
            raise PanelError("The Games need a channel.")
        await self._set_id(guild, "channel_id", value)
        return f"Channel set to {value.mention}."

    async def _apply_ping_role(self, guild, member, value) -> str:
        await self._set_id(guild, "ping_role_id", value)
        return "Ping role saved." if value else "No ping role: announcements won't ping."

    async def _apply_victor_role(self, guild, member, value) -> str:
        await self._set_id(guild, "victor_role_id", value)
        return "Victor role saved." if value else "No Victor role."

    async def _apply_teaser(self, guild, member, value) -> str:
        await self._set_id(guild, "teaser_channel_id", value)
        return f"Teasers go to {value.mention}." if value else "Teasers off."

    async def _apply_test_channel(self, guild, member, value) -> str:
        await self._set_id(guild, "test_channel_id", value)
        return f"Test runs post in {value.mention}." if value else "Test channel cleared."

    async def _apply_prize(self, guild, member, values) -> str:
        try:
            share = float(values["share"]) / 100
            floor = int(values["floor"].replace(",", ""))
        except (KeyError, ValueError):
            raise PanelError("Use numbers: a percent like 15 and a floor like 10000.")
        if not 0 <= share <= 1 or floor < 0:
            raise PanelError("The share must be 0-100% and the floor 0 or more.")
        conf = self.config.guild(guild)
        await conf.prize_share.set(share)
        await conf.prize_floor.set(floor)
        return f"Victor gets {share:.0%} of sponsorship spend, at least {floor:,}."

    async def _apply_prices(self, guild, member, values) -> str:
        prices = await self.config.guild(guild).prices()
        for key, raw in values.items():
            try:
                n = int(str(raw).replace(",", ""))
            except ValueError:
                raise PanelError(f"{ITEMS[key][0]}: use a whole number.")
            if n < 100:
                raise PanelError(f"{ITEMS[key][0]}: at least 100.")
            prices[key] = n
        await self.config.guild(guild).prices.set(prices)
        return "Prices saved (Tuesday prices; they rise each day up to x1.5 on Saturday)."

    def _describe_next(self, ed: dict | None, s: dict) -> str:
        if not ed:
            if not s["enabled"]:
                return "Nothing running and the Games are off."
            sunday, sched = engine.next_reaping(self._now())
            return f"Nothing running. The next Reaping opens {embeds.ts(sched[0][1], 'F')}."
        if ed.get("broadcast") and ed["broadcast"]["pos"] < len(ed["broadcast"]["queue"]):
            left = len(ed["broadcast"]["queue"]) - ed["broadcast"]["pos"]
            return f"{engine.edition_title(ed)}: a broadcast is posting ({left} lines left). Advancing waits for it to finish."
        if ed["step"] >= len(ed["schedule"]):
            return f"{engine.edition_title(ed)}: wrapping up."
        name, at = ed["schedule"][ed["step"]]
        return (f"{engine.edition_title(ed)}, phase: {engine.current_phase(ed)}. Next step: **{name}** "
                f"at {embeds.ts(at, 'F')}. Advancing runs it within a few seconds.")

    async def _act_preview(self, guild, member, _value) -> str:
        s = await self.config.guild(guild).all()
        return self._describe_next((s["current"] or None), s)

    async def _act_advance(self, guild, member, _value) -> str:
        async with self._lock(guild.id):
            ed = (await self.config.guild(guild).current() or None)
            if not ed:
                raise PanelError("Nothing is running.")
            if ed["step"] >= len(ed["schedule"]):
                raise PanelError("All steps have run.")
            name = ed["schedule"][ed["step"]][0]
            ed["schedule"][ed["step"]][1] = self._now()
            await self.config.guild(guild).current.set(ed)
        return f"Running **{name}** now."

    async def _act_cancel(self, guild, member, _value) -> str:
        async with self._lock(guild.id):
            s = await self.config.guild(guild).all()
            ed = (s["current"] or None)
            if not ed:
                raise PanelError("Nothing is running.")
            if ed.get("victor") and not ed.get("test"):
                raise PanelError("The finale is settling. Cancellation is no longer available.")
            await self._recover_purchase(guild, ed)
            if "predictions" in ed:
                ed["prediction_cancel_requested"] = True
                await self.config.guild(guild).current.set(ed)
                await self._cancel_prediction_edition(guild, s, ed)
                return f"Cancelled {engine.edition_title(ed)}. Full wager and sponsorship refunds are queued."
            refunded = 0
            if not ed.get("test"):
                for row in ed["ledger"]:
                    sponsor = guild.get_member(int(row["sponsor"]))
                    if sponsor is not None:
                        try:
                            await bank.deposit_credits(sponsor, row["price"])
                            refunded += row["price"]
                        except Exception:
                            log.exception("hungergames: refund failed")
            await self.config.guild(guild).current.set({})
            await self._cleanup_threads(guild, ed)
            await self._retire_board(self._channel(guild, s, ed), ed)
            await self._send(self._channel(guild, s, ed), f"🛑 The Gamemakers have cancelled {engine.edition_title(ed)}."
                             + (f" Sponsors were refunded ({refunded:,} in total)." if refunded else ""))
        return f"Cancelled {engine.edition_title(ed)}." + (f" Refunded {refunded:,} to sponsors." if refunded else "")

    async def _cancel_prediction_edition(self, guild, s, ed):
        await self._queue_prediction_payments(guild, ed, None)
        await self.config.guild(guild).current.set({})
        await self._cleanup_threads(guild, ed)
        channel = self._channel(guild, s, ed)
        await self._retire_board(channel, ed)
        await self._send(channel, f"🛑 The Gamemakers have cancelled {engine.edition_title(ed)}. "
                         "Full wager and sponsorship refunds are queued.")

    async def _act_signup(self, guild, member, _value) -> str:
        s = await self.config.guild(guild).all()
        channel = guild.get_channel(s["channel_id"]) if s["channel_id"] else None
        if channel is None:
            raise PanelError("Set the Hunger Games channel first (Setup tab).")
        _, sched = engine.next_reaping(self._now())
        embed, view = embeds.signup_embed(engine.step_ts(sched, "reaping")), ui.OptInView(self)
        if s["signup_message_id"]:
            try:
                await channel.get_partial_message(s["signup_message_id"]).edit(embed=embed, view=view)
                return f"Refreshed the sign-up message in {channel.mention}."
            except discord.NotFound:
                pass                                            # deleted by hand: post a fresh one
            except _DISCORD_ERRORS as exc:
                raise PanelError(f"I couldn't edit the sign-up message ({exc.__class__.__name__}).")
        msg = await self._send(channel, embed=embed, view=view)
        if msg is None:
            raise PanelError(f"I couldn't post in {channel.mention}. Check my Send Messages and Embed Links permissions.")
        await self.config.guild(guild).signup_message_id.set(msg.id)
        self._pins.add(msg.id)
        try:
            await msg.pin()
        except _DISCORD_ERRORS:
            self._pins.discard(msg.id)
            return f"Posted in {channel.mention}, but I couldn't pin it (needs Manage Messages). Pin it by hand."
        return f"Posted and pinned in {channel.mention}."

    async def _act_test(self, guild, member, _value) -> str:
        async with self._lock(guild.id):
            s = await self.config.guild(guild).all()
            if (s["current"] or None):
                raise PanelError("An edition is already running. Cancel it first (if it's a test run).")
            if not s["test_channel_id"] or guild.get_channel(s["test_channel_id"]) is None:
                raise PanelError("Pick a test channel first (Setup tab). Use an owner-only channel.")
            ed = await self._start_edition(guild, s, engine.test_schedule(self._now()), self._now(), test=True, admin=member)
            await self.config.guild(guild).current.set(ed)
        return ("Test run started in the test channel with you as a tribute: Reaping now, training in about 80 seconds "
                "(5 minutes to play), then the shop and 4 broadcasts about 2 minutes apart (the shop is open between them) "
                "and the Finale, about 16 minutes in all. No coins move and nobody is pinged.")

    async def _act_report(self, guild, member, _value) -> str:
        async with self._lock(guild.id):
            s = await self.config.guild(guild).all()
        try:
            currency = await bank.get_currency_name(guild)
        except Exception:
            currency = "coins"
        parts = []
        if s["bank_reviews"]:
            from .payment_review import case_id
            rows = [r for i, r in enumerate(s["bank_reviews"])
                    if case_id(i, r) not in s.get("payment_done", {})]
            parts.append(f"**Bank review ({len(rows)} records, latest 3)** — verify before adjusting coins.\n" +
                         "\n".join(f"Edition {r['edition']} · {r['kind']} · {r['amount']:,} {currency}"
                                   for r in rows[-3:]))
        reports = [r for r in s["reports"] if not r.get("test")]
        current = s["current"]
        if current and (current.get("test") or not any(r["edition"] == current["edition"] for r in reports)):
            live = engine.edition_report(current, s["last_participation"])
            if prediction_stats := prediction_pool.participation(current):
                live["predictions"] = prediction_stats
            parts.append("**Running now**\n" + embeds.report_text(live, currency, live=True))
        for r in reversed(reports[-3:]):
            parts.append(embeds.report_text(r, currency))
        if current or reports:
            parts.append("Participants count once across voluntary entries, swap requests, kept seats, "
                         "training results, interviews, plans, alliances, cheers and sponsorships. "
                         "Returning compares consecutive real editions. Full training requires four finished "
                         "challenges and an interview.")
        pulse = "ServerPulse counts available" if self.bot.get_cog("ServerPulse") else "ServerPulse NOT loaded: drafts use equal odds"
        return ("\n\n".join(parts) or "No editions yet.") + f"\n\n*{pulse}.*"

    async def _status_get(self, guild):
        s = await self.config.guild(guild).all()
        return self._describe_next((s["current"] or None), s)
