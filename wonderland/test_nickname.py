from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from wonderland.guide import Wonderland


@pytest.fixture
def nickname_lock(config_fr):
    config_fr.register_guild(nickname_locks={})
    guild = SimpleNamespace(id=1, owner_id=99)
    guild.me = SimpleNamespace(
        id=2, top_role=10, guild_permissions=SimpleNamespace(manage_nicknames=True)
    )
    staff = SimpleNamespace(id=3, top_role=5)
    target = SimpleNamespace(id=5, guild=guild, bot=False, top_role=1, nick="Before")

    async def edit(*, nick, reason):
        target.nick = nick

    target.edit = AsyncMock(side_effect=edit)
    guild.fetch_member = AsyncMock(return_value=target)
    cog = Wonderland.__new__(Wonderland)
    cog.config = config_fr
    cog._nickname_setup()
    return cog, guild, staff, target


def test_nickname_commands_registered():
    group = Wonderland.wonderland.get_command("nickname")
    assert group is not None
    assert group.get_command("lock") and group.get_command("unlock")


async def test_lock_survives_restart_and_expires(nickname_lock, monkeypatch):
    cog, guild, staff, target = nickname_lock
    assert "Nickname locked" in await cog._nickname_lock(staff, target, "After")
    assert target.nick == "After"
    assert "already has a nickname lock" in await cog._nickname_lock(staff, target, "Second")

    restarted = Wonderland.__new__(Wonderland)
    restarted.config = cog.config
    restarted._nickname_setup()
    target.nick = None
    await restarted._nickname_on_member_change(target)
    assert target.nick == "After"

    lock_config = cog.config.guild_from_id(guild.id).nickname_locks
    expires_at = (await lock_config())["5"]["expires_at"]
    monkeypatch.setattr("wonderland.nickname_cog.time", SimpleNamespace(time=lambda: expires_at))
    await restarted._nickname_sync(guild, target.id)
    assert target.nick == "Before"
    assert await lock_config() == {}


async def test_failed_edit_leaves_no_lock(nickname_lock):
    cog, guild, staff, target = nickname_lock
    target.edit.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Denied")
    assert "couldn't complete" in await cog._nickname_lock(staff, target, "After")
    assert not await cog.config.guild_from_id(guild.id).nickname_locks()
