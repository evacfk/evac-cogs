import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from . import setup
from .characterbuild import Config
from .test_engine import card


class FakeDiscoveries:
    def __init__(self, store):
        self.store = store

    async def read(self):
        return self.store.copy()

    def __call__(self):
        return self

    def __await__(self):
        return self.read().__await__()

    async def __aenter__(self):
        return self.store

    async def __aexit__(self, *_):
        pass


@pytest.fixture
async def game(monkeypatch):
    known = {}
    config = SimpleNamespace(register_member=Mock(),
                             member=Mock(return_value=SimpleNamespace(discoveries=FakeDiscoveries(known))))
    monkeypatch.setattr(Config, "get_conf", lambda *_, **__: config)
    cards = SimpleNamespace(character_build_cards=AsyncMock(return_value=[card(i) for i in range(12)]),
                            character_build_art=Mock(return_value=b"test image"))
    bot = SimpleNamespace(add_cog=AsyncMock(), get_cog=Mock(return_value=cards))
    await setup(bot)
    cog = bot.add_cog.await_args.args[0]
    channel = SimpleNamespace(
        get_partial_message=Mock(return_value=SimpleNamespace(edit=AsyncMock())),
        permissions_for=Mock(return_value=SimpleNamespace(attach_files=True)),
    )
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=10), author=SimpleNamespace(id=20, display_name="Player"),
        channel=channel, clean_prefix=".", send=AsyncMock(return_value=SimpleNamespace(id=30)),
        me=object(), defer=AsyncMock(),
    )
    command = cog.characterbuild
    assert command.app_command.name == "characterbuild"
    await command.callback(cog, ctx)
    view = ctx.send.await_args.kwargs["view"]
    yield cog, ctx, view, known
    cog.cog_unload()


def interaction(player=20):
    return SimpleNamespace(
        user=SimpleNamespace(id=player),
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock(), defer=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


async def test_completed_draft_saves_only_assigned_stats_and_can_look_them_up(game):
    cog, ctx, view, known = game
    first = view.draft.current
    assert ctx.send.await_args.kwargs["embed"].title == first.name
    assert ctx.send.await_args.kwargs["file"].filename == "card.png"
    assert not await view.interaction_check(interaction(player=99))
    for button_index in range(10):
        click = interaction()
        await view.children[button_index].callback(click)
        if button_index < 9:
            update = click.response.edit_message.await_args.kwargs
            assert update["view"] is view
            assert view.children[button_index].disabled
            assert not known

    update = click.edit_original_response.await_args.kwargs
    assert update["view"] is None
    assert update["attachments"] == []
    assert update["embed"].title.endswith(f"{view.draft.score:.1f}/100")
    assert "New traits discovered: **10**" in update["embed"].description
    assert known[first.key] == ["Strength"]
    assert not cog.active

    await cog.characterbuild.callback(cog, ctx, character=first.name)
    profile = ctx.send.await_args.kwargs["embed"]
    assert f"**Strength**  {first.scores['Strength']}" in profile.fields[0].value
    assert "**Speed**  ???" in profile.fields[0].value


async def test_stale_click_does_not_lock_the_next_hero(game):
    _, _, view, _ = game
    first, stale = interaction(), interaction()
    strength, speed = view.children[:2]
    await asyncio.gather(strength.callback(first), speed.callback(stale))
    assert list(view.draft.picks) == ["Strength"]
    stale.response.send_message.assert_awaited_once()


async def test_expired_draft_can_be_restarted_without_saving(game):
    cog, ctx, view, known = game
    await cog.characterbuild.callback(cog, ctx)
    assert ctx.send.await_args.args == ("You already have an open draft in this server.",)
    await view.children[0].callback(interaction())
    await view.on_timeout()
    assert view.message.edit.await_args.kwargs["view"] is None
    assert not known
    assert not cog.active
    await cog.characterbuild.callback(cog, ctx)
    assert ctx.send.await_args.kwargs["view"] is not view


async def test_unavailable_or_small_collection_gets_an_explanation(game):
    cog, ctx, view, _ = game
    view.close()
    cards = cog.bot.get_cog.return_value
    cog.bot.get_cog.return_value = None
    await cog.characterbuild.callback(cog, ctx)
    assert "CardCollect loaded" in ctx.send.await_args.args[0]
    cog.bot.get_cog.return_value = cards
    cards.character_build_cards.return_value = [card(1)]
    await cog.characterbuild.callback(cog, ctx)
    assert ctx.send.await_args.args[0].endswith("You have 1.")


async def test_roll_explains_lore_and_suggests_only_open_traits(game):
    from .engine import Draft, make_roster
    from .test_engine import card

    _, _, view, _ = game
    roster = make_roster([card(50, "Nami", "One Piece", anilist_id=723)] + [card(i) for i in range(10)])
    view.draft = Draft(roster)
    nami = next(hero for hero in roster if hero.name == "Nami")
    view.draft.current = nami
    embed = view.embed()
    assert "navigator" in embed.description
    assert "weather" in embed.description
    assert "Good picks: Intelligence" in embed.description
    assert "98" not in embed.description
    assert embed.url == "https://anilist.co/character/723"
    view.draft.picks["Intelligence"] = roster[-1]
    tips = next(line for line in view.embed().description.splitlines() if "Good picks" in line)
    assert "Intelligence" not in tips


async def test_roll_gives_gameplay_hints_without_inventing_a_bio(game):
    _, _, view, _ = game
    description = view.embed().description
    assert "Good picks" in description
    assert "based on this card’s game ratings" in description
