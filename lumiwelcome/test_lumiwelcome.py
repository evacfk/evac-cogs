from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from .lumiwelcome import LumiWelcome


@pytest.mark.asyncio
async def test_deleted_welcome_channel_reports_how_to_fix_it():
    cog = object.__new__(LumiWelcome)
    cog.config = Mock()
    cog.config.guild.return_value.channel_id = AsyncMock(return_value=42)
    cog._welcome = AsyncMock()
    ctx = SimpleNamespace(
        guild=SimpleNamespace(get_channel=Mock(return_value=None)),
        channel=object(),
        author=object(),
        clean_prefix=".",
        send=AsyncMock(),
    )

    await LumiWelcome.lumiwelcome_test.callback(cog, ctx)

    cog._welcome.assert_not_awaited()
    ctx.send.assert_awaited_once()
    assert ".lumiwelcome channel" in ctx.send.await_args.args[0]


@pytest.mark.parametrize(
    ("username", "display_name", "expected"),
    [
        ("moonlit_maya", "Maya 🌙", "moonlit maya"),
        ("moonlit.maya99", "Maya 🌙", "moonlit maya"),
        ("", "Maya 🌙", "Maya"),
        ("", "🌙", "friend"),
        ("", "", "friend"),
        ("m", "Maya", "friend"),
        ("a" * 41, "Maya", "a" * 40),
    ],
)
def test_spoken_name(username, display_name, expected):
    from .engine import spoken_name

    assert spoken_name(username, display_name) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("tts_fails", [False, True])
async def test_welcome_posts_audio_or_falls_back_to_text(tts_fails):
    cog = object.__new__(LumiWelcome)
    cog._speak = AsyncMock(return_value=b"audio")
    if tts_fails:
        cog._speak.side_effect = RuntimeError("Fish Audio unavailable")
    member = SimpleNamespace(id=42, name="moonlit_maya", display_name="Maya", mention="<@42>")
    channel = SimpleNamespace(send=AsyncMock())

    await cog._welcome(member, channel)

    assert "moonlit maya" in cog._speak.await_args.args[0]
    channel.send.assert_awaited_once()
    assert "<@42>" in channel.send.await_args.args[0]
    attachment = channel.send.await_args.kwargs.get("file")
    if tts_fails:
        assert attachment is None
        assert "make yourself at home" in channel.send.await_args.args[0]
    else:
        assert attachment.filename == "lumi-welcome.mp3"
        assert attachment.fp.read() == b"audio"
        attachment.close()
