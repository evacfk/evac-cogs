"""The Play card in Discord terms: rendering, scheduled posts, settings, routing. Real Red Config and discord.py."""
import asyncio
from datetime import datetime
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
if not _real_red or not hasattr(discord.ui, "LayoutView"):
    pytest.skip("needs real Red and Components V2", allow_module_level=True)

from wonderland import play, play_cog
from wonderland.settings_panel import PanelError, SettingsPanel

CUDDLE, GUIDE, CASINO, OTHER = play_cog.CUDDLE_ID, play_cog.GUIDE_ID, 30, 40


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=play.TZ)


def http_error(cls=discord.HTTPException, status=500):
    return cls(SimpleNamespace(status=status, reason="x"), "boom")


IDS = iter(range(1000, 9999))


class Channel:
    def __init__(self, cid, log):
        self.id, self.mention, self.log = cid, f"<#{cid}>", log
        self.messages, self.fail, self.refuse_bare = {}, None, False
        self.perms = discord.Permissions(view_channel=True, send_messages=True, attach_files=True)

    def permissions_for(self, who):
        return self.perms

    async def send(self, **kw):
        if self.fail:
            raise self.fail
        mid = next(IDS)
        self.messages[mid] = kw
        self.log.append(("send", self.id, mid))
        return SimpleNamespace(id=mid)

    def get_partial_message(self, mid):
        channel = self

        class Partial:
            async def edit(self, **kw):
                if mid not in channel.messages:
                    raise http_error(discord.NotFound, 404)
                if channel.refuse_bare and "attachments" not in kw:
                    raise http_error()
                channel.messages[mid].update(kw)
                channel.log.append(("edit", channel.id, mid))

            async def delete(self):
                if channel.messages.pop(mid, None) is None:
                    raise http_error(discord.NotFound, 404)
                channel.log.append(("delete", channel.id, mid))
        return Partial()


class Guild:
    id = 5
    me = object()

    def __init__(self, log):
        self.chans = {c: Channel(c, log) for c in (CUDDLE, GUIDE, OTHER)}

    def get_channel(self, cid):
        return self.chans.get(cid)


class Base:
    async def cog_load(self):
        pass

    def cog_unload(self):
        pass


class Cog(play_cog.PlayMixin, Base):
    pass


async def _ret(value):
    return value


@pytest.fixture
def w(config_fr, tmp_path):
    log, calls = [], []
    config_fr.register_guild(play=dict(play_cog.DEFAULT_PLAY), play_taps={})

    async def record(*args):
        calls.append(args)

    quests = SimpleNamespace(
        on=True, day_status=lambda m: _ret([{"key": "payday", "done": False, "channel": None}]),
        open_quest_panel=lambda i: record("quests"))
    quests.quests_open = lambda g: _ret(quests.on)
    gamble = SimpleNamespace(
        run_from_card=lambda i, key: record("gamble", key),
        config=SimpleNamespace(guild=lambda g: SimpleNamespace(bot_channel_id=lambda: _ret(CASINO))))
    cogs = {"DailyQuests": quests, "GambleThreads": gamble}
    cog = Cog()
    cog.config = config_fr
    cog.views = []
    cog.bot = SimpleNamespace(get_cog=cogs.get, guilds=[], add_view=cog.views.append)
    cog.bot.wait_until_ready = lambda: _ret(None)
    cog._play_setup()
    cog._play_data_path = lambda: tmp_path
    return SimpleNamespace(cog=cog, log=log, calls=calls, cogs=cogs, quests=quests, guild=Guild(log))


def parts(view):
    def walk(items):
        for c in items:
            yield c
            yield from walk(c.get("components", []))
    return list(walk(view.to_components()))


def buttons(view):
    return [p["custom_id"] for p in parts(view) if p["type"] == 2]


class Click:
    def __init__(self, guild, channel_id=CUDDLE, uid=7):
        self.guild, self.channel_id, self.user, self.sent = guild, channel_id, SimpleNamespace(id=uid), []
        self.done = False
        self.response = SimpleNamespace(is_done=lambda: self.done, defer=self._defer, send_message=self._send)
        self.followup = SimpleNamespace(send=self._send)

    async def _defer(self, **kw):
        self.done = True

    async def _send(self, content=None, **kw):
        self.done = True
        assert kw.get("ephemeral") is True
        self.sent.append(kw.get("embed") or content)


# ------------------------------------------------------------------ the card

def test_the_card_has_its_buttons_a_banner_and_a_pointer_to_the_casino():
    view = play_cog.PlayCard(object(), tuple(play.BUTTONS), CASINO)
    assert view.has_components_v2() and view.is_persistent()
    assert buttons(view) == ["wldplay:day", "wldplay:quests", "wldplay:cards", "wldplay:payday", "wldplay:duel"]
    assert any(p["type"] == 12 and p["items"][0]["media"]["url"] == "attachment://play.jpg" for p in parts(view))
    assert any("<#30>" in p.get("content", "") for p in parts(view))


