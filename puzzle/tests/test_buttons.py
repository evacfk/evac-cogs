"""Buttons under a drop: colours, layout, the More menu and the alerts menu."""
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from puzzle import views
from puzzle.gameplay import Gameplay

OLD_KEYS = {"puzzle2:" + k for k in ("Claim", "My Puzzle", "Standings", "Trades", "Guess", "Reveal", "Catch up",
                                     "Alerts", "Season", "Submit image", "spare")}


def cog():
    c = Mock()
    c._controls = set()
    return c


async def test_claim_is_the_only_green_button_on_an_open_drop():
    buttons = views.markup(cog()).children
    assert [b.label for b in buttons if b.style is discord.ButtonStyle.success] == ["Claim"]
    assert all(b.emoji for b in buttons) and len(buttons) == 5
    alerts = next(b for b in buttons if b.custom_id == "puzzle2:Alerts")
    assert alerts.style is discord.ButtonStyle.primary and alerts.row == 1


async def test_old_drops_keep_working():
    view = views.board(cog())
    assert view.is_persistent()
    assert OLD_KEYS <= {b.custom_id for b in view.children}


async def test_closed_drop_swaps_claim_for_spare():
    labels = [b.label for b in views.markup(cog(), closed=True).children]
    assert labels[0] == "Take spare" and "Claim" not in labels


async def test_every_action_is_reachable():
    c = cog()
    assert set(views.FRONT) | set(views.MORE) >= {k[8:] for k in OLD_KEYS} - {"Reveal", "spare", "Guess"}
    assert len(views.more(c).children) == len(views.MORE)


async def test_reveal_is_unavailable_during_an_active_round():
    assert "Reveal so far" not in [button.label for button in views.more(cog()).children]
    game = object.__new__(Gameplay)
    game._get_active = AsyncMock()
    interaction = Obj(guild=1, user=Obj(id=1, bot=False),
                      response=Obj(is_done=lambda: False, send_message=AsyncMock()))
    await game.board_action(interaction, "Reveal")
    game._get_active.assert_not_awaited()
    response = interaction.response.send_message.call_args
    assert "My Puzzle" in response.args[0]
    assert response.kwargs["ephemeral"] is True


async def test_post_offer_modal_shows_current_spares_and_missing_positions():
    game = Gameplay()
    active = {"started_ts": 1, "piece_rows": [3, 3], "inventories": {"1": [1, 2, 2]}}
    current = {**active, "inventories": {"1": [1, 2, 2, 4, 4]}}
    game._get_active = AsyncMock(return_value=current)
    interaction = Obj(guild=1, user=Obj(id=1), response=Obj(
        is_done=lambda: False, send_message=AsyncMock(), send_modal=AsyncMock(),
    ))

    await game.trading(interaction, active)
    view = interaction.response.send_message.call_args.kwargs["view"]
    await next(button for button in view.children if button.label == "Post offer").callback(interaction)

    modal = interaction.response.send_modal.call_args.args[0]
    components = modal.to_dict()["components"]
    assert components[0]["content"] == "**Your spares:** 3, 5\n**You need:** 1, 4, 6"
    assert [component["label"] for component in components[1:]] == ["Spare to give", "Missing position to receive"]


async def test_alert_toggle_repaints_the_menu_in_green():
    class Prefs(dict):
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
    game = object.__new__(Gameplay)
    prefs = Prefs()
    game.config = Obj(guild=lambda g: Obj(subscriptions=lambda: prefs))
    i = Obj(user=Obj(id=1), guild=1, followup=None,
            response=Obj(is_done=lambda: False, send_message=AsyncMock(), edit_message=AsyncMock()))
    await game.alerts(i)
    assert all(b.style is discord.ButtonStyle.secondary for b in i.response.send_message.call_args.kwargs["view"].children)
    assert "All drops: off" in [b.label for b in i.response.send_message.call_args.kwargs["view"].children]
    await game.alerts(i, "New puzzles")
    first = i.response.edit_message.call_args.kwargs["view"].children[0]
    assert first.label == "New puzzles: on" and first.style is discord.ButtonStyle.success
    assert prefs == {"1": ["New puzzles"]}
    i.response.send_message.assert_awaited_once()


    all_drops = i.response.edit_message.call_args.kwargs["view"].children[-1]
    await all_drops.callback(i)
    all_drops = i.response.edit_message.call_args.kwargs["view"].children[-1]
    assert all_drops.label == "All drops: on" and all_drops.style is discord.ButtonStyle.success
    assert prefs == {"1": ["All drops", "New puzzles"]}
    await all_drops.callback(i)
    assert prefs == {"1": ["New puzzles"]}


@pytest.mark.parametrize(
    ("kind", "pieces", "expected"),
    [
        (None, [], set()),
        (None, [], {4}),
        ("Standard", [0], {1, 2}),
        ("Team", [1], {1, 2, 3}),
        ("Double", [0, 1], {1, 2, 3, 6}),
        ("Mystery", [], {1, 2, 6}),
        ("Golden", [], {1, 2, 6}),
    ],
)
async def test_notify_players_pings_matching_members_in_the_drop_channel(kind, pieces, expected):
    prefs = {
        "1": ["All drops"],
        "2": ["All drops", "Missing pieces", "Special drops"],
        "3": ["Missing pieces"],
        "4": ["New puzzles"],
        "5": ["All drops"],
        "6": ["Special drops"],
        "7": [],
    }
    if not expected:
        del prefs["4"]
    members = {uid: Obj(id=uid, mention=f"<@{uid}>", send=AsyncMock()) for uid in range(1, 8)}
    guild = Obj(name="Wonderland", get_member=members.get)
    channel = Obj(send=AsyncMock(), permissions_for=lambda member: Obj(view_channel=member.id != 5))
    message = Obj(channel=channel, jump_url="https://discord.example/drop")
    active = {"image_id": 1, "inventories": {"2": [0], "3": [0]}}
    item = None if kind is None else {"kind": kind, "pieces": pieces}
    game = Gameplay()
    game.config = Obj(guild=lambda g: Obj(subscriptions=AsyncMock(return_value=prefs)))

    await game.notify_players(guild, active, message, item)

    for member in members.values():
        member.send.assert_not_awaited()
    if not expected:
        channel.send.assert_not_awaited()
        return
    channel.send.assert_awaited_once()
    args, kwargs = channel.send.await_args
    assert "http" not in args[0]
    label = f"{kind} drop" if kind else "New puzzle"
    assert args[0].endswith(f"\nPuzzle #1 · {label}")
    assert {word for word in args[0].split() if word.startswith("<@")} == {
        members[uid].mention for uid in expected
    }
    assert kwargs["allowed_mentions"].to_dict() == {"parse": [], "users": sorted(expected)}


async def test_guess_is_gone_from_more_and_old_buttons_give_piece_guidance():
    assert "Guess" not in views.MORE
    game = Gameplay()
    game._get_active = AsyncMock()
    interaction = Obj(guild=1, user=Obj(id=1, bot=False), response=Obj(
        is_done=lambda: False, send_message=AsyncMock(), send_modal=AsyncMock(),
    ))
    await game.board_action(interaction, "Guess")
    game._get_active.assert_not_awaited()
    interaction.response.send_modal.assert_not_awaited()
    assert "My Puzzle" in interaction.response.send_message.call_args.args[0]
