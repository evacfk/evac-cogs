"""Handler-level tests with real discord.py objects (Embed/AllowedMentions) and fake guild/channel/message."""
import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import discord
import pytest

from . import bumpreward as br
from . import engine

CHANNEL_ID = 111
ROLE_ID = 999


class FakeChannel:
    def __init__(self, cid):
        self.id = cid
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)

    async def fetch_message(self, mid):
        for m in getattr(self, "stored", []):
            if m.id == mid:
                return m
        raise discord.HTTPException(SimpleNamespace(status=404, reason="nf"), "not found")

    async def history(self, limit=40):
        for m in reversed(getattr(self, "stored", [])):
            yield m


class FakeGuild:
    def __init__(self):
        self.id = 1
        self.channel = FakeChannel(CHANNEL_ID)
        self.other_channel = FakeChannel(222)
        self.members = {}

    def get_channel(self, cid):
        return {CHANNEL_ID: self.channel, 222: self.other_channel}.get(cid)

    def get_member(self, uid):
        return self.members.get(uid)


def make_member(uid):
    return SimpleNamespace(id=uid, mention=f"<@{uid}>", display_name=f"user{uid}")


def make_msg(guild, *, mid, text="Bump done! :thumbsup:", uid=42, channel=None, author=engine.DISBOARD_ID, legacy=False, v2=False):
    embeds = [discord.Embed(description=text)] if text and not v2 else []
    ns = SimpleNamespace(
        id=mid, guild=guild, author=SimpleNamespace(id=author), content="", embeds=embeds,
        channel=channel or guild.channel,
    )
    if v2:   # Components V2: Container -> [TextDisplay, Separator, Section -> [TextDisplay]]
        td = lambda c: SimpleNamespace(content=c)  # noqa: E731
        ns.components = [SimpleNamespace(children=[td(text.split("\n")[0]), SimpleNamespace(),
                                                   SimpleNamespace(children=[td("\n".join(text.split("\n")[1:]) or "x")])])]
    user = SimpleNamespace(id=uid) if uid else None
    if legacy:
        ns.interaction = SimpleNamespace(user=user)
    else:
        ns.interaction_metadata = SimpleNamespace(user=user)
    return ns


@pytest.fixture
async def env(monkeypatch):
    from redbot.core import bank
    bank.deposits.clear()
    bank.raise_on_deposit = None
    bot = SimpleNamespace(guilds=[])
    cog = br.BumpReward(bot)
    guild = FakeGuild()
    guild.members[42] = make_member(42)
    guild.members[43] = make_member(43)
    bot.guilds.append(guild)
    conf = cog.config.guild(guild)
    await conf.enabled.set(True)
    await conf.channel_id.set(CHANNEL_ID)
    await conf.role_id.set(ROLE_ID)
    await conf.min_reward.set(100)
    await conf.max_reward.set(100)  # deterministic
    yield SimpleNamespace(cog=cog, guild=guild, conf=conf, bank=bank, monkeypatch=monkeypatch)
    for t in cog._timers.values():
        t.cancel()


async def test_successful_bump_pays_posts_and_schedules(env):
    await env.cog._handle(make_msg(env.guild, mid=1))
    assert env.bank.deposits == [(42, 100)]
    g = await env.conf.all()
    assert g["reminded"] is False
    assert abs(g["next_bump_at"] - (time.time() + 7200)) < 5
    assert g["last_bumper"] == 42
    assert g["daily"]["counts"] == {"42": 1}
    sent = env.guild.channel.sent
    assert len(sent) == 1
    desc = sent[0]["embed"].description
    assert "<@42>" in desc and "100" in desc and "wondercoin" in desc and "Bump #1" in desc
    assert sent[0]["allowed_mentions"].users is False


async def test_ignored_outside_bump_channel(env):
    await env.cog._handle(make_msg(env.guild, mid=1, channel=env.guild.other_channel))
    assert env.bank.deposits == [] and env.guild.channel.sent == []
    assert (await env.conf.all())["reminded"] is True