async def test_buttons_that_cannot_work_are_left_off(w):
    w.quests.on = False
    assert await w.cog._play_keys(w.guild) == ["day", "cards", "payday"]
    del w.cogs["GambleThreads"]
    assert await w.cog._play_keys(w.guild) == ["day"]


# ------------------------------------------------------------------ on, off, schedule

async def test_it_ships_off_and_never_posts_until_switched_on(w):
    await w.cog._play_tick(w.guild, at("2026-12-16 12:00:05"))
    assert w.log == []


async def test_switching_on_posts_both_copies_and_the_schedule_takes_over(w):
    text = await w.cog._play_apply_enabled(w.guild, None, True)
    assert "12:15am and noon Pacific" in text and w.cog._play_live is True
    assert [e[:2] for e in w.log] == [("send", CUDDLE), ("send", GUIDE)]
    first = w.log[0][2]
    await w.cog._play_save(w.guild, last_slot="2026-12-16T00:15", guide_day="2026-12-16")
    w.log.clear()
    await w.cog._play_tick(w.guild, at("2026-12-16 11:59:50"))
    assert w.log == []
    for _ in range(3):                                                     # several ticks in the same slot: one post
        await w.cog._play_tick(w.guild, at("2026-12-16 12:00:10"))
    assert [e[0] for e in w.log] == ["send", "delete"] and w.log[1][2] == first
    assert len(w.guild.chans[CUDDLE].messages) == 1


async def test_switching_on_does_not_repeat_the_slot_that_just_passed(w, monkeypatch):
    monkeypatch.setattr(play_cog.play, "local_now", lambda ts=None: at("2026-12-16 00:20"))
    await w.cog._play_apply_enabled(w.guild, None, True)
    w.log.clear()
    await w.cog._play_tick(w.guild, at("2026-12-16 00:20:30"))
    assert w.log == []


async def test_the_guide_copy_is_edited_once_a_day_and_comes_back_if_deleted(w, monkeypatch):
    monkeypatch.setattr(play_cog.play, "local_now", lambda ts=None: at("2026-12-16 09:00"))
    await w.cog._play_apply_enabled(w.guild, None, True)
    await w.cog._play_save(w.guild, last_slot="2026-12-17T00:15")
    w.log.clear()
    for _ in range(2):
        await w.cog._play_tick(w.guild, at("2026-12-17 00:16"))
    assert [e[:2] for e in w.log] == [("edit", GUIDE)]
    w.guild.chans[GUIDE].messages.clear()
    await w.cog._play_save(w.guild, last_slot="2026-12-18T00:15")
    w.log.clear()
    await w.cog._play_tick(w.guild, at("2026-12-18 00:16"))
    assert [e[:2] for e in w.log] == [("send", GUIDE)]


async def test_a_failed_post_is_retried_a_few_times_then_waits_for_the_next_slot(w):
    await w.cog._play_apply_enabled(w.guild, None, True)
    await w.cog._play_save(w.guild, last_slot="2026-12-16T00:15", guide_day="2026-12-16")
    channel, w.log[:] = w.guild.chans[CUDDLE], []
    channel.fail = http_error()
    await w.cog._play_tick(w.guild, at("2026-12-16 12:00:10"))
    channel.fail = None
    await w.cog._play_tick(w.guild, at("2026-12-16 12:00:30"))
    assert [e[0] for e in w.log] == ["send", "delete"]                      # the hiccup didn't cost the post
    w.log.clear()
    channel.fail, sends = http_error(), []
    original = channel.send

    async def counted(**kw):
        sends.append(1)
        return await original(**kw)
    channel.send = counted
    for i in range(10):
        await w.cog._play_tick(w.guild, at(f"2026-12-17 00:16:{i:02d}"))
    assert len(sends) == play_cog.MAX_TRIES and len(channel.messages) == 1  # gave up, old card left in place


async def test_missing_permission_refuses_to_switch_on_and_says_which(w):
    w.guild.chans[CUDDLE].perms = discord.Permissions(view_channel=True, send_messages=True)
    with pytest.raises(PanelError, match="Attach Files"):
        await w.cog._play_apply_enabled(w.guild, None, True)
    assert (await w.cog._play_conf(w.guild))["enabled"] is False and w.log == []


async def test_switching_off_takes_both_copies_down(w):
    await w.cog._play_apply_enabled(w.guild, None, True)
    await w.cog._play_apply_enabled(w.guild, None, False)
    assert not w.guild.chans[CUDDLE].messages and not w.guild.chans[GUIDE].messages and w.cog._play_live is False
    await w.cog._play_tick(w.guild, at("2026-12-20 12:00:05"))
    assert [e[0] for e in w.log] == ["send", "send", "delete", "delete"]


