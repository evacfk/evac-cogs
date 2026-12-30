"""Matchmaking: the pairing rules, then searches, pairing and the ready check around the real fight code."""
import asyncio
import itertools
import time
from types import SimpleNamespace

import pytest

import discord

if not hasattr(discord, "__version__"):
    pytest.skip("real discord.py not installed", allow_module_level=True)

from duel import engine, match
from duel.engine import Seeker, pair_up, parse_wager
from duel.test_duel import Player, win_for_challenger, world  # noqa: F401  (world is a fixture)


def ids(pairs):
    return sorted(tuple(sorted((a.uid, b.uid))) for a, b in pairs)


# ------------------------------------------------------------------ rules

@pytest.mark.parametrize("text,want", [("5000", 5000), ("5,000", 5000), ("5k", 5000), ("1.5K", 1500), ("2 m", 2_000_000),
                                       ("1.5", None), ("lots", None), ("-5", None), ("0", None), ("", None)])
def test_reading_a_limit(text, want):
    assert parse_wager(text) == want


def test_four_people_pair_by_closest_limit_first():
    assert ids(pair_up([Seeker(1, 1000, 1000, 1), Seeker(2, 50000, 1000, 2), Seeker(3, 1200, 1300, 3),
                        Seeker(4, 60000, 1300, 4)])) == [(1, 3), (2, 4)]


def test_equal_limits_pair_by_closest_rating():
    assert ids(pair_up([Seeker(1, 5000, 1000, 1), Seeker(2, 5000, 1300, 2), Seeker(3, 5000, 1290, 3),
                        Seeker(4, 5000, 1010, 4)])) == [(1, 4), (2, 3)]


def test_odd_one_out_is_the_worst_fit_and_the_newest_on_a_tie():
    assert ids(pair_up([Seeker(1, 100000, 1000, 1), Seeker(2, 1000, 1000, 2), Seeker(3, 1000, 1000, 3)])) == [(2, 3)]
    assert ids(pair_up([Seeker(1, 1000, 1000, 1), Seeker(2, 1000, 1000, 2), Seeker(3, 1000, 1000, 3)])) == [(1, 2)]


def test_pairing_is_the_best_possible_and_stays_quick():
    import random
    rng = random.Random(4)
    for _ in range(40):
        pool = [Seeker(i, rng.randint(1000, 90000), rng.randint(800, 1400), i) for i in range(6)]

        def total(pairs):
            costs = [engine._pair_cost(a, b) for a, b in pairs]
            return sum(c[0] for c in costs), sum(c[1] for c in costs)
        best = min(total([(p[0], p[1]), (p[2], p[3]), (p[4], p[5])]) for p in itertools.permutations(pool))
        assert total(pair_up(pool)) == best
    start = time.perf_counter()
    assert len(pair_up([Seeker(i, 1000 + i, 1000, i) for i in range(30)])) == engine.PAIR_POOL // 2
    assert time.perf_counter() - start < 0.5


# ------------------------------------------------------------------ the cog

CH = match.MATCH_CHANNEL_ID
HTTP = discord.HTTPException(SimpleNamespace(status=500, reason="x"), "x")


class Click:
    def __init__(self, guild, user):
        self.guild, self.user, self.said, self.modal, self.note, self.views = guild, user, [], None, None, []
        self.response = SimpleNamespace(send_message=self._say, send_modal=self._modal, edit_message=self._edit)

    async def _say(self, text, **kw):
        assert kw.get("ephemeral") is True
        self.said.append(text)

    async def _modal(self, modal):
        self.modal = modal

    async def _edit(self, content=None, **kw):
        self.note = content

    async def edit_original_response(self, content=None, view=None):
        self.note = content


@pytest.fixture
def mm(world):
    w = world
    w.events = []
    w.cog.bot.dispatch = lambda event, *a: w.events.append(event)
    w.channel.id, w.channel.mention = CH, f"<#{CH}>"
    w.visible = True
    w.channel.permissions_for = lambda who: discord.Permissions(view_channel=w.visible, send_messages=True)
    guild = w.channel.guild
    guild.me, guild.get_channel = object(), {CH: w.channel}.get
    w.guild = guild
    original = w.channel.send

    async def send(*a, **k):
        message = await original(*a, **k)
        message.text, message.jump_url = (a[0] if a else None), "https://discord.com/x"
        return message
    w.channel.send = send
    w.group.quest_min_wager.store["quest_min_wager"] = 100
    w.cog._mm_wake = lambda g: None                       # ticks are driven by hand
    return w


async def search(w, uid, limit):
    click = Click(w.guild, w.players[uid])
    await w.cog.join_matchmaking(click, str(limit))
    return click


