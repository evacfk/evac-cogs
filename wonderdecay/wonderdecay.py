"""Wondercoin decay for inactive members.

Based on BankDecay 0.5.0 by vertyco (https://github.com/vertyco/vrt-cogs), MIT licence, see LICENSE.
"""
from __future__ import annotations

import asyncio
import io
import logging
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import discord
from discord.ext import tasks
from redbot.core import Config, bank, commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path

from . import constants as C
from . import engine

log = logging.getLogger("red.evac-cogs.wonderdecay")


def ledger_activity(path, guild_id: int, since: float) -> dict:
    """{user_id: latest time} from ledger rows the member clearly started. Read-only."""
    self_marks = ",".join("?" * len(C.LEDGER_SELF_ACTIONS))
    send_marks = ",".join("?" * len(C.LEDGER_SENDER_ACTIONS))
    query = (
        "SELECT user_id, MAX(ts) FROM changes WHERE guild_id = ? AND ts >= ? AND "
        f"(action IN ({self_marks}) OR (delta < 0 AND action IN ({send_marks}))) GROUP BY user_id"
    )
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        args = (guild_id, since, *C.LEDGER_SELF_ACTIONS, *C.LEDGER_SENDER_ACTIONS)
        return {int(uid): ts for uid, ts in con.execute(query, args)}
    finally:
        con.close()