async def test_ignored_when_disabled(env):
    await env.conf.enabled.set(False)
    await env.cog._handle(make_msg(env.guild, mid=1))
    assert env.bank.deposits == []


async def test_ignores_other_bots_and_unrelated_disboard_messages(env):
    await env.cog._handle(make_msg(env.guild, mid=1, author=12345))
    await env.cog._handle(make_msg(env.guild, mid=2, text="Server stats blah"))
    assert env.bank.deposits == [] and env.guild.channel.sent == []


async def test_same_message_seen_via_create_and_edit_pays_once(env):
    m = make_msg(env.guild, mid=7)
    await env.cog._handle(m)
    await env.cog._handle(m)
    assert env.bank.deposits == [(42, 100)]


async def test_deferred_reply_loading_then_edit(env):
    await env.cog._handle(make_msg(env.guild, mid=8, text=""))   # "thinking..." placeholder
    assert env.bank.deposits == []
    await env.cog._handle(make_msg(env.guild, mid=8))            # edited into the real result
    assert env.bank.deposits == [(42, 100)]


async def test_legacy_interaction_attribute_fallback(env):
    await env.cog._handle(make_msg(env.guild, mid=9, legacy=True))
    assert env.bank.deposits == [(42, 100)]


async def test_unresolvable_bumper_still_starts_reminder_but_no_payout(env):
    await env.cog._handle(make_msg(env.guild, mid=10, uid=None))
    assert env.bank.deposits == []
    assert (await env.conf.all())["reminded"] is False


async def test_balance_too_high_does_not_crash_and_is_reported(env):
    from redbot.core import errors
    env.bank.raise_on_deposit = errors.BalanceTooHigh()
    await env.cog._handle(make_msg(env.guild, mid=11))
    assert "maximum" in env.guild.channel.sent[0]["embed"].description


async def test_cooldown_notice_syncs_timer(env):
    await env.cog._handle(make_msg(env.guild, mid=12, text="Please wait another 37 minutes until the server can be bumped"))
    g = await env.conf.all()
    assert g["reminded"] is False
    assert abs(g["next_bump_at"] - (time.time() + 37 * 60)) < 5
    assert env.bank.deposits == []


async def test_cooldown_notice_does_not_disturb_accurate_timer(env):
    await env.cog._handle(make_msg(env.guild, mid=13))
    before = (await env.conf.all())["next_bump_at"]
    await env.cog._handle(make_msg(env.guild, mid=14, text="Please wait another 120 minutes until the server can be bumped"))
    assert (await env.conf.all())["next_bump_at"] == before


async def test_bumps_in_a_row_grow_bonus_and_reset_when_someone_else_bumps(env):
    order = [42, 42, 42, 43, 42, 42, 42, 42, 42, 42, 42]
    for i, uid in enumerate(order):
        await env.cog._handle(make_msg(env.guild, mid=100 + i, uid=uid))
    amounts = [a for _, a in env.bank.deposits]
    # 42: 100,110,120 | 43 breaks the run: 100 | 42 restarts: 100,110,120,130,140,150, then capped 150
    assert amounts == [100, 110, 120, 100, 100, 110, 120, 130, 140, 150, 150]
    g = await env.conf.all()
    assert g["last_bumper"] == 42 and g["run_count"] == 7
    assert "7 bumps in a row" in env.guild.channel.sent[-1]["embed"].description
    assert "+50%" in env.guild.channel.sent[-1]["embed"].description


async def test_first_bump_has_no_streak_text(env):
    await env.cog._handle(make_msg(env.guild, mid=200))
    assert "in a row" not in env.guild.channel.sent[0]["embed"].description


async def test_unidentified_bumper_breaks_the_run(env):
    await env.cog._handle(make_msg(env.guild, mid=210, uid=42))
    await env.cog._handle(make_msg(env.guild, mid=211, uid=None))    # unknown person bumps
    await env.cog._handle(make_msg(env.guild, mid=212, uid=42))
    assert [a for _, a in env.bank.deposits] == [100, 100]
    assert (await env.conf.all())["run_count"] == 1


