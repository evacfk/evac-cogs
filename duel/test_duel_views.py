"""The duel buttons and forms through real discord.py components (fake interactions)."""
import asyncio
from types import SimpleNamespace

import pytest

import discord

if not hasattr(discord, "__version__"):
    pytest.skip("real discord.py not installed", allow_module_level=True)

from duel import engine
from duel.duel import Duel
from duel.test_duel import Player, make, world  # noqa: F401  (world is a fixture)
from duel.views import BetView, DuelView, OpenChallengeView, RematchView, RoundView


class Resp:
    def __init__(self):
        self.sent, self.edited, self.modal = [], [], None

    async def send_message(self, *a, **k):
        self.sent.append((a, k))

    async def edit_message(self, **kw):
        self.edited.append(kw)

    async def send_modal(self, modal):
        self.modal = modal


class Click:
    def __init__(self, user, guild=None, message=None):
        self.user, self.guild, self.response = user, guild, Resp()
        self.channel = SimpleNamespace()
        self._message = message

    async def original_response(self):
        return self._message

    def said(self):
        return " ".join(str(a[0]) for a, _k in self.response.sent)


def hands():
    return {1: engine.new_hand(), 2: engine.new_hand()}


def pressed(view, index, user):
    click = Click(user)
    return click, view.children[index].callback(click)


# ------------------------------------------------------------------ move picks

async def test_a_pick_is_locked_once_and_the_round_ends_when_both_have_picked():
    a, b = Player(1), Player(2)
    view = RoundView((a, b), hands())
    click, coro = pressed(view, 0, a)
    await coro
    assert view.picks == {1: "toss"} and "Card Toss" in click.said()
    click, coro = pressed(view, 1, a)
    await coro
    assert view.picks == {1: "toss"} and "already locked" in click.said()
    assert not view.is_finished()
    click, coro = pressed(view, 2, b)
    await coro
    assert view.picks == {1: "toss", 2: "hat"} and view.is_finished()


async def test_a_spent_move_cannot_be_picked_and_strangers_are_turned_away():
    a, b = Player(1), Player(2)
    h = hands()
    h[1]["toss"] = 0
    view = RoundView((a, b), h)
    click, coro = pressed(view, 0, a)
    await coro
    assert view.picks == {} and "out of Card Toss" in click.said()
    stranger = Click(Player(9))
    assert await view.interaction_check(stranger) is False and "not in this duel" in stranger.said()
    assert await view.interaction_check(Click(a)) is True


# ------------------------------------------------------------------ challenges

async def test_declining_or_timing_out_frees_the_players():
    cog, _g = make()
    a, b = Player(1), Player(2)
    cog._lock(1, 2)
    view = DuelView(cog, a, b, 100)
    await view.decline.callback(Click(b))
    assert not cog._active
    cog._lock(1, 2)
    view = DuelView(cog, a, b, 100)
    view.message = SimpleNamespace(edit=lambda **k: asyncio.sleep(0))
    await view.on_timeout()
    assert not cog._active


async def test_only_the_challenged_member_can_answer():
    cog, _g = make()
    view = DuelView(cog, Player(1), Player(2), 100)
    click = Click(Player(3))
    assert await view.interaction_check(click) is False and "isn't addressed to you" in click.said()


async def test_an_open_challenge_goes_to_the_first_valid_taker(world):
    w = world
    cog = w.cog
    started = []

    async def fake_run(channel, challenger, opponent, amount, *, via="challenge"):
        started.append((challenger.id, opponent.id, amount, via))

    cog.run_duel = fake_run
    cog._lock(1)
    guild = w.channel.guild
    view = OpenChallengeView(cog, w.players[1], 500)
    me = Click(w.players[1], guild)
    await view.accept.callback(me)
    assert started == [] and "own challenge" in me.said()
    poor = Click(Player(5), guild)
    await view.accept.callback(poor)                                    # can't cover 500 (no balance)
    assert started == [] and "doesn't have enough" in poor.said() and not view.taken
    first = Click(w.players[3], guild)
    await view.accept.callback(first)
    late = Click(w.players[4], guild)
    await view.accept.callback(late)
    assert started == [(1, 3, 500, "open")] and "Too late" in late.said()
    assert 3 in cog._active


async def test_the_challenger_can_cancel_an_open_challenge_and_a_stranger_cannot(world):
    w = world
    w.cog._lock(1)
    view = OpenChallengeView(w.cog, w.players[1], 500)
    stranger = Click(w.players[3], w.channel.guild)
    await view.cancel.callback(stranger)
    assert 1 in w.cog._active and "Only the challenger" in stranger.said()
    await view.cancel.callback(Click(w.players[1], w.channel.guild))
    assert not w.cog._active and view.taken


async def test_an_unanswered_open_challenge_frees_the_challenger(world):
    w = world
    w.cog._lock(1)
    view = OpenChallengeView(w.cog, w.players[1], 500)
    view.message = SimpleNamespace(edit=lambda **k: asyncio.sleep(0))
    await view.on_timeout()
    assert not w.cog._active


async def test_the_duel_command_posts_an_open_challenge_and_reports_problems(world):
    w = world
    sent = []

    class Ctx:
        guild, author = w.channel.guild, w.players[1]

        async def send(self, *a, **k):
            sent.append((a, k))
            return SimpleNamespace()

    run = Duel.duel.callback
    await run(w.cog, Ctx(), "abc")
    assert "open challenge" in sent[-1][0][0] and not w.cog._active
    await run(w.cog, Ctx(), "999999")
    assert "don't have" in sent[-1][0][0]
    await run(w.cog, Ctx(), "1,000")
    assert isinstance(sent[-1][1]["view"], OpenChallengeView) and 1 in w.cog._active
    await run(w.cog, Ctx(), "500")                                       # already waiting on one
    assert "already in an active duel" in sent[-1][0][0]