async def test_moving_the_scheduled_copy_posts_there_and_removes_the_old_one(w):
    await w.cog._play_apply_enabled(w.guild, None, True)
    assert "<#40>" in await w.cog._play_apply_channel(w.guild, "cuddle", SimpleNamespace(id=OTHER))
    assert not w.guild.chans[CUDDLE].messages and len(w.guild.chans[OTHER].messages) == 1


async def test_changing_the_times_saves_them_without_posting(w):
    await w.cog._play_apply_enabled(w.guild, None, True)
    w.log.clear()
    assert "noon" in await w.cog._play_apply_times(w.guild, None, {"times": "noon"})
    await w.cog._play_tick(w.guild)
    assert w.log == [] and (await w.cog._play_conf(w.guild))["times"] == ["12:00"]
    with pytest.raises(PanelError):
        await w.cog._play_apply_times(w.guild, None, {"times": "lunch"})


# ------------------------------------------------------------------ taps

async def test_daily_opens_the_members_private_checklist_without_a_play_card(w):
    from wonderland.guide import Wonderland

    command, = [command for command in Wonderland.__cog_app_commands__ if command.name == "daily"]
    assert command.guild_only
    assert not (await w.cog._play_conf(w.guild))["enabled"]
    seen = []

    async def status(member):
        seen.append(member)
        return [{"key": "payday", "done": False, "channel": None}]

    w.quests.day_status = status
    click = Click(w.guild, OTHER)
    await command.callback(w.cog, click)

    assert seen == [click.user]
    assert click.sent[0].title == "☀️ Your day"
    assert "**Payday** · ready" in click.sent[0].description
    assert not await w.cog.config.guild(w.guild).play_taps()

    del w.cogs["DailyQuests"]
    unavailable = Click(w.guild, OTHER)
    await command.callback(w.cog, unavailable)
    assert unavailable.sent == ["Your daily checklist is unavailable right now."]


async def test_each_button_reaches_its_feature_and_is_counted(w):
    for key in ("day", "quests", "cards", "payday"):
        click = Click(w.guild, GUIDE if key == "day" else CUDDLE)
        await w.cog.play_click(click, key)
        if key == "day":
            assert "**Payday** · ready" in click.sent[0].description
    assert w.calls == [("quests",), ("gamble", "dailycards"), ("gamble", "payday")]
    await asyncio.gather(*w.cog._play_bg)
    usage = await w.cog._play_apply_usage(w.guild, None)
    assert "1 different members" in usage and "#cuddle 3, #server-guide 1" in usage
    await w.cog._play_delete_user(7)
    assert "0 different members" in await w.cog._play_apply_usage(w.guild, None)


async def test_pet_care_is_done_from_the_private_panel_and_the_line_turns_done(w):
    used = []

    async def care(interaction, kind):
        used.append(kind)
        await interaction.response.send_message("You fed Bun.", ephemeral=True)
    w.quests.day_status = lambda m: _ret([{"key": "pet", "done": bool(used), "channel": CUDDLE}])
    embed, view = await w.cog._play_day_parts(None)                    # pet cog gone: no line, no dead buttons
    assert view is None and "Pet care" not in embed.description

    w.cogs["WonderPet"] = SimpleNamespace(handle_action=care)
    embed, view = await w.cog._play_day_parts(None)
    assert "pick one below" in embed.description and f"<#{CUDDLE}>" not in embed.description
    assert [b.label for b in view.children] == ["Feed", "Play", "Clean"]
    click, edits = Click(w.guild), []
    click.message = SimpleNamespace(id=55)

    async def edit_message(mid, **kw):
        edits.append((mid, kw))
    click.followup.edit_message = edit_message
    await view.children[0].callback(click)
    assert used == ["feed"] and click.sent == ["You fed Bun."]
    (mid, kw), = edits
    assert mid == 55 and "✅ **Pet care** · done" in kw["embed"].description and kw["view"] is None
    await asyncio.gather(*w.cog._play_bg)


async def test_a_tap_on_something_gone_or_broken_still_gets_an_answer(w):
    w.quests.on = False
    click = Click(w.guild)
    await w.cog.play_click(click, "quests")
    assert click.sent == ["That isn't available right now."]

    async def boom(*a):
        raise RuntimeError
    w.cogs["GambleThreads"].run_from_card = boom
    click = Click(w.guild)
    await w.cog.play_click(click, "payday")
    assert click.sent == ["Something went wrong. Try again in a moment."]
    await asyncio.gather(*w.cog._play_bg)


# ------------------------------------------------------------------ find a duel

