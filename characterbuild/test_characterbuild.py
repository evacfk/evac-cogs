import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from . import setup


@pytest.fixture
async def game():
    bot = SimpleNamespace(add_cog=AsyncMock())
    await setup(bot)
    cog = bot.add_cog.await_args.args[0]
    channel = SimpleNamespace(get_partial_message=Mock(return_value=SimpleNamespace(edit=AsyncMock())))
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=10), author=SimpleNamespace(id=20, display_name="Player"),
        channel=channel, clean_prefix=".", send=AsyncMock(return_value=SimpleNamespace(id=30)),
    )
    command = cog.characterbuild
    assert command.app_command.name == "characterbuild"
    await command.callback(cog, ctx)
    view = ctx.send.await_args.kwargs["view"]
    yield cog, ctx, view
    cog.cog_unload()


def interaction(player=20):
    return SimpleNamespace(
        user=SimpleNamespace(id=player),
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
    )


async def test_draft_reveals_scores_only_after_last_pick(game):
    cog, ctx, view = game
    assert view.draft.current.description in ctx.send.await_args.kwargs["embed"].description
    assert not await view.interaction_check(interaction(player=99))

    for button_index in range(10):
        click = interaction()
        await view.children[button_index].callback(click)
        update = click.response.edit_message.await_args.kwargs
        if button_index < 9:
            assert update["view"] is view
            assert view.children[button_index].disabled
            assert "· **" not in update["embed"].fields[0].value

    assert update["view"] is None
    assert update["embed"].title.endswith(f"{view.draft.score:.1f}/100")
    assert "· **" in update["embed"].fields[0].value
    assert not cog.active


async def test_stale_click_does_not_lock_the_next_hero(game):
    _, _, view = game
    first, stale = interaction(), interaction()
    strength, speed = view.children[:2]
    await asyncio.gather(strength.callback(first), speed.callback(stale))
    assert list(view.draft.picks) == ["Strength"]
    stale.response.send_message.assert_awaited_once()


async def test_expired_draft_can_be_restarted(game):
    cog, ctx, view = game
    await cog.characterbuild.callback(cog, ctx)
    assert ctx.send.await_args.args == ("You already have an open draft in this server.",)
    await view.on_timeout()
    assert view.message.edit.await_args.kwargs["view"] is None
    assert not cog.active
    await cog.characterbuild.callback(cog, ctx)
    assert ctx.send.await_args.kwargs["view"] is not view
