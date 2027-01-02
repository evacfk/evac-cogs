"""Environment C (real Red). Only Discord's network side is faked."""
import asyncio
import uuid
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("redbot.core.bot")
from redbot.core import Config  # noqa: E402

from evaccounter import evaccounter as mod  # noqa: E402


@pytest.fixture
def cog(monkeypatch, tmp_path):
    from redbot.core._drivers import JsonDriver
    uid = str(uuid.uuid4().int)  # JsonDriver caches by id, so each test needs its own
    monkeypatch.setattr(mod.Config, "get_conf", classmethod(
        lambda cls, c, identifier, force_registration: Config(
            "EvacCounter", uid, JsonDriver("EvacCounter", uid, data_path_override=tmp_path),
            force_registration=force_registration)))
    clock = NS(now=1798857600)
    monkeypatch.setattr(mod.time, "time", lambda: clock.now)

    def make():
        bot = MagicMock()
        bot.get_guild = lambda i: NS(id=i)
        bot.old = MagicMock(delete=AsyncMock())
        bot.get_channel = lambda i: NS(get_partial_message=lambda m: bot.old)
        c = mod.EvacCounter(bot)
        c.clock = clock
        return c
    make.clock = clock
    return make


def ctx(guild=1, members=3, message=10, user=7):
    sent = NS(id=message, pin=AsyncMock())
    return NS(guild=NS(id=guild, member_count=members), channel=NS(id=5), author=NS(id=user),
              send=AsyncMock(return_value=sent))


def tap(user=7, message=10):
    return NS(user=NS(id=user), message=NS(id=message),
              response=NS(send_message=AsyncMock(), edit_message=AsyncMock()))


def shown(interaction):
    return interaction.response.edit_message.call_args.kwargs["embed"]


def test_setup_press_undo_and_restart(cog):
    async def run():
        c = cog()
        x = ctx()
        await c.evaccounter.callback(c, x, title="My Title")
        embed = x.send.call_args.kwargs["embed"]
        assert embed.title == "My Title 2027" and embed.description.startswith("# 0\n")
        for n in (1, 2):
            cog.clock.now += 60
            t = tap()
            await c.view.add.callback(t)
            assert shown(t).description.startswith(f"# {n}\n")
        t = tap()
        await c.view.undo.callback(t)
        assert shown(t).description.startswith("# 1\n")
        # A fresh cog instance reads the same total; reposting keeps it and removes the old panel.
        c2 = cog()
        c2.config = c.config
        x2 = ctx(message=11)
        await c2.evaccounter.callback(c2, x2, title=None)
        embed = x2.send.call_args.kwargs["embed"]
        assert embed.title == "My Title 2027" and embed.description.startswith("# 1\n")
        c2.bot.old.delete.assert_awaited_once()
        old = tap(message=10)
        await c2.view.add.callback(old)
        old.response.edit_message.assert_not_called()
        assert len(await c2.config.presses()) == 1
    asyncio.run(run())


def test_other_people_cannot_press(cog):
    async def run():
        c = cog()
        await c.evaccounter.callback(c, ctx(), title=None)
        t = tap(user=8)
        await c.view.add.callback(t)
        assert t.response.send_message.call_args.kwargs["ephemeral"] is True
        assert await c.config.presses() == []
    asyncio.run(run())


def test_refuses_big_server_and_second_server(cog):
    async def run():
        c = cog()
        big = ctx(members=7700)
        await c.evaccounter.callback(c, big, title="secret")
        assert big.send.call_args.args == ("Not available in this server.",)
        assert await c.config.guild_id() is None
        await c.evaccounter.callback(c, ctx(guild=1), title="secret")
        other = ctx(guild=2)
        await c.evaccounter.callback(c, other, title=None)
        assert other.send.call_args.args == ("Not available in this server.",)
    asyncio.run(run())


def test_command_is_hidden_owner_only_and_view_is_persistent(cog):
    async def run():
        c = cog()
        assert c.evaccounter.hidden
        assert c.evaccounter.requires.privilege_level.name == "BOT_OWNER"
        assert c.view.is_persistent()
    asyncio.run(run())


def test_data_deletion_clears_everything(cog):
    async def run():
        c = cog()
        await c.evaccounter.callback(c, ctx(), title=None)
        await c.view.add.callback(tap())
        await c.red_delete_data_for_user(requester="user", user_id=7)
        assert await c.config.presses() == [] and await c.config.owner_id() is None
    asyncio.run(run())


@pytest.mark.parametrize("given,shown_title", [("2027", "2027"), ("My Title 2027", "My Title 2027"), ("My Title", "My Title 2027")])
def test_mid_size_server_works_and_year_is_not_doubled(cog, given, shown_title):
    async def run():
        c = cog()
        x = ctx(members=300)
        await c.evaccounter.callback(c, x, title=given)
        assert x.send.call_args.kwargs["embed"].title == shown_title
        again = ctx(members=300, message=11)
        await c.evaccounter.callback(c, again, title=None)
        assert again.send.call_args.kwargs["embed"].title == shown_title
    asyncio.run(run())
