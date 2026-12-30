"""celebrations: birthdays and join anniversaries for Wonderland.

Birthdays (all dates are America/Los_Angeles):
- Members save theirs with `.birthday set March 14` (year optional; with a
  year, the post says how old they're turning).
- At midnight Pacific on the day: the hoisted birthday role is added and a
  wondercoin gift is paid (once per 300 days, never to brand-new joiners).
- At the announce hour: an embed in the chat channel (with a star reaction so
  it can be starred onto the starboard) and an embed in #announcements.
- When the day ends: the role comes off and the #announcements post is deleted.

Anniversaries: once a day at the announce hour, one embed in the chat channel
listing everyone whose join anniversary is today (current join date). The
"N year club!" roles are kept here too (`.yearclub`): one per member, swapped on each
anniversary, checked hourly.

Lurkers (hidden by the lurker cog) are skipped for both.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Dict, Optional

import discord
from redbot.core import Config, bank, commands

from . import embeds, engine
from . import panel as panel_specs
from .settings_panel import PanelError, open_panel
from .constants import (
    COG_VERSION,
    COLOR_BIRTHDAY,
    CONFIG_IDENTIFIER,
    DEFAULT_GUILD,
    DEFAULT_MEMBER,
    LURKER_CONFIG_IDENTIFIER,
    TICK_MINUTES,
)

log = logging.getLogger("red.evac-cogs.celebrations")

_DISCORD_ERRORS = (discord.Forbidden, discord.NotFound, discord.HTTPException)


class Celebrations(commands.Cog):
    """Birthdays (role, gift, posts) and join-anniversary shout-outs."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=CONFIG_IDENTIFIER, force_registration=True)
        self.config.register_guild(**DEFAULT_GUILD)
        self.config.register_member(**DEFAULT_MEMBER)
        self._locks: dict[int, asyncio.Lock] = {}
        self._member_locks: dict[tuple, asyncio.Lock] = {}
        self._yearclub_running: set[int] = set()
        self._yearclub_checked: dict[int, float] = {}
        self._task = self.bot.loop.create_task(self._loop())

    def cog_unload(self):
        self._task.cancel()

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        for guild in self.bot.guilds:
            await self.config.member_from_ids(guild.id, user_id).clear()

    # ------------------------------------------------------------------
    # helpers other cogs use
    # ------------------------------------------------------------------

    async def transient_role_ids(self, guild: discord.Guild) -> set[int]:
        """Roles the lurker cog must strip but never store/restore (the birthday role and the year club roles)."""
        await self._migrate_yearclub(guild)
        gconf = self.config.guild(guild)
        role_id = await gconf.role_id()
        ids = {role_id} if role_id else set()
        if await gconf.yearclub_enabled():
            ids |= set(engine.club_mapping(await gconf.yearclub_roles()).values())
        return ids

    async def club_role_for(self, member: discord.Member) -> Optional[int]:
        """The year club role id this member should hold right now (None if off / under a year)."""
        await self._migrate_yearclub(member.guild)
        gconf = self.config.guild(member.guild)
        if not await gconf.yearclub_enabled() or member.joined_at is None:
            return None
        mapping = engine.club_mapping(await gconf.yearclub_roles())
        years = engine.years_completed(member.joined_at.timestamp(), datetime.now(timezone.utc).timestamp())
        return engine.club_target(years, mapping)

    async def _lurker_role_id(self, guild: discord.Guild):
        lurker = self.bot.get_cog("Lurker")
        if lurker is None:
            return None
        try:
            return await lurker.config.guild(guild).lurker_role_id()
        except Exception:
            log.exception("celebrations: could not read the Lurker role")
            return None

    def _lock(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    @staticmethod
    def _is_lurker(member, lurker_role_id) -> bool:
        return bool(lurker_role_id) and any(r.id == lurker_role_id for r in member.roles)

    async def _currency(self, guild) -> str:
        try:
            return await bank.get_currency_name(guild)
        except Exception:
            return "credits"

    async def _gift(self, member, amount: int, why: str) -> bool:
        if amount <= 0:
            return False
        try:
            await bank.deposit_credits(member, amount)
            return True
        except Exception:
            log.exception("celebrations: %s gift of %s failed for %s", why, amount, member.id)
            return False

    # ------------------------------------------------------------------
    # the daily cycle
    # ------------------------------------------------------------------

    async def _loop(self):
        await self.bot.wait_until_red_ready()
        while True:
            for guild in list(self.bot.guilds):
                try:
                    await self._tick(guild)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("celebrations: tick failed for guild %s", guild.id)
            await self._run_yearclub_upkeep()
            await asyncio.sleep(TICK_MINUTES * 60)

    async def _tick(self, guild: discord.Guild, now_ts: float | None = None) -> None:
        async with self._lock(guild.id):
            await self._tick_locked(guild, now_ts or time.time())

    async def _tick_locked(self, guild: discord.Guild, now_ts: float) -> None:
        gconf = self.config.guild(guild)
        s = await gconf.all()
        if not (s["channel_id"] or s["role_id"] or s["announce_channel_id"]):
            return  # not configured in this server
        today = engine.local_today(now_ts)
        state = s["state"] or {}
        if state.get("date") != today.isoformat():
            if state.get("date"):
                await self._end_day(guild, s, state)
            state = {"date": today.isoformat(), "birthdays": {}, "anniv_posted": False}
            await gconf.state.set(state)

        role = guild.get_role(s["role_id"]) if s["role_id"] else None
        lurker_role_id = await self._lurker_role_id(guild)

        # anyone still wearing the role who isn't celebrating today (a cleanup missed by a restart)
        if role is not None:
            for m in list(role.members):
                if str(m.id) not in state["birthdays"]:
                    await self._remove_role(m, role, "Birthday is over")

        await self._start_birthdays(guild, s, state, today, now_ts, role, lurker_role_id)

        if engine.local_hour(now_ts) >= s["announce_hour"]:
            await self._post_birthdays(guild, s, state)
            if s["anniversaries"] and not state.get("anniv_posted"):
                state["anniv_posted"] = True  # mark first: at most one anniversary post per day
                await gconf.state.set(state)
                await self._post_anniversaries(guild, s, today, lurker_role_id)

    async def _start_birthdays(self, guild, s, state, today, now_ts, role, lurker_role_id):
        gconf = self.config.guild(guild)
        all_members = await self.config.all_members(guild)
        for uid, mc in all_members.items():
            if mc.get("month") is None or mc.get("day") is None or str(uid) in state["birthdays"]:
                continue
            if not engine.is_today(mc["month"], mc["day"], today):
                continue
            if engine.recently_celebrated(mc.get("last_celebrated"), today):
                continue
            member = guild.get_member(int(uid))
            if member is None or member.bot or self._is_lurker(member, lurker_role_id):
                continue
            gift = 0
            joined = member.joined_at.timestamp() if member.joined_at else now_ts
            if now_ts - joined >= s["gift_min_member_days"] * 86400:
                gift = engine.pick_gift(s["gift_min"], s["gift_max"])
            state["birthdays"][str(uid)] = {
                "gift": gift,
                "age": engine.turning_age(mc.get("year"), mc["month"], mc["day"], today),
                "posted": False,
                "ann": None,
            }
            # record before paying: a crash can at worst skip a gift, never pay it twice
            await gconf.state.set(state)
            await self.config.member(member).last_celebrated.set(today.isoformat())
            if role is not None:
                try:
                    await member.add_roles(role, reason="Birthday")
                except _DISCORD_ERRORS:
                    log.warning("celebrations: could not add the birthday role to %s", member.id)
            if gift and not await self._gift(member, gift, "birthday"):
                state["birthdays"][str(uid)]["gift"] = 0
                await gconf.state.set(state)

    def _tell_pet(self, event: str, guild, payload) -> None:
        """Let the WonderPet cog (if loaded) react; harmless when it isn't."""
        dispatch = getattr(self.bot, "dispatch", None)
        if dispatch is None or not payload:
            return
        try:
            dispatch(event, guild, payload)
        except Exception:
            log.exception("celebrations: could not dispatch %s", event)

    async def _post_birthdays(self, guild, s, state):
        gconf = self.config.guild(guild)
        celebrated = []
        chat = guild.get_channel(s["channel_id"]) if s["channel_id"] else None
        ann_channel = guild.get_channel(s["announce_channel_id"]) if s["announce_channel_id"] else None
        if chat is None and ann_channel is None:
            return
        currency = None
        for uid, entry in state["birthdays"].items():
            if entry.get("posted"):
                continue
            member = guild.get_member(int(uid))
            if member is None:
                entry["posted"] = True
                await gconf.state.set(state)
                continue
            currency = currency or await self._currency(guild)
            if chat is not None:
                try:
                    msg = await chat.send(
                        content=f"\N{PARTY POPPER} Happy birthday {member.mention}! \N{BIRTHDAY CAKE}",
                        embed=embeds.birthday_embed(member, age=entry.get("age"), gift=entry.get("gift", 0),
                                                    currency=currency, star=s["star_emoji"]),
                        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                    )
                    if s["star_emoji"]:
                        try:
                            await msg.add_reaction(s["star_emoji"])
                        except _DISCORD_ERRORS:
                            log.warning("celebrations: could not add the star reaction")
                except _DISCORD_ERRORS:
                    log.warning("celebrations: could not post the birthday in %s", chat.id)
            if ann_channel is not None:
                try:
                    amsg = await ann_channel.send(
                        embed=embeds.announcement_embed(member, chat_channel_id=s["channel_id"]),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    entry["ann"] = [ann_channel.id, amsg.id]
                except _DISCORD_ERRORS:
                    log.warning("celebrations: could not post in announcements %s", ann_channel.id)
            entry["posted"] = True
            await gconf.state.set(state)
            celebrated.append(member)
        self._tell_pet("wonder_birthday", guild, celebrated)

    async def _post_anniversaries(self, guild, s, today, lurker_role_id):
        chat = guild.get_channel(s["channel_id"]) if s["channel_id"] else None
        if chat is None:
            return
        rows = []
        for member in guild.members:
            if member.bot or member.joined_at is None or self._is_lurker(member, lurker_role_id):
                continue
            joined = engine.local_today(member.joined_at.timestamp())
            years = engine.anniversary_years(joined, today)
            if years >= 1:
                rows.append((member, years))
        if not rows:
            return
        rows.sort(key=lambda r: (-r[1], r[0].display_name.lower()))
        gift = int(s["anniversary_gift"] or 0)
        if gift:
            all_paid = True
            for member, _years in rows:
                if not await self._gift(member, gift, "anniversary"):
                    all_paid = False
            if not all_paid:
                gift = 0  # Never promise everyone a payment on partial success.
        mentions = " ".join(m.mention for m, _ in rows[:40])
        try:
            msg = await chat.send(
                content=f"\N{PARTY POPPER} Happy Wonderland anniversary {mentions}!"[:2000],
                embed=embeds.anniversary_embed(rows, star=s["star_emoji"], gift=gift, currency=await self._currency(guild)),
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
            if s["star_emoji"]:
                try:
                    await msg.add_reaction(s["star_emoji"])
                except _DISCORD_ERRORS:
                    pass
            self._tell_pet("wonder_anniversary", guild, [m for m, _ in rows[:5]])
        except _DISCORD_ERRORS:
            log.warning("celebrations: could not post anniversaries in %s", chat.id)

    async def _end_day(self, guild, s, state):
        role = guild.get_role(s["role_id"]) if s["role_id"] else None
        for uid, entry in (state.get("birthdays") or {}).items():
            member = guild.get_member(int(uid))
            if member is not None and role is not None:
                await self._remove_role(member, role, "Birthday is over")
            ann = entry.get("ann")
            if ann:
                channel = guild.get_channel(ann[0])
                if channel is not None:
                    try:
                        await channel.get_partial_message(ann[1]).delete()
                    except _DISCORD_ERRORS:
                        pass

    @staticmethod
    async def _remove_role(member, role, reason):
        if not any(r.id == role.id for r in member.roles):
            return
        try:
            await member.remove_roles(role, reason=reason)
        except _DISCORD_ERRORS:
            log.warning("celebrations: could not remove the birthday role from %s", member.id)

    # ------------------------------------------------------------------
    # member commands
    # ------------------------------------------------------------------

    @commands.group(name="birthday", aliases=["bday"], invoke_without_command=True)
    @commands.guild_only()
    async def birthday(self, ctx: commands.Context):
        """Your birthday. `.birthday set March 14` (year optional), `.birthday remove`, `.birthday upcoming`."""
        mc = await self.config.member(ctx.author).all()
        if mc["month"] is None:
            await ctx.send(
                "You haven't set a birthday. `.birthday set March 14`, or `.birthday set March 14 1998` "
                "to show the age you're turning in your birthday post."
            )
            return
        await ctx.send(
            f"\N{BIRTHDAY CAKE} Your birthday: **{engine.fmt_birthday(mc['month'], mc['day'], mc['year'])}**. "
            "Change it with `.birthday set`, remove it with `.birthday remove`."
        )

    @birthday.command(name="set")
    async def birthday_set(self, ctx: commands.Context, *, date: str):
        """Save your birthday: `March 14`, `14 March`, `March 14 1998`, `1998-03-14`. The year is optional."""
        await self._save_birthday(ctx, ctx.author, date)

    async def _save_birthday(self, ctx, member, text):
        today = engine.local_today(time.time())
        try:
            bd = engine.parse_birthday(text, today)
        except engine.BirthdayError as exc:
            await ctx.send(str(exc))
            return
        mconf = self.config.member(member)
        await mconf.month.set(bd.month)
        await mconf.day.set(bd.day)
        await mconf.year.set(bd.year)
        self_set = member == ctx.author
        who = "Your" if self_set else f"{member.display_name}'s"
        extra = ""
        if bd.year:
            extra = " Your age will show in your birthday post." if self_set else " Their age will show in the birthday post."
        if engine.is_today(bd.month, bd.day, today):
            extra += " That's today, happy birthday! \N{PARTY POPPER}"
        await ctx.send(f"\N{BIRTHDAY CAKE} Saved. {who} birthday: **{engine.fmt_birthday(bd.month, bd.day, bd.year)}**.{extra}")

    @birthday.command(name="remove")
    async def birthday_remove(self, ctx: commands.Context):
        """Forget your birthday."""
        mconf = self.config.member(ctx.author)
        await mconf.month.clear()
        await mconf.day.clear()
        await mconf.year.clear()
        await ctx.send("Done, your birthday is removed.")

    @birthday.command(name="show")
    async def birthday_show(self, ctx: commands.Context, member: discord.Member):
        """See someone's birthday (never their year)."""
        mc = await self.config.member(member).all()
        if mc["month"] is None:
            await ctx.send(f"{member.display_name} hasn't set a birthday.")
            return
        await ctx.send(f"\N{BIRTHDAY CAKE} {member.display_name}: **{engine.fmt_birthday(mc['month'], mc['day'])}**")

    @birthday.command(name="upcoming", aliases=["list"])
    async def birthday_upcoming(self, ctx: commands.Context, days: int = 30):
        """Birthdays in the next N days (default 30)."""
        days = max(1, min(days, 366))
        today = engine.local_today(time.time())
        lurker_role_id = await self._lurker_role_id(ctx.guild)
        rows = []
        for uid, mc in (await self.config.all_members(ctx.guild)).items():
            if mc.get("month") is None:
                continue
            member = ctx.guild.get_member(int(uid))
            if member is None or member.bot or self._is_lurker(member, lurker_role_id):
                continue
            nxt = engine.next_occurrence(mc["month"], mc["day"], today)
            if (nxt - today).days < days:
                rows.append((nxt, member.display_name))
        if not rows:
            await ctx.send(f"No birthdays in the next {days} days.")
            return
        rows.sort()
        lines = [
            f"`{d.strftime('%b %d')}` {name}" + (" \N{BIRTHDAY CAKE} today!" if d == today else "")
            for d, name in rows[:40]
        ]
        if len(rows) > 40:
            lines.append(f"…and {len(rows) - 40} more")
        e = discord.Embed(title=f"\N{BIRTHDAY CAKE} Birthdays in the next {days} days",
                          description="\n".join(lines), color=discord.Color(COLOR_BIRTHDAY))
        await ctx.send(embed=e)

    # ------------------------------------------------------------------
    # staff commands
    # ------------------------------------------------------------------

    @commands.group(name="celebrations", aliases=["celebrate"], invoke_without_command=True)
    @commands.guild_only()
    @commands.mod_or_permissions(manage_guild=True)
    async def celebrations(self, ctx: commands.Context):
        """Birthday/anniversary settings panel (admins). Mods get the summary. Also: settings, setfor, clearfor, preview, run, version."""
        perms = ctx.author.guild_permissions
        if perms.administrator or perms.manage_guild:
            await open_panel(ctx, self, panel_specs.build_specs(), title="Celebrations", intro=panel_specs.INTRO)
            return
        await self._send_settings(ctx)

    @celebrations.command(name="settings")
    async def celebrations_settings(self, ctx: commands.Context):
        """Print the current settings as text."""
        await self._send_settings(ctx)

    async def _send_settings(self, ctx):
        s = await self.config.guild(ctx.guild).all()
        role = ctx.guild.get_role(s["role_id"]) if s["role_id"] else None
        role_ok = ""
        if role is not None:
            role_ok = "(hoisted)" if role.hoist else "(⚠️ not hoisted: pick the role in the `.celebrations` panel again to fix)"
        await ctx.send(embeds.settings_text(s, role_ok=role_ok), allowed_mentions=discord.AllowedMentions.none())

    @celebrations.command(name="version")
    async def celebrations_version(self, ctx: commands.Context):
        """Show the running build (deploy probe)."""
        await ctx.send(f"Celebrations v{COG_VERSION}")


    # ------------------------------------------------------------------
    # year club ("N year club!" roles; these used to live in the lurker cog)
    # ------------------------------------------------------------------

    async def _migrate_yearclub(self, guild: discord.Guild) -> None:
        """Copy the year club settings out of the lurker cog's Config, once per server."""
        gconf = self.config.guild(guild)
        if await gconf.yearclub_migrated():
            return
        try:
            old = Config.get_conf(None, identifier=LURKER_CONFIG_IDENTIFIER, cog_name="Lurker", force_registration=False)
            old.register_guild(yearclub_roles={}, yearclub_enabled=False, yearclub_last={})
            old_roles = await old.guild(guild).yearclub_roles()
            if old_roles and not await gconf.yearclub_roles():
                await gconf.yearclub_roles.set(old_roles)
                await gconf.yearclub_enabled.set(bool(await old.guild(guild).yearclub_enabled()))
                await gconf.yearclub_last.set(await old.guild(guild).yearclub_last())
        except Exception:
            log.exception("celebrations: could not copy the year club settings from the lurker cog")
            return  # try again next time
        await gconf.yearclub_migrated.set(True)

    async def _lurker_report_channel(self, guild: discord.Guild):
        lurker = self.bot.get_cog("Lurker")
        if lurker is None:
            return None
        try:
            channel_id = await lurker.config.guild(guild).report_channel_id()
        except Exception:
            return None
        return guild.get_channel(channel_id) if channel_id else None

    async def _alert_mods(self, guild: discord.Guild, text: str) -> None:
        channel = await self._lurker_report_channel(guild)
        if channel is None:
            log.warning("celebrations: %s", text)
            return
        try:
            await channel.send(text)
        except _DISCORD_ERRORS:
            log.warning("celebrations: could not post an alert in %s", channel)

    async def _club_blocker(self, guild: discord.Guild) -> Optional[str]:
        """Why a year club pass must not run right now, or None. Without the lurker cog (or its role)
        we can't tell who the hidden members are, and a pass would hand club roles to thousands of them."""
        if self.bot.get_cog("Lurker") is None:
            return "The Lurker cog isn't loaded, so I can't tell who the lurkers are. Load it first."
        if not await self._lurker_role_id(guild):
            return "The Lurker role isn't set in `.lurkerset`, so I can't tell who the lurkers are."
        return None

    def _member_lock(self, guild_id: int, user_id: int) -> asyncio.Lock:
        """Share the lurker cog's per-member lock so a flag and a club swap never interleave."""
        lurker = self.bot.get_cog("Lurker")
        shared = getattr(lurker, "_lock_for", None)
        if shared is not None:
            return shared(guild_id, user_id)
        return self._member_locks.setdefault((guild_id, user_id), asyncio.Lock())

    def _yearclub_plans(self, guild: discord.Guild, mapping: Dict[int, int], lurker_role_id: Optional[int], now: float):
        """Every member who needs a change: [(member, add_role_or_None, [roles_to_remove])], plus stats."""
        club_ids = set(mapping.values())
        top = guild.me.top_role
        plans, stats = [], {"skipped_lurkers": 0, "blocked": 0}
        for member in guild.members:
            if member.bot or member.joined_at is None:
                continue
            current = {r.id for r in member.roles}
            if lurker_role_id and lurker_role_id in current:
                stats["skipped_lurkers"] += 1
                continue
            years = engine.years_completed(member.joined_at.timestamp(), now)
            add_id, remove_ids = engine.club_plan(current, engine.club_target(years, mapping), club_ids)
            if add_id is None and not remove_ids:
                continue
            add = guild.get_role(add_id) if add_id else None
            remove = [r for r in member.roles if r.id in remove_ids]
            if (add_id and add is None) or any(r >= top or r.managed for r in ([add] if add else []) + remove):
                stats["blocked"] += 1
                continue
            plans.append((member, add, remove))
        return plans, stats

    async def _apply_club_plan(self, member: discord.Member, mapping: Dict[int, int], lurker_role_id: Optional[int]) -> bool:
        """Re-check under the member lock (a flag may have landed meanwhile), then add-then-remove."""
        guild = member.guild
        async with self._member_lock(guild.id, member.id):
            current = {r.id for r in member.roles}
            if lurker_role_id and lurker_role_id in current:
                return False
            years = engine.years_completed(member.joined_at.timestamp(), datetime.now(timezone.utc).timestamp())
            add_id, remove_ids = engine.club_plan(current, engine.club_target(years, mapping), set(mapping.values()))
            add = guild.get_role(add_id) if add_id else None
            remove = [r for r in member.roles if r.id in remove_ids]
            if add is not None:
                await member.add_roles(add, reason=f"Year club: {years} year(s) in the server")
            if remove:
                await member.remove_roles(*remove, reason="Year club: replaced by current year")
            return add is not None or bool(remove)

    async def _yearclub_pass(self, guild: discord.Guild, *, auto: bool, progress=None) -> Optional[dict]:
        await self._migrate_yearclub(guild)
        gconf = self.config.guild(guild)
        mapping = engine.club_mapping(await gconf.yearclub_roles())
        if not mapping or guild.id in self._yearclub_running:
            return None
        blocked = await self._club_blocker(guild)
        if blocked:
            log.warning("celebrations: year club pass skipped in %s: %s", guild.id, blocked)
            return None
        self._yearclub_running.add(guild.id)
        try:
            lurker_role_id = await self._lurker_role_id(guild)
            now = datetime.now(timezone.utc).timestamp()
            plans, stats = self._yearclub_plans(guild, mapping, lurker_role_id, now)
            stats.update({"ts": now, "planned": len(plans), "changed": 0, "errors": 0, "aborted": False})
            if auto and len(plans) > engine.YEARCLUB_AUTO_MAX:
                stats["aborted"] = True
                await gconf.yearclub_last.set(stats)
                await self._alert_mods(
                    guild,
                    f"⚠️ **Year club upkeep paused.** {len(plans)} members need a role change, more than "
                    f"an hourly anniversary pass should ever see ({engine.YEARCLUB_AUTO_MAX}). Nothing was "
                    "changed. Check `.yearclub`, then run `.yearclub sync` to review and apply.",
                )
                return stats
            for i, (member, _add, _remove) in enumerate(plans, 1):
                try:
                    if await self._apply_club_plan(member, mapping, lurker_role_id):
                        stats["changed"] += 1
                except Exception:
                    stats["errors"] += 1
                    log.exception("celebrations: year club failed to update %s in %s", member.id, guild.id)
                await asyncio.sleep(0.5)  # gentle pacing against role-edit rate limits
                if progress is not None and i % 25 == 0:
                    await progress(i, len(plans))
            if not auto or plans:  # an hourly no-op pass must not rewrite the settings file
                await gconf.yearclub_last.set(stats)
            return stats
        finally:
            self._yearclub_running.discard(guild.id)

    async def _run_yearclub_upkeep(self) -> None:
        """Hourly: apply anniversaries for every server with the year club switched on."""
        now = time.monotonic()
        for guild in list(self.bot.guilds):
            if now - self._yearclub_checked.get(guild.id, -3600.0) < 3600:
                continue
            self._yearclub_checked[guild.id] = now
            try:
                await self._migrate_yearclub(guild)
                if await self.config.guild(guild).yearclub_enabled():
                    await self._yearclub_pass(guild, auto=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("celebrations: year club upkeep failed for %s", guild.id)

    @commands.group(name="yearclub", invoke_without_command=True)
    @commands.guild_only()
    @commands.admin_or_permissions(manage_roles=True)
    async def yearclub(self, ctx: commands.Context):
        """Year club roles: one "N year club!" role per member, swapped on each join anniversary."""
        await self._migrate_yearclub(ctx.guild)
        gconf = self.config.guild(ctx.guild)
        mapping = engine.club_mapping(await gconf.yearclub_roles())
        lines = [f"Automatic anniversary upkeep: **{'ON' if await gconf.yearclub_enabled() else 'off'}** (checks hourly)"]
        if not mapping:
            lines.append("No club roles mapped yet. Open `.celebrations` → Year club and press Find club roles (finds roles named like `5 year club!`).")
        for years in sorted(mapping):
            role = ctx.guild.get_role(mapping[years])
            lines.append(f"`{years:>2}` year → {role.mention + f' ({len(role.members)} members)' if role else '⚠️ role deleted'}")
        last = await gconf.yearclub_last()
        if last:
            note = " — PAUSED by safety limit" if last.get("aborted") else ""
            lines.append(
                f"Last pass: <t:{int(last['ts'])}:R>: {last.get('changed', 0)} updated, "
                f"{last.get('skipped_lurkers', 0)} lurkers skipped, {last.get('blocked', 0)} blocked, "
                f"{last.get('errors', 0)} errors{note}"
            )
        lines.append("Commands: `check @member`, `sync`. Roles and the on/off switch live in `.celebrations` → Year club.")
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())

    @yearclub.command(name="check")
    async def yearclub_check(self, ctx: commands.Context, member: discord.Member):
        """Show a member's years in the server and what club role they should hold."""
        gconf = self.config.guild(ctx.guild)
        mapping = engine.club_mapping(await gconf.yearclub_roles())
        years = engine.years_completed(member.joined_at.timestamp(), datetime.now(timezone.utc).timestamp()) if member.joined_at else 0
        target = engine.club_target(years, mapping)
        holds = [r.mention for r in member.roles if r.id in set(mapping.values())]
        lurker_role_id = await self._lurker_role_id(ctx.guild)
        note = " (a lurker: skipped until they're back)" if lurker_role_id and any(r.id == lurker_role_id for r in member.roles) else ""
        await ctx.send(
            f"{member.mention}: **{years}** year(s) in the server.\n"
            f"Should hold: {f'<@&{target}>' if target else 'no club role'}{note}\n"
            f"Holds now: {', '.join(holds) if holds else 'no club role'}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @yearclub.command(name="sync")
    async def yearclub_sync(self, ctx: commands.Context, confirm: Optional[str] = None):
        """Preview the one-time fix for every member; `.yearclub sync confirm` applies it.

        Each active member ends with exactly one club role (their current year).
        Lurkers are skipped: they get the right one back when they reactivate.
        Safe to re-run any time; it only touches members who are wrong.
        """
        await self._migrate_yearclub(ctx.guild)
        gconf = self.config.guild(ctx.guild)
        mapping = engine.club_mapping(await gconf.yearclub_roles())
        if not mapping:
            await ctx.send("No club roles mapped. Open `.celebrations` → Year club first.")
            return
        if ctx.guild.id in self._yearclub_running:
            await ctx.send("A year club pass is already running.")
            return
        blocked = await self._club_blocker(ctx.guild)
        if blocked:
            await ctx.send(blocked)
            return
        plans, stats = self._yearclub_plans(
            ctx.guild, mapping, await self._lurker_role_id(ctx.guild), datetime.now(timezone.utc).timestamp())
        adds: Dict[int, int] = {}
        removes = 0
        for _m, add, remove in plans:
            if add is not None:
                adds[add.id] = adds.get(add.id, 0) + 1
            removes += len(remove)
        summary = (
            f"**{len(plans)}** members need a change: {sum(adds.values())} role adds, {removes} role removals.\n"
            + "".join(f"• +<@&{rid}> ×{n}\n" for rid, n in sorted(adds.items(), key=lambda kv: -kv[1]))
            + f"Skipped: {stats['skipped_lurkers']} lurkers (fixed on reactivation), {stats['blocked']} blocked "
            "(role above the bot / managed / deleted)."
        )
        if (confirm or "").lower() != "confirm":
            await ctx.send(summary + f"\nApply with `.yearclub sync confirm` (~{max(1, len(plans) // 120)} min).",
                           allowed_mentions=discord.AllowedMentions.none())
            return
        if not plans:
            await ctx.send("Everyone already holds the right club role.")
            return
        status = await ctx.send(f"Applying… 0/{len(plans)}")

        async def progress(done, total):
            try:
                await status.edit(content=f"Applying… {done}/{total}")
            except discord.HTTPException:
                pass

        result = await self._yearclub_pass(ctx.guild, auto=False, progress=progress)
        if result is None:
            await ctx.send("Could not start (another pass is running, or no roles mapped).")
            return
        await status.edit(content=(
            f"✅ Year club sync done: {result['changed']} members updated, {result['errors']} errors, "
            f"{result['skipped_lurkers']} lurkers skipped, {result['blocked']} blocked."
        ))

    async def _apply_yearclub_enabled(self, guild, member, state: bool) -> str:
        gconf = self.config.guild(guild)
        if state and not engine.club_mapping(await gconf.yearclub_roles()):
            raise PanelError("Map the club roles first (Find club roles, or add them one by one).")
        await gconf.yearclub_enabled.set(bool(state))
        if state:
            return "Year club upkeep on. Anniversaries are applied within the hour (Pacific dates). Run `.yearclub sync` once to fix everyone now."
        return "Year club upkeep off. Roles are left as they are."

    async def _apply_yearclub_autodetect(self, guild, member, _value=None) -> str:
        found = {}
        for role in guild.roles:
            n = engine.parse_club_role_name(role.name)
            if n is not None and n not in found:
                found[n] = role.id
        if not found:
            raise PanelError("No roles named like `5 year club!` found. Add them one by one instead.")
        await self.config.guild(guild).yearclub_roles.set({str(k): v for k, v in found.items()})
        listed = ", ".join(f"{n}→<@&{found[n]}>" for n in sorted(found))
        return f"Mapped {len(found)} club roles: {listed}. Next: `.yearclub sync` to preview the one-time fix."

    async def _apply_yearclub_save(self, guild, member, item_id, values, picked) -> str:
        if item_id is None:
            try:
                years = int(str((values or {}).get("years", "")).strip())
            except ValueError:
                raise PanelError("Years must be a whole number.")
        else:
            years = int(item_id)
        if not 1 <= years <= 50:
            raise PanelError("Years must be between 1 and 50.")
        role = (picked or [None])[0]
        if role is None:
            raise PanelError("Pick the role for that year.")
        async with self.config.guild(guild).yearclub_roles() as roles:
            roles[str(years)] = role.id
        return f"{years} year → {role.mention}."

    async def _apply_yearclub_remove(self, guild, member, item_id) -> str:
        async with self.config.guild(guild).yearclub_roles() as roles:
            if roles.pop(str(item_id), None) is None:
                raise PanelError("That year isn't mapped.")
        return f"Removed the {item_id}-year mapping (the role itself is not deleted)."

    # ---------- settings (the panel calls these) ----------

    async def _apply_channel(self, guild, member, channel) -> str:
        if channel is None:
            raise PanelError("The birthday channel is required.")
        await self.config.guild(guild).channel_id.set(channel.id)
        return f"Birthday and anniversary posts go to {channel.mention}."

    async def _apply_announce_channel(self, guild, member, channel) -> str:
        await self.config.guild(guild).announce_channel_id.set(channel.id if channel else None)
        return f"Temporary birthday posts go to {channel.mention}." if channel else "Announcement posts off."

    async def _apply_role(self, guild, member, role) -> str:
        if role is None:
            raise PanelError("The birthday role is required (or use Create role).")
        await self.config.guild(guild).role_id.set(role.id)
        note = ""
        if not role.hoist:
            try:
                await role.edit(hoist=True, reason="Birthday role must display separately")
            except _DISCORD_ERRORS:
                note = " ⚠️ I couldn't make it hoisted; tick *Display role members separately* on it."
        return f"Birthday role: {role.name}.{note}" + self._position_note(guild, role)

    async def _apply_makerole(self, guild, member, _value=None) -> str:
        try:
            role = await guild.create_role(
                name="\N{BIRTHDAY CAKE} Birthday", colour=discord.Colour(COLOR_BIRTHDAY), hoist=True,
                mentionable=False, reason="Celebrations birthday role",
            )
        except _DISCORD_ERRORS:
            raise PanelError("I couldn't create the role (I need Manage Roles).")
        try:  # as high as the bot can put it, so birthday members are listed in their own group
            await role.edit(position=max(1, guild.me.top_role.position - 1))
        except _DISCORD_ERRORS:
            pass
        await self.config.guild(guild).role_id.set(role.id)
        return f"Created {role.name} and set it as the birthday role." + self._position_note(guild, role)

    @staticmethod
    def _position_note(guild, role) -> str:
        higher = [r for r in guild.roles if r.hoist and r > role and r != guild.me.top_role and not r.managed]
        if not higher:
            return ""
        names = ", ".join(r.name for r in sorted(higher, reverse=True)[:5])
        return (f"\nNote: members with a higher hoisted role ({names}) will still be listed under that role. "
                "Drag the birthday role above them in Server Settings → Roles if you want everyone shown separately.")

    async def _apply_gift(self, guild, member, values) -> str:
        try:
            minimum = int(float(values["gift_min"]))
            raw_max = str(values.get("gift_max") or "").strip()
            maximum = int(float(raw_max)) if raw_max else minimum
            days = int(float(values["min_days"]))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Every box needs a plain number (the maximum can be blank).")
        if minimum < 0 or maximum < minimum:
            raise PanelError("The minimum can't be negative and can't be above the maximum.")
        gconf = self.config.guild(guild)
        await gconf.gift_min.set(minimum)
        await gconf.gift_max.set(maximum)
        await gconf.gift_min_member_days.set(max(0, days))
        gift = "off" if maximum == 0 else f"{minimum:,}–{maximum:,}" if maximum != minimum else f"{minimum:,}"
        return f"Birthday gift: {gift}. Members need {max(0, days)} days in the server."

    async def _apply_hour(self, guild, member, values) -> str:
        try:
            hour = int(float(values["hour"]))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Enter an hour from 0 to 23.")
        if not 0 <= hour <= 23:
            raise PanelError("Pick an hour from 0 to 23.")
        await self.config.guild(guild).announce_hour.set(hour)
        return f"Posts go out at {hour}:00 Pacific."

    async def _apply_star(self, guild, member, values) -> str:
        raw = str((values or {}).get("emoji") or "").strip()
        value = "" if raw.lower() in ("", "off") else raw
        if " " in value or len(value) > 64:
            raise PanelError("Enter one emoji, or leave it blank for no star reaction.")
        await self.config.guild(guild).star_emoji.set(value)
        return "Star reaction off." if not value else f"Posts get a {value} reaction."

    async def _apply_anniversaries(self, guild, member, on) -> str:
        await self.config.guild(guild).anniversaries.set(bool(on))
        return f"Anniversary posts {'on' if on else 'off'}."

    async def _apply_anniversary_gift(self, guild, member, values) -> str:
        try:
            amount = int(float(values["amount"]))
        except (KeyError, TypeError, ValueError):
            raise PanelError("Enter a whole number (0 = off).")
        if amount < 0:
            raise PanelError("Must be 0 or more.")
        await self.config.guild(guild).anniversary_gift.set(amount)
        return "Anniversary gift off." if amount == 0 else f"Anniversary gift: {amount:,}."

    @celebrations.command(name="setfor")
    async def celebrations_setfor(self, ctx: commands.Context, member: discord.Member, *, date: str):
        """Set or fix a member's birthday."""
        await self._save_birthday(ctx, member, date)

    @celebrations.command(name="clearfor")
    async def celebrations_clearfor(self, ctx: commands.Context, member: discord.Member):
        """Remove a member's birthday."""
        mconf = self.config.member(member)
        await mconf.month.clear()
        await mconf.day.clear()
        await mconf.year.clear()
        await ctx.send(f"Removed {member.display_name}'s birthday.")

    @celebrations.command(name="preview")
    async def celebrations_preview(self, ctx: commands.Context, member: discord.Member = None):
        """Show what a birthday post looks like, here (no role, no gift)."""
        member = member or ctx.author
        s = await self.config.guild(ctx.guild).all()
        mc = await self.config.member(member).all()
        today = engine.local_today(time.time())
        age = engine.turning_age(mc["year"], mc["month"] or 1, mc["day"] or 1, today) if mc["year"] else None
        await ctx.send(
            content="*(preview)*",
            embed=embeds.birthday_embed(member, age=age, gift=s["gift_max"], currency=await self._currency(ctx.guild),
                                        star=s["star_emoji"]),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @celebrations.command(name="run")
    async def celebrations_run(self, ctx: commands.Context):
        """Run the birthday/anniversary check right now instead of waiting up to 10 minutes."""
        await self._tick(ctx.guild)
        await ctx.send("Checked. \N{WHITE HEAVY CHECK MARK}")
