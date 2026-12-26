"""Buttons under a drop: colours, layout, the More menu and the alerts menu."""
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

import discord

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
    assert set(views.FRONT) | set(views.MORE) >= {k[8:] for k in OLD_KEYS} - {"Reveal", "spare"}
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
    await game.alerts(i, "New puzzles")
    first = i.response.edit_message.call_args.kwargs["view"].children[0]
    assert first.label == "New puzzles: on" and first.style is discord.ButtonStyle.success
    assert prefs == {"1": ["New puzzles"]}
    i.response.send_message.assert_awaited_once()