class WonderDecay(commands.Cog):
    """Decay wondercoin held by inactive members."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=2026122401, force_registration=True)
        self.config.register_guild(**C.GUILD_DEFAULTS)
        self._seen: dict = {}            # {guild_id: {user_id: time}} waiting to be saved
        self._locks: dict = {}

    async def cog_load(self) -> None:
        self.loop.start()

    async def cog_unload(self) -> None:
        self.loop.cancel()
        await self._flush()

    def _lock(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        for pending in self._seen.values():
            pending.pop(user_id, None)
        for guild_id in await self.config.all_guilds():
            async with self.config.guild_from_id(guild_id).users() as users:
                users.pop(str(user_id), None)

    # ------------------------------------------------------------ activity

    def _mark(self, guild, user) -> None:
        if guild is None or user is None or user.bot:
            return
        self._seen.setdefault(guild.id, {})[user.id] = time.time()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild and not message.webhook_id:
            self._mark(message.guild, message.author)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id and payload.member:
            self._mark(payload.member.guild, payload.member)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        self._mark(member.guild, member)

    async def _flush(self) -> None:
        pending, self._seen = self._seen, {}
        for guild_id, seen in pending.items():
            async with self.config.guild_from_id(guild_id).users() as users:
                for uid, ts in seen.items():
                    warned = users.get(str(uid), {}).get("warned", False)   # one DM ever
                    users[str(uid)] = {"seen": ts, "warned": warned}

    # ------------------------------------------------------------ bank

    async def _balances(self, guild) -> dict:
        accounts = await bank._config.all_members(guild)
        out = {}
        for uid, data in accounts.items():
            member = guild.get_member(int(uid))
            if member is None or not member.bot:
                out[int(uid)] = data["balance"]
        return out

    async def _plan(self, guild, min_days: int, percent: float) -> list:
        await self._flush()
        conf = await self.config.guild(guild).all()
        rows = engine.plan(await self._balances(guild), conf["users"], time.time(), min_days, percent, conf["floor"])
        ignored = set(conf["ignored_roles"])
        keep = []
        for row in rows:
            member = guild.get_member(row[0])
            if member and ignored.intersection(role.id for role in member.roles):
                continue
            keep.append(row)
        return keep

    async def _apply(self, guild, rows: list, percent: float) -> list:
        """Take the coins. Each balance is read again first, so the floor holds if it changed."""
        group = self.config.guild(guild)
        floor = await group.floor()
        review = {"started": int(time.time()), "planned": len(rows), "failures": 0, "finished": False}
        await group.run_review.set(review)
        recent = self._seen.setdefault(guild.id, {})
        done = []
        for uid, _, _, days in rows:
            try:
                ignored = await group.ignored_roles()
                member = guild.get_member(uid)
                if member:
                    balance = await bank.get_balance(member)
                else:
                    balance = await bank._config.member_from_ids(guild.id, uid).balance()
                if uid in recent or uid in self._seen.get(guild.id, {}):
                    continue
                if member and (member.bot or any(role.id in ignored for role in member.roles)):
                    continue
                amount = engine.decay_amount(balance, percent, floor)
                if not amount:
                    continue
                if member:
                    await bank.set_balance(member, balance - amount)
                else:
                    await bank._config.member_from_ids(guild.id, uid).balance.set(balance - amount)
                done.append((uid, balance, amount, days))
            except Exception:
                review["failures"] += 1
                log.exception("decay failed for user %s in guild %s", uid, guild.id)
        total = await self.config.guild(guild).total()
        await self.config.guild(guild).total.set(total + sum(row[2] for row in done))
        review.update(finished=True, applied=len(done))
        await group.run_review.set(review)
        return done

    def _report(self, guild, rows: list) -> discord.File:
        lines = ["name | id | balance | loses | days inactive"]
        for uid, balance, amount, days in rows:
            member = guild.get_member(uid)
            name = member.display_name if member else "(left the server)"
            lines.append(f"{name} | {uid} | {balance:,} | {amount:,} | {days}")
        return discord.File(io.BytesIO("\n".join(lines).encode()), filename="decay.txt")

    async def _log(self, guild, text: str, rows: Optional[list] = None) -> None:
        channel = guild.get_channel(await self.config.guild(guild).log_channel())
        if channel is None:
            return
        try:
            if rows:
                await channel.send(text, file=self._report(guild, rows))
            else:
                await channel.send(text)
        except discord.HTTPException:
            log.warning("could not post to the log channel in guild %s", guild.id, exc_info=True)

    # ------------------------------------------------------------ daily run

    async def _warn(self, guild) -> None:
        conf = await self.config.guild(guild).all()
        if not conf["notify"]:
            return
        currency = await bank.get_currency_name(guild)
        warned, failed, now = [], 0, time.time()
        ignored = set(conf["ignored_roles"])
        for uid, balance in (await self._balances(guild)).items():
            member = guild.get_member(uid)
            record = conf["users"].get(str(uid))
            if not member or record is None or ignored.intersection(role.id for role in member.roles):
                continue
            if not engine.needs_warning(record, balance, now, conf["inactive_days"], conf["warn_days"], conf["floor"]):
                continue
            try:
                await member.send(
                    f"Your {currency} in **{guild.name}** above {conf['floor']:,} decays by "
                    f"{conf['percent']:.1%} a day after {conf['inactive_days']} days of inactivity. "
                    "Send a message, add a reaction or join voice in the server to stop it. "
                    "This is the only reminder you will get."
                )
            except discord.HTTPException:
                failed += 1
            warned.append(str(uid))
        if warned:
            async with self.config.guild(guild).users() as users:
                for uid in warned:
                    if uid in users:
                        users[uid]["warned"] = True
        if failed:
            await self._log(guild, f"Decay warning DMs that could not be delivered: {failed}")

    async def _run_day(self, guild, today: str) -> None:
        async with self._lock(guild.id):
            group = self.config.guild(guild)
            conf = await group.all()
            if not conf["enabled"] or not conf["backfilled"] or conf["last_run"] == today:
                return
            if not guild.chunked:        # otherwise members look like they left and lose their exemptions
                await guild.chunk()
            await group.last_run.set(today)    # first, so a failure cannot decay the same day twice
            await self._flush()
            # an account nobody has seen yet starts its clock now
            balances = await self._balances(guild)
            async with group.users() as users:
                for uid in balances:
                    users.setdefault(str(uid), {"seen": time.time(), "warned": False})
            await self._warn(guild)
            rows = await self._plan(guild, conf["inactive_days"], conf["percent"])
            done = await self._apply(guild, rows, conf["percent"])
            if done:
                total = sum(row[2] for row in done)
                await self._log(guild, f"Daily decay: {len(done)} accounts, {total:,} removed.", done)

    @tasks.loop(minutes=10)
    async def loop(self):
        try:
            await self._flush()
            if await bank.is_global():
                return
            today = datetime.now(ZoneInfo(C.TIMEZONE)).date().isoformat()
        except Exception:
            log.exception("decay loop failed")
            return
        for guild_id in await self.config.all_guilds():
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            try:
                await self._run_day(guild, today)
            except Exception:
                log.exception("daily decay failed in guild %s", guild_id)

    @loop.before_loop
    async def before_loop(self):
        await self.bot.wait_until_red_ready()

    # ------------------------------------------------------------ commands

    @commands.group(name="bankdecay", aliases=["bdecay"], invoke_without_command=True)
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def bankdecay(self, ctx: commands.Context):
        """Wondercoin decay for inactive members."""
        await ctx.send_help()

    async def cog_check(self, ctx: commands.Context) -> bool:
        if await bank.is_global():
            raise commands.UserFeedbackCheckFailure("This does not work with a global bank.")
        return True

    @bankdecay.command(name="view")
    async def view(self, ctx: commands.Context):
        """Show the settings."""
        conf = await self.config.guild(ctx.guild).all()
        roles = ", ".join(r.name for r in ctx.guild.roles if r.id in conf["ignored_roles"]) or "none"
        channel = ctx.guild.get_channel(conf["log_channel"])
        run = conf.get("run_review")
        summary = "No batch recorded"
        if run:
            summary = (f"<t:{run['started']}:R> · {run.get('applied', 'unknown')} applied of {run['planned']} planned"
                       f" · {run['failures']} errors" + ("" if run["finished"] else " · interrupted, check logs"))
        await ctx.send(
            f"**WonderDecay {C.VERSION}**\n"
            f"Enabled: {conf['enabled']}\n"
            f"Per day: {conf['percent']:.1%} after {conf['inactive_days']} inactive days\n"
            f"Floor: {conf['floor']:,}\n"
            f"DM warnings: {conf['notify']}, {conf['warn_days']} days before\n"
            f"Exempt roles: {roles}\n"
            f"Log channel: {channel.mention if channel else 'not set'}\n"
            f"Backfill done: {conf['backfilled']}\n"
            f"One-time decay done: {conf['onetime_done']}\n"
            f"Latest batch: {summary}\n"
            f"Total removed: {conf['total']:,}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bankdecay.command(name="toggle")
    async def toggle(self, ctx: commands.Context):
        """Turn daily decay on or off. The first run is the next day (Pacific time)."""
        group = self.config.guild(ctx.guild)
        if not await group.enabled():
            if not await group.backfilled():
                return await ctx.send("Run `.bankdecay backfill confirm` first.")
            await group.last_run.set(datetime.now(ZoneInfo(C.TIMEZONE)).date().isoformat())
            await group.enabled.set(True)
            return await ctx.send("Decay is **on**. The first decay runs just after midnight Pacific.")
        await group.enabled.set(False)
        await ctx.send("Decay is **off**.")

    @bankdecay.command(name="setpercent")
    async def setpercent(self, ctx: commands.Context, fraction: float):
        """Daily decay as a fraction: 0.031 is 3.1% a day."""
        if not 0 <= fraction <= 0.1:
            return await ctx.send("Use a fraction from 0 to 0.1 (10% a day). 0.031 is about 20% a week.")
        await self.config.guild(ctx.guild).percent.set(fraction)
        week = 1 - (1 - fraction) ** 7
        await ctx.send(f"{fraction:.1%} a day, about {week:.0%} a week.")

    @bankdecay.command(name="setdays")
    async def setdays(self, ctx: commands.Context, days: int):
        """Days of inactivity before decay starts."""
        if days < 1:
            return await ctx.send("Use at least 1 day.")
        await self.config.guild(ctx.guild).inactive_days.set(days)
        await ctx.send(f"Decay starts after {days} inactive days.")

    @bankdecay.command(name="setwarndays")
    async def setwarndays(self, ctx: commands.Context, days: int):
        """Days before decay starts to send the DM warning."""
        if days < 0 or days > await self.config.guild(ctx.guild).inactive_days():
            return await ctx.send("Use a number from 0 up to the inactive days.")
        await self.config.guild(ctx.guild).warn_days.set(days)
        await ctx.send(f"Warnings go out {days} days before decay.")

    @bankdecay.command(name="setfloor")
    async def setfloor(self, ctx: commands.Context, coins: int):
        """Decay never takes a balance below this."""
        if coins < 0:
            return await ctx.send("The floor cannot be negative.")
        await self.config.guild(ctx.guild).floor.set(coins)
        await ctx.send(f"Floor set to {coins:,}.")

    @bankdecay.command(name="notify")
    async def notify(self, ctx: commands.Context):
        """Turn the DM warnings on or off."""
        value = not await self.config.guild(ctx.guild).notify()
        await self.config.guild(ctx.guild).notify.set(value)
        await ctx.send(f"DM warnings are {'on' if value else 'off'}.")

    @bankdecay.command(name="ignorerole")
    async def ignorerole(self, ctx: commands.Context, *, role: discord.Role):
        """Add or remove a role whose members never decay."""
        async with self.config.guild(ctx.guild).ignored_roles() as roles:
            if role.id in roles:
                roles.remove(role.id)
                text = "no longer exempt"
            else:
                roles.append(role.id)
                text = "now exempt"
        await ctx.send(f"{role.name} is {text}.", allowed_mentions=discord.AllowedMentions.none())

    @bankdecay.command(name="logchannel")
    async def logchannel(self, ctx: commands.Context, channel: discord.TextChannel):
        """Channel for the daily decay report."""
        await self.config.guild(ctx.guild).log_channel.set(channel.id)
        await ctx.send(f"Reports go to {channel.mention}.")

    @bankdecay.command(name="getexpired")
    async def getexpired(self, ctx: commands.Context):
        """Preview the next daily decay. Changes nothing."""
        conf = await self.config.guild(ctx.guild).all()
        rows = await self._plan(ctx.guild, conf["inactive_days"], conf["percent"])
        await self._send_preview(ctx, rows, "The next daily decay")

    async def _send_preview(self, ctx, rows: list, label: str) -> None:
        if not rows:
            return await ctx.send(f"{label} would affect nobody.")
        total = sum(row[2] for row in rows)
        await ctx.send(f"{label} would take {total:,} from {len(rows)} accounts.", file=self._report(ctx.guild, rows))

    # ------------------------------------------------------------ backfill

    async def _scan(self, guild, since: datetime) -> tuple:
        """({user_id: latest message time}, [names that could not be read])."""
        found: dict = {}
        unread: list = []
        places = {c.id: c for c in [*guild.text_channels, *guild.voice_channels, *guild.stage_channels, *guild.threads]}
        for parent in [*guild.text_channels, *guild.forums]:
            kinds = [{}] if isinstance(parent, discord.ForumChannel) else [{}, {"private": True}]
            for kwargs in kinds:
                try:
                    async for thread in parent.archived_threads(limit=None, **kwargs):
                        if thread.archive_timestamp < since:
                            if not kwargs:     # public threads come newest first
                                break
                            continue
                        places[thread.id] = thread
                except discord.HTTPException:
                    unread.append(f"{parent.name} ({'private' if kwargs else 'public'} archived threads)")
        for place in places.values():
            try:
                async for message in place.history(limit=None, after=since, oldest_first=False):
                    if message.author.bot or message.webhook_id:
                        continue
                    ts = message.created_at.timestamp()
                    if ts > found.get(message.author.id, 0):
                        found[message.author.id] = ts
            except discord.HTTPException:
                unread.append(place.name)
        return found, unread

    async def _backfill(self, ctx: commands.Context, write: bool) -> None:
        guild = ctx.guild
        lock = self._lock(guild.id)
        if lock.locked():
            return await ctx.send("Already working on this server. Wait for it to finish.")
        async with lock:
            await ctx.send(f"Reading {C.BACKFILL_DAYS} days of history. This can take a long while.")
            since = discord.utils.utcnow() - timedelta(days=C.BACKFILL_DAYS)
            found, unread = await self._scan(guild, since)
            path = cog_data_path(raw_name="Wonderland") / "ledger.sqlite3"
            ledger_ok = path.is_file()
            try:
                extra = await asyncio.to_thread(ledger_activity, path, guild.id, since.timestamp())
                note = "Ledger paydays and sent transfers were counted too."
            except sqlite3.Error:
                ledger_ok = False
                extra, note = {}, "The ledger could not be read, so only messages were counted."
            for uid, ts in extra.items():
                found[uid] = max(ts, found.get(uid, 0))
            await self._flush()
            balances = await self._balances(guild)
            group = self.config.guild(guild)
            now = time.time()
            existing = await group.users()
            incomplete = bool(unread) or not ledger_ok
            unknown = sum(str(uid) not in existing and uid not in found for uid in balances)
            users = engine.backfill(balances, existing, found, now, C.BACKFILL_DAYS, incomplete=incomplete)
            if incomplete:
                note += f" Partial history. {unknown} unknown accounts start a fresh observation window."
            floor = await group.floor()
            over = [uid for uid, bal in balances.items() if bal > floor]
            quiet = [
                uid for uid in over
                if engine.days_inactive(users[str(uid)]["seen"], now) >= await group.inactive_days()
            ]
            if write:
                await group.users.set(users)
                await group.backfilled.set(True)
            skipped = f"\nCould not read: {', '.join(unread)}"[:1200] if unread else "\nEvery channel was readable."
            await ctx.send(
                f"{'Saved' if write else 'Preview only, nothing saved'}. {len(balances)} accounts, "
                f"{len(over)} above {floor:,}, {len(quiet)} of those inactive. {note}{skipped}",
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @bankdecay.group(name="backfill", invoke_without_command=True)
    async def backfill_group(self, ctx: commands.Context):
        """Preview the history backfill. Changes nothing."""
        await self._backfill(ctx, write=False)

    @backfill_group.command(name="confirm")
    async def backfill_confirm(self, ctx: commands.Context):
        """Read history and save everyone's last activity."""
        await self._backfill(ctx, write=True)

    # ------------------------------------------------------------ one-time decay

    async def _onetime_ready(self, ctx) -> bool:
        group = self.config.guild(ctx.guild)
        if await group.onetime_done():
            await ctx.send("The one-time decay has already run.")
            return False
        if not await group.backfilled():
            await ctx.send("Run `.bankdecay backfill confirm` first.")
            return False
        return True

    @bankdecay.group(name="onetime", invoke_without_command=True)
    async def onetime_group(self, ctx: commands.Context):
        """Preview the one-time 10% decay. Changes nothing."""
        if not await self._onetime_ready(ctx):
            return
        rows = await self._plan(ctx.guild, C.ONETIME_DAYS, C.ONETIME_PERCENT)
        await self._send_preview(ctx, rows, "The one-time decay")

    @onetime_group.command(name="confirm")
    async def onetime_confirm(self, ctx: commands.Context):
        """Take 10% once from members inactive 14 days or more. Cannot be run again."""
        async with self._lock(ctx.guild.id):
            if not await self._onetime_ready(ctx):
                return
            if not ctx.guild.chunked:
                await ctx.guild.chunk()
            rows = await self._plan(ctx.guild, C.ONETIME_DAYS, C.ONETIME_PERCENT)
            await self.config.guild(ctx.guild).onetime_done.set(True)
            done = await self._apply(ctx.guild, rows, C.ONETIME_PERCENT)
        total = sum(row[2] for row in done)
        await ctx.send(f"Done: {total:,} taken from {len(done)} accounts.", file=self._report(ctx.guild, done))
        await self._log(ctx.guild, f"One-time decay: {len(done)} accounts, {total:,} removed.", done)