async def test_total_week_and_month_counts_recorded(env):
    for i, uid in enumerate([42, 42, 43, 42]):
        await env.cog._handle(make_msg(env.guild, mid=300 + i, uid=uid))
    g = await env.conf.all()
    assert g["weekly"] == {"key": engine.week_key(), "counts": {"42": 3, "43": 1}}
    assert g["monthly"] == {"key": engine.month_key(), "counts": {"42": 3, "43": 1}}
    assert g["daily"]["counts"] == {"42": 3, "43": 1}
    assert (await env.cog.config.member(env.guild.members[42]).all())["total_bumps"] == 3


async def test_stale_week_and_month_buckets_reset_on_next_bump(env):
    await env.conf.weekly.set({"key": "2000-W01", "counts": {"42": 50}})
    await env.conf.monthly.set({"key": "2000-01", "counts": {"42": 90}})
    await env.cog._handle(make_msg(env.guild, mid=310))
    g = await env.conf.all()
    assert g["weekly"] == {"key": engine.week_key(), "counts": {"42": 1}}
    assert g["monthly"] == {"key": engine.month_key(), "counts": {"42": 1}}


def make_ctx(env):
    sent = []

    async def send(*a, **k):
        sent.append((a, k))

    return SimpleNamespace(guild=env.guild, send=send, sent=sent, channel=env.guild.channel)


async def test_top_all_week_month(env):
    ctx = make_ctx(env)
    await env.cog.br_top(ctx)                                        # nothing yet
    assert ctx.sent[-1][0] == ("Nobody has bumped yet.",)
    for i, uid in enumerate([43, 42, 42]):
        await env.cog._handle(make_msg(env.guild, mid=400 + i, uid=uid))
    for period, title in [("all", "All-time"), ("week", "this week"), ("weekly", "this week"),
                          ("month", "this month"), ("monthly", "this month")]:
        await env.cog.br_top(ctx, period)
        emb = ctx.sent[-1][1]["embed"]
        assert title in emb.title
        assert emb.description.index("<@42>") < emb.description.index("<@43>")
        assert "**2** bumps" in emb.description and "**1** bump" in emb.description
        assert ctx.sent[-1][1]["allowed_mentions"].users is False


async def test_top_ignores_stale_period_buckets_but_keeps_all_time(env):
    await env.cog._handle(make_msg(env.guild, mid=410))
    await env.conf.weekly.set({"key": "2000-W01", "counts": {"42": 50}})
    await env.conf.monthly.set({"key": "2000-01", "counts": {"42": 90}})
    ctx = make_ctx(env)
    await env.cog.br_top(ctx, "week")
    assert ctx.sent[-1][0] == ("No bumps yet this week.",)
    await env.cog.br_top(ctx, "month")
    assert ctx.sent[-1][0] == ("No bumps yet this month.",)
    await env.cog.br_top(ctx, "all")
    assert "<@42>" in ctx.sent[-1][1]["embed"].description


async def test_top_rejects_unknown_period_and_stats_command_is_gone(env):
    ctx = make_ctx(env)
    await env.cog.br_top(ctx, "decade")
    assert "top week" in ctx.sent[-1][0][0]
    assert not hasattr(br.BumpReward, "br_stats")


async def _pending(env, due_in, lead=10):
    now = time.time()
    await env.conf.next_bump_at.set(now + due_in)
    await env.conf.reminded.set(False)
    await env.conf.reminder_lead_seconds.set(lead)
    return now