async def pair(w):
    now = time.time()
    await w.cog._mm_tick(w.guild, now)
    await w.cog._mm_tick(w.guild, now + match.GATHER_SECONDS)


async def settle():
    for _ in range(30):
        await asyncio.get_running_loop().run_in_executor(None, lambda: None)


def ready_post(w):
    return next(m for m in reversed(w.channel.sent) if isinstance(m.kwargs.get("view"), match.ReadyView))


async def press(w, post, uid, button=0):
    click = Click(w.guild, w.players[uid])
    view = post.kwargs["view"]
    assert await view.interaction_check(click)
    await view.children[button].callback(click)
    return click


async def test_the_button_asks_for_a_limit_and_remembers_it(mm):
    click = Click(mm.guild, mm.players[1])
    await mm.cog.open_matchmaking(click)
    assert click.modal.box.default == "100" and "100 to 1,000" == click.modal.box.placeholder
    await search(mm, 1, 400)
    mm.cog.leave_matchmaking(mm.guild, 1)
    click = Click(mm.guild, mm.players[1])
    await mm.cog.open_matchmaking(click)
    assert click.modal.box.default == "400"


async def test_pressing_it_again_shows_the_search_and_it_can_be_stopped(mm):
    first = await search(mm, 1, 400)
    assert "up to **400 wc**" in first.said[0] and mm.cog.matchmaking_waiting(mm.guild) == 1
    again = Click(mm.guild, mm.players[1])
    await mm.cog.open_matchmaking(again)
    assert again.modal is None and "Searching" in again.said[0]
    view = match.SearchView(mm.cog)
    stop = Click(mm.guild, mm.players[1])
    await view.children[0].callback(stop)
    assert stop.note == "Search stopped." and mm.cog.matchmaking_waiting(mm.guild) == 0


async def test_who_cannot_search_is_told_why(mm):
    async def reply(uid=1, text="400"):
        return (await search(mm, uid, text)).said[0]
    assert "lowest limit is 100" in await reply(text="50")
    assert "isn't an amount" in await reply(text="lots")
    mm.bank.balances[1] = 99
    assert "need at least 100" in await reply()
    mm.bank.balances[1] = 1000
    mm.cog._lock(1)
    assert "already have a duel" in await reply()
    mm.cog._unlock(1)
    mm.visible = False
    assert "can't see the channel" in await reply()
    mm.visible = True
    await mm.cog._apply_match(mm.guild, None, None)
    assert await mm.cog.matchmaking_open(mm.guild) is False and "off right now" in await reply()
    assert mm.cog.matchmaking_waiting(mm.guild) == 0


async def test_two_people_fight_for_the_lower_limit_and_the_money_adds_up(mm):
    mm.round.script = win_for_challenger()
    a = await search(mm, 1, 900)
    await search(mm, 2, 300)
    now = time.time()
    await mm.cog._mm_tick(mm.guild, now)
    assert mm.channel.sent == [] and mm.cog.matchmaking_waiting(mm.guild) == 2          # a moment for others to join
    await mm.cog._mm_tick(mm.guild, now + match.GATHER_SECONDS)
    await settle()
    post = ready_post(mm)
    assert "**300 wc** each" in post.text and "<@1>" in post.text and "<@2>" in post.text
    assert [u.id for u in post.kwargs["allowed_mentions"].users] == [1, 2] and "Press Ready" in a.note
    assert mm.bank.balances == {1: 1000, 2: 1000, 3: 1000, 4: 1000}                       # nothing moves before Ready
    await press(mm, post, 1)
    await settle()
    assert mm.bank.balances[1] == 1000
    await press(mm, post, 2)
    await settle()
    assert mm.bank.balances[1] == 1000 + 300 - 30 and mm.bank.balances[2] == 700          # 5% of the 600 pot
    assert mm.cog._active == set() and mm.group.store["escrow"] == {}
    text = await mm.cog._apply_usage(mm.guild, None, None)
    assert "2 searches by 2, 1 matches found, 1 fought" in text and "1 from matchmaking" in text


async def test_no_show_costs_nothing_and_the_other_player_goes_back_in(mm):
    await search(mm, 1, 500)
    await search(mm, 2, 500)
    await pair(mm)
    await settle()
    post = ready_post(mm)
    await press(mm, post, 1)
    post.kwargs["view"].stop()                                                             # what the timeout does
    await settle()
    assert "did not press Ready" in post.edits[-1]["content"] and "p1 is searching again" in post.edits[-1]["content"]
    assert list(mm.cog._mm_queue(mm.guild)) == [1] and mm.cog._active == set()
    assert mm.bank.balances[1] == mm.bank.balances[2] == 1000


