from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from redbot.core import Config
from redbot.pytest.core import override_data_path

from . import Lumi


@pytest.mark.asyncio
async def test_lumi_reads_existing_lumiwelcome_config(override_data_path):
    old_config = Config.get_conf(None, 2026121801, cog_name="LumiWelcome")
    old_guild = old_config.guild_from_id(42)
    await old_guild.enabled.set(True)
    await old_guild.channel_id.set(123)

    cog = Lumi(SimpleNamespace())
    try:
        assert cog.__class__.__name__ == "Lumi"
        guild_config = cog.config.guild_from_id(42)
        assert await guild_config.enabled() is True
        assert await guild_config.channel_id() == 123
        assert await cog.config.guild_from_id(43).enabled() is False
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "kwargs", "speech", "title", "mention"),
    [
        ("say", {"text": "Hello"}, "[warm] Hello", "Voice announcement", None),
        ("say", {"text": "[gentle] " + "x" * 591}, "[gentle] " + "x" * 591, "Voice announcement", None),
        ("question", {}, "Daily question from Lumi", "Daily question", None),
        ("story", {}, "Wonderland", None, None),
        ("compliment", {}, "moonlit maya", "A compliment", "<@42>"),
        (
            "roast",
            {"member": SimpleNamespace(name="tea.cup", display_name="Tea", mention="<@12>")},
            "tea cup",
            "A friendly roast",
            "<@12>",
        ),
    ],
)
async def test_voice_commands(command, kwargs, speech, title, mention):
    cog = object.__new__(Lumi)
    cog._speak = AsyncMock(return_value=b"audio")
    ctx = SimpleNamespace(
        channel=SimpleNamespace(send=AsyncMock()),
        message=SimpleNamespace(delete=AsyncMock()),
        author=SimpleNamespace(name="moonlit_maya", display_name="Maya", mention="<@42>"),
    )

    group = next(iter(cog.get_commands()))
    subcommand = group.get_command(command)
    assert subcommand is not None
    await subcommand.callback(cog, ctx, **kwargs)

    prompt = cog._speak.await_args.args[0]
    assert speech in prompt
    if command == "say":
        assert prompt == speech
    ctx.channel.send.assert_awaited_once()
    embed = ctx.channel.send.await_args.kwargs["embed"]
    assert embed.author.name == "Lumi"
    if command == "story":
        assert embed.title in {"The Lantern by the Gate", "The Teacup Library"}
    else:
        assert embed.title == title
    assert ctx.channel.send.await_args.args == (mention,)
    attachment = ctx.channel.send.await_args.kwargs["file"]
    assert attachment.filename == "lumi.mp3"
    attachment.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tts_fails", [False, True])
async def test_say_deletes_only_after_posting_audio(tts_fails):
    events = []
    cog = object.__new__(Lumi)
    cog._speak = AsyncMock(return_value=b"audio")
    if tts_fails:
        cog._speak.side_effect = RuntimeError("Fish Audio unavailable")

    async def send(*args, **kwargs):
        if "file" in kwargs:
            events.append("audio posted")
            kwargs["file"].close()

    async def delete():
        events.append("invocation deleted")

    ctx = SimpleNamespace(
        channel=SimpleNamespace(send=AsyncMock(side_effect=send)),
        message=SimpleNamespace(delete=AsyncMock(side_effect=delete)),
        send=AsyncMock(),
    )

    await Lumi.lumi_say.callback(cog, ctx, text="An announcement")

    if tts_fails:
        ctx.message.delete.assert_not_awaited()
        assert not events
    else:
        ctx.message.delete.assert_awaited_once()
        assert events == ["audio posted", "invocation deleted"]


@pytest.mark.asyncio
async def test_say_keeps_overlength_announcement_intact():
    cog = object.__new__(Lumi)
    cog._post_voice = AsyncMock()
    ctx = SimpleNamespace(
        channel=object(),
        message=SimpleNamespace(delete=AsyncMock()),
        send=AsyncMock(),
    )

    await Lumi.lumi_say.callback(cog, ctx, text="x" * 601)

    cog._post_voice.assert_not_awaited()
    ctx.message.delete.assert_not_awaited()
    assert "600 characters" in ctx.send.await_args.args[0]


@pytest.mark.asyncio
async def test_say_reports_when_message_deletion_is_forbidden():
    cog = object.__new__(Lumi)
    cog._post_voice = AsyncMock(return_value=True)
    response = SimpleNamespace(status=403, reason="Forbidden")
    ctx = SimpleNamespace(
        channel=object(),
        message=SimpleNamespace(delete=AsyncMock(side_effect=discord.Forbidden(response, ""))),
        send=AsyncMock(),
    )

    await Lumi.lumi_say.callback(cog, ctx, text="An announcement")

    cog._post_voice.assert_awaited_once()
    ctx.message.delete.assert_awaited_once()
    assert "couldn't delete" in ctx.send.await_args.args[0]


@pytest.mark.asyncio
async def test_say_posts_plain_audio_when_embeds_are_forbidden():
    cog = object.__new__(Lumi)
    cog._speak = AsyncMock(return_value=b"audio")
    response = SimpleNamespace(status=403, reason="Forbidden")
    missing_permissions = discord.Forbidden(
        response, {"code": 50013, "message": "Missing Permissions"}
    )

    async def send(*args, **kwargs):
        kwargs["file"].close()
        if "embed" in kwargs:
            raise missing_permissions

    ctx = SimpleNamespace(
        channel=SimpleNamespace(send=AsyncMock(side_effect=send)),
        message=SimpleNamespace(delete=AsyncMock()),
    )

    await Lumi.lumi_say.callback(cog, ctx, text="An announcement")

    assert ctx.channel.send.await_count == 2
    first_send, second_send = ctx.channel.send.await_args_list
    assert first_send.kwargs["embed"].title == "Voice announcement"
    assert second_send.args == ("Lumi · Voice announcement",)
    assert "embed" not in second_send.kwargs
    assert second_send.kwargs["file"] is not first_send.kwargs["file"]
    ctx.message.delete.assert_awaited_once()
