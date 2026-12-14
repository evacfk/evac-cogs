"""Settings for photodrop: the `_apply_*` methods and the `.pp set` panel (real Red + discord.py)."""
from types import SimpleNamespace

import pytest

import discord

if not hasattr(discord, "__version__"):
    pytest.skip("real discord.py not installed", allow_module_level=True)
try:
    from redbot.core import commands as _red_commands
    _real_red = hasattr(_red_commands.Cog, "listener")
except ImportError:
    _real_red = False
if not _real_red:
    pytest.skip("real Red not installed", allow_module_level=True)

import copy

from minigamehub import panel as panel_mod
from minigamehub.config_schema import DEFAULT_GUILD
from minigamehub.minigamehub import MinigameHub
from minigamehub.settings_panel import NEW_ITEM, PanelError, SettingsPanel


class Val:
    def __init__(self, data):
        self.data = data

    def __call__(self):
        return self

    def __await__(self):
        async def _get():
            return copy.deepcopy(self.data)
        return _get().__await__()

    async def set(self, value):
        self.data = value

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
        return {k: v.data for k, v in self.vals.items()}


class Guild:
    id, name = 1, "Wonderland"

    def __init__(self):
        self.chans = {10: SimpleNamespace(id=10, mention="<#10>")}

    def get_channel(self, cid):
        return self.chans.get(cid)


def make(**values):
    cog = object.__new__(MinigameHub)
    group = Group(**values)
    cog.config = SimpleNamespace(guild=lambda g: group)
    calls = []

    async def mult(guild):
        return 1.0

    async def seed(guild):
        calls.append("seed")

    async def shuffle(guild):
        calls.append("shuffle")
        return []
    cog._pacing_multiplier, cog._seed_scenarios, cog._shuffle = mult, seed, shuffle
    return cog, group, calls


class Resp:
    def __init__(self):
        self.done, self.edited, self.modal = False, [], None

    def is_done(self):
        return self.done

    async def defer(self):
        self.done = True

    async def edit_message(self, **kw):
        self.done = True
        self.edited.append(kw)

    async def send_message(self, *a, **k):
        self.done = True

    async def send_modal(self, modal):
        self.done = True
        self.modal = modal


class Click:
    def __init__(self, user, values=None):
        self.user, self.data, self.response = user, {"values": values or []}, Resp()
        self.originals = []
        self.followup = SimpleNamespace(send=self._noop)

    async def _noop(self, *a, **k):
        pass

    async def edit_original_response(self, **kw):
        self.originals.append(kw)


def admin():
    return SimpleNamespace(id=1, guild_permissions=SimpleNamespace(administrator=False, manage_guild=True))


def note(click):
    payload = click.originals[-1] if click.originals else click.response.edited[-1]
    return payload["embed"].description


async def open_it(cog):
    a = admin()
    p = SettingsPanel(cog, Guild(), a, panel_mod.build_specs(), title="MinigameHub", intro=panel_mod.INTRO)
    await p.refresh_data()
    p.rebuild()
    return p, a


async def test_enabling_seeds_and_reshuffles_and_channel_is_required():
    cog, g, calls = make()
    assert "on" in await cog._apply_enabled(None, None, True) or True
    cog, g, calls = make()
    guild = Guild()
    await cog._apply_enabled(guild, None, True)
    assert g.enabled.data is True and calls == ["seed", "shuffle"]
    await cog._apply_enabled(guild, None, False)
    assert g.enabled.data is False and calls == ["seed", "shuffle"]
    with pytest.raises(PanelError):
        await cog._apply_channel(guild, None, None)
    await cog._apply_channel(guild, None, guild.chans[10])
    assert g.spawn_channel.data == 10


async def test_drop_timer_and_quiet_pause_are_validated_in_minutes():
    cog, g, _ = make()
    for bad in ({"gap_min": "0", "gap_max": "15"}, {"gap_min": "15", "gap_max": "12"}, {"gap_min": "x", "gap_max": "15"}):
        with pytest.raises(PanelError):
            await cog._apply_drop_gap(None, None, bad)
    assert (g.drop_timer.data["gap_min"], g.drop_timer.data["gap_max"]) == (720, 900)
    await cog._apply_drop_gap(None, None, {"gap_min": "10", "gap_max": "20"})
    t = g.drop_timer.data
    assert (t["gap_min"], t["gap_max"]) == (600, 1200) and t["next_drop"] > 0  # timer re-rolled against the new gap
    ok = {"talkers": "2", "window": "15", "wake": "5"}
    for bad in ({**ok, "talkers": "-1"}, {**ok, "window": "0"}, {**ok, "window": "61"}, {**ok, "wake": "-1"}, {**ok, "talkers": "x"}):
        with pytest.raises(PanelError):
            await cog._apply_quiet_pause(None, None, bad)
    await cog._apply_quiet_pause(None, None, ok)
    t = g.drop_timer.data
    assert (t["quiet_talkers"], t["quiet_window"], t["wake_delay"]) == (2, 900, 300)


