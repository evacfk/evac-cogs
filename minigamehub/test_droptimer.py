"""The shared drop timer and quiet-room pause (2026-12): one clock for every game, nothing while the room is quiet."""
import asyncio
import copy
import random
from types import SimpleNamespace

import pytest

from minigamehub import droptimer, migrations
from minigamehub.config_schema import DEFAULT_GUILD
from minigamehub.constants import GAME_KEYS

TIMER = dict(droptimer.DEFAULT_TIMER)


def games(**weights):
    return {k: {"enabled": True, "weight": weights.get(k, 1)} for k in GAME_KEYS}


# -- pure helpers ---------------------------------------------------------- #

def test_defaults_are_twelve_to_fifteen_minutes_and_pause_at_one_talker_over_ten():
    assert (TIMER["gap_min"], TIMER["gap_max"]) == (720, 900)
    assert (TIMER["quiet_talkers"], TIMER["quiet_window"]) == (1, 600)
    assert DEFAULT_GUILD["drop_timer"] == TIMER


def test_gap_stays_in_range_and_stretches_with_pacing():
    rng = random.Random(1)
    gaps = [droptimer.roll_gap(TIMER, 1.0, rng) for _ in range(500)]
    assert 720 <= min(gaps) and max(gaps) <= 900
    slow = [droptimer.roll_gap(TIMER, 3.0, rng) for _ in range(500)]
    assert 2160 <= min(slow) and max(slow) <= 2700
    assert 720 <= droptimer.roll_gap(TIMER, 0.2, rng) <= 900  # never faster than the busy gap


def test_quiet_means_one_talker_or_fewer():
    assert droptimer.is_quiet(0, TIMER) and droptimer.is_quiet(1, TIMER)
    assert not droptimer.is_quiet(2, TIMER)


def test_wake_delay_only_pushes_the_drop_later():
    assert droptimer.after_wake(0, 1000, TIMER) == 1180
    assert droptimer.after_wake(5000, 1000, TIMER) == 5000


def test_pick_never_repeats_and_follows_weight():
    rng = random.Random(7)
    g = games(pet=3, mathdrop=1, hunt=0)
    picks = [droptimer.pick_game(g, GAME_KEYS, "lootdrop", rng) for _ in range(4000)]
    assert "lootdrop" not in picks and "hunt" not in picks  # last game and weight-0 game are skipped
    assert 0.55 < picks.count("pet") / len(picks) < 0.65  # 3 of 5 (pet 3, mathdrop 1, whosthat 1)
    only = {k: {"enabled": k == "pet", "weight": 1} for k in GAME_KEYS}
    assert droptimer.pick_game(only, GAME_KEYS, "pet", rng) == "pet"  # the only game may repeat
    assert droptimer.pick_game({k: {"enabled": False} for k in GAME_KEYS}, GAME_KEYS, None, rng) is None


def test_chance_table():
    table = droptimer.chance_table(games(pet=2), GAME_KEYS)
    assert set(table) == set(GAME_KEYS) and round(table["pet"]) == 33 and round(table["whosthat"]) == 17


def test_old_per_game_timers_become_weights():
    saved = {
        "pet": {"enabled": True, "min_frequency": 1500, "max_frequency": 4500, "next_spawn": 9, "adaptive_pacing": True},
        "mathdrop": {"enabled": True, "min_frequency": 3000, "max_frequency": 9000, "next_spawn": 9},  # admin made it rarer
        "hunt": {"enabled": False, "min_frequency": 750, "max_frequency": 2250},                      # and this one commoner
        "lootdrop": {"enabled": True, "weight": 2},                                                   # already migrated
    }
    assert migrations.move_to_shared_timer(saved) is True
    assert saved == {"pet": {"enabled": True, "weight": 1.0}, "mathdrop": {"enabled": True, "weight": 0.5},
                     "hunt": {"enabled": False, "weight": 2.0}, "lootdrop": {"enabled": True, "weight": 2}}
    assert migrations.move_to_shared_timer(saved) is False


# -- the scheduler tick (real Red) ----------------------------------------- #

try:
    from minigamehub.minigamehub import MinigameHub
except ImportError:
    MinigameHub = None
needs_red = pytest.mark.skipif(MinigameHub is None, reason="Red isn't installed here")


