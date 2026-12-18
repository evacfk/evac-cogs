from types import SimpleNamespace
from unittest.mock import AsyncMock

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
    ("command", "kwargs", "speech", "caption"),
    [
        ("say", {"text": "Hello"}, "[warm] Hello", "🌙 Lumi"),
        ("say", {"text": "[gentle] " + "x" * 610}, "[gentle] " + "x" * 591, "🌙 Lumi"),
        ("question", {}, "Daily question from Lumi", "🌙 Daily question from Lumi"),
        ("story", {}, "Wonderland", "🌙 A little story from Lumi"),
        ("compliment", {}, "moonlit maya", "🌙 For <@42>"),
        (
            "roast",
            {"member": SimpleNamespace(name="tea.cup", display_name="Tea", mention="<@12>")},
            "tea cup",
            "🎭 Lumi has words for <@12>",
        ),
    ],
)
async def test_voice_commands(command, kwargs, speech, caption):
    cog = object.__new__(Lumi)
    cog._speak = AsyncMock(return_value=b"audio")
    ctx = SimpleNamespace(
        channel=SimpleNamespace(send=AsyncMock()),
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
    assert ctx.channel.send.await_args.args[0].startswith(caption)
    attachment = ctx.channel.send.await_args.kwargs["file"]
    assert attachment.filename == "lumi.mp3"
    attachment.close()