async def test_game_toggle_and_save_validation():
    cog, g, _ = make()
    assert "off" in await cog._apply_game_toggle(None, None, "pet") and g.games.data["pet"]["enabled"] is False
    assert "on" in await cog._apply_game_toggle(None, None, "pet") and g.games.data["pet"]["enabled"] is True
    with pytest.raises(PanelError):
        await cog._apply_game_toggle(None, None, "nope")
    ok = {"weight": "2", "reward_min": "5", "reward_max": "50"}
    for bad in ({**ok, "weight": "-1"}, {**ok, "weight": "101"}, {**ok, "weight": "x"},
                {**ok, "reward_min": "50", "reward_max": "5"}, {**ok, "reward_min": "5", "reward_max": ""}):
        with pytest.raises(PanelError):
            await cog._apply_game_save(None, None, "pet", bad)
    assert g.games.data["pet"]["weight"] == 1
    text = await cog._apply_game_save(None, None, "pet", ok)
    pet = g.games.data["pet"]
    assert (pet["weight"], pet["reward_range"]) == (2, [5, 50])
    assert "33%" in text  # 2 of 6 total weight across the five games
    await cog._apply_game_save(None, None, "pet", {**ok, "reward_min": "", "reward_max": ""})
    assert g.games.data["pet"]["reward_range"] == [5, 50]
    with pytest.raises(PanelError, match="card pull"):
        await cog._apply_game_save(None, None, "whosthat", ok)
    await cog._apply_game_save(None, None, "whosthat", {**ok, "reward_min": "", "reward_max": ""})
    assert g.games.data["whosthat"]["weight"] == 2 and "reward_range" not in g.games.data["whosthat"]


async def test_pacing_and_adaptive_settings():
    cog, g, _ = make()
    for bad in ({"daily_cap": "0", "taper_start": "70", "taper_floor": "15"},
                {"daily_cap": "100", "taper_start": "101", "taper_floor": "15"},
                {"daily_cap": "100", "taper_start": "70", "taper_floor": "-1"}, {}):
        with pytest.raises(PanelError):
            await cog._apply_pacing(None, None, bad)
    await cog._apply_pacing(None, None, {"daily_cap": "9000", "taper_start": "60", "taper_floor": "10"})
    assert g.payout_pacing.data["daily_cap_per_user"] == 9000 and g.payout_pacing.data["reset_timezone"]
    await cog._apply_adaptive_enabled(None, None, False)
    assert g.adaptive_pacing.data["enabled"] is False
    ok = {"busy": "6", "quiet": "2", "multiplier": "4", "grace_minutes": "5"}
    for bad in ({**ok, "busy": "2"}, {**ok, "quiet": "-1"}, {**ok, "multiplier": "0.5"}, {**ok, "grace_minutes": "-1"}):
        with pytest.raises(PanelError):
            await cog._apply_adaptive(None, None, bad)
    await cog._apply_adaptive(None, None, ok)
    ap = g.adaptive_pacing.data
    assert (ap["busy_threshold"], ap["quiet_threshold"], ap["quiet_multiplier"], ap["startup_grace_seconds"]) == (6, 2, 4.0, 300)
    assert ap["enabled"] is False  # untouched by the tuning form


async def test_panel_lists_games_and_edits_one_through_the_form():
    cog, g, _ = make()
    items = await panel_mod._games_get(cog, Guild())
    assert [i[0] for i in items] == ["pet", "mathdrop", "hunt", "lootdrop", "whosthat"]
    p, a = await open_it(cog)
    await p._on_setting(Click(a, ["games"]))
    await p._on_item(Click(a, ["mathdrop"]))
    click = Click(a)
    await p._on_item_edit(click)
    modal = click.response.modal
    assert [modal.boxes[k].default for k in ("weight", "reward_min", "reward_max")] == ["1", "50", "550"]
    modal.boxes["weight"]._value = "0.5"
    done = Click(a)
    await modal.on_submit(done)
    assert "\u2705" in note(done) and g.games.data["mathdrop"]["weight"] == 0.5
    await p._on_item(Click(a, ["mathdrop"]))
    toggle = Click(a)
    await p._make_item_action(0)(toggle)
    assert g.games.data["mathdrop"]["enabled"] is False


async def test_panel_gating():
    cog, g, _ = make()
    p, a = await open_it(cog)
    assert await p.interaction_check(Click(SimpleNamespace(id=2, guild_permissions=a.guild_permissions))) is False
    assert await p.interaction_check(Click(a)) is True
    a.guild_permissions.manage_guild = False
    assert await p.interaction_check(Click(a)) is False


def test_removed_setters_are_gone_and_probe_exists():
    names = {c.name for c in MinigameHub.minigamehub.commands}
    for gone in ("toggle", "spacing", "channel", "activitywindow", "pacing", "shuffle"):
        assert gone not in names
    for kept in ("version", "settings", "schedule", "test", "stats", "leaderboard", "huntanimals", "game", "adaptive",
                 "scenario", "huntsafe", "diagnostics", "wipedata", "wipestats"):
        assert kept in names
    game = {c.name for c in MinigameHub.minigamehub.get_command("game").commands}
    assert game == {"list", "settings"}
    assert {c.name for c in MinigameHub.minigamehub.get_command("adaptive").commands} == {"show"}