async def test_a_cooldown_blocks_the_challenge_but_not_a_rematch(world):
    w = world
    await w.cog.config.guild(None).cooldown.set(600)
    w.cog.config.member(w.players[1]).store["last_duel"] = discord.utils.utcnow().timestamp()
    assert "cooldown" in await w.cog._challenge_problem(w.channel.guild, w.players[1], w.players[2], 100)
    assert await w.cog._challenge_problem(w.channel.guild, w.players[1], w.players[2], 100, skip_cooldown=True) is None


# ------------------------------------------------------------------ rematch

async def test_only_the_loser_can_ask_for_a_rematch_and_it_has_no_rematch_of_its_own(world):
    w = world
    guild = w.channel.guild
    sent_message = SimpleNamespace(edit=lambda **k: asyncio.sleep(0))
    view = RematchView(w.cog, w.players[2], w.players[1], 200)
    winner_click = Click(w.players[1], guild)
    await view.rematch.callback(winner_click)
    assert "player who lost" in winner_click.said() and not view.used
    loser_click = Click(w.players[2], guild, sent_message)
    await view.rematch.callback(loser_click)
    challenge = loser_click.response.sent[0][1]["view"]
    assert isinstance(challenge, DuelView) and challenge.via == "rematch"
    assert (challenge.challenger.id, challenge.opponent.id, challenge.amount) == (2, 1, 200)
    assert w.cog._active == {1, 2} and view.used
    again = Click(w.players[2], guild)
    await view.rematch.callback(again)
    assert "already offered" in again.said()

    w.round.script = [{1: "toss", 2: "hat"}] * 2
    await w.cog.run_duel(w.channel, w.players[1], w.players[2], 100, via="rematch")
    assert w.channel.sent[0].edits[-1]["view"] is None                    # a rematch ends with no rematch button
    w.round.script = [{1: "toss", 2: "hat"}] * 2
    w.cog._lock(1, 2)
    await w.cog.run_duel(w.channel, w.players[1], w.players[2], 100)
    assert isinstance(w.channel.sent[-1].edits[-1]["view"], RematchView)


# ------------------------------------------------------------------ side bets

def bet_view(w, cap=100):
    return BetView(w.cog, w.channel.guild, "k", (w.players[1], w.players[2]), cap)


async def test_a_bet_is_taken_journalled_and_limited(world):
    w = world
    w.group.store["escrow"]["k"] = {"amount": 100, "taken": [1, 2], "bets": [], "settling": False}
    view = bet_view(w)
    view.message = SimpleNamespace(edit=lambda **k: asyncio.sleep(0))
    click = Click(w.players[3], w.channel.guild)
    await view.place(click, 0, "60")
    assert w.bank.balances[3] == 940 and view.bets == [(3, 0, 60)]
    assert w.group.store["escrow"]["k"]["bets"] == [[3, 0, 60]]
    for text, said in (("30", "already placed"),):
        c = Click(w.players[3], w.channel.guild)
        await view.place(c, 1, text)
        assert said in c.said()
    for text, said in (("0", "Bets are 1 to 100"), ("101", "Bets are 1 to 100"), ("lots", "whole number")):
        c = Click(w.players[4], w.channel.guild)
        await view.place(c, 1, text)
        assert said in c.said() and w.bank.balances[4] == 1000
    broke = Click(Player(8), w.channel.guild)
    await view.place(broke, 1, "10")
    assert "can't cover" in broke.said()
    assert view.pools() == [60, 0]


async def test_fighters_cannot_bet_and_nobody_bets_after_the_close(world):
    w = world
    view = bet_view(w)
    fighter = Click(w.players[1], w.channel.guild)
    await view.children[0].callback(fighter)
    assert "can't bet on their own" in fighter.said() and fighter.response.modal is None
    watcher = Click(w.players[3], w.channel.guild)
    await view.children[0].callback(watcher)
    assert watcher.response.modal is not None                            # the amount form opens
    await view.close("wc")
    late = Click(w.players[4], w.channel.guild)
    await view.children[1].callback(late)
    assert "closed" in late.said() and late.response.modal is None
    placed = Click(w.players[4], w.channel.guild)
    await view.place(placed, 1, "10")
    assert "closed" in placed.said() and w.bank.balances[4] == 1000


async def test_a_duel_that_dies_gives_the_side_bets_back_too(world):
    w = world
    await w.cog.config.guild(None).side_bets.set(True)
    ran = {}

    class Bets(BetView):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            ran["view"] = self

    w.mp.setattr(w.module, "BetView", Bets)

    async def cancel_after_betting(_):
        view = ran.get("view")
        if view is not None and not view.bets:
            await view.place(Click(w.players[3], w.channel.guild), 0, "40")
            raise asyncio.CancelledError

    w.mp.setattr(w.module.asyncio, "sleep", cancel_after_betting)
    w.cog._lock(1, 2)
    with pytest.raises(asyncio.CancelledError):
        await w.cog.run_duel(w.channel, w.players[1], w.players[2], 100)
    assert (w.bank.balances[1], w.bank.balances[2], w.bank.balances[3]) == (1000, 1000, 1000)
    assert w.group.store["escrow"] == {}


async def test_recovery_stale_bet_cannot_charge_after_fight_is_gone(world):
    w = world
    view = bet_view(w)
    await view.place(Click(w.players[3], w.channel.guild), 0, "60")
    assert w.bank.balances[3] == 1000 and not view.bets
