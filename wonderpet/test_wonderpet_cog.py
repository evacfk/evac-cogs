"""Behaviour tests for WonderPet against fakes (redbot faked, discord real or stubbed).

Proves: card posting, once-a-day care limits, treats charging the bank, hatching, the warning ladder
(each level announced once, pings only on the serious ones), loss -> memorial -> new egg, daily repost,
restart forgiveness, staff-only commands and server-life reactions. It does NOT prove live Discord
behaviour (real buttons, select menus, attachments, permissions).
"""
import asyncio
import importlib
import sys
import types
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from wonderpet import _testkit as tk

LA = ZoneInfo("America/Los_Angeles")
T0 = datetime(2026, 10, 10, 12, 0, tzinfo=LA).timestamp()   # Saturday noon, after the 9am daily post
H = 3600
STAFF = 1556159237451681803


@pytest.fixture
def mod(monkeypatch, tmp_path):
    tk.install(monkeypatch, data_path=tmp_path)
    tk.install_ui(monkeypatch)
    for name in ("wonderpet.wonderpet", "wonderpet.embeds"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    m = importlib.import_module("wonderpet.wonderpet")
    yield m
    for name in ("wonderpet.wonderpet", "wonderpet.embeds"):
        sys.modules.pop(name, None)


GUILD = types.SimpleNamespace(id=1)   # same id the fake guild uses


class Member:
    def __init__(self, uid, roles=()):
        self.id, self.bot, self.roles, self.guild = uid, False, list(roles), GUILD

    @property
    def mention(self):
        return f"<@{self.id}>"


class Interaction:
    def __init__(self, guild, member):
        self.guild, self.user = guild, member
        self.sent = []
        outer = self

        class Resp:
            async def send_message(self, text=None, **kw):
                outer.sent.append((text, kw))

        self.response = Resp()

    @property
    def text(self):
        return self.sent[-1][0]


class PetGuild(tk.FakeGuild):
    pass


@pytest.fixture
async def env(mod):  # async: real discord.py Views need a running loop
    g = PetGuild()
    chan = g.add_channel(100, "cuddle")
    ping = g.add_role(900, "Pet Watch")
    bank = tk.FakeBank()
    bot = tk.FakeBot(g)
    bot.add_view = lambda v: None
    bot.is_owner = lambda m: _false()
    mod.bank = bank
    cog = mod.WonderPet(bot)
    cog.render_delay = 0
    clock = types.SimpleNamespace(t=T0)
    cog._now = lambda: clock.t
    e = types.SimpleNamespace(mod=mod, cog=cog, guild=g, chan=chan, ping=ping, bank=bank, clock=clock)
    return e


async def _false():
    return False


async def _setup(env, pet_stage=None):
    gconf = env.cog.config.guild(env.guild)
    await gconf.channel_id.set(env.chan.id)
    await gconf.ping_role_id.set(env.ping.id)
    s = await gconf.all()
    await env.cog._new_egg(env.guild, s, env.clock.t, announce=False)
    if pet_stage:
        pet = await gconf.pet()
        pet["stage"] = pet_stage
        await gconf.pet.set(pet)


async def _pet(env):
    return await env.cog.config.guild(env.guild).pet()


async def _settle():
    await asyncio.sleep(0)
    await asyncio.sleep(0)


def texts(env):
    return [m.content for m in env.chan.sent if m.content]


async def test_newegg_posts_one_card_with_buttons(env):
    await _setup(env)
    cards = [m for m in env.chan.sent if m.embed is not None]
    assert len(cards) == 1 and cards[0].kw["view"] is env.cog.view
    s = await env.cog.config.guild(env.guild).all()
    assert s["card_message_id"] == cards[0].id and s["pet"]["stage"] == "egg"


async def test_each_member_gets_one_free_care_a_day_of_their_choice(env):
    await _setup(env, "baby")
    a, b = Member(1), Member(2)
    ia = Interaction(env.guild, a)
    await env.cog.handle_action(ia, "feed")
    assert "fed" in ia.text and "hunger" in ia.text and " to " in ia.text   # shows the meter that moved
    await env.cog.handle_action(ia, "feed")
    assert "already used your free care" in ia.text
    await env.cog.handle_action(ia, "play")          # a different action is NOT available any more
    assert "already used your free care" in ia.text and "played" not in ia.text.split("(")[0]
    ib = Interaction(env.guild, b)
    await env.cog.handle_action(ib, "play")          # another member gets their own pick
    assert "played" in ib.text
    pet = await _pet(env)
    assert pet["carers"] == {"1": 1, "2": 1}
    assert [(e, a[1:]) for e, *a in getattr(env.cog.bot, "dispatched", []) if e == "wonderland_quest"] == [("wonderland_quest", ["pet", 1])] * 2   # refused cares don't count
    week = (await env.cog.config.guild(env.guild).all())["week_carers"]
    assert list(week.values()) == [{"1": 1, "2": 1}]
    env.clock.t += 24 * H                             # tomorrow it resets
    await env.cog.handle_action(ia, "play")
    assert "played" in ia.text


async def test_treats_still_work_after_the_free_care_is_used(env):
    await _setup(env, "baby")
    m = Member(5)
    env.bank.balances[5] = 10_000
    await env.cog.handle_action(Interaction(env.guild, m), "feed")
    ia = Interaction(env.guild, m)
    await env.cog.handle_treat(ia, "toy")
    assert env.bank.withdrawals[-1] == (5, 10000)


async def test_card_redraw_is_batched_not_per_click(env):
    await _setup(env, "baby")
    card = [m for m in env.chan.sent if m.embed is not None][0]
    edits = []
    orig = card.edit

    async def spy(**kw):
        edits.append(kw)
        await orig(**kw)

    card.edit = spy
    for uid in range(1, 6):
        await env.cog.handle_action(Interaction(env.guild, Member(uid)), "feed")
    await _settle()
    await asyncio.sleep(0.01)
    assert 1 <= len(edits) <= 2


async def test_egg_hatches_after_enough_love_and_time(env):
    await _setup(env)
    for uid in range(1, 7):
        await env.cog.handle_action(Interaction(env.guild, Member(uid)), "feed")
    assert (await _pet(env))["stage"] == "egg"        # six taps but it is brand new
    env.clock.t += 13 * H
    await env.cog.handle_action(Interaction(env.guild, Member(99)), "play")
    pet = await _pet(env)
    assert pet["stage"] == "baby"
    assert any("hatched" in t for t in texts(env))


async def test_treat_costs_coins_and_boosts_more_than_free_care(env):
    await _setup(env, "baby")
    m = Member(5)
    env.bank.balances[5] = 50_000
    pet = await _pet(env)
    pet["hunger"] = 10.0
    await env.cog.config.guild(env.guild).pet.set(pet)
    ia = Interaction(env.guild, m)
    await env.cog.handle_treat(ia, "snack")
    assert env.bank.withdrawals == [(5, 10000)] and (await _pet(env))["hunger"] == 40.0
    await env.cog.handle_treat(ia, "feast")        # 40,000 needed, exactly 40,000 left: allowed
    assert env.bank.withdrawals[-1] == (5, 40000) and (await _pet(env))["clean"] >= 80


async def test_treat_refused_without_funds_and_changes_nothing(env):
    await _setup(env, "baby")
    ia = Interaction(env.guild, Member(5))
    before = await _pet(env)
    await env.cog.handle_treat(ia, "snack")
    assert "need" in ia.text and env.bank.withdrawals == []
    after = await _pet(env)
    assert after["care_points"] == before["care_points"]
    assert (await env.cog.config.member(Member(5)).daily()) == {}   # nothing was recorded for the failed purchase


async def test_treat_daily_cap_and_not_for_eggs(env):
    await _setup(env)
    ia = Interaction(env.guild, Member(5))
    env.bank.balances[5] = 100_000
    await env.cog.handle_treat(ia, "snack")
    assert "aren't available" in ia.text and env.bank.withdrawals == []
    pet = await _pet(env)
    pet["stage"] = "baby"
    await env.cog.config.guild(env.guild).pet.set(pet)
    for _ in range(2):                                  # default cap is 2 a day
        await env.cog.handle_treat(ia, "snack")
    assert len(env.bank.withdrawals) == 2
    await env.cog.handle_treat(ia, "snack")
    assert "already" in ia.text and len(env.bank.withdrawals) == 2


async def test_warning_ladder_announces_each_level_once_and_pings_only_serious(env):
    await _setup(env, "baby")
    pet = await _pet(env)
    pet.update(hunger=100.0, happy=100.0, clean=100.0, last_tick_ts=env.clock.t)
    await env.cog.config.guild(env.guild).pet.set(pet)
    for _ in range(120):                      # a long quiet stretch, ticking every simulated hour
        env.clock.t += H
        await env.cog._tick(env.guild, env.clock.t)
    said = texts(env)
    pings = [t for t in said if t.startswith("<@&900>")]
    assert sum("feeling" in t for t in said) == 1                       # worried: once, no ping
    assert not any("feeling" in t for t in pings)
    assert len(pings) == 3                                              # sick, critical, final
    assert sum("passed away" in t or "ran away" in t for t in said) == 1
    s = await env.cog.config.guild(env.guild).all()
    assert not s["pet"] and s["history"][-1]["end"] in ("died", "ran_away")
    assert s["card_message_id"] is None
    assert [m for m in env.chan.sent if m.embed is not None and not m.deleted] == []


async def test_new_egg_arrives_a_day_after_losing_the_pet(env):
    await _setup(env, "baby")
    pet = await _pet(env)
    pet.update(hunger=0.0, happy=0.0, clean=0.0, neglect_hours=71.5, weak="hunger", last_tick_ts=env.clock.t)
    await env.cog.config.guild(env.guild).pet.set(pet)
    env.clock.t += H
    await env.cog._tick(env.guild, env.clock.t)
    assert not (await _pet(env))
    env.clock.t += 23 * H
    await env.cog._tick(env.guild, env.clock.t)
    assert not (await _pet(env))
    env.clock.t += 2 * H
    await env.cog._tick(env.guild, env.clock.t)
    pet = await _pet(env)
    assert pet and pet["stage"] == "egg" and pet["id"] == 2
    assert any("new egg" in t for t in texts(env))


async def test_a_restart_gap_does_not_hurt_the_pet(env):
    await _setup(env, "baby")
    pet = await _pet(env)
    pet.update(hunger=100.0, happy=100.0, clean=100.0, last_tick_ts=env.clock.t)
    await env.cog.config.guild(env.guild).pet.set(pet)
    env.clock.t += 5 * 24 * H                 # bot was down for five days
    await env.cog._tick(env.guild, env.clock.t)
    pet = await _pet(env)
    assert pet["alive"] and pet["neglect_hours"] == 0 and pet["hunger"] > 80


async def test_card_is_reposted_fresh_once_a_day_after_the_hour(env):
    await _setup(env, "baby")
    gconf = env.cog.config.guild(env.guild)
    old = (await gconf.all())["card_message_id"]
    env.clock.t += 24 * H                     # next day, noon: past the 9am hour
    await env.cog._tick(env.guild, env.clock.t)
    new = (await gconf.all())["card_message_id"]
    assert new != old and [m for m in env.chan.sent if m.id == old][0].deleted
    await env.cog._tick(env.guild, env.clock.t + 600)
    assert (await gconf.all())["card_message_id"] == new      # same day: no second repost


async def test_before_the_daily_hour_the_card_is_only_edited(env):
    await _setup(env, "baby")
    gconf = env.cog.config.guild(env.guild)
    old = (await gconf.all())["card_message_id"]
    early = datetime(2026, 10, 11, 7, 0, tzinfo=LA).timestamp()
    await env.cog._tick(env.guild, early)
    assert (await gconf.all())["card_message_id"] == old


async def test_only_staff_can_change_things(env):
    await _setup(env, "baby")
    sent = []

    class Ctx:
        guild = env.guild

        def __init__(self, author):
            self.author, self.sent = author, sent

        async def send(self, text=None, **kw):
            sent.append(text)

    fn = getattr(env.mod.WonderPet.pet_name, "callback", env.mod.WonderPet.pet_name)
    before = (await env.cog.config.guild(env.guild).pet())["name"]
    await fn(env.cog, Ctx(Member(1)), name="Zed")
    assert "Only Staff" in sent[-1] and (await env.cog.config.guild(env.guild).pet())["name"] == before
    staff = Member(2, roles=[types.SimpleNamespace(id=STAFF)])
    await fn(env.cog, Ctx(staff), name="Zed")
    assert (await env.cog.config.guild(env.guild).pet())["name"] == "Zed"


async def test_newegg_needs_confirmation_when_a_pet_is_alive(env):
    await _setup(env, "baby")
    sent = []
    staff = Member(2, roles=[types.SimpleNamespace(id=STAFF)])

    class Ctx:
        guild, author = env.guild, staff

        async def send(self, text=None, **kw):
            sent.append(text)

    fn = getattr(env.mod.WonderPet.pet_newegg, "callback", env.mod.WonderPet.pet_newegg)
    await fn(env.cog, Ctx(), "")
    assert "confirm" in sent[-1] and (await _pet(env))["stage"] == "baby"
    await fn(env.cog, Ctx(), "confirm")
    s = await env.cog.config.guild(env.guild).all()
    assert s["pet"]["stage"] == "egg" and s["history"][-1]["end"] == "replaced"


async def test_server_life_reactions_are_rate_limited_and_cheer_the_pet_up(env):
    await _setup(env, "baby")
    pet = await _pet(env)
    pet["happy"] = 50.0
    await env.cog.config.guild(env.guild).pet.set(pet)
    await env.cog.on_wonder_birthday(env.guild, [Member(7)])
    assert (await _pet(env))["happy"] == 55.0 and any("birthday" in t for t in texts(env))
    n = len(texts(env))
    await env.cog.on_wonder_anniversary(env.guild, [Member(8)])
    assert len(texts(env)) == n                              # within three hours: stays quiet
    env.clock.t += 4 * H
    await env.cog.on_wonder_event_start(env.guild, "Movie Night")
    assert any("Movie Night" in t for t in texts(env))


async def test_eggs_ignore_server_life(env):
    await _setup(env)
    await env.cog.on_wonder_birthday(env.guild, [Member(7)])
    assert not any("birthday" in t for t in texts(env))


async def test_data_deletion_removes_a_user_everywhere(env):
    await _setup(env, "baby")
    await env.cog.handle_action(Interaction(env.guild, Member(5)), "feed")
    await env.cog.red_delete_data_for_user(requester="user", user_id=5)
    s = await env.cog.config.guild(env.guild).all()
    assert s["pet"]["carers"] == {} and all("5" not in w for w in s["week_carers"].values())


async def test_card_embed_shows_weekly_carers_and_time_left(env):
    await _setup(env, "baby")
    await env.cog.handle_action(Interaction(env.guild, Member(5)), "feed")
    s = await env.cog.config.guild(env.guild).all()
    embed, file = await env.cog._card(env.guild, s, env.clock.t)
    fields = {f.name: f.value for f in embed.fields}
    assert "<@5>" in fields["Top carers this week"] and file is None
    s["pet"].update(neglect_hours=40.0, warn_level=3)
    s["pet"].update(hunger=5.0, happy=5.0, clean=5.0)
    embed, _ = await env.cog._card(env.guild, s, env.clock.t)
    assert any("Time left" in f.name for f in embed.fields)


async def test_streak_grows_on_consecutive_days_resets_after_a_gap_and_shows_in_me(env):
    await _setup(env, "baby")
    m = Member(8)
    ia = Interaction(env.guild, m)
    await env.cog.handle_action(ia, "feed")
    assert "streak" not in ia.text                      # day one: nothing to brag about yet
    env.clock.t += 24 * H
    await env.cog.handle_action(ia, "play")
    assert "2-day care streak" in ia.text
    env.clock.t += 24 * H
    env.bank.balances[8] = 10_000
    await env.cog.handle_treat(ia, "snack")             # a treat alone keeps the streak going
    assert "3-day care streak" in ia.text
    state = await env.cog.config.member(m).all()
    assert state["streak"] == 3 and state["best_streak"] == 3
    env.clock.t += 3 * 24 * H                           # skipped days: streak is gone
    ctx = types.SimpleNamespace(author=m, guild=env.guild, sent=[])

    async def send(text, **kw):
        ctx.sent.append(text)
    ctx.send = send
    me = getattr(env.mod.WonderPet.pet_me, "callback", env.mod.WonderPet.pet_me)
    await me(env.cog, ctx)
    assert "No care streak yet" in ctx.sent[0] and "best 3" in ctx.sent[0]
    await env.cog.handle_action(ia, "feed")
    assert (await env.cog.config.member(m).all())["streak"] == 1


async def test_card_names_the_neediest_meter():
    from wonderpet import embeds, engine
    pet = engine.new_pet(0.0, 1)
    pet.update(stage="baby", hunger=90.0, happy=35.0, clean=70.0)
    assert "Happy" in embeds.needs_line(pet) and "Play" in embeds.needs_line(pet) and "35%" in embeds.needs_line(pet)
    pet.update(hunger=95.0, happy=90.0, clean=85.0)
    assert "nothing right now" in embeds.needs_line(pet)


async def test_card_command_has_a_15_minute_server_wide_cooldown_staff_skip_it(env):
    await _setup(env, "baby")
    reposts = []

    async def fake_repost(guild):
        reposts.append(1)
    env.cog._repost = fake_repost

    def ctx_for(member):
        c = types.SimpleNamespace(author=member, guild=env.guild, channel=env.chan, sent=[])

        async def send(text=None, **kw):
            c.sent.append(text)
        c.send = send
        return c

    card = getattr(env.mod.WonderPet.pet_card, "callback", env.mod.WonderPet.pet_card)
    a, b = ctx_for(Member(1)), ctx_for(Member(2))
    await card(env.cog, a)
    await card(env.cog, b)                                  # someone else, seconds later
    assert len(reposts) == 1 and "again in about" in b.sent[0]
    env.clock.t += 14 * 60
    c14 = ctx_for(Member(3))
    await card(env.cog, c14)
    assert len(reposts) == 1 and "about 2 min" in c14.sent[0]
    staff = ctx_for(Member(4, roles=[types.SimpleNamespace(id=426696709780013066)]))
    await card(env.cog, staff)                              # staff can force it
    assert len(reposts) == 2
    env.clock.t += 15 * 60 + 1
    await card(env.cog, ctx_for(Member(5)))
    assert len(reposts) == 3


async def test_card_embed_carries_the_needs_line_in_the_wellbeing_field():
    from wonderpet import embeds, engine
    pet = engine.new_pet(0.0, 1)
    pet.update(stage="baby", hunger=20.0, happy=80.0, clean=80.0)
    e = embeds.card_embed(pet, now=3600.0, this_week=[], last_week=[])
    field = next(f for f in e.fields if f.name == "Wellbeing")
    assert "Needs most" in field.value and "Feed" in field.value


# ------------------------------------------------------------ settings (the panel's apply methods)

async def test_channel_role_hour_and_treat_settings(env):
    gconf = env.cog.config.guild(env.guild)
    with pytest.raises(env.mod.PanelError):
        await env.cog._apply_channel(env.guild, None, None)
    await env.cog._apply_channel(env.guild, None, env.chan)
    assert await gconf.channel_id() == env.chan.id
    await env.cog._apply_ping_role(env.guild, None, types.SimpleNamespace(id=5, name="Carers"))
    assert await gconf.ping_role_id() == 5
    await env.cog._apply_ping_role(env.guild, None, None)
    assert await gconf.ping_role_id() is None
    for bad in ("24", "-1", "x", ""):
        with pytest.raises(env.mod.PanelError):
            await env.cog._apply_hour(env.guild, None, {"hour": bad})
    assert await gconf.daily_hour() == 9
    await env.cog._apply_hour(env.guild, None, {"hour": "7"})
    assert await gconf.daily_hour() == 7
    for bad in ({"price": "-1", "cap": "3"}, {"price": "5", "cap": "-1"}, {"price": "x", "cap": "1"}, {}):
        with pytest.raises(env.mod.PanelError):
            await env.cog._apply_treats(env.guild, None, bad)
    msg = await env.cog._apply_treats(env.guild, None, {"price": "250", "cap": "4"})
    assert (await gconf.treat_price(), await gconf.treat_cap()) == (250, 4) and "1,000" in msg


async def test_settings_opens_the_panel_for_admins_and_prints_for_others(env, monkeypatch):
    opened = []

    async def fake_open(ctx, cog, specs, *, title, intro=""):
        opened.append((title, [s.key for s in specs]))
    monkeypatch.setattr(env.mod, "open_panel", fake_open)
    sent = []

    class Ctx:
        guild = env.guild

        def __init__(self, manage):
            self.author = types.SimpleNamespace(guild_permissions=types.SimpleNamespace(administrator=False, manage_guild=manage))

        async def send(self, text=None, **kw):
            sent.append(text)
    fn = getattr(env.mod.WonderPet.pet_settings, "callback", env.mod.WonderPet.pet_settings)
    await fn(env.cog, Ctx(True))
    assert opened == [("WonderPet", ["channel", "ping_role", "hour", "treats"])] and sent == []
    await fn(env.cog, Ctx(False))
    assert "WonderPet v" in sent[-1] and len(opened) == 1


async def test_removed_setter_commands_are_gone(env):
    for gone in ("pet_channel", "pet_pingrole", "pet_hour", "pet_treatprice", "pet_treatcap"):
        assert not hasattr(env.mod.WonderPet, gone)
    for kept in ("pet_card", "pet_name", "pet_newegg", "pet_art", "pet_settings", "pet_version"):
        assert hasattr(env.mod.WonderPet, kept)


async def test_a_paid_treat_is_not_a_daily_quest_only_the_free_care_is(env):
    await _setup(env, "baby")
    ia = Interaction(env.guild, Member(5))
    await env.cog.handle_treat(ia, "snack")                    # no coins
    env.bank.balances[5] = 50_000
    await env.cog.handle_treat(ia, "snack")
    await env.cog.handle_treat(ia, "snack")
    await env.cog.handle_treat(ia, "snack")                    # past the daily cap of 2
    hits = [(a[1:]) for e, *a in getattr(env.cog.bot, "dispatched", []) if e == "wonderland_quest"]
    assert hits == []                                          # the treat quest was retired: treats send no quest event



async def test_retirement_before_checkout(env):
    await _setup(env, "adult")
    pet = await _pet(env)
    pet["stage_ts"] -= 365 * 86400
    await env.cog.config.guild(env.guild).pet.set(pet)
    env.bank.balances[5] = 50000
    await env.cog.handle_treat(Interaction(env.guild, Member(5)), "snack")
    assert not env.bank.withdrawals
    assert not (await _pet(env)).get("alive")
