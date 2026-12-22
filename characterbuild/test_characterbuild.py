import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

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
    art = io.BytesIO()
    Image.new("RGB", (128, 168), "#8f708f").save(art, format="PNG")
    cards = SimpleNamespace(character_build_cards=AsyncMock(return_value=[card(i, series="Marvel Rivals") for i in range(12)]),
                            character_build_art=Mock(return_value=art.getvalue()))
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
        message=SimpleNamespace(edit=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=31))),
    )


async def test_completed_preview_renders_a_sheet_without_saving_new_progress(game):
    cog, ctx, view, known = game
    first = view.draft.current
    assert ctx.send.await_args.kwargs["embed"].title == first.name
    assert "Test preview" in ctx.send.await_args.kwargs["embed"].description
    known[first.key] = ["Speed"]
    assert ctx.send.await_args.kwargs["file"].filename == "card.png"
    assert not await view.interaction_check(interaction(player=99))
    for button_index in range(10):
        click = interaction()
        await view.children[button_index].callback(click)
        if button_index < 9:
            update = click.response.edit_message.await_args.kwargs
            assert update["view"] is view
            assert view.children[button_index].disabled
            assert known == {first.key: ["Speed"]}

    update = click.edit_original_response.await_args.kwargs
    assert update["view"].children[0].label == "Roll Again"
    sheet, = update["attachments"]
    assert sheet.filename == "character-build.png"
    assert update["embed"].image.url == "attachment://character-build.png"
    with Image.open(sheet.fp) as preview:
        assert preview.format == "PNG"
        assert preview.width >= 1000 and preview.height >= 1000
    assert update["embed"].title.endswith(f"{view.draft.score:.1f}/100")
    assert "aren’t saved" in update["embed"].description
    assert known == {first.key: ["Speed"]}
    assert not cog.active

    await cog.characterbuild.callback(cog, ctx, character=first.name)
    profile = ctx.send.await_args.kwargs["embed"]
    assert "**Strength**  ???" in profile.fields[0].value
    assert f"**Speed**  {first.scores['Speed']}" in profile.fields[0].value


async def test_preview_without_attachments_keeps_rank_and_replay(game):
    _, _, view, known = game
    view.art = None
    for index in range(10):
        click = interaction()
        await view.children[index].callback(click)
    result = click.edit_original_response.await_args.kwargs
    assert result["attachments"] == []
    assert result["embed"].title.endswith(f"{view.draft.score:.1f}/100")
    assert "Test preview" in result["embed"].description
    assert result["view"].children[0].label == "Roll Again"
    assert not known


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
    cards.character_build_cards.return_value = [card(1, series="Marvel Rivals")]
    await cog.characterbuild.callback(cog, ctx)
    assert ctx.send.await_args.args[0].endswith("You have 1.")


async def test_roll_hints_keep_character_strengths_visible_when_slots_fill(game):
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
    assert "**Top traits:** Intelligence" in embed.description
    assert "98" not in embed.description
    assert embed.url == "https://anilist.co/character/723"
    view.draft.picks["Intelligence"] = roster[-1]
    assert "**Top traits:** Intelligence (filled)" in view.embed().description
    view.draft.picks.update({trait: roster[-1] for trait in nami.scores if trait != "Combat"})
    description = view.embed().description
    assert "**Last slot: Combat.** Lock it in or spend a reroll." in description
    assert "Good picks: Combat" not in description


async def test_roll_gives_gameplay_hints_without_inventing_a_bio(game):
    _, _, view, _ = game
    description = view.embed().description
    assert "Top traits" in description
    assert "From this card’s game ratings" in description


async def test_roll_again_starts_a_fresh_draft_and_keeps_the_previous_result(game, monkeypatch):
    cog, ctx, draft_view, _ = game
    for index in range(10):
        finished_pick = interaction()
        await draft_view.children[index].callback(finished_pick)
    result = finished_pick.edit_original_response.await_args.kwargs["view"]
    assert not await result.interaction_check(interaction(player=99))

    monkeypatch.setattr(cog.characterbuild, "can_run", AsyncMock(return_value=True))
    cards = cog.bot.get_cog("CardCollect")
    cards.character_build_cards.return_value = [card(i, series="World of Warcraft") for i in range(100, 110)] + [card(99, series="One Piece")]
    click, duplicate = interaction(), interaction()
    button = result.children[0]
    await asyncio.gather(button.callback(click), button.callback(duplicate))
    new_view = click.followup.send.await_args.kwargs["view"]
    assert new_view.draft.current.card_id >= 100
    assert not new_view.draft.picks
    assert new_view.draft.rerolls == 0
    assert cog.active[(ctx.guild.id, ctx.author.id)] is new_view
    finished_pick.message.edit.assert_awaited_once_with(view=None)
    assert duplicate.followup.send.await_count == 0


async def test_draft_filters_owned_cards_across_collections_and_aliases(game):
    cog, ctx, view, _ = game
    view.close()
    cards = cog.bot.get_cog.return_value
    marvel = [card(i, series="  MARVEL   Rivals ") for i in range(2)]
    warcraft = [{**card(i, series="Alternate catalog title"), "series_alt": "World of Warcraft"}
                for i in range(2, 4)]
    overwatch = [card(4, series="Overwatch"), card(5, series="Overwatch 2"), card(6, series="OVERWATCH")]
    genshin = [card(7, series="Genshin Impact"), card(8, series="Genshin"), card(9, series="Genshin Impact")]
    excluded = [card(i, series="One Piece", rarity="legendary") for i in range(10, 30)]
    cards.character_build_cards.return_value = marvel + warcraft + overwatch + genshin + excluded
    await cog.characterbuild.callback(cog, ctx)
    draft = ctx.send.await_args.kwargs["view"].draft
    assert draft.rerolls == 0
    rolled = set()
    for trait in draft.current.scores:
        rolled.add(draft.current.card_id)
        draft.pick(trait)
    assert rolled == set(range(10))


async def test_insufficient_pool_counts_only_eligible_unique_characters(game):
    cog, ctx, view, _ = game
    view.close()
    owned = [card(1, "Storm", "Marvel Rivals"), card(2, "Storm", "Marvel Rivals")]
    owned += [card(i, series="Marvel Comics") for i in range(3, 15)]
    cog.bot.get_cog.return_value.character_build_cards.return_value = owned
    await cog.characterbuild.callback(cog, ctx)
    feedback = ctx.send.await_args.args[0]
    assert "Marvel Rivals, World of Warcraft, Overwatch, and Genshin Impact" in feedback
    assert feedback.endswith("You have 1.")
    assert not cog.active