def duel_cog(w, waiting=0):
    async def opened(interaction):
        w.calls.append(("duel",))
    cog = SimpleNamespace(waiting=waiting, on=True, open_matchmaking=opened)
    cog.matchmaking_open = lambda g: _ret(cog.on)
    cog.matchmaking_waiting = lambda g: cog.waiting
    w.cogs["Duel"] = cog
    return cog


def duel_label(w, cid=CUDDLE):
    (message,) = w.guild.chans[cid].messages.values()
    return next((p["label"] for p in parts(message["view"]) if p.get("custom_id") == "wldplay:duel"), None)


async def test_find_a_duel_shows_the_queue_on_both_cards_and_opens_it(w):
    duel = duel_cog(w)
    await w.cog._play_apply_enabled(w.guild, None, True)
    assert duel_label(w) == duel_label(w, GUIDE) == "Find a duel"
    duel.waiting, w.log[:] = 2, []
    await w.cog._play_refresh(w.guild)
    assert [e[:2] for e in w.log] == [("edit", CUDDLE), ("edit", GUIDE)]                  # in place: no new posts
    assert duel_label(w) == duel_label(w, GUIDE) == "Find a duel · 2 waiting"
    await w.cog.play_click(Click(w.guild), "duel")
    assert w.calls == [("duel",)]
    duel.on = False
    await w.cog._play_refresh(w.guild)
    assert duel_label(w) is None
    await asyncio.gather(*w.cog._play_bg)


async def test_a_refused_in_place_update_is_retried_with_the_picture(w):
    duel = duel_cog(w)
    await w.cog._play_apply_enabled(w.guild, None, True)
    for chan in w.guild.chans.values():
        chan.refuse_bare = True
    duel.waiting = 1
    await w.cog._play_refresh(w.guild)
    assert duel_label(w) == "Find a duel · 1 waiting"


async def test_a_busy_queue_is_bunched_into_one_update(w, monkeypatch):
    duel_cog(w)
    waits, gate, refreshed = [], asyncio.Event(), []

    async def fake_sleep(seconds):
        waits.append(seconds)
        await gate.wait()

    async def refresh(guild):
        refreshed.append(guild)
    monkeypatch.setattr(play_cog, "asyncio", SimpleNamespace(sleep=fake_sleep, create_task=asyncio.create_task))
    w.cog._play_refresh = refresh
    for _ in range(5):
        await w.cog.on_wonderland_duel_queue(w.guild)
    task = w.cog._play_count_tasks[w.guild.id]
    gate.set()
    await task
    assert len(refreshed) == 1 and waits == [1.0] and not w.cog._play_count_tasks
    await w.cog.on_wonderland_duel_queue(w.guild)                                          # right after: waits out the gap
    await w.cog._play_count_tasks[w.guild.id]
    assert waits[1] > play_cog.COUNT_GAP - 2


async def test_an_in_place_update_stops_the_view_it_replaces(w):
    duel_cog(w)
    await w.cog._play_apply_enabled(w.guild, None, True)
    old = w.cog._play_views[(w.guild.id, "cuddle")]
    await w.cog._play_refresh(w.guild)
    new = w.cog._play_views[(w.guild.id, "cuddle")]
    assert old.is_finished() and not new.is_finished() and new is not old


# ------------------------------------------------------------------ lifecycle, panel

async def test_unload_stops_every_view_so_a_reload_answers_old_cards(w):
    await w.cog.cog_load()
    assert len(w.cog.views) == 1 and w.cog.views[0].is_persistent()
    await w.cog._play_apply_enabled(w.guild, None, True)
    sent = [m["view"] for c in (CUDDLE, GUIDE) for m in w.guild.chans[c].messages.values()]
    task = w.cog._play_task
    w.cog.cog_unload()
    await asyncio.sleep(0)
    assert task.done() and len(sent) == 2
    assert all(v.is_finished() for v in sent + w.cog.views)


async def test_the_saved_switch_is_read_back_on_load_for_the_guide(w):
    await w.cog._play_apply_enabled(w.guild, None, True)
    w.cog._play_live = False
    await w.cog.cog_load()
    assert w.cog._play_live is True
    w.cog.cog_unload()


async def test_the_settings_panel_renders_every_tab(w):
    admin = SimpleNamespace(id=1, guild_permissions=SimpleNamespace(administrator=False, manage_guild=True))
    panel = SettingsPanel(w.cog, w.guild, admin, play_cog.build_specs(), title="Play card", intro=play_cog.INTRO)
    seen = ""
    for tab in dict.fromkeys(s.tab for s in play_cog.build_specs()):
        panel.tab = tab
        for spec in [s for s in play_cog.build_specs() if s.tab == tab]:
            panel.spec_key = spec.key
            await panel.refresh_data()
            panel.rebuild()
            seen += panel.build_embed().description
    assert "12:15am and noon Pacific" in seen and f"<#{CUDDLE}>" in seen and f"<#{GUIDE}>" in seen
