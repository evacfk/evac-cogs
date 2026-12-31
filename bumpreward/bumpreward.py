"""bumpreward: pay Red currency for successful Disboard /bump, auto-remind, post a daily bump board."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict

import discord
from discord.ext import tasks
from redbot.core import Config, bank, commands, errors

from . import engine
from . import panel as panel_specs
from .settings_panel import PanelError, open_panel

log = logging.getLogger("red.evac-cogs.bumpreward")

COG_VERSION = "1.4.0"  # bumped on every deploy so `.bumpreward version` can confirm the new build is live

DEFAULT_ROLE_ID = 461511961494945812  # Bumper role pinged on reminders
SEEN_LIMIT = 100

DEFAULT_GUILD = {
    "processed_bumps": [],
    "discordme_bot_id": 0,         # bot that posts the "Discord.me bumped" card; 0 = off
    "discordme_min": 0,
    "discordme_max": 0,
    "discordme_paid": [],          # recent windows already paid (one payout per window)
    "enabled": False,
    "channel_id": None,            # bump channel; everything is ignored outside it
    "role_id": DEFAULT_ROLE_ID,
    "min_reward": 100,
    "max_reward": 250,
    "streak_bonus_pct": 10,        # extra % per bump in a row (same bumper, uninterrupted) after the first
    "streak_max": 5,               # max number of bonus steps (5 x 10% = +50%)
    "reminders_enabled": True,     # False = no reminders at all (e.g. rely on Disboard's own /reminder); rewards still work
    "reminder_lead_seconds": 10,   # the single reminder goes out this many seconds before the server is bumpable (0 = exactly when ready)
    "mode": "free",                # "free" (2h cooldown) or "pro" (DISBOARD Pro: 30 min while <12 bumps/24h)
    "recent_bumps": [],            # timestamps of bumps we saw in the last 24h (Pro allowance tracking)
    "next_bump_at": 0.0,           # unix ts the server can be bumped again
    "reminded": True,              # True = nothing pending
    "last_bump_at": 0.0,
    "last_bumper": 0,              # who made the most recent bump (0 = unknown / run broken)
    "run_count": 0,                # how many bumps in a row last_bumper has made
    "daily": {"date": "", "counts": {}},     # bumps per member for the current LA day
    "weekly": {"key": "", "counts": {}},     # current ISO week (Mon-Sun, LA time)
    "monthly": {"key": "", "counts": {}},    # current calendar month (LA time)
}

DEFAULT_MEMBER = {
    "total_bumps": 0,              # all-time
}


class BumpReward(commands.Cog):
    """Currency rewards, bump-run bonuses, reminders and leaderboards for Disboard bumps."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0xB0B0B0B1, force_registration=True)
        self.config.register_guild(payment_done={}, payment_cases={}, **DEFAULT_GUILD)
        self.config.register_member(**DEFAULT_MEMBER)
        self._locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._seen: dict[int, None] = {}
        self._timers: dict[int, asyncio.Task] = {}

    async def cog_load(self):
        self._loop.start()

    def cog_unload(self):
        self._loop.cancel()
        for task in self._timers.values():
            task.cancel()
        self._timers.clear()

    # ------------------------------------------------------------------ helpers

    @classmethod
    def _component_text(cls, comp, out: list, depth: int = 0):
        """Collect text from Components V2 messages (containers / sections / text displays)."""
        if depth > 8:
            return
        content = getattr(comp, "content", None)
        if isinstance(content, str) and content:
            out.append(content)
        for attr in ("children", "components"):
            for child in getattr(comp, attr, None) or []:
                cls._component_text(child, out, depth + 1)

    @classmethod
    def _message_text(cls, message: discord.Message) -> str:
        parts = [message.content or ""]
        for e in message.embeds:
            parts.append(e.title or "")
            parts.append(e.description or "")
        # Disboard's newer replies use Components V2 (no embed): the text lives in the components.
        for comp in getattr(message, "components", None) or []:
            cls._component_text(comp, parts)
        return "\n".join(p for p in parts if p)

    @staticmethod
    def _bumper_id(message: discord.Message) -> int | None:
        meta = getattr(message, "interaction_metadata", None)
        user = getattr(meta, "user", None) if meta is not None else None
        if user is not None:
            return user.id
        inter = getattr(message, "interaction", None)  # older discord.py
        user = getattr(inter, "user", None) if inter is not None else None
        return user.id if user is not None else None

    def _remember(self, message_id: int) -> bool:
        """Return True if newly remembered, False if we've already handled this message."""
        if message_id in self._seen:
            return False
        self._seen[message_id] = None
        while len(self._seen) > SEEN_LIMIT:
            self._seen.pop(next(iter(self._seen)))
        return True

    async def _send(self, guild: discord.Guild, channel_id: int, **kwargs):
        channel = guild.get_channel(channel_id)
        if channel is None:
            log.warning("bumpreward: channel %s not found in guild %s; message not sent", channel_id, guild.id)
            return None
        try:
            return await channel.send(**kwargs)
        except discord.HTTPException:
            log.exception("bumpreward: failed to post in %s", channel_id)
            return None

    async def _schedule_reminder(self, guild: discord.Guild, seconds: float, latency: float = 0.0):
        """Start a fresh reminder cycle. Caller holds the guild lock."""
        conf = self.config.guild(guild)
        if not await conf.reminders_enabled():
            await conf.reminded.set(True)   # nothing pending
            return
        await conf.next_bump_at.set(time.time() + seconds - latency)
        await conf.reminded.set(False)
        self._arm(guild)

    def _arm(self, guild: discord.Guild):
        """(Re)start the precise per-guild timer. The 15s loop is only a fallback."""
        old = self._timers.pop(guild.id, None)
        if old is not None and old is not asyncio.current_task():
            old.cancel()
        self._timers[guild.id] = asyncio.create_task(self._reminder_timer(guild))

    async def _reminder_timer(self, guild: discord.Guild):
        try:
            g = await self.config.guild(guild).all()
            if g["reminded"] or not g["next_bump_at"]:
                return
            fire_at = g["next_bump_at"] - g["reminder_lead_seconds"]
            await asyncio.sleep(max(fire_at - time.time(), 0))
            async with self._locks[guild.id]:
                await self._run_reminders(guild, time.time())
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("bumpreward: reminder timer failed for guild %s", guild.id)

    # ------------------------------------------------------------------ daily board

    async def _roll_day(self, guild: discord.Guild, today: str):
        """Post the finished day's board and start a fresh day. Caller holds the guild lock."""
        conf = self.config.guild(guild)
        daily = await conf.daily()
        old = daily.get("date", "")
        if old and old != today:
            if daily.get("counts"):
                await self._post_board(guild, daily)
            await conf.daily.set({"date": today, "counts": {}})
        elif not old:
            await conf.daily.set({"date": today, "counts": {}})

    async def _post_board(self, guild: discord.Guild, daily: dict):
        channel_id = await self.config.guild(guild).channel_id()
        if not channel_id:
            return
        counts = {k: v for k, v in daily["counts"].items() if v > 0}
        ranked = engine.rank_counts(counts, 10)
        medals = ["🥇", "🥈", "🥉"]
        lines = []
        for i, (uid, n) in enumerate(ranked):
            prefix = medals[i] if i < 3 else f"`{i + 1}.`"
            lines.append(f"{prefix} <@{uid}> — **{n}** bump{'s' if n != 1 else ''}")
        total = sum(counts.values())
        embed = discord.Embed(
            title=f"🏆 Top bumpers — {daily['date']}",
            description="\n".join(lines),
            color=discord.Color.gold(),
        )
        embed.set_footer(text=f"{total} bump{'s' if total != 1 else ''} today by {len(counts)} member{'s' if len(counts) != 1 else ''}")
        await self._send(guild, channel_id, embed=embed, allowed_mentions=discord.AllowedMentions.none())

    # ------------------------------------------------------------------ reminders / board loop

    @tasks.loop(seconds=15)
    async def _loop(self):
        for guild in self.bot.guilds:
            try:
                await self._tick_guild(guild)
            except Exception:
                log.exception("bumpreward: tick failed for guild %s", guild.id)

    @_loop.before_loop
    async def _before_loop(self):
        await self.bot.wait_until_red_ready()

    async def _tick_guild(self, guild: discord.Guild):
        g = await self.config.guild(guild).all()
        if not g["enabled"] or not g["channel_id"]:
            return
        now = time.time()
        today = engine.day_key(now)
        needs_roll = g["daily"].get("date") != today
        pending = bool(g["next_bump_at"]) and not g["reminded"]
        if not needs_roll and not pending:
            return
        async with self._locks[guild.id]:
            if needs_roll:
                await self._roll_day(guild, today)
            if pending:
                await self._run_reminders(guild, now)
                timer = self._timers.get(guild.id)
                if (timer is None or timer.done()) and not await self.config.guild(guild).reminded():
                    self._arm(guild)   # e.g. after a restart/reload

    async def _run_reminders(self, guild: discord.Guild, now: float):
        """Send the single "bumpable soon" message once `now` is within the lead time. Caller holds the guild lock."""
        conf = self.config.guild(guild)
        g = await conf.all()
        if not g["enabled"] or not g["channel_id"] or g["reminded"] or not g["next_bump_at"]:
            return
        due = g["next_bump_at"]
        if now < due - g["reminder_lead_seconds"]:
            return
        await conf.reminded.set(True)   # first, so this can never send twice
        remaining = round(due - now)
        if remaining >= 1:
            text = f"⏳ The server can be bumped in {remaining} second{'s' if remaining != 1 else ''}! Use `/bump`."
        else:
            text = "🔔 The server can be bumped now! Use `/bump`."
        role_id = g["role_id"]
        ping = f"<@&{role_id}> " if role_id else ""
        allowed = discord.AllowedMentions(roles=[discord.Object(id=role_id)]) if role_id else None
        await self._send(guild, g["channel_id"], content=f"{ping}{text}", allowed_mentions=allowed)

    # ------------------------------------------------------------------ Disboard detection

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        await self._handle(message)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        # Disboard defers its slash reply ("thinking...") and then edits in the real result.
        await self._handle(after)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        if payload.cached_message is not None or payload.guild_id is None:
            return  # on_message_edit covers cached messages
        data = payload.data or {}
        author = data.get("author") or {}
        if int(author.get("id", 0) or 0) != engine.DISBOARD_ID and not author.get("bot"):
            return
        channel = self.bot.get_channel(payload.channel_id)
        if channel is None:
            return
        try:
            message = await channel.fetch_message(payload.message_id)
        except discord.HTTPException:
            return
        await self._handle(message)

    async def _handle(self, message: discord.Message):
        if message.guild is None:
            return
        if message.author.id != engine.DISBOARD_ID:
            await self._handle_discordme(message)
            return
        text = self._message_text(message)
        success = engine.is_success_text(text)
        cooldown_seconds = None if success else engine.parse_cooldown_seconds(text)
        if not success and cooldown_seconds is None:
            return

        guild = message.guild
        async with self._locks[guild.id]:
            g = await self.config.guild(guild).all()   # read under the lock so it can't be stale
            if not g["enabled"] or not g["channel_id"] or message.channel.id != g["channel_id"]:
                return
            if success:
                if message.id in g["processed_bumps"] or not self._remember(message.id):
                    return
                await self.config.guild(guild).processed_bumps.set((g["processed_bumps"] + [message.id])[-512:])
                await self._on_successful_bump(message, g)
            else:
                await self._on_cooldown_notice(guild, g, cooldown_seconds)

    async def _on_cooldown_notice(self, guild: discord.Guild, g: dict, cooldown_seconds: int):
        """Someone tried too early: use Disboard's own number to (re)sync the reminder timer."""
        target = time.time() + cooldown_seconds
        if g["reminded"] or abs(g["next_bump_at"] - target) > 180:
            await self._schedule_reminder(guild, cooldown_seconds)

    async def _on_successful_bump(self, message: discord.Message, g: dict):
        guild = message.guild
        uid = self._bumper_id(message)
        now = time.time()
        today = engine.day_key(now)

        # Always (re)start the reminder, even if we can't identify or pay the bumper.
        conf = self.config.guild(guild)
        recent = engine.prune_recent(await conf.recent_bumps(), now) + [now]
        await conf.recent_bumps.set(recent)
        cooldown = engine.cooldown_seconds(g["mode"], len(recent))
        created = getattr(message, "created_at", None)
        latency = engine.bump_latency(now, created.timestamp() if created else None)
        await self._schedule_reminder(guild, cooldown, latency)
        await conf.last_bump_at.set(now)
        await self._roll_day(guild, today)

        if engine.is_early_bump_text(self._message_text(message)):
            return  # Pro early bump: timer updated above, but no coins, counts or streak change

        member = guild.get_member(uid) if uid else None
        if member is None:
            log.warning("bumpreward: could not resolve bumper for message %s (uid=%s)", message.id, uid)
            # Someone we can't identify bumped, so nobody's run continues.
            await conf.last_bumper.set(0)
            await conf.run_count.set(0)
            return

        run = engine.update_run(await conf.last_bumper(), await conf.run_count(), member.id)
        await conf.last_bumper.set(member.id)
        await conf.run_count.set(run)

        pct = engine.streak_bonus_pct(run, g["streak_bonus_pct"], g["streak_max"])
        base = engine.roll_reward(g["min_reward"], g["max_reward"])
        amount = engine.final_reward(base, pct)

        total = await self._count_bump(guild, member, now)
        currency = await bank.get_currency_name(guild)
        failure = await self._pay(guild, member, amount, str(message.id), now)

        lines = [f"🎉 {member.mention} bumped the server!"]
        lines.append(failure or f"**+{amount:,} {currency}**")
        extras = []
        if run > 1:
            extras.append(f"🔥 {run} bumps in a row" + (f" · +{pct}% bonus" if pct else ""))
        extras.append(f"Bump #{total:,}")
        lines.append(" · ".join(extras))
        if g["reminders_enabled"]:
            lines.append(f"⏰ Next bump reminder <t:{int(now + cooldown - latency)}:R>")
        if g["mode"] == "pro" and g["reminders_enabled"]:
            lines.append(f"⚡ {len(recent)}/{engine.PRO_FAST_BUMP_LIMIT} bumps in the last 24h")
        embed = discord.Embed(description="\n".join(lines), color=discord.Color.green())
        await self._send(guild, g["channel_id"], embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _count_bump(self, guild: discord.Guild, member, now: float) -> int:
        """Add one bump to the all-time, daily, weekly and monthly counts. Returns the all-time total."""
        conf = self.config.guild(guild)
        today = engine.day_key(now)
        mconf = self.config.member(member)
        total = await mconf.total_bumps() + 1
        await mconf.total_bumps.set(total)

        daily = await conf.daily()
        counts = dict(daily.get("counts", {}))
        counts[str(member.id)] = counts.get(str(member.id), 0) + 1
        await conf.daily.set({"date": today, "counts": counts})
        await conf.weekly.set(engine.add_bump(await conf.weekly(), engine.week_key(now), member.id))
        await conf.monthly.set(engine.add_bump(await conf.monthly(), engine.month_key(now), member.id))
        dispatch = getattr(getattr(self, "bot", None), "dispatch", None)
        if dispatch is not None:
            dispatch("wonderland_badge_progress", guild.id, member.id, {"Bumps": total})
        return total

    async def _pay(self, guild: discord.Guild, member, amount: int, key: str, now: float) -> str | None:
        """Deposit with a payment-review record. Returns the failure text, or None on success."""
        conf = self.config.guild(guild)
        cases = await conf.payment_cases()
        cases[key] = dict(uid=member.id, amount=amount, ts=int(now), step="bump credit unconfirmed")
        await conf.payment_cases.set(cases)
        try:
            await bank.deposit_credits(member, amount)
        except errors.BalanceTooHigh:
            cases[key]["step"] = "balance cap · unpaid"
            await conf.payment_cases.set(cases)
            log.warning("bumpreward: %s is at the max balance, reward skipped", member.id)
            return "Couldn't pay out — their balance is at the maximum."
        except Exception:
            log.exception("bumpreward: deposit failed for %s", member.id)
            return "Couldn't pay out — something went wrong (it's been logged)."
        cases.pop(key)
        await conf.payment_cases.set(cases)
        return None

    async def _handle_discordme(self, message: discord.Message):
        """Pay whoever pressed the Discord.me "Bumped" button (trusted: the card names them)."""
        if not getattr(message.author, "bot", False):
            return
        uid = engine.parse_discordme_bumper(self._message_text(message))
        if uid is None:
            return
        guild = message.guild
        async with self._locks[guild.id]:
            conf = self.config.guild(guild)
            g = await conf.all()
            if (not g["enabled"] or message.channel.id != g["channel_id"]
                    or not g["discordme_bot_id"] or message.author.id != g["discordme_bot_id"]):
                return
            member = guild.get_member(uid)
            if member is None:
                log.warning("bumpreward: unknown Discord.me bumper %s on message %s", uid, message.id)
                return
            now = time.time()
            created = getattr(message, "created_at", None)
            window = engine.discordme_window(created.timestamp() if created else now)
            if message.id in g["processed_bumps"] or window in g["discordme_paid"]:
                return
            await conf.processed_bumps.set((g["processed_bumps"] + [message.id])[-512:])
            await conf.discordme_paid.set((g["discordme_paid"] + [window])[-16:])
            await self._roll_day(guild, engine.day_key(now))
            amount = engine.roll_reward(g["discordme_min"], g["discordme_max"])
            total = await self._count_bump(guild, member, now)
            currency = await bank.get_currency_name(guild)
            failure = await self._pay(guild, member, amount, str(message.id), now)
            lines = [f"🌿 {member.mention} bumped Discord.me!", failure or f"**+{amount:,} {currency}**",
                     f"Bump #{total:,}"]
            embed = discord.Embed(description="\n".join(lines), color=discord.Color.green())
            await self._send(guild, g["channel_id"], embed=embed, allowed_mentions=discord.AllowedMentions.none())

    # ------------------------------------------------------------------ commands

    @commands.group(name="bumpreward", invoke_without_command=True)
    @commands.guild_only()
    async def bumpreward(self, ctx: commands.Context):
        """Bump rewards: leaderboards and (for mods) settings."""
        await ctx.send_help(ctx.command)

    @bumpreward.command(name="top")
    async def br_top(self, ctx: commands.Context, period: str = "all"):
        """Top bumpers. Use `all` (default), `week` or `month`."""
        p = period.lower()
        if p in ("all", "alltime", "all-time", "total"):
            data = await self.config.all_members(ctx.guild)
            counts = {str(uid): d.get("total_bumps", 0) for uid, d in data.items()}
            title, empty = "🏆 All-time top bumpers", "Nobody has bumped yet."
        elif p in ("week", "weekly"):
            counts = engine.bump_period(await self.config.guild(ctx.guild).weekly(), engine.week_key())
            title, empty = "🏆 Top bumpers — this week", "No bumps yet this week."
        elif p in ("month", "monthly"):
            counts = engine.bump_period(await self.config.guild(ctx.guild).monthly(), engine.month_key())
            title, empty = "🏆 Top bumpers — this month", "No bumps yet this month."
        else:
            return await ctx.send("Use `top`, `top week` or `top month`.")
        counts = {k: v for k, v in counts.items() if v > 0}
        if not counts:
            return await ctx.send(empty)
        ranked = engine.rank_counts(counts, 10)
        medals = ["🥇", "🥈", "🥉"]
        lines = [f"{medals[i] if i < 3 else f'`{i + 1}.`'} <@{uid}> — **{n:,}** bump{'s' if n != 1 else ''}"
                 for i, (uid, n) in enumerate(ranked)]
        embed = discord.Embed(title=title, description="\n".join(lines), color=discord.Color.gold())
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @bumpreward.command(name="status")
    @commands.mod_or_permissions(manage_guild=True)
    async def br_status(self, ctx: commands.Context):
        """Last detected bump and the reminder timer (use this to check Disboard detection still works)."""
        g = await self.config.guild(ctx.guild).all()
        who = f"<@{g['last_bumper']}>" if g["last_bumper"] else "an unidentified member"
        last = f"<t:{int(g['last_bump_at'])}:R> by {who}" if g["last_bump_at"] else "none detected yet"
        if g["reminded"] or not g["next_bump_at"]:
            nxt = "nothing pending"
        else:
            nxt = f"<t:{int(g['next_bump_at'])}:R>"
        embed = discord.Embed(title="Bump status", color=discord.Color.blurple())
        embed.add_field(name="Last bump", value=last, inline=False)
        embed.add_field(name="Next reminder", value=nxt, inline=False)
        recent = engine.prune_recent(g["recent_bumps"], time.time())
        embed.add_field(name="Bumps in last 24h", value=f"{len(recent)} (seen by this cog; web bumps aren't visible)", inline=False)
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @bumpreward.command(name="settings")
    @commands.mod_or_permissions(manage_guild=True)
    async def br_settings(self, ctx: commands.Context):
        """Admins: open the settings panel. Mods: print the current settings."""
        perms = ctx.author.guild_permissions
        if perms.administrator or perms.manage_guild:
            await open_panel(ctx, self, panel_specs.build_specs(), title="Bump rewards", intro=panel_specs.INTRO)
            return
        g = await self.config.guild(ctx.guild).all()
        embed = discord.Embed(title="bumpreward settings", color=discord.Color.blurple())
        embed.add_field(name="Enabled", value=str(g["enabled"]))
        embed.add_field(name="Channel", value=f"<#{g['channel_id']}>" if g["channel_id"] else "not set")
        embed.add_field(name="Ping role", value=f"<@&{g['role_id']}>" if g["role_id"] else "none")
        embed.add_field(name="Reward", value=f"{g['min_reward']:,}–{g['max_reward']:,}")
        embed.add_field(name="Streak bonus", value=f"+{g['streak_bonus_pct']}% per bump in a row, up to {g['streak_max']} steps "
                                                   f"(max +{g['streak_bonus_pct'] * g['streak_max']}%)")
        embed.add_field(name="Reminders", value="on" if g["reminders_enabled"] else "off (using Disboard's own reminder)")
        embed.add_field(name="Heads-up", value=f"{g['reminder_lead_seconds']}s before ready" if g["reminder_lead_seconds"] else "exactly when ready")
        embed.add_field(name="Mode", value=self._mode_text(g["mode"]))
        await ctx.send(embed=embed)

    @bumpreward.command(name="discordme")
    @commands.admin_or_permissions(manage_guild=True)
    async def br_discordme(self, ctx: commands.Context, bot_user: discord.Member):
        """Pay for Discord.me bumps. Name the bot that posts the "Discord.me bumped" card.

        First time only: Discord.me gets the current Disboard reward and Disboard's is halved.
        """
        if not bot_user.bot:
            return await ctx.send("Mention the bot that posts the Discord.me card, not a person.")
        async with self._locks[ctx.guild.id]:
            conf = self.config.guild(ctx.guild)
            if not await conf.discordme_max():
                lo, hi = await conf.min_reward(), await conf.max_reward()
                await conf.discordme_min.set(lo)
                await conf.discordme_max.set(hi)
                await conf.min_reward.set(lo // 2)
                await conf.max_reward.set(hi // 2)
            await conf.discordme_bot_id.set(bot_user.id)
            g = await conf.all()
        await ctx.send(f"Discord.me rewards on, read from {bot_user.mention}.\n"
                       f"Discord.me: **{g['discordme_min']:,}–{g['discordme_max']:,}** (max 4 payouts a day)\n"
                       f"Disboard: **{g['min_reward']:,}–{g['max_reward']:,}** before streak bonus",
                       allowed_mentions=discord.AllowedMentions.none())

    @bumpreward.command(name="version")
    async def br_version(self, ctx: commands.Context):
        """Show the running build (deploy probe)."""
        await ctx.send(f"bumpreward v{COG_VERSION}")

    # ---------- settings (the panel calls these) ----------

    async def _apply_enabled(self, guild, member, on) -> str:
        if on and not await self.config.guild(guild).channel_id():
            raise PanelError("Pick the bump channel first.")
        await self.config.guild(guild).enabled.set(bool(on))
        return f"bumpreward is now {'on' if on else 'off'}."

    async def _apply_channel(self, guild, member, channel) -> str:
        if channel is None:
            raise PanelError("The bump channel is required.")
        await self.config.guild(guild).channel_id.set(channel.id)
        return f"Bump channel set to {channel.mention}."

    async def _apply_role(self, guild, member, role) -> str:
        await self.config.guild(guild).role_id.set(role.id if role else None)
        return f"Reminder role: {role.name}." if role else "Reminder role: none (no pings)."

    async def _apply_reward(self, guild, member, values) -> str:
        try:
            minimum = int(float(values["min"]))
            maximum = int(float(values["max"]))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Both boxes need a whole number.")
        if minimum < 0 or maximum < 0:
            raise PanelError("Rewards can't be negative.")
        lo, hi = sorted((minimum, maximum))
        conf = self.config.guild(guild)
        await conf.min_reward.set(lo)
        await conf.max_reward.set(hi)
        return f"Base reward is now {lo:,}–{hi:,}."

    async def _apply_discordme_reward(self, guild, member, values) -> str:
        try:
            lo, hi = sorted((int(float(values["min"])), int(float(values["max"]))))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Both boxes need a whole number.")
        if lo < 0:
            raise PanelError("Rewards can't be negative.")
        conf = self.config.guild(guild)
        await conf.discordme_min.set(lo)
        await conf.discordme_max.set(hi)
        return f"Discord.me reward is now {lo:,}–{hi:,}."

    async def _apply_streak(self, guild, member, values) -> str:
        try:
            pct = int(float(values["pct"]))
            steps = int(float(values["steps"]))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Both boxes need a whole number.")
        if pct < 0 or steps < 0:
            raise PanelError("Values can't be negative.")
        conf = self.config.guild(guild)
        await conf.streak_bonus_pct.set(pct)
        await conf.streak_max.set(steps)
        return f"Bonus: +{pct}% per bump in a row, capped at +{pct * steps}%."

    async def _apply_reminders(self, guild, member, on) -> str:
        async with self._locks[guild.id]:
            conf = self.config.guild(guild)
            await conf.reminders_enabled.set(bool(on))
            if not on:
                await conf.reminded.set(True)
                task = self._timers.pop(guild.id, None)
                if task is not None:
                    task.cancel()
        return f"Reminders are now {'on' if on else 'off'}. Rewards and boards are unaffected."

    async def _apply_lead(self, guild, member, values) -> str:
        try:
            seconds = int(float(values["seconds"]))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Enter a whole number of seconds.")
        if not 0 <= seconds <= engine.MAX_LEAD_SECONDS:
            raise PanelError(f"Seconds must be between 0 and {engine.MAX_LEAD_SECONDS}.")
        async with self._locks[guild.id]:
            await self.config.guild(guild).reminder_lead_seconds.set(seconds)
            if not await self.config.guild(guild).reminded():
                self._arm(guild)
        return (f"Reminder will be sent {seconds}s before the server can be bumped." if seconds
                else "Reminder will be sent exactly when the server can be bumped.")

    async def _apply_mode(self, guild, member, mode) -> str:
        if mode not in ("free", "pro"):
            raise PanelError("Pick Free or Pro.")
        await self.config.guild(guild).mode.set(mode)
        return f"Mode set to {self._mode_text(mode)}. Applies from the next bump."

    @staticmethod
    def _mode_text(mode: str) -> str:
        slow = engine.format_duration(engine.BUMP_COOLDOWN_SECONDS)
        if mode == "pro":
            fast = engine.format_duration(engine.PRO_FAST_COOLDOWN_SECONDS)
            return f"Pro — {fast} between bumps while under {engine.PRO_FAST_BUMP_LIMIT} bumps in 24h, otherwise {slow}"
        return f"Free — {slow} between bumps"

    @bumpreward.command(name="debug")
    @commands.mod_or_permissions(manage_guild=True)
    async def br_debug(self, ctx: commands.Context):
        """Show how the cog reads the last Disboard messages in this channel (for troubleshooting missed bumps)."""
        rows = []
        async for m in ctx.channel.history(limit=40):
            if m.author.id != engine.DISBOARD_ID:
                continue
            text = self._message_text(m)
            cd = engine.parse_cooldown_seconds(text)
            verdict = "SUCCESS" if engine.is_success_text(text) else (f"cooldown {cd}s" if cd is not None else "ignored")
            flags = getattr(getattr(m, "flags", None), "value", 0)
            rows.append(f"`{m.id}` bumper={self._bumper_id(m)} embeds={len(m.embeds)} "
                        f"components={len(getattr(m, 'components', None) or [])} flags={flags} -> **{verdict}**\n> {text[:70]!r}")
            if len(rows) >= 6:
                break
        await ctx.send("\n".join(rows) or "No recent Disboard messages found in this channel.")

    @bumpreward.command(name="replay")
    @commands.mod_or_permissions(manage_guild=True)
    async def br_replay(self, ctx: commands.Context, message_id: int):
        """Process a Disboard 'Bump done' message the cog missed (pays the bumper). Use a message ID from `debug`."""
        try:
            msg = await ctx.channel.fetch_message(message_id)
        except discord.HTTPException:
            return await ctx.send("Couldn't find that message in this channel.")
        if msg.author.id != engine.DISBOARD_ID or not engine.is_success_text(self._message_text(msg)):
            return await ctx.send("That isn't a Disboard 'Bump done' message.")
        if engine.is_early_bump_text(self._message_text(msg)):
            return await ctx.send("That was an early Pro bump, which earns no reward.")
        await self._handle(msg)

    @bumpreward.command(name="seed")
    @commands.mod_or_permissions(manage_guild=True)
    async def br_seed(self, ctx: commands.Context, count: int):
        """Tell the cog how many bumps the server has had in the last 24h (web + pre-install bumps it can't see).

        Counted as happening now, so the cog stays on the slow cooldown until they age out (conservative).
        """
        if not 0 <= count <= 50:
            return await ctx.send("Count must be between 0 and 50.")
        async with self._locks[ctx.guild.id]:
            await self.config.guild(ctx.guild).recent_bumps.set([time.time()] * count)
        await ctx.send(f"Recording **{count}** bump{'s' if count != 1 else ''} in the last 24h. "
                       f"Pro's fast window reopens once they age out or the count drops below {engine.PRO_FAST_BUMP_LIMIT}.")

    @bumpreward.command(name="nexttimer")
    @commands.mod_or_permissions(manage_guild=True)
    async def br_nexttimer(self, ctx: commands.Context, minutes: int):
        """Hand over a running timer: remind in N minutes (use when switching off the YAGPDB reminder)."""
        if not 0 <= minutes <= 120:
            return await ctx.send("Minutes must be between 0 and 120.")
        async with self._locks[ctx.guild.id]:
            await self._schedule_reminder(ctx.guild, minutes * 60)
        await ctx.send(f"Reminder set for {minutes} minute{'s' if minutes != 1 else ''} from now.")