async def test_single_heads_up_at_lead_with_role_ping_and_nothing_after(env):
    now = await _pending(env, 100)
    await env.cog._run_reminders(env.guild, now + 50)      # 50s left: too early
    assert env.guild.channel.sent == []
    await env.cog._run_reminders(env.guild, now + 90)      # 10s left -> the one message
    await env.cog._run_reminders(env.guild, now + 95)      # no repeat
    await env.cog._run_reminders(env.guild, now + 101)     # no "NOW" message either
    sent = env.guild.channel.sent
    assert len(sent) == 1
    assert f"<@&{ROLE_ID}>" in sent[0]["content"] and "10 seconds" in sent[0]["content"]
    assert (await env.conf.all())["reminded"] is True


async def test_no_minute_warning_anymore(env):
    now = await _pending(env, 500)
    await env.cog._run_reminders(env.guild, now + 440)     # where the old 1-min warning would fire
    assert env.guild.channel.sent == []


async def test_lead_zero_sends_exactly_when_ready(env):
    now = await _pending(env, 100, lead=0)
    await env.cog._run_reminders(env.guild, now + 99)
    assert env.guild.channel.sent == []
    await env.cog._run_reminders(env.guild, now + 100)
    assert len(env.guild.channel.sent) == 1 and "can be bumped now" in env.guild.channel.sent[0]["content"]


async def test_overdue_reminder_after_downtime_fires_once_as_now(env):
    await _pending(env, -3600)
    await env.cog._tick_guild(env.guild)
    await env.cog._tick_guild(env.guild)
    assert len(env.guild.channel.sent) == 1
    assert "can be bumped now" in env.guild.channel.sent[0]["content"]


async def test_no_reminder_when_disabled(env):
    now = await _pending(env, 5)
    await env.conf.enabled.set(False)
    await env.cog._run_reminders(env.guild, now + 10)
    assert env.guild.channel.sent == []


async def test_precise_timer_fires_at_lead_before_due(env):
    await _pending(env, 1.6, lead=1)
    env.cog._arm(env.guild)
    await asyncio.sleep(0.3)
    assert env.guild.channel.sent == []
    await asyncio.sleep(0.6)                               # ~0.9s in; lead hit at ~0.6s
    assert len(env.guild.channel.sent) == 1
    assert "second" in env.guild.channel.sent[0]["content"] and "now" not in env.guild.channel.sent[0]["content"]
    await asyncio.sleep(1.5)                               # past due: still just one
    assert len(env.guild.channel.sent) == 1


async def test_new_bump_cancels_old_timer(env):
    await _pending(env, 1.2, lead=1)
    env.cog._arm(env.guild)
    old = env.cog._timers[env.guild.id]
    await env.cog._handle(make_msg(env.guild, mid=77))     # new bump -> 2h cycle
    await asyncio.sleep(0.5)
    assert old.cancelled()
    assert env.cog._timers[env.guild.id] is not old
    assert [m for m in env.guild.channel.sent if "content" in m and "bumped" in m["content"]] == []


async def test_tick_rearms_timer_after_restart(env):
    await _pending(env, 100)
    assert env.guild.id not in env.cog._timers
    await env.cog._tick_guild(env.guild)
    assert env.guild.id in env.cog._timers and not env.cog._timers[env.guild.id].done()


async def test_latency_compensation_uses_reply_timestamp(env):
    msg = make_msg(env.guild, mid=5)
    msg.created_at = datetime.fromtimestamp(time.time() - 3, timezone.utc)
    await env.cog._handle(msg)
    g = await env.conf.all()
    assert abs(g["next_bump_at"] - (time.time() + 7200 - 3)) < 1.5
    msg2 = make_msg(env.guild, mid=6)
    msg2.created_at = datetime.fromtimestamp(time.time() - 500, timezone.utc)   # absurd -> capped at 5s
    await env.cog._handle(msg2)
    assert abs((await env.conf.all())["next_bump_at"] - (time.time() + 7200 - 5)) < 1.5


async def test_lead_setting_validates_sets_and_rearms(env):
    await env.cog._apply_lead(env.guild, None, {"seconds": "30"})
    assert (await env.conf.all())["reminder_lead_seconds"] == 30
    for bad in ("500", "-1", "x"):
        with pytest.raises(br.PanelError):
            await env.cog._apply_lead(env.guild, None, {"seconds": bad})
    assert (await env.conf.all())["reminder_lead_seconds"] == 30
    assert not hasattr(br.BumpReward, "br_warning")


