from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from .lumi import Lumi


@pytest.mark.asyncio
@pytest.mark.parametrize(("command_name", "args"), [("test", {}), ("testname", {"name": "Maya"})])
async def test_deleted_welcome_channel_reports_how_to_fix_it(command_name, args):
    cog = object.__new__(Lumi)
    cog.config = Mock()
    cog.config.guild.return_value.channel_id = AsyncMock(return_value=42)
    cog._speak = AsyncMock()
    ctx = SimpleNamespace(
        guild=SimpleNamespace(get_channel=Mock(return_value=None)),
        channel=object(),
        author=SimpleNamespace(name="maya", display_name="Maya", mention="<@1>"),
        clean_prefix=".",
        send=AsyncMock(),
    )

    command = Lumi.lumi_welcome.get_command(command_name)
    await command.callback(cog, ctx, **args)

    cog._speak.assert_not_awaited()
    ctx.send.assert_awaited_once()
    assert ".lumi welcome channel" in ctx.send.await_args.args[0]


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
    cog = object.__new__(Lumi)
    cog._speak = AsyncMock(return_value=b"audio")
    if tts_fails:
        cog._speak.side_effect = RuntimeError("Fish Audio unavailable")
    member = SimpleNamespace(id=42, name="moonlit_maya", display_name="Maya", mention="<@42>")
    channel = SimpleNamespace(send=AsyncMock())

    await cog._welcome(member, channel)

    assert "moonlit maya" in cog._speak.await_args.args[0]
    channel.send.assert_awaited_once()
    attachment = channel.send.await_args.kwargs.get("file")
    if tts_fails:
        assert attachment is None
        assert "<@42>" in channel.send.await_args.args[0]
        assert "make yourself at home" in channel.send.await_args.args[0]
    else:
        embed = channel.send.await_args.kwargs["embed"]
        assert embed.author.name == "Lumi"
        assert embed.title == "Welcome to Wonderland"
        assert channel.send.await_args.args == ("<@42>",)
        assert attachment.filename == "lumi-welcome.mp3"
        assert attachment.fp.read() == b"audio"
        attachment.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_name", "spoken"),
    [
        ("moonlit_maya.99 🌙", "moonlit maya 99"),
        ("🌙", "friend"),
        ("fück", "friend"),
        ("f4gg0t", "friend"),
        ("grape_tea", "grape tea"),
        ("ミカ", "ミカ"),
        ("a" * 41, "a" * 40),
    ],
)
async def test_custom_name_preview_posts_to_welcome_channel(raw_name, spoken):
    cog = object.__new__(Lumi)
    cog.config = Mock()
    cog.config.guild.return_value.channel_id = AsyncMock(return_value=42)
    cog._speak = AsyncMock(return_value=b"audio")
    welcome_channel = SimpleNamespace(send=AsyncMock(), mention="<#42>")
    ctx = SimpleNamespace(
        guild=SimpleNamespace(get_channel=Mock(return_value=welcome_channel)),
        channel=object(),
        send=AsyncMock(),
    )

    command = Lumi.lumi_welcome.get_command("testname")
    assert command is not None
    await command.callback(cog, ctx, name=raw_name)

    assert spoken in cog._speak.await_args.args[0]
    assert welcome_channel.send.await_args.args == (None,)
    embed = welcome_channel.send.await_args.kwargs["embed"]
    assert embed.title == "Welcome to Wonderland"
    assert embed.description == f"For {spoken}"
    attachment = welcome_channel.send.await_args.kwargs["file"]
    assert attachment.filename == "lumi-welcome.mp3"
    attachment.close()
    ctx.send.assert_awaited_once_with("Test welcome posted in <#42>.")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("username", "display_name", "tts_fails"),
    [
        ("f.u.c.k", "Maya", False),
        ("moonlit_maya", "ＦＵＣＫ", False),
        ("fu\u200bck", "Maya", True),
    ],
)
async def test_join_uses_generic_greeting_for_blocked_names(username, display_name, tts_fails):
    cog = object.__new__(Lumi)
    cog._speak = AsyncMock(return_value=b"audio")
    if tts_fails:
        cog._speak.side_effect = RuntimeError("Fish Audio unavailable")
    cog.config = Mock()
    settings = cog.config.guild.return_value
    settings.enabled = AsyncMock(return_value=True)
    settings.channel_id = AsyncMock(return_value=42)
    channel = SimpleNamespace(send=AsyncMock())
    guild = SimpleNamespace(get_channel=Mock(return_value=channel))
    member = SimpleNamespace(
        bot=False, guild=guild, name=username, display_name=display_name, mention="<@12>"
    )

    await cog.on_member_join(member)

    assert "friend" in cog._speak.await_args.args[0]
    if tts_fails:
        caption = channel.send.await_args.args[0]
        assert "Welcome to Wonderland, friend!" in caption
        assert "<@12>" not in caption
    else:
        assert channel.send.await_args.args == (None,)
        assert channel.send.await_args.kwargs["embed"].description == "For friend"
    attachment = channel.send.await_args.kwargs.get("file")
    if attachment:
        attachment.close()
    assert bool(attachment) is not tts_fails
