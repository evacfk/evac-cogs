import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from redbot.core import commands
from redbot.pytest.core import override_data_path

from . import Lumi
from . import lumi as lumi_module


CHANNEL_ID = 1543458107642880080


def request(text, *, channel_id=CHANNEL_ID, bot=False, guild=True, guild_id=23):
    server = SimpleNamespace(id=guild_id)
    author = SimpleNamespace(
        id=42, guild=server, name="moonlit_maya", display_name="Maya",
        mention="<@42>", bot=bot, send=AsyncMock(),
    )
    return SimpleNamespace(
        author=author, channel=SimpleNamespace(id=channel_id, send=AsyncMock()),
        content=text, guild=server if guild else None, webhook_id=None,
    )


@pytest.mark.asyncio
async def test_greet_privately_with_separate_persistent_cooldowns(override_data_path, monkeypatch):
    now = 1_000_000
    monkeypatch.setattr(lumi_module, "time", lambda: now, raising=False)
    bot = SimpleNamespace(cog_disabled_in_guild=AsyncMock(return_value=False))
    morning = request(" gm ")
    night = request("Gn")

    first = Lumi(bot)
    first._speak = AsyncMock(return_value=b"audio")
    try:
        await asyncio.gather(first.on_message(morning), first.on_message(morning))
        await first.on_message(night)
        morning.author.send.assert_awaited_once()
        night.author.send.assert_awaited_once()
        morning.channel.send.assert_not_awaited()
        night.channel.send.assert_not_awaited()
        assert "good morning" in first._speak.await_args_list[0].args[0].lower()
        assert "good night" in first._speak.await_args_list[1].args[0].lower()
        for recipient in (morning.author, night.author):
            attachment = recipient.send.await_args.kwargs["file"]
            assert attachment.fp.read() == b"audio"
            attachment.close()
        assert all("moonlit maya" in call.args[0] for call in first._speak.await_args_list)
    finally:
        await first.cog_unload()

    second = Lumi(bot)
    second._post_voice = AsyncMock()
    try:
        now += 12 * 60 * 60 - 1
        await second.on_message(morning)
        await second.on_message(night)
        second._post_voice.assert_not_awaited()

        now += 1
        await second.on_message(night)
        second._post_voice.assert_awaited_once()
        stats = await second.config.member(night.author).greetings()
        assert stats["gm"]["count"] == 1
        assert stats["gn"]["count"] == 2
    finally:
        await second.cog_unload()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        {"text": "gn everyone"},
        {"text": "GM", "channel_id": 99},
        {"text": "GM", "bot": True},
        {"text": "GN", "guild": False},
    ],
)
async def test_ignores_non_requests(options):
    cog = object.__new__(Lumi)
    cog.config = Mock()
    cog._post_voice = AsyncMock()
    message = request(**options)

    await cog.on_message(message)

    cog.config.member.assert_not_called()
    cog._post_voice.assert_not_awaited()


@pytest.mark.asyncio
async def test_closed_dms_do_not_expose_greeting_or_stats(override_data_path):
    cog = Lumi(SimpleNamespace(cog_disabled_in_guild=AsyncMock(return_value=False)))
    message = request("GM", guild_id=24)
    response = SimpleNamespace(status=403, reason="Forbidden")
    message.author.send.side_effect = discord.Forbidden(response, "")
    cog._speak = AsyncMock(return_value=b"audio")
    try:
        await cog.on_message(message)
        await cog.on_message(message)
        cog._speak.assert_awaited_once()
        message.channel.send.assert_not_awaited()
        stats = await cog.config.member(message.author).greetings()
        assert stats["gm"]["count"] == 1
        assert stats["gn"]["count"] == 0
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_staff_lookup_dms_counts_and_keeps_closed_dm_result_private(override_data_path):
    cog = Lumi(SimpleNamespace())
    member = request("GM", guild_id=25).author
    author = SimpleNamespace(send=AsyncMock())
    ctx = SimpleNamespace(author=author, guild=member.guild, send=AsyncMock())
    try:
        async with cog.config.member(member).greetings() as stats:
            stats["gm"]["count"] = 3
            stats["gn"]["count"] = 8

        command = Lumi.lumi.get_command("greetingstats")
        assert command is not None
        assert command.requires.privilege_level is commands.PrivilegeLevel.MOD
        await command.callback(cog, ctx, member=member)
        author.send.assert_awaited_once()
        assert "<@42>" in author.send.await_args.args[0]
        assert "GM **3**" in author.send.await_args.args[0]
        assert "GN **8**" in author.send.await_args.args[0]
        assert not author.send.await_args.kwargs["allowed_mentions"].users
        ctx.send.assert_not_awaited()

        await command.callback(cog, ctx)
        assert "GM **3** · GN **8**" in author.send.await_args.args[0]
        ctx.send.assert_not_awaited()

        author.send.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), ""
        )
        await command.callback(cog, ctx)
        ctx.send.assert_awaited_once_with("I couldn't DM the greeting stats. Check your DM settings.")
    finally:
        await cog.cog_unload()