async def test_day_rollover_posts_board_then_resets(env):
    await env.conf.daily.set({"date": "2000-01-01", "counts": {"42": 3, "43": 1}})
    await env.cog._tick_guild(env.guild)
    sent = env.guild.channel.sent
    assert len(sent) == 1
    emb = sent[0]["embed"]
    assert "2000-01-01" in emb.title
    assert emb.description.index("<@42>") < emb.description.index("<@43>")
    assert "4 bumps" in emb.footer.text
    assert (await env.conf.daily())["counts"] == {}
    assert (await env.conf.daily())["date"] == engine.day_key()
    await env.cog._tick_guild(env.guild)                   # second tick: nothing more
    assert len(env.guild.channel.sent) == 1


async def test_empty_day_rollover_posts_nothing(env):
    await env.conf.daily.set({"date": "2000-01-01", "counts": {}})
    await env.cog._tick_guild(env.guild)
    assert env.guild.channel.sent == []


async def test_reward_message_shows_next_reminder_time(env):
    await env.cog._handle(make_msg(env.guild, mid=500))
    desc = env.guild.channel.sent[0]["embed"].description
    g = await env.conf.all()
    assert f"⏰ Next bump reminder <t:{int(g['next_bump_at'])}:R>" in desc


async def test_free_mode_is_two_hours_and_still_records_bumps(env):
    await env.cog._handle(make_msg(env.guild, mid=510))
    g = await env.conf.all()
    assert abs(g["next_bump_at"] - (time.time() + 7200)) < 5
    assert len(g["recent_bumps"]) == 1
    assert "⚡" not in env.guild.channel.sent[0]["embed"].description


async def test_pro_mode_fast_cooldown_while_under_the_limit(env):
    await env.conf.mode.set("pro")
    await env.cog._handle(make_msg(env.guild, mid=520))
    g = await env.conf.all()
    assert abs(g["next_bump_at"] - (time.time() + 1800)) < 5
    desc = env.guild.channel.sent[0]["embed"].description
    assert "⚡ 1/12 bumps in the last 24h" in desc
    assert f"<t:{int(g['next_bump_at'])}:R>" in desc


async def test_pro_mode_twelfth_bump_falls_back_to_two_hours(env):
    await env.conf.mode.set("pro")
    now = time.time()
    await env.conf.recent_bumps.set([now - 600 * i for i in range(1, 12)])   # 11 bumps already today
    await env.cog._handle(make_msg(env.guild, mid=530))                      # this is #12
    g = await env.conf.all()
    assert len(g["recent_bumps"]) == 12
    assert abs(g["next_bump_at"] - (time.time() + 7200)) < 5
    assert "⚡ 12/12" in env.guild.channel.sent[0]["embed"].description


async def test_pro_mode_eleventh_bump_is_still_fast(env):
    await env.conf.mode.set("pro")
    now = time.time()
    await env.conf.recent_bumps.set([now - 600 * i for i in range(1, 11)])   # 10 already
    await env.cog._handle(make_msg(env.guild, mid=540))                      # this is #11
    assert abs((await env.conf.all())["next_bump_at"] - (time.time() + 1800)) < 5


async def test_pro_mode_old_bumps_age_out_of_the_window(env):
    await env.conf.mode.set("pro")
    now = time.time()
    await env.conf.recent_bumps.set([now - 86400 - 60 * i for i in range(1, 20)])   # all older than 24h
    await env.cog._handle(make_msg(env.guild, mid=550))
    g = await env.conf.all()
    assert len(g["recent_bumps"]) == 1
    assert abs(g["next_bump_at"] - (time.time() + 1800)) < 5