async def test_not_now_calls_it_off_even_after_pressing_ready(mm):
    await search(mm, 1, 500)
    await search(mm, 2, 500)
    await pair(mm)
    await settle()
    post = ready_post(mm)
    await press(mm, post, 1)
    await press(mm, post, 1, button=1)
    await settle()
    assert "Called off: p1 said not now" in post.edits[-1]["content"]
    assert list(mm.cog._mm_queue(mm.guild)) == [2] and mm.cog._active == set()               # p2 did nothing wrong


async def test_a_requeued_player_keeps_the_lock_of_their_next_match(mm):
    """The first match's clean-up must not unlock someone who has already been paired again."""
    await search(mm, 1, 500)
    await search(mm, 2, 500)
    await pair(mm)
    await settle()
    post = ready_post(mm)

    async def slow_edit(**kw):
        mm.cog._lock(1)                                                                    # paired again meanwhile
    post.edit = slow_edit
    await press(mm, post, 1)
    post.kwargs["view"].stop()
    await settle()
    assert mm.cog._active == {1}


async def test_coins_spent_while_searching_lower_the_stake_or_end_the_search(mm):
    await search(mm, 1, 900)
    await search(mm, 2, 900)
    broke = await search(mm, 3, 900)
    mm.bank.balances.update({1: 250, 3: 20})
    await pair(mm)
    await settle()
    assert "**250 wc** each" in ready_post(mm).text and "no longer have enough" in broke.note


async def test_someone_already_fighting_is_skipped_but_keeps_searching(mm):
    await search(mm, 1, 500)
    await search(mm, 2, 500)
    mm.cog._lock(2)
    await pair(mm)
    assert mm.channel.sent == [] and mm.cog.matchmaking_waiting(mm.guild) == 2


async def test_cancelling_while_the_pairing_is_being_worked_out_wins(mm, monkeypatch):
    await search(mm, 1, 500)
    await search(mm, 2, 500)
    real = engine.pair_up

    def cancelled_meanwhile(found):
        mm.cog.leave_matchmaking(mm.guild, 2)
        return real(found)
    monkeypatch.setattr(match.engine, "pair_up", cancelled_meanwhile)
    await pair(mm)
    assert mm.cog._active == set() and list(mm.cog._mm_queue(mm.guild)) == [1]


async def test_a_search_runs_out_with_a_next_step(mm):
    click = await search(mm, 1, 500)
    await mm.cog._mm_tick(mm.guild, time.time() + match.SEARCH_SECONDS + 1)
    assert "Nobody turned up" in click.note and "`.duel 500`" in click.note
    assert mm.cog.matchmaking_waiting(mm.guild) == 0
    assert "1 searches ran out" in await mm.cog._apply_usage(mm.guild, None, None)


async def test_a_match_that_cannot_be_posted_frees_both(mm):
    a = await search(mm, 1, 500)
    await search(mm, 2, 500)

    async def broken(*args, **kw):
        raise HTTP
    mm.channel.send = broken
    await pair(mm)
    await settle()
    assert mm.cog._active == set() and "couldn't post it" in a.note


async def test_every_queue_change_is_announced_for_the_play_card(mm):
    await search(mm, 1, 500)
    mm.cog.leave_matchmaking(mm.guild, 1)
    mm.cog.leave_matchmaking(mm.guild, 1)
    assert mm.events.count("wonderland_duel_queue") == 2


async def test_strangers_cannot_press_ready():
    view = match.ReadyView((Player(1), Player(2)))
    click = Click(None, Player(9))
    assert await view.interaction_check(click) is False and "isn't yours" in click.said[0]


async def test_last_7_days_means_calendar_days(mm):
    """It used to take the last 7 days that had a duel, so a quiet month could pass for a busy week."""
    from datetime import datetime, timedelta
    today = datetime.now(engine.TZ).date()
    mm.group.store["stats"]["daily"] = {
        (today - timedelta(days=d)).isoformat(): {"duels": 1, "players": [d]} for d in (0, 3, 6, 7, 10, 20)}
    assert "Last 7 days: 3 duels, 3 different players" in await mm.cog._apply_usage(mm.guild, None, None)


async def test_requeued_search_counted_once_on_original_day(mm):
    yesterday = time.time() - 86400
    entry = match.Waiting(mm.players[1], 500, yesterday, time.time() + 5)
    await mm.cog._mm_reached(mm.guild, entry)
    mm.cog._mm_requeue(mm.guild, entry)
    await mm.cog._mm_reached(mm.guild, entry)
    stats = await mm.cog.config.guild(mm.guild).stats()
    assert stats["daily"][engine.day_key(yesterday)]["reached"] == 1