class Val:
    def __init__(self, data):
        self.data = data

    def __call__(self):
        return self

    def __await__(self):
        async def get():
            return copy.deepcopy(self.data)
        return get().__await__()

    async def set(self, value):
        self.data = value

    async def set_raw(self, key, value):
        self.data[key] = value

    async def __aenter__(self):
        return self.data

    async def __aexit__(self, *exc):
        return False


class Group:
    def __init__(self, **values):
        self.vals = {k: Val(copy.deepcopy(v)) for k, v in {**DEFAULT_GUILD, **values}.items()}
        for k, v in self.vals.items():
            setattr(self, k, v)

    async def all(self):
        return {k: copy.deepcopy(v.data) for k, v in self.vals.items()}


class Tracker:
    def __init__(self):
        import time
        self.talkers = 0
        self.last_message_at = time.time()  # someone posted just now

    def talkers_within(self, seconds, now=None):
        return self.talkers


def make_cog(next_drop=0):
    cog = object.__new__(MinigameHub)
    group = Group(enabled=True, spawn_channel=10)
    group.drop_timer.data["next_drop"] = next_drop
    games_conf = group.games.data
    for k in GAME_KEYS:
        games_conf[k] = {"enabled": True, "weight": 1}
    cog.config = SimpleNamespace(guild=lambda g: group)
    cog.active_game, cog._quiet, cog._seeded_guilds = {}, {}, {1}
    tracker = Tracker()
    cog._get_tracker = lambda guild: tracker
    started = []

    async def log_spawn(guild, key, mult):
        pass

    async def mult(guild):
        return 1.0

    async def run_game(guild, channel, key, conf):
        started.append(key)
    cog._log_spawn, cog._pacing_multiplier, cog._run_game = log_spawn, mult, run_game
    cog.bot = SimpleNamespace(loop=SimpleNamespace(create_task=lambda coro: asyncio.ensure_future(coro)))
    guild = SimpleNamespace(id=1, get_channel=lambda cid: SimpleNamespace(id=cid))
    return cog, group, tracker, started, guild


@needs_red
async def test_nothing_drops_while_quiet_even_when_overdue():
    cog, group, tracker, started, guild = make_cog(next_drop=0)
    for talkers in (0, 1):
        tracker.talkers = talkers
        await cog._tick_guild(guild)
    await asyncio.sleep(0)
    assert started == [] and cog._quiet[1] is True


@needs_red
async def test_waking_up_waits_out_the_delay_then_drops_once():
    cog, group, tracker, started, guild = make_cog(next_drop=0)
    tracker.talkers = 3
    await cog._tick_guild(guild)  # first busy tick after quiet (or after a reload): push the drop back
    await asyncio.sleep(0)
    assert started == [] and group.drop_timer.data["next_drop"] > 0
    group.drop_timer.data["next_drop"] = 0  # the wake delay has passed
    await cog._tick_guild(guild)
    await asyncio.sleep(0)
    assert len(started) == 1 and group.last_game.data == started[0]
    await cog._tick_guild(guild)  # slot still claimed: no second game
    await asyncio.sleep(0)
    assert len(started) == 1


@needs_red
async def test_one_clock_for_every_game():
    cog, group, tracker, started, guild = make_cog(next_drop=10**12)  # next drop far away
    cog._quiet[1] = False
    tracker.talkers = 8
    await cog._tick_guild(guild)
    await asyncio.sleep(0)
    assert started == []  # no game has a timer of its own that could fire early


@needs_red
async def test_after_a_game_the_next_drop_is_a_fresh_gap():
    import time
    cog, group, tracker, started, guild = make_cog()
    before = time.time()
    when = await MinigameHub._roll_next_drop(cog, guild)
    assert before + 720 <= when <= time.time() + 900


@needs_red
def test_tracker_counts_talkers_over_the_quiet_window():
    from minigamehub.activity import ActivityTracker
    t = ActivityTracker(None, SimpleNamespace(id=1))
    now = 100_000.0
    t._recent_authors.extend([(now - 900, 1), (now - 500, 2), (now - 60, 3), (now - 30, 3)])
    assert t.talkers_within(600, now) == 2   # 2 and 3 in the last 10 min
    assert t.talkers_within(300, now) == 1   # only 3 in the last 5 min
    assert t.talkers_within(1200, now) == 3