async def test_switching_to_pro_uses_bumps_recorded_while_free(env):
    for i in range(11):
        await env.cog._handle(make_msg(env.guild, mid=560 + i, uid=42 + (i % 2)))   # 11 bumps in free mode
    await env.conf.mode.set("pro")
    await env.cog._handle(make_msg(env.guild, mid=600))                              # #12 -> slow
    assert abs((await env.conf.all())["next_bump_at"] - (time.time() + 7200)) < 5


async def test_mode_setting(env):
    assert "Free" in env.cog._mode_text((await env.conf.all())["mode"])
    msg = await env.cog._apply_mode(env.guild, None, "pro")
    assert (await env.conf.all())["mode"] == "pro"
    assert "Pro" in msg and "30m" in msg and "12" in msg
    await env.cog._apply_mode(env.guild, None, "free")
    assert (await env.conf.all())["mode"] == "free"
    with pytest.raises(br.PanelError):
        await env.cog._apply_mode(env.guild, None, "gold")
    assert (await env.conf.all())["mode"] == "free"


async def test_handler_uses_settings_as_of_when_it_gets_the_lock_not_before(env):
    """A settings change made while a handler is queued behind the lock must be honoured."""
    import asyncio
    await env.cog._locks[env.guild.id].acquire()
    task = asyncio.create_task(env.cog._handle(make_msg(env.guild, mid=700)))
    await asyncio.sleep(0.05)                      # handler is now waiting for the lock
    await env.conf.enabled.set(False)              # mod turns the cog off in the meantime
    env.cog._locks[env.guild.id].release()
    await task
    assert env.bank.deposits == []
    assert env.guild.channel.sent == []


async def test_status_does_not_show_a_fake_user_when_bumper_unknown(env):
    await env.cog._handle(make_msg(env.guild, mid=710, uid=None))     # bump seen, bumper unidentified
    ctx = make_ctx(env)
    await env.cog.br_status(ctx)
    text = ctx.sent[-1][1]["embed"].fields[0].value
    assert "<@0>" not in text and "unidentified" in text


async def test_generic_payout_failure_is_not_reported_as_max_balance(env):
    env.bank.raise_on_deposit = RuntimeError("bank exploded")
    await env.cog._handle(make_msg(env.guild, mid=720))
    desc = env.guild.channel.sent[0]["embed"].description
    assert "maximum" not in desc and "+100" not in desc and "couldn't pay" in desc.lower()
    assert "bumped the server" in desc
    assert len(await env.conf.payment_cases()) == 1


async def test_seed_makes_next_bump_use_slow_cooldown(env):
    await env.conf.mode.set("pro")
    ctx = make_ctx(env)
    await env.cog.br_seed(ctx, 12)
    await env.cog._handle(make_msg(env.guild, mid=900))    # 13th in window -> 2h, not 30m
    assert abs((await env.conf.all())["next_bump_at"] - (time.time() + 7200)) < 5
    await env.cog.br_seed(ctx, 99)
    assert "between 0 and 50" in ctx.sent[-1][0][0]


async def test_reminders_off_pays_but_never_reminds(env):
    await env.cog._apply_reminders(env.guild, None, False)
    await env.cog._handle(make_msg(env.guild, mid=800))
    g = await env.conf.all()
    assert env.bank.deposits == [(42, 100)]
    assert g["reminded"] is True and env.guild.id not in env.cog._timers
    assert "reminder" not in env.guild.channel.sent[0]["embed"].description
    await env.cog._tick_guild(env.guild)
    assert len(env.guild.channel.sent) == 1                # just the reward message
    await env.cog._apply_reminders(env.guild, None, True)
    await env.cog._handle(make_msg(env.guild, mid=801))
    assert (await env.conf.all())["reminded"] is False


