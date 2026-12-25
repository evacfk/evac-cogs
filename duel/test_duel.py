"""Duel rules and the cog around them, against fakes (real Red is installed here, but Config and the bank are faked)."""
import asyncio
import copy
from types import SimpleNamespace

import discord
import pytest

from duel import engine
from duel.duel import DEFAULT_GUILD, DEFAULT_MEMBER, Duel
from duel.settings_panel import PanelError


# ------------------------------------------------------------------ fakes

class Val:
    """One Config value: awaitable for a copy, an async context manager for the live object, `.set` to replace."""

    def __init__(self, store, key=None):
        self.store, self.key = store, key

    def __call__(self):
        return self

    def _data(self):
        return self.store if self.key is None else self.store[self.key]

    def __await__(self):
        async def _get():
            return copy.deepcopy(self._data())
        return _get().__await__()

    async def __aenter__(self):
        return self._data()

    async def __aexit__(self, *exc):
        return False

    async def set(self, value):
        if self.key is None:
            self.store.clear()
            self.store.update(value)
        else:
            self.store[self.key] = value


class Group:
    def __init__(self, defaults):
        self.store = copy.deepcopy(defaults)
        for key in defaults:
            setattr(self, key, Val(self.store, key))

    def all(self):
        return Val(self.store)


class FakeConfig:
    def __init__(self, guild_values=None):
        self._guild = Group({**DEFAULT_GUILD, **(guild_values or {})})
        self._members = {}

    def guild(self, _g):
        return self._guild

    def member(self, m):
        return self._members.setdefault(m.id, Group(DEFAULT_MEMBER))

    async def all_members(self, _guild):
        return {uid: copy.deepcopy(g.store) for uid, g in self._members.items()}

    async def all_guilds(self):
        return {1: copy.deepcopy(self._guild.store)}


def make(**guild_values):
    cog = object.__new__(Duel)
    cog._active = set()
    cog._season_lock = asyncio.Lock()
    cog._mm_setup()
    from duel.wagers import Wagers
    cog.config = FakeConfig(guild_values)
    cog.bot = SimpleNamespace(dispatch=lambda *a: None, get_cog=lambda n: None, guilds=[])
    cog._wagers = Wagers(cog.config, cog.bot)
    return cog, cog.config.guild(None)


class Player:
    def __init__(self, uid):
        self.id, self.display_name, self.mention, self.bot = uid, f"p{uid}", f"<@{uid}>", False
        self.display_avatar = SimpleNamespace(url="https://x/a.png")


class Msg:
    def __init__(self, sink):
        self.sink, self.edits = sink, []

    async def edit(self, **kw):
        self.edits.append(kw)
        if self.sink.fail_edits:
            raise discord.HTTPException(SimpleNamespace(status=500, reason="boom"), "boom")


class Channel:
    def __init__(self, players):
        self.fail_edits = False
        self.sent = []
        self.guild = SimpleNamespace(id=1, get_member=lambda uid: players.get(uid), get_channel=lambda cid: None)

    async def send(self, *a, **k):
        m = Msg(self)
        m.kwargs = k
        self.sent.append(m)
        return m


class FakeBank:
    def __init__(self, balances):
        self.balances = dict(balances)
        self.fail_withdraw_for = set()

    async def currency(self, _g):
        return "wc"

    async def can_spend(self, member, amount):
        return self.balances.get(member.id, 0) >= amount

    async def withdraw(self, member, amount):
        if member.id in self.fail_withdraw_for:
            raise ValueError
        assert self.balances[member.id] >= amount
        self.balances[member.id] -= amount

    async def deposit(self, member, amount):
        self.balances[member.id] = self.balances.get(member.id, 0) + amount
        return self.balances[member.id]

    async def balance(self, member):
        return self.balances.get(member.id, 0)


