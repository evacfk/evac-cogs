"""Staff-managed nickname locks for approved Shop requests."""
from __future__ import annotations

import asyncio
import logging
import time

import discord

log = logging.getLogger("red.evac-cogs.wonderland.nickname")

LOCK_SECONDS = 24 * 60 * 60


class NicknameMixin:
    def _nickname_setup(self):
        self._nickname_mutex = asyncio.Lock()
        self._nickname_task = None

    def _nickname_can_edit(self, actor, target):
        guild = target.guild
        return target.id != guild.owner_id and (
            actor.id == guild.owner_id or actor.top_role > target.top_role
        )

    async def _nickname_lock(self, staff, target, nickname):
        nickname = nickname.strip()
        if not 1 <= len(nickname) <= 32:
            return "Enter a nickname between 1 and 32 characters."
        if target.bot or (staff.id != target.id and not self._nickname_can_edit(staff, target)):
            return "You can't lock that member's nickname."
        bot_member = target.guild.me
        if not (bot_member.guild_permissions.manage_nicknames and self._nickname_can_edit(bot_member, target)):
            return "Hana needs Manage Nicknames and a higher role than the target."

        try:
            async with self._nickname_mutex:
                return await self._nickname_apply(target, nickname)
        except discord.HTTPException:
            log.exception("Nickname lock failed for member %s in guild %s", target.id, target.guild.id)
            return "Discord couldn't complete the nickname change. Check the current nickname before retrying."

    async def _nickname_apply(self, target, nickname):
        locks = self.config.guild(target.guild).nickname_locks
        stored = await locks()
        target_id = str(target.id)
        if target_id in stored:
            return "That member already has a nickname lock."
        # A command can wait behind another staff action. Read the current server nickname.
        target = await target.guild.fetch_member(target.id)
        if target.nick == nickname:
            return "That member already has that server nickname."

        expires_at = int(time.time()) + LOCK_SECONDS
        stored[target_id] = {
            "nickname": nickname,
            "previous": target.nick,
            "expires_at": expires_at,
        }
        await locks.set(stored)
        try:
            await target.edit(nick=nickname, reason="Wonderland Shop nickname redemption")
        except discord.HTTPException:
            del stored[target_id]
            await locks.set(stored)
            raise

        return f"Nickname locked until <t:{expires_at}:F> (<t:{expires_at}:R>)."

    async def _nickname_finish(self, guild, member_id, stored):
        key = str(member_id)
        record = stored[key]
        try:
            member = await guild.fetch_member(member_id)
            if member.nick == record["nickname"]:
                await member.edit(nick=record["previous"], reason="Wonderland Shop nickname lock ended")
        except discord.NotFound:
            pass  # The member left the server.
        del stored[key]
        await self.config.guild(guild).nickname_locks.set(stored)

    async def _nickname_unlock(self, staff, target):
        if staff.id != target.id and not self._nickname_can_edit(staff, target):
            return "You can't end a nickname lock for that member."
        async with self._nickname_mutex:
            stored = await self.config.guild(target.guild).nickname_locks()
            if str(target.id) not in stored:
                return "That member doesn't have a nickname lock."
            try:
                await self._nickname_finish(target.guild, target.id, stored)
            except discord.HTTPException:
                log.exception("Could not end nickname lock for member %s", target.id)
                return "Discord couldn't restore the nickname. The lock is still recorded."
        return "Nickname lock ended."

    async def _nickname_sync(self, guild, member_id):
        async with self._nickname_mutex:
            stored = await self.config.guild(guild).nickname_locks()
            record = stored.get(str(member_id))
            if record is None:
                return
            if record["expires_at"] <= time.time():
                await self._nickname_finish(guild, member_id, stored)
            else:
                try:
                    member = await guild.fetch_member(member_id)
                    if member.nick != record["nickname"]:
                        await member.edit(nick=record["nickname"], reason="Wonderland Shop nickname lock")
                except discord.NotFound:
                    pass  # Keep the lock until expiry in case the member rejoins.

    async def _nickname_sweep(self):
        await self.bot.wait_until_red_ready()
        reconcile = True
        while True:
            for guild in self.bot.guilds:
                try:
                    records = await self.config.guild(guild).nickname_locks()
                    for member_id, record in records.items():
                        member_id = int(member_id)
                        member = guild.get_member(member_id)
                        changed = member is not None and member.nick != record["nickname"]
                        if reconcile or changed or record["expires_at"] <= time.time():
                            try:
                                await self._nickname_sync(guild, member_id)
                            except Exception:
                                log.exception("Nickname lock reconciliation failed for member %s", member_id)
                except Exception:
                    log.exception("Nickname lock sweep failed in guild %s", guild.id)
            reconcile = False
            await asyncio.sleep(30)

    async def _nickname_on_member_change(self, member):
        try:
            await self._nickname_sync(member.guild, member.id)
        except discord.HTTPException:
            log.exception("Could not enforce nickname lock for member %s", member.id)

    async def _nickname_delete_user(self, user_id):
        async with self._nickname_mutex:
            for guild_id, data in (await self.config.all_guilds()).items():
                stored = data.get("nickname_locks", {})
                if str(user_id) not in stored:
                    continue
                guild = self.bot.get_guild(guild_id)
                if guild is not None:
                    try:
                        await self._nickname_finish(guild, user_id, stored)
                        continue
                    except discord.HTTPException:
                        log.exception("Could not restore nickname during a data deletion")
                stored.pop(str(user_id))
                await self.config.guild_from_id(guild_id).nickname_locks.set(stored)