async def test_debug_and_replay_recover_a_missed_bump(env):
    missed = make_msg(env.guild, mid=555, text="Bump done! \U0001f44d\nReminder set for later")
    other = make_msg(env.guild, mid=556, text="hello", author=7)
    env.guild.channel.stored = [missed, other]
    ctx = make_ctx(env)
    await env.cog.br_debug(ctx)
    out = ctx.sent[-1][0][0]
    assert "555" in out and "SUCCESS" in out and "556" not in out
    await env.cog.br_replay(ctx, 999)
    assert "Couldn't find" in ctx.sent[-1][0][0]
    await env.cog.br_replay(ctx, 556)
    assert "isn't a Disboard" in ctx.sent[-1][0][0]
    await env.cog.br_replay(ctx, 555)
    assert env.bank.deposits == [(42, 100)]
    await env.cog.br_replay(ctx, 555)                      # replay twice never double-pays
    assert env.bank.deposits == [(42, 100)]


V2_TEXT = "Bump done! \U0001f44d\nCheck it out on DISBOARD.\nReminder set for Wednesday, September 30, 2026 5:19 PM (in 2 hours)."


async def test_components_v2_bump_message_is_detected_and_paid(env):
    await env.cog._handle(make_msg(env.guild, mid=321, text=V2_TEXT, v2=True))
    assert env.bank.deposits == [(42, 100)]
    assert (await env.conf.all())["last_bumper"] == 42


async def test_components_v2_non_bump_text_is_ignored(env):
    await env.cog._handle(make_msg(env.guild, mid=322, text="Something else\nentirely", v2=True))
    assert env.bank.deposits == []


# ------------------------------------------------------------ settings (the panel's apply methods)

async def test_enable_needs_a_channel_and_channel_role_are_saved(env):
    await env.conf.channel_id.set(None)
    await env.conf.enabled.set(False)
    with pytest.raises(br.PanelError):
        await env.cog._apply_enabled(env.guild, None, True)
    assert await env.conf.enabled() is False
    with pytest.raises(br.PanelError):
        await env.cog._apply_channel(env.guild, None, None)
    chan = SimpleNamespace(id=77, mention="<#77>")
    await env.cog._apply_channel(env.guild, None, chan)
    assert "on" in await env.cog._apply_enabled(env.guild, None, True) and await env.conf.enabled() is True
    assert "off" in await env.cog._apply_enabled(env.guild, None, False)
    await env.cog._apply_role(env.guild, None, SimpleNamespace(id=5, name="Bumpers"))
    assert await env.conf.role_id() == 5
    await env.cog._apply_role(env.guild, None, None)
    assert await env.conf.role_id() is None


async def test_reward_and_streak_settings(env):
    for bad in ({"min": "-1", "max": "5"}, {"min": "x", "max": "5"}, {}):
        with pytest.raises(br.PanelError):
            await env.cog._apply_reward(env.guild, None, bad)
    await env.cog._apply_reward(env.guild, None, {"min": "900", "max": "300"})   # swapped like before
    g = await env.conf.all()
    assert (g["min_reward"], g["max_reward"]) == (300, 900)
    for bad in ({"pct": "-1", "steps": "2"}, {"pct": "5", "steps": "-1"}, {"pct": "a", "steps": "1"}):
        with pytest.raises(br.PanelError):
            await env.cog._apply_streak(env.guild, None, bad)
    await env.cog._apply_streak(env.guild, None, {"pct": "20", "steps": "3"})
    g = await env.conf.all()
    assert (g["streak_bonus_pct"], g["streak_max"]) == (20, 3)


async def test_settings_opens_the_panel_for_admins_and_prints_for_mods(env, monkeypatch):
    opened = []

    async def fake_open(ctx, cog, specs, *, title, intro=""):
        opened.append((title, [s.key for s in specs]))
    monkeypatch.setattr(br, "open_panel", fake_open)
    ctx = make_ctx(env)
    ctx.author = SimpleNamespace(guild_permissions=SimpleNamespace(administrator=False, manage_guild=True))
    await env.cog.br_settings(ctx)
    assert opened == [("Bump rewards", ["enabled", "channel", "role", "mode", "reward", "discordme", "streak", "reminders", "lead", "payments"])]
    ctx = make_ctx(env)
    ctx.author = SimpleNamespace(guild_permissions=SimpleNamespace(administrator=False, manage_guild=False))
    await env.cog.br_settings(ctx)
    assert len(opened) == 1 and ctx.sent[-1][1]["embed"].title == "bumpreward settings"