@pytest.fixture
def world(monkeypatch):
    """A running world: players 1 and 2 fight, 3 and 4 watch; picks are scripted, sleeps are instant."""
    bank_mod = pytest.importorskip("redbot.core.bank")
    from duel import duel as module
    from duel import views

    players = {i: Player(i) for i in (1, 2, 3, 4)}
    fake = FakeBank({1: 1000, 2: 1000, 3: 1000, 4: 1000})
    for name, fn in (("get_currency_name", fake.currency), ("can_spend", fake.can_spend),
                     ("withdraw_credits", fake.withdraw), ("deposit_credits", fake.deposit),
                     ("get_balance", fake.balance)):
        monkeypatch.setattr(bank_mod, name, fn)

    async def no_sleep(_):
        pass

    monkeypatch.setattr(module.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(module.random, "choice", lambda seq: seq[0])   # fate rounds: the challenger always wins

    class ScriptedRound:
        script = []

        def __init__(self, players, hands, seconds=20):
            self.hands = hands
            self.picks = dict(ScriptedRound.script.pop(0)) if ScriptedRound.script else {}

        async def wait(self):
            pass

    monkeypatch.setattr(module, "RoundView", ScriptedRound)
    cog, group = make(side_bets=False)
    cog.badge_hits = []

    def dispatch(event, *args):
        if event == "wonderland_badge_progress":
            cog.badge_hits.append(args)
        elif event == "wonderland_quest":
            member, key, amount = args
            cog.hits.append((event, member.id, key, amount))

    cog.bot.dispatch = dispatch
    cog.hits = []
    channel = Channel(players)
    return SimpleNamespace(cog=cog, group=group, bank=fake, players=players, channel=channel,
                           round=ScriptedRound, module=module, views=views, mp=monkeypatch)


def win_for_challenger(rounds=2):
    """Challenger plays Card Toss into Hat Trick: a hit every round."""
    return [{1: "toss", 2: "hat"}] * rounds


async def fight(w, amount=100, via="challenge"):
    w.cog._lock(1, 2)
    await w.cog.run_duel(w.channel, w.players[1], w.players[2], amount, via=via)


# ------------------------------------------------------------------ engine

def test_the_triangle_and_its_ties():
    assert engine.resolve("toss", "hat") == 1 and engine.resolve("hat", "toss") == -1
    assert engine.resolve("hat", "glass") == 1 and engine.resolve("glass", "toss") == 1
    assert engine.resolve("glass", "glass") == 0
    for a in engine.MOVES:
        assert engine.resolve(a, engine.BEATS[a]) == 1


def test_hands_run_out_and_random_moves_respect_them():
    hand = engine.new_hand()
    assert engine.moves_left(hand) == 9
    hand.update(toss=0, glass=0)
    assert {engine.random_move(hand) for _ in range(20)} == {"hat"}
    hand["hat"] = 0
    assert engine.random_move(hand) is None


def test_rake_split_floors_and_sums():
    assert engine.split_rake(200, 5, 50) == (10, 5, 5)
    assert engine.split_rake(2, 5, 50) == (0, 0, 0)          # a 1-coin duel pays no cut
    rake, pot, burned = engine.split_rake(999, 7, 33)
    assert pot + burned == rake


def test_side_bets_pay_the_winners_out_of_the_losing_pool_only():
    bets = [(10, 0, 100), (11, 0, 300), (12, 1, 200)]
    out = engine.settle_bets(bets, 0, 10, 50)
    assert out["kind"] == "paid" and out["rake"] == 20 and out["to_pot"] == 10
    # losing pool 200, rake 20, prize 180 split 1:3 across a 400 pool
    assert out["payouts"] == {10: 100 + 45, 11: 300 + 135}
    assert out["burned"] == 10        # half the rake, no dust left (45 + 135 = 180)
    assert all(v >= stake for v, stake in ((out["payouts"][10], 100), (out["payouts"][11], 300)))


def test_side_bets_refund_when_a_side_is_empty_and_nothing_when_nobody_bets():
    out = engine.settle_bets([(10, 1, 50), (11, 1, 70)], 0, 10, 50)
    assert out["kind"] == "refund" and out["payouts"] == {10: 50, 11: 70} and out["rake"] == 0
    assert engine.settle_bets([], 0, 10, 50)["kind"] == "none"


def test_dust_from_uneven_splits_is_burned_not_lost():
    out = engine.settle_bets([(1, 0, 1), (2, 0, 1), (3, 0, 1), (4, 1, 10)], 0, 0, 50)
    paid = sum(out["payouts"].values())
    assert paid + out["burned"] + out["to_pot"] == 3 + 10


def test_ratings_move_by_k_and_favorites_gain_less():
    even = engine.rating_delta(1000, 1000, True, 0, 1.0)
    assert even == 20                                      # K 40 while provisional, expected 0.5
    assert engine.rating_delta(1400, 1000, True, 30, 1.0) < engine.rating_delta(1000, 1400, True, 30, 1.0)
    assert engine.rating_delta(1000, 1000, False, 30, 1.0) == -12
    assert engine.rating_delta(1000, 1000, True, 0, 0.0) == 0


def test_pair_factor_and_titles_and_streaks():
    assert [engine.pair_factor(n) for n in (0, 1, 2, 5)] == [1.0, 0.5, 0.0, 0.0]
    assert engine.title(1500, 3) == "Unranked"
    assert engine.title(850, 9).endswith("Gumdrop") and engine.title(1350, 9).endswith("Rainbow")
    assert engine.streak_label(2) == "" and "On fire" in engine.streak_label(3) and "Unstoppable" in engine.streak_label(5)


def test_recent_opponents_forget_old_duels():
    now = 1_000_000.0
    out = engine.recent_opponents({"1": [now - 10, now - 90_000], "2": [now - 100_000]}, now)
    assert out == {"1": [now - 10]}


def test_season_helpers():
    assert engine.season_key(1_796_000_000).count("-") == 1
    assert engine.soft_reset(1200) == 1100 and engine.soft_reset(800) == 900 and engine.soft_reset(1000) == 1000
    prizes, left = engine.split_prizes(1000, 3)
    assert prizes == [500, 300, 200] and left == 0
    prizes, left = engine.split_prizes(1000, 1)
    assert prizes == [500] and left == 500
    assert engine.split_prizes(1000, 0) == ([], 1000)
    assert engine.season_end_ts() > 0


# ------------------------------------------------------------------ settings

async def test_limits_save_and_report():
    cog, g = make()
    msg = await cog._apply_limits(None, None, {"min_bet": "10", "max_bet": "500", "cooldown": "30"})
    assert (g.min_bet.store["min_bet"], g.max_bet.store["max_bet"], g.cooldown.store["cooldown"]) == (10, 500, 30)
    assert "10 to 500" in msg and "30s" in msg
    assert "no cap" in await cog._apply_limits(None, None, {"min_bet": "0", "max_bet": "0", "cooldown": "0"})


async def test_limits_refuse_junk_negatives_and_a_max_below_the_min():
    cog, g = make(min_bet=5, max_bet=50, cooldown=9)
    for values, text in (
        ({"min_bet": "x", "max_bet": "1", "cooldown": "1"}, "plain number"),
        ({"min_bet": "-1", "max_bet": "1", "cooldown": "1"}, "0 or higher"),
        ({"min_bet": "100", "max_bet": "50", "cooldown": "1"}, "below the minimum"),
        ({"min_bet": "1", "max_bet": "1"}, "plain number"),
    ):
        with pytest.raises(PanelError) as err:
            await cog._apply_limits(None, None, values)
        assert text in str(err.value)
    assert (g.store["min_bet"], g.store["max_bet"], g.store["cooldown"]) == (5, 50, 9)


async def test_economy_settings_validate_and_describe_the_burn():
    cog, g = make()
    msg = await cog._apply_economy(None, None, {"rake_pct": "8", "pot_share": "25", "quest_min_wager": "2000"})
    assert (g.store["rake_pct"], g.store["pot_share"], g.store["quest_min_wager"]) == (8, 25, 2000)
    assert "6% of the pot) is burned" in msg
    for values, text in (
        ({"rake_pct": "21", "pot_share": "50", "quest_min_wager": "1"}, "between 0 and 20"),
        ({"rake_pct": "5", "pot_share": "101", "quest_min_wager": "1"}, "between 0 and 100"),
        ({"rake_pct": "5", "pot_share": "50", "quest_min_wager": "0"}, "at least 1"),
        ({"rake_pct": "x", "pot_share": "50", "quest_min_wager": "1"}, "plain number"),
    ):
        with pytest.raises(PanelError) as err:
            await cog._apply_economy(None, None, values)
        assert text in str(err.value)
    assert g.store["rake_pct"] == 8


async def test_side_bets_toggle_and_announce_channel():
    cog, g = make()
    assert "off" in await cog._apply_side_bets(None, None, False) and g.store["side_bets"] is False
    assert "on" in await cog._apply_side_bets(None, None, True)
    chan = SimpleNamespace(id=55, mention="<#55>")
    assert "<#55>" in await cog._apply_announce(None, None, chan) and g.store["announce_channel"] == 55
    await cog._apply_announce(None, None, None)
    assert g.store["announce_channel"] == 0


async def test_quest_floor_is_the_larger_of_min_bet_and_the_quest_floor():
    cog, g = make(min_bet=0, quest_min_wager=1000)
    assert await cog.quest_floor(None) == 1000
    cog, g = make(min_bet=5000, quest_min_wager=1000)
    assert await cog.quest_floor(None) == 5000


async def test_duelset_opens_the_panel_and_version_reports(monkeypatch):
    from duel import duel as module
    opened, sent = {}, []

    async def fake_open(ctx, cog, specs, *, title, intro=""):
        opened.update(title=title, n=len(specs))

    monkeypatch.setattr(module, "open_panel", fake_open)
    await getattr(Duel.duelset, "callback")(object.__new__(Duel), "CTX")
    assert opened == {"title": "Duels", "n": 6}

    class Ctx:
        async def send(self, text, **kw):
            sent.append(text)

    await getattr(Duel.duelset_version, "callback")(SimpleNamespace(__version__=Duel.__version__), Ctx())
    assert sent == [f"Duel v{Duel.__version__}"]


def test_the_old_setter_commands_are_gone():
    for name in ("duelset_mincost", "duelset_maxcost", "duelset_cooldown", "duelset_settings"):
        assert not hasattr(Duel, name), name


# ------------------------------------------------------------------ the fight

async def test_winner_is_paid_minus_the_house_cut_and_no_coin_is_lost(world):
    w = world
    w.round.script = win_for_challenger()
    await fight(w)
    assert w.bank.balances[1] == 1000 - 100 + 190 and w.bank.balances[2] == 900
    assert w.group.store["season"]["pot"] == 5                      # half of the 10 cut
    assert w.group.store["stats"]["burned"] == 5                    # the other half
    assert w.bank.balances[1] + w.bank.balances[2] + 5 + 5 == 2000  # pot + burned account for everything
    assert not w.cog._active and w.group.store["escrow"] == {}
    final = w.channel.sent[0].edits[-1]["embed"]
    assert "190" in final.fields[-2].value or any("190" in f.value for f in final.fields)


async def test_the_fight_record_and_ladder_are_updated(world):
    w = world
    w.round.script = win_for_challenger()
    await fight(w)
    assert w.cog.badge_hits == [(w.channel.guild.id, w.players[1].id, {"Duel wins": 1})]
    a, b = w.cog.config.member(w.players[1]).store, w.cog.config.member(w.players[2]).store
    assert (a["wins"], a["losses"], a["coins_won"], a["streak"], a["best_streak"]) == (1, 0, 90, 1, 1)
    assert (b["wins"], b["losses"], b["coins_lost"], b["streak"]) == (0, 1, 100, 0)
    assert a["rating"] == 1020 and b["rating"] == 980
    assert a["s_id"] == engine.season_key() and a["s_games"] == 1 and "2" in a["recent"]


async def test_a_clash_costs_a_move_but_no_heart_and_both_hands_shrink(world):
    w = world
    w.round.script = [{1: "toss", 2: "toss"}] + win_for_challenger()
    await fight(w)
    log = [f for f in w.channel.sent[0].edits[-1]["embed"].fields if f.name == "Fight log"][0].value
    assert "both played Card Toss, no hit" in log and log.count("hit with") == 2


async def test_out_of_moves_fate_finishes_the_fight(world):
    w = world
    w.round.script = [{1: m, 2: m} for m in ("toss",) * 3 + ("glass",) * 3 + ("hat",) * 3]   # nine ties
    await fight(w)
    log = [f for f in w.channel.sent[0].edits[-1]["embed"].fields if f.name == "Fight log"][0].value
    assert log.count("no hit") == 9 and log.count("fate favored") == 2
    assert w.bank.balances[1] == 1090                                  # the scripted fate gives the challenger both


async def test_a_player_who_does_not_pick_gets_a_random_move(world):
    w = world
    w.round.script = [{1: "toss"}, {1: "toss"}, {1: "toss"}]            # player 2 never locks in
    await fight(w)
    edits = [e["embed"].description for e in w.channel.sent[0].edits if "embed" in e]
    assert any("Random move for: p2" in d for d in edits)
    assert not w.cog._active


async def test_hit_is_decided_by_the_triangle_not_by_who_is_challenger(world):
    w = world
    w.round.script = [{1: "glass", 2: "hat"}] * 2                       # Hat Trick beats Looking Glass
    await fight(w)
    assert w.bank.balances[2] == 1000 - 100 + 190 and w.bank.balances[1] == 900


# ---- the money can't vanish

async def test_cancelled_mid_fight_refunds_both_wagers(world):
    w = world
    calls = {"n": 0}

    async def cancel_on_second_sleep(_):
        calls["n"] += 1
        if calls["n"] == 2:
            raise asyncio.CancelledError

    w.mp.setattr(w.module.asyncio, "sleep", cancel_on_second_sleep)
    w.round.script = win_for_challenger()
    w.cog._lock(1, 2)
    with pytest.raises(asyncio.CancelledError):
        await w.cog.run_duel(w.channel, w.players[1], w.players[2], 100)
    assert w.bank.balances[1] == 1000 and w.bank.balances[2] == 1000
    assert w.group.store["escrow"] == {} and not w.cog._active


async def test_a_crash_inside_the_fight_refunds_both_wagers(world):
    w = world

    def boom(_):
        raise RuntimeError("bug")

    w.mp.setattr(w.module.engine, "random_move", boom)
    w.round.script = [{}]                                               # nobody picks: random_move is called and crashes
    w.cog._lock(1, 2)
    with pytest.raises(RuntimeError):
        await w.cog.run_duel(w.channel, w.players[1], w.players[2], 100)
    assert w.bank.balances[1] == 1000 and w.bank.balances[2] == 1000 and not w.cog._active


async def test_a_second_withdrawal_failing_gives_the_first_wager_back(world):
    w = world
    w.bank.fail_withdraw_for.add(2)
    await fight(w)
    assert w.bank.balances[1] == 1000 and w.bank.balances[2] == 1000
    assert w.group.store["escrow"] == {} and not w.cog._active


async def test_failed_message_edits_do_not_void_the_duel(world):
    w = world
    w.channel.fail_edits = True
    w.round.script = win_for_challenger()
    await fight(w)
    assert w.bank.balances[1] == 1090 and w.bank.balances[2] == 900


async def test_leftover_escrow_from_a_restart_is_refunded_once(world):
    w = world
    w.group.store["escrow"] = {
        "a": {"amount": 100, "taken": [1, 2], "bets": [[3, 0, 40]], "settling": False},
        "b": {"amount": 100, "taken": [1, 2], "bets": [], "settling": True},     # died mid-payout: leave it
    }
    w.cog.bot.get_guild = lambda gid: w.channel.guild
    await w.cog._refund_orphans()
    assert (w.bank.balances[1], w.bank.balances[2], w.bank.balances[3]) == (1100, 1100, 1040)
    assert w.group.store["escrow"] == {}
    await w.cog._refund_orphans()
    assert w.bank.balances[1] == 1100


# ---- the daily quest

async def test_the_quest_needs_the_floor_and_counts_a_pair_once_a_day(world):
    w = world
    w.bank.balances.update({1: 10_000, 2: 10_000})
    w.round.script = win_for_challenger()
    await fight(w, amount=100)                                          # below the 1000 floor
    assert w.cog.hits == []
    w.round.script = win_for_challenger()
    await fight(w, amount=1000)
    assert sorted(w.cog.hits) == [("wonderland_quest", 1, "duel", 1), ("wonderland_quest", 2, "duel", 1)]
    w.cog.hits.clear()
    w.round.script = win_for_challenger()
    await fight(w, amount=1000)                                         # same pair again today
    assert w.cog.hits == []


async def test_repeat_pairings_move_ratings_less(world):
    w = world
    for _ in range(3):
        w.round.script = win_for_challenger()
        await fight(w)
    a = w.cog.config.member(w.players[1]).store
    # +20 for the first game, then the repeat counts half (K 40 * 0.5 at ~even ratings), then nothing
    first = 20
    second = engine.rating_delta(1020, 980, True, 1, 0.5)
    assert a["rating"] == 1000 + first + second and a["games"] == 3
    assert 0 < second < first


# ---- side bets

async def test_side_bets_are_settled_and_the_cut_is_shared(world):
    w = world
    pre = [(3, 0, 50), (4, 1, 30)]

    class Bets(w.views.BetView):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.bets = list(pre)

    w.mp.setattr(w.module, "BetView", Bets)
    await w.cog.config.guild(None).side_bets.set(True)
    w.round.script = win_for_challenger()
    await fight(w)
    # bets were pre-loaded without taking coins (the fake pool only exists for settlement):
    # bettor 3 backed the winner and gets the 50 stake plus the other pool (30) less the 5% cut (1) = 79
    assert w.bank.balances[3] == 1000 + 50 + 29
    assert w.bank.balances[4] == 1000
    assert w.group.store["season"]["pot"] == 5 + 0 and w.group.store["stats"]["bets"] == 2
    summary = w.channel.sent[1].edits[-1]["embed"]
    assert "settled" in summary.title.lower()


async def test_nobody_backing_the_other_side_means_refunds(world):
    w = world

    class Bets(w.views.BetView):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.bets = [(3, 0, 50)]

    w.mp.setattr(w.module, "BetView", Bets)
    await w.cog.config.guild(None).side_bets.set(True)
    w.round.script = win_for_challenger()
    await fight(w)
    assert w.bank.balances[3] == 1000 + 50                              # the stake comes back, nothing is taken


# ---- seasons

async def test_a_new_month_pays_the_pot_to_the_top_three_and_resets(world):
    w = world
    w.group.store["season"] = {"id": "2026-11", "pot": 1000}
    stores = {1: (1300, 9), 2: (1200, 9), 3: (1100, 9), 4: (1500, 2)}    # player 4 played too few duels
    for uid, (rating, games) in stores.items():
        s = w.cog.config.member(w.players[uid]).store
        s.update(rating=rating, s_games=games, s_id="2026-11", games=games)
    w.mp.setattr(engine, "season_key", lambda ts=None: "2026-12")
    await w.cog._maybe_roll_season(w.channel.guild)
    assert (w.bank.balances[1], w.bank.balances[2], w.bank.balances[3], w.bank.balances[4]) == (1500, 1300, 1200, 1000)
    assert w.group.store["season"] == {"id": "2026-12", "pot": 0}
    assert [row[0] for row in w.group.store["last_season"]["top"]] == [1, 2, 3]
    await w.cog._maybe_roll_season(w.channel.guild)                      # a second call the same month pays nothing
    assert w.bank.balances[1] == 1500


async def test_the_first_ever_call_starts_a_season_without_paying(world):
    w = world
    w.group.store["season"] = {"id": "", "pot": 40}
    await w.cog._maybe_roll_season(w.channel.guild)
    assert w.group.store["season"] == {"id": engine.season_key(), "pot": 40}


async def test_unfilled_places_leave_their_share_in_the_pot(world):
    w = world
    w.group.store["season"] = {"id": "2026-11", "pot": 1000}
    s = w.cog.config.member(w.players[1]).store
    s.update(rating=1100, s_games=6, s_id="2026-11")
    w.mp.setattr(engine, "season_key", lambda ts=None: "2026-12")
    await w.cog._maybe_roll_season(w.channel.guild)
    assert w.bank.balances[1] == 1500 and w.group.store["season"]["pot"] == 500


async def test_a_member_is_soft_reset_the_first_time_they_duel_in_a_new_season(world):
    w = world
    s = w.cog.config.member(w.players[1]).store
    s.update(rating=1200, s_id="2026-11", s_games=9, games=9)
    w.round.script = win_for_challenger()
    await fight(w)
    assert s["s_id"] == engine.season_key() and s["s_games"] == 1
    assert s["rating"] == 1100 + engine.rating_delta(1100, 1000, True, 9, 1.0)


async def test_usage_numbers_report_what_happened(world):
    w = world
    w.round.script = win_for_challenger()
    await fight(w)
    w.round.script = win_for_challenger()
    await fight(w, via="open")
    w.round.script = win_for_challenger()
    await fight(w, via="rematch")
    text = await w.cog._apply_usage(w.channel.guild, None, None)
    assert "3 duels, 2 different players" in text and "1 from open challenges" in text and "1 rematches" in text


def test_the_rules_are_a_chart_with_one_line_per_move():
    lines = engine.RULE_CHART.split("\n")
    assert len(lines) == 3 and "," not in engine.RULE_CHART
    for line, move in zip(lines, engine.MOVES):
        assert engine.MOVE_NAME[move] in line and f"beats  {engine.MOVE_ICON[engine.BEATS[move]]} {engine.MOVE_NAME[engine.BEATS[move]]}" in line


async def test_every_pick_screen_carries_the_chart(world):
    w = world
    w.round.script = [{1: "toss", 2: "toss"}] + win_for_challenger()
    await fight(w)
    edits = [e["embed"] for e in w.channel.sent[0].edits if "embed" in e and e["embed"].title.endswith("choose your move!")]
    assert len(edits) == 3
    for embed in edits:
        assert [f.value for f in embed.fields if f.name == "What beats what"] == [engine.RULE_CHART]
    assert "What beats what" in [f.name for f in w.channel.sent[0].kwargs["embed"].fields]


def interrupted_duel(w):
    w.group.store["escrow"]["old"] = dict(amount=100, taken=[1, 2], bets=[[3, 0, 40]], settling=False)
    w.cog.bot.get_guild = lambda gid: w.channel.guild


@pytest.mark.parametrize("reason", ["absent", "limit"])
async def test_recovery_retries_only_unpaid_recipient(world, reason):
    from redbot.core.errors import BalanceTooHigh
    w = world
    interrupted_duel(w)
    if reason == "absent":
        player = w.players.pop(2)
    else:
        async def capped(member, amount):
            if member.id == 2:
                raise BalanceTooHigh(member, 1000, "wc")
            return await w.bank.deposit(member, amount)
        w.mp.setattr(w.module.bank, "deposit_credits", capped)
    await w.cog._refund_orphans()
    assert w.bank.balances == {1: 1100, 2: 1000, 3: 1040, 4: 1000}
    if reason == "absent":
        w.players[2] = player
    else:
        w.mp.setattr(w.module.bank, "deposit_credits", w.bank.deposit)
    await asyncio.gather(w.cog._refund_orphans(), w.cog._refund_orphans())
    assert w.bank.balances == {1: 1100, 2: 1100, 3: 1040, 4: 1000}
    assert not w.group.store["escrow"]


async def test_recovery_interrupted_credit_does_not_repeat_or_lose_later_refunds(world):
    w = world
    interrupted_duel(w)
    async def interrupted(member, amount):
        await w.bank.deposit(member, amount)
        if member.id == 2:
            raise asyncio.CancelledError
    w.mp.setattr(w.module.bank, "deposit_credits", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await w.cog._refund_orphans()
    w.mp.setattr(w.module.bank, "deposit_credits", w.bank.deposit)
    await w.cog._refund_orphans()
    await w.cog._refund_orphans()
    assert w.bank.balances == {1: 1100, 2: 1100, 3: 1040, 4: 1000}
    assert len(w.group.store["bank_reviews"]) == 1


async def test_recovery_ignores_live_fight(world):
    w = world
    w.cog.bot.get_guild = lambda gid: w.channel.guild
    async def scan(_):
        await w.cog._refund_orphans()
    w.mp.setattr(w.module.asyncio, "sleep", scan)
    w.round.script = win_for_challenger()
    await fight(w)
    assert w.bank.balances[1] == 1090 and w.bank.balances[2] == 900


async def test_recovery_uncertain_second_debit_is_recorded(world):
    w = world
    async def interrupted(member, amount):
        await w.bank.withdraw(member, amount)
        if member.id == 2:
            raise asyncio.CancelledError
    w.mp.setattr(w.module.bank, "withdraw_credits", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await fight(w)
    assert w.bank.balances[1] == 1000 and w.bank.balances[2] == 900
    assert w.group.store.get("bank_reviews")


async def test_recovery_keeps_legacy_partial_payment_for_review(world):
    w = world
    interrupted_duel(w)
    w.group.store["escrow"]["old"]["settling"] = True
    await w.cog._refund_orphans()
    assert set(w.bank.balances.values()) == {1000}
    assert w.group.store.get("bank_reviews")


async def test_recovery_missing_side_winner_gets_payout_not_refund(world):
    w = world
    w.cog.bot.get_guild = lambda gid: w.channel.guild
    class Bets(w.views.BetView):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.bets = [(3, 0, 50), (4, 1, 30)]
    w.mp.setattr(w.module, "BetView", Bets)
    await w.group.side_bets.set(True)
    player = w.players.pop(3)
    w.round.script = win_for_challenger()
    await fight(w)
    w.players[3] = player
    await w.cog._refund_orphans()
    assert w.bank.balances == {1: 1090, 2: 900, 3: 1079, 4: 1000}


async def test_recovery_lost_config_ack_after_refund(world):
    w = world
    interrupted_duel(w)
    original = w.group.escrow.set
    lost = False

    async def persist(value):
        nonlocal lost
        if w.bank.balances[1] == 1100 and not lost:
            lost = True
            raise OSError("interrupted Config write")
        await original(copy.deepcopy(value))

    w.mp.setattr(w.group.escrow, "set", persist)
    await w.cog._refund_orphans()
    await w.cog._refund_orphans()
    assert lost and w.bank.balances == {1: 1100, 2: 1100, 3: 1040, 4: 1000}
    assert len(w.group.store["bank_reviews"]) == 1