async def test_version_probe_and_removed_setters(env):
    ctx = make_ctx(env)
    await env.cog.br_version(ctx)
    assert ctx.sent[-1][0][0] == f"bumpreward v{br.COG_VERSION}"
    for gone in ("br_enabled", "br_channel", "br_role", "br_reward", "br_streak", "br_reminders", "br_lead", "br_mode"):
        assert not hasattr(br.BumpReward, gone)
    for kept in ("br_top", "br_status", "br_settings", "br_debug", "br_replay", "br_seed", "br_nexttimer", "br_version"):
        assert hasattr(br.BumpReward, kept)


EARLY = "Bump done!\n:zap: Bumped early with **DISBOARD Pro**! Used 1 accelerated bump (0 of 12 left)."


@pytest.mark.parametrize("v2", [False, True])
async def test_early_pro_bump_earns_nothing_and_keeps_the_streak(env, v2):
    await env.cog._handle(make_msg(env.guild, mid=1))
    await env.cog._handle(make_msg(env.guild, mid=2, uid=43, text=EARLY, v2=v2))
    assert env.bank.deposits == [(42, 100)]
    assert len(env.guild.channel.sent) == 1
    g = await env.conf.all()
    assert g["last_bumper"] == 42 and g["run_count"] == 1
    assert g["daily"]["counts"] == {"42": 1}
    assert len(g["recent_bumps"]) == 2   # still counted toward the Pro timer


async def test_current_disboard_wording_pays_a_normal_bump(env):
    text = "@member bumped this server.\nNo accelerated bump was used, a normal bump was already possible."
    await env.cog._handle(make_msg(env.guild, mid=1, text=text))
    assert env.bank.deposits == [(42, 100)]


ALICE = 555


def alice_card(env, mid, uid=43, author=ALICE, bot=True, created=None):
    m = make_msg(env.guild, mid=mid, text=None, author=author)
    m.author.bot = bot
    m.embeds = [discord.Embed(title="\u2705 Discord.me bumped", description=f"Bumped by <@{uid}>")]
    m.created_at = created or datetime(2026, 12, 30, 23, 57, tzinfo=timezone.utc)
    return m


async def test_discordme_button_pays_once_per_window(env):
    await env.conf.discordme_bot_id.set(ALICE)
    await env.conf.discordme_min.set(300)
    await env.conf.discordme_max.set(300)
    await env.cog._handle(alice_card(env, 1))
    await env.cog._handle(alice_card(env, 1))
    await env.cog._handle(alice_card(env, 2, uid=42))   # same 6h window
    assert env.bank.deposits == [(43, 300)]
    await env.cog._handle(alice_card(env, 3, uid=42, created=datetime(2026, 12, 31, 5, 57, tzinfo=timezone.utc)))
    assert env.bank.deposits == [(43, 300), (42, 300)]
    assert (await env.conf.all())["last_bumper"] == 0    # Disboard streak untouched


async def test_discordme_ignores_other_bots_and_people(env):
    await env.conf.discordme_bot_id.set(ALICE)
    await env.cog._handle(alice_card(env, 1, author=556))
    await env.cog._handle(alice_card(env, 2, bot=False))
    assert env.bank.deposits == []


async def test_discordme_setup_moves_the_range_once(env):
    bot_member = SimpleNamespace(id=ALICE, bot=True, mention="<@555>")
    sent = []

    async def send(*a, **k):
        sent.append(a)

    ctx = SimpleNamespace(guild=env.guild, send=send)
    for _ in range(2):
        await env.cog.br_discordme(ctx, bot_member)
    g = await env.conf.all()
    assert (g["discordme_min"], g["discordme_max"], g["min_reward"], g["max_reward"]) == (100, 100, 50, 50)
