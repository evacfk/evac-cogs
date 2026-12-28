"""Behaviour tests for Verdict against fakes. Proves the logic and clean imports, not live Discord behaviour
(real buttons/ephemerals, reaction events, role edits)."""
import importlib
import sys
import types
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from verdict import _testkit as tk

LA = ZoneInfo("America/Los_Angeles")


def ts(y, mo, d, h=10, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=LA).timestamp()


@pytest.fixture
def mod(monkeypatch):
    tk.install(monkeypatch)
    tk.install_ui(monkeypatch)
    for name in ("verdict.verdict", "verdict.embeds", "verdict.acro", "verdict.acro_embeds"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    import discord
    if not hasattr(discord.ui, "Button") or not hasattr(discord.ui.Button, "__init__"):
        pass
    cog = importlib.import_module("verdict.verdict")
    yield cog
    for name in ("verdict.verdict", "verdict.embeds", "verdict.acro", "verdict.acro_embeds"):
        sys.modules.pop(name, None)


class Member:
    def __init__(self, guild, uid, roles=()):
        self.id, self.guild, self.roles, self.bot = uid, guild, list(roles), False
        self.display_name = f"user{uid}"
        guild.members.append(self)

    async def add_roles(self, *r, reason=None):
        self.roles += [x for x in r if x not in self.roles]

    async def remove_roles(self, *r, reason=None):
        self.roles = [x for x in self.roles if x not in r]


class Click:
    def __init__(self, guild, user, cid):
        self.guild, self.user, self.data = guild, user, {"custom_id": cid}
        self.out, outer = [], self

        class Resp:
            def is_done(self):
                return bool(outer.out)

            async def send_message(self, content=None, **kw):
                outer.out.append(("send", content, kw))

            async def edit_message(self, **kw):
                outer.out.append(("edit", kw.get("content"), kw))

        self.response = Resp()
        self.followups = []

        class Follow:
            async def send(self, content=None, **kw):
                outer.followups.append(content)

        self.followup = Follow()


@pytest.fixture
async def env(mod):
    g = tk.FakeGuild()
    chan = g.add_channel(100, "cuddle")
    review = g.add_channel(101, "review")
    review.permissions_for = lambda role: types.SimpleNamespace(view_channel=False)
    bot = tk.FakeBot(g)
    bot.user = types.SimpleNamespace(id=999)
    bot.get_guild = lambda gid: g if gid == g.id else None
    owner_ids = {1}

    async def is_owner(m):
        return m.id in owner_ids
    bot.is_owner = is_owner
    cog = mod.Verdict(bot)
    conf = cog.config.guild(g)
    await conf.channel_id.set(chan.id)
    await conf.review_channel_id.set(review.id)
    await conf.enabled.set(True)
    return types.SimpleNamespace(mod=mod, cog=cog, g=g, chan=chan, review=review, conf=conf)


async def play(env, user, a, p):
    cur = await env.conf.current()
    cid = lambda kind, i: f"verdict:{kind}:{cur['qid']}:{i}"  # noqa: E731
    first = Click(env.g, user, cid("a", a))
    await env.cog.on_interaction(first)
    second = Click(env.g, user, cid("p", p))
    await env.cog.on_interaction(second)
    return first, second


async def test_tick_posts_once_a_day_at_the_right_hour(env):
    await env.conf.question_hour.set(9)
    await env.cog._tick(env.g, ts(2026, 10, 5, 8))
    assert not env.chan.sent  # before 9am Pacific
    await env.cog._tick(env.g, ts(2026, 10, 5, 9, 5))
    assert len(env.chan.sent) == 1
    await env.cog._tick(env.g, ts(2026, 10, 5, 18))
    assert len(env.chan.sent) == 1  # once per day
    msg = env.chan.sent[0]
    cur = await env.conf.current()
    assert msg.id == cur["message_id"] and cur["seq"] == 1
    assert msg.embed.title.endswith("#1") and len(cur["options"]) >= 2


async def test_daily_game_openings_share_one_role_ping_per_day(env):
    import asyncio

    role = env.g.add_role(1586972205412257792, "Daily Games")
    now = ts(2026, 10, 5)
    await env.conf.acro_enabled.set(True)
    await asyncio.gather(env.cog._tick(env.g, now), env.cog._acro_tick(env.g, now), env.cog._drop_tick(env.g, now))

    assert len(env.chan.sent) == 3
    pings = [post for post in env.chan.sent if role.mention in (post.content or "")]
    assert len(pings) == 1
    mentions = pings[0].kw["allowed_mentions"]
    assert mentions.roles == [role]
    assert mentions.users is mentions.everyone is False

    await env.cog._drop_tick(env.g, ts(2026, 10, 6))
    assert env.chan.sent[-1].content.startswith("🐇 **Rabbit Drop")
    assert role.mention in env.chan.sent[-1].content

    await env.cog._apply_ping_role(env.g, None, None)
    await env.cog._drop_tick(env.g, ts(2026, 10, 7))
    assert role.mention not in env.chan.sent[-1].content


async def test_wordle_reminds_once_per_pacific_day_in_bot_commands(env):
    import asyncio

    from verdict.notifications import wordle_tick

    env.g.add_role(1586972205412257792, "Daily Games")
    channel = env.g.add_channel(1546909458582474772, "bot-commands")
    await env.conf.enabled.set(False)

    async def tick(day, hour):
        await wordle_tick(env.g, env.conf, env.cog._lock(env.g.id), ts(2026, 10, day, hour))

    await tick(5, 8)
    assert not channel.sent
    await asyncio.gather(tick(5, 9), tick(5, 9))
    assert len(channel.sent) == 1
    assert channel.sent[0].content == "Play today’s Wordle with `/wordle`."
    assert channel.sent[0].kw["allowed_mentions"].roles is False
    assert await env.conf.wordle_reminder_date() == "2026-10-05"
    await tick(6, 9)
    assert len(channel.sent) == 2
    assert not env.chan.sent


async def test_queue_goes_before_seeds_and_credits_submitter(env):
    async with env.conf.queue() as q:
        q.append({"question": "Q one?", "options": ["a", "b"], "submitter_id": 42})
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    cur = await env.conf.current()
    assert cur["question"] == "Q one?" and cur["submitter_id"] == 42
    assert await env.conf.queue() == []
    assert any(f.name == "Question by" for f in env.chan.sent[0].embed.fields)


async def test_answer_then_guess_locks_in_and_counts_streak(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    u = Member(env.g, 10)
    first, second = await play(env, u, 0, 1)
    assert "Now guess" in first.out[0][1] and first.out[0][2]["ephemeral"]
    assert "Locked in" in second.out[0][1] and "Streak: 1" in second.out[0][1]
    cur = await env.conf.current()
    assert cur["answers"] == {"10": 0} and cur["predictions"] == {"10": 1}
    # tapping again changes nothing
    again = Click(env.g, u, f"verdict:a:{cur['qid']}:1")
    await env.cog.on_interaction(again)
    assert "Locked in" in again.out[0][1]
    assert (await env.conf.current())["answers"] == {"10": 0}
    assert [(e, a[1:]) for e, *a in getattr(env.cog.bot, "dispatched", []) if e == "wonderland_quest"] == [("wonderland_quest", ["verdict", 1])]   # daily quests: once


async def test_guess_without_answer_is_refused(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    cur = await env.conf.current()
    c = Click(env.g, Member(env.g, 11), f"verdict:p:{cur['qid']}:0")
    await env.cog.on_interaction(c)
    assert "answer first" in c.out[0][1]
    assert (await env.conf.current())["predictions"] == {}


async def test_old_question_buttons_are_closed(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    old = (await env.conf.current())["qid"]
    await env.cog.post_daily(env.g, ts(2026, 10, 6))
    c = Click(env.g, Member(env.g, 12), f"verdict:a:{old}:0")
    await env.cog.on_interaction(c)
    assert "closed" in c.out[0][1]


async def test_other_custom_ids_and_dms_are_ignored(env):
    c = Click(env.g, Member(env.g, 13), "wonderevents:going")
    await env.cog.on_interaction(c)
    assert c.out == []


async def test_reveal_scores_streaks_and_final_post(env):
    async with env.conf.queue() as q:
        q.append({"question": "Cats or dogs?", "options": ["Cats", "Dogs"], "submitter_id": None})
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    first_msg = env.chan.sent[0]
    users = [Member(env.g, 100 + i) for i in range(10)]
    for i, u in enumerate(users):
        await play(env, u, 0 if i < 9 else 1, 0)   # 9 say cats, 1 dog; everyone guesses cats
    dropout = Member(env.g, 200)
    cur = await env.conf.current()
    await env.cog.on_interaction(Click(env.g, dropout, f"verdict:a:{cur['qid']}:0"))  # answered, never guessed

    await env.cog.post_daily(env.g, ts(2026, 10, 6))
    assert first_msg.view is None and "final" in first_msg.embed.title
    assert "91%" in first_msg.embed.description and "Lone wolves" in first_msg.embed.fields[0].value
    yest = next(f for f in env.chan.sent[1].embed.fields if f.name.endswith("Yesterday"))
    assert "Cats (91%)" in yest.value and "11 voted" in yest.value  # everyone's answer counts for the crowd...
    m = env.cog.config.member(users[0])
    assert (await m.played(), await m.correct()) == (1, 1)
    wolf = env.cog.config.member(users[9])
    assert (await wolf.played(), await wolf.correct()) == (1, 1)  # guessed the crowd right though they differed
    assert await env.cog.config.member(dropout).played() == 0   # ...but only answer + guess earns a score or a streak
    scores = (await env.conf.months())["2026-10"]
    assert scores["100"] == [1, 1]


async def test_streak_grows_across_days_and_resets_after_a_miss(env):
    u = Member(env.g, 20)
    for day in (5, 6, 7):
        await env.cog.post_daily(env.g, ts(2026, 10, day))
        await play(env, u, 0, 0)
    assert await env.cog.config.member(u).streak() == 3
    await env.cog.post_daily(env.g, ts(2026, 10, 8))   # skipped
    await env.cog.post_daily(env.g, ts(2026, 10, 9))
    await play(env, u, 0, 0)
    m = env.cog.config.member(u)
    assert await m.streak() == 1 and await m.best_streak() == 3


async def test_streak_milestone_is_called_out_in_the_reveal(env):
    u = Member(env.g, 21)
    for day in range(1, 8):
        await env.cog.post_daily(env.g, ts(2026, 10, day))
        await play(env, u, 0, 0)
    await env.cog.post_daily(env.g, ts(2026, 10, 8))
    text = env.chan.sent[-1].embed.fields[-1].value
    assert "Streak milestones" in text and "<@21> (7)" in text


async def test_mind_reader_role_goes_to_last_months_best_and_moves(env):
    role = env.g.add_role(900, "Mind Reader")
    await env.conf.mind_reader_role_id.set(role.id)
    old = Member(env.g, 30, roles=[role])
    best, other = Member(env.g, 31), Member(env.g, 32)
    await env.cog.post_daily(env.g, ts(2026, 9, 28))     # first run: sets the month, no award
    assert role in old.roles
    async with env.conf.months() as months:
        months["2026-09"] = {"31": [4, 6], "32": [3, 9], "30": [1, 9]}
    await env.cog.post_daily(env.g, ts(2026, 10, 1))
    assert role in best.roles and role not in old.roles and role not in other.roles
    assert "<@31>" in env.chan.sent[-1].embed.fields[-1].value
    await env.cog.post_daily(env.g, ts(2026, 10, 2))     # same month: no second award
    assert all(f.name != "\N{CROWN} Mind Reader" for f in env.chan.sent[-1].embed.fields)


async def test_empty_day_does_not_crash(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    await env.cog.post_daily(env.g, ts(2026, 10, 6))
    assert "Nobody answered" in env.chan.sent[1].embed.fields[-1].value


async def test_seed_questions_do_not_repeat_until_exhausted(env):
    seen = []
    for day in range(1, 11):
        await env.cog.post_daily(env.g, ts(2026, 10, day))
        seen.append((await env.conf.current())["question"])
    assert len(set(seen)) == 10


class Ctx:
    def __init__(self, env, author):
        self.guild, self.author, self.sent = env.g, author, []

    async def send(self, content=None, **kw):
        self.sent.append(content)


def cmd(env, name):
    fn = getattr(env.mod.Verdict, name)
    return getattr(fn, "callback", fn)


async def test_suggest_goes_to_private_channel_and_owner_tick_queues_it(env):
    author = Member(env.g, 50)
    ctx = Ctx(env, author)
    await cmd(env, "verdict_suggest")(env.cog, ctx, text="Best snack? | Chips | Candy")
    assert "Sent for approval" in ctx.sent[-1]
    review_msg = env.review.sent[0]
    assert review_msg.reactions == ["✅", "❌"]
    assert list((await env.conf.pending()).values())[0]["submitter_id"] == 50

    rando = types.SimpleNamespace(guild_id=env.g.id, user_id=77, message_id=review_msg.id, emoji="✅")
    await env.cog.on_raw_reaction_add(rando)
    assert await env.conf.queue() == [] and len(await env.conf.pending()) == 1   # a non-owner can't approve

    owner = types.SimpleNamespace(guild_id=env.g.id, user_id=1, message_id=review_msg.id, emoji="✅")
    await env.cog.on_raw_reaction_add(owner)
    q = await env.conf.queue()
    assert q[0]["question"] == "Best snack?" and q[0]["submitter_id"] == 50
    assert await env.conf.pending() == {} and "Approved" in review_msg.embed.footer.text if hasattr(review_msg.embed, "footer") else True


async def test_cross_rejects_and_nothing_is_queued(env):
    ctx = Ctx(env, Member(env.g, 51))
    await cmd(env, "verdict_suggest")(env.cog, ctx, text="Q? | a | b")
    mid = env.review.sent[0].id
    await env.cog.on_raw_reaction_add(types.SimpleNamespace(guild_id=env.g.id, user_id=1, message_id=mid, emoji="❌"))
    assert await env.conf.queue() == [] and await env.conf.pending() == {}


async def test_extra_approver_can_approve(env):
    await env.conf.approver_ids.set([77])
    ctx = Ctx(env, Member(env.g, 52))
    await cmd(env, "verdict_suggest")(env.cog, ctx, text="Q? | a | b")
    mid = env.review.sent[0].id
    await env.cog.on_raw_reaction_add(types.SimpleNamespace(guild_id=env.g.id, user_id=77, message_id=mid, emoji="✅"))
    assert len(await env.conf.queue()) == 1


async def test_suggest_limits_and_validation(env):
    author = Member(env.g, 53)
    ctx = Ctx(env, author)
    await cmd(env, "verdict_suggest")(env.cog, ctx, text="just words")
    assert "question | option" in ctx.sent[-1] and not env.review.sent
    await cmd(env, "verdict_suggest")(env.cog, ctx, text="Q1? | a | b")
    await cmd(env, "verdict_suggest")(env.cog, ctx, text="Q2? | a | b")
    assert "Slow down" in ctx.sent[-1] and len(env.review.sent) == 1   # cooldown
    await env.cog.config.member(author).last_suggest_ts.set(0)
    async with env.conf.pending() as p:
        p["x"] = {"question": "q", "options": ["a", "b"], "submitter_id": 53}
        p["y"] = {"question": "q", "options": ["a", "b"], "submitter_id": 53}
    await cmd(env, "verdict_suggest")(env.cog, ctx, text="Q3? | a | b")
    assert "waiting for approval" in ctx.sent[-1] and len(env.review.sent) == 1


async def test_suggest_closed_without_review_channel(env):
    await env.conf.review_channel_id.set(None)
    ctx = Ctx(env, Member(env.g, 54))
    await cmd(env, "verdict_suggest")(env.cog, ctx, text="Q? | a | b")
    assert "aren't open" in ctx.sent[-1]


async def test_review_channel_must_be_private(env):
    ctx = Ctx(env, Member(env.g, 1))
    public = env.g.add_channel(102, "public")
    public.permissions_for = lambda role: types.SimpleNamespace(view_channel=True)
    with pytest.raises(env.mod.PanelError, match="seen by @everyone"):
        await env.cog._apply_review_channel(env.g, ctx.author, public)
    assert await env.conf.review_channel_id() == 101
    private = env.g.add_channel(103, "private")
    private.permissions_for = lambda role: types.SimpleNamespace(view_channel=False)
    await env.cog._apply_review_channel(env.g, ctx.author, private)
    assert await env.conf.review_channel_id() == 103


async def test_staff_commands_need_a_staff_role(env):
    nobody = Ctx(env, Member(env.g, 60))
    await cmd(env, "verdict_add")(env.cog, nobody, text="Q? | a | b")
    assert "Only Staff" in nobody.sent[-1] and await env.conf.queue() == []
    mod = Ctx(env, Member(env.g, 61, roles=[types.SimpleNamespace(id=426696709780013066)]))
    await cmd(env, "verdict_add")(env.cog, mod, text="Q? | a | b")
    assert len(await env.conf.queue()) == 1
    await cmd(env, "verdict_remove")(env.cog, mod, 1)
    assert await env.conf.queue() == []


async def test_disabled_guild_posts_nothing(env):
    await env.conf.enabled.set(False)
    await env.cog._tick(env.g, ts(2026, 10, 5, 12))
    assert not env.chan.sent


async def test_delete_data_removes_answers_and_scores(env):
    u = Member(env.g, 70)
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    await play(env, u, 0, 0)
    async with env.conf.months() as m:
        m["2026-10"] = {"70": [1, 2]}
    await env.cog.red_delete_data_for_user(requester="user", user_id=70)
    cur = await env.conf.current()
    assert cur["answers"] == {} and (await env.conf.months())["2026-10"] == {}
    assert await env.cog.config.member(u).streak() == 0


async def test_someone_who_never_guessed_is_not_named_a_lone_wolf(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    for i in range(8):
        await play(env, Member(env.g, 300 + i), 0, 0)
    cur = await env.conf.current()
    await env.cog.on_interaction(Click(env.g, Member(env.g, 399), f"verdict:a:{cur['qid']}:1"))  # minority, no guess
    await env.cog.post_daily(env.g, ts(2026, 10, 6))
    assert "399" not in str(env.chan.sent[1].embed.fields[0].value)


async def test_settings_command_works_while_a_question_is_open(env):
    # Regression: a stored dict under a None default makes Red's Config.all() raise TypeError on the real bot.
    await env.cog._tick(env.g, ts(2026, 10, 5, 10, 5))
    assert await env.conf.current()
    mod = Ctx(env, Member(env.g, 61, roles=[types.SimpleNamespace(id=426696709780013066)]))
    mod.author.guild_permissions = types.SimpleNamespace(administrator=False, manage_guild=False)
    await cmd(env, "verdict_settings")(env.cog, mod)
    assert "Daily Verdict" in mod.sent[-1]


async def test_manual_post_after_midnight_does_not_block_the_9am_post(env):
    """Regression: a .verdict post at 12:36am used up the day, so the 9am tick never fired."""
    await env.conf.question_hour.set(9)
    await env.cog.post_daily(env.g, ts(2026, 10, 4, 0, 36))
    assert len(env.chan.sent) == 1
    await env.cog._tick(env.g, ts(2026, 10, 4, 10, 5))
    assert len(env.chan.sent) == 2
    await env.cog._tick(env.g, ts(2026, 10, 4, 18))
    assert len(env.chan.sent) == 2  # still once at the scheduled hour


async def test_manual_post_in_the_afternoon_still_counts_for_the_day(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 4, 15))
    await env.cog._tick(env.g, ts(2026, 10, 4, 18))
    assert len(env.chan.sent) == 1
    await env.cog._tick(env.g, ts(2026, 10, 5, 10, 5))
    assert len(env.chan.sent) == 2


async def test_close_keeps_participants_and_results_command_lists_them(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    for uid, a, p in ((10, 0, 0), (11, 0, 1), (12, 1, 0)):
        await play(env, Member(env.g, uid), a, p)
    await env.cog.post_daily(env.g, ts(2026, 10, 6))
    hist = await env.conf.history()
    assert len(hist) == 1 and hist[0]["seq"] == 1
    assert hist[0]["players"] == ["10", "11", "12"] and hist[0]["readers"] == ["10", "12"]
    assert "answers" not in hist[0] and "predictions" not in hist[0]  # who picked what is not kept

    ctx = Ctx(env, Member(env.g, 1))  # bot owner
    await cmd(env, "verdict_results")(env.cog, ctx)
    out = "\n".join(ctx.sent)
    assert "<@10>" in out and "<@11>" in out and "<@12>" in out and "3 played" in out and "2 read the crowd" in out

    rando = Ctx(env, Member(env.g, 99))
    await cmd(env, "verdict_results")(env.cog, rando)
    assert "Only Staff" in rando.sent[0]


async def test_results_with_no_history_and_unknown_number(env):
    ctx = Ctx(env, Member(env.g, 1))
    await cmd(env, "verdict_results")(env.cog, ctx)
    assert "No closed questions" in ctx.sent[0]
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    await env.cog.post_daily(env.g, ts(2026, 10, 6))
    ctx2 = Ctx(env, Member(env.g, 1))
    await cmd(env, "verdict_results")(env.cog, ctx2, number=7)
    assert "isn't one of them" in ctx2.sent[0]


async def test_question_embed_explains_the_two_taps_scoring_and_public_results(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    fields = {f.name: f.value for f in env.chan.sent[0].embed.fields}
    how = fields["How to play"]
    assert "your own answer" in how and "most people" in how and "Tap an answer again" in how
    assert "Mind Reader" in how and "streak" in how
    footer = fields_footer = env.chan.sent[0].embed.footer.text
    assert "who picked what" in footer and "12am" in footer


async def test_step_two_prompt_says_how_the_guess_scores(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    first, _ = await play(env, Member(env.g, 10), 0, 1)
    assert "Step 2 of 2" in first.out[0][1] and "matches the winning answer" in first.out[0][1]


async def test_final_post_lists_who_voted_for_each_option(env):
    async with env.conf.queue() as q:
        q.append({"question": "Cats or dogs?", "options": ["Cats", "Dogs"], "submitter_id": None})
    await env.cog.post_daily(env.g, ts(2026, 10, 5))
    first_msg = env.chan.sent[0]
    for uid, a, p in ((101, 0, 0), (102, 0, 1), (103, 1, 0), (104, 0, 0)):
        await play(env, Member(env.g, uid), a, p)
    dropout = Member(env.g, 200)
    cur = await env.conf.current()
    await env.cog.on_interaction(Click(env.g, dropout, f"verdict:a:{cur['qid']}:1"))  # answered, never guessed
    await env.cog.post_daily(env.g, ts(2026, 10, 6))
    desc = first_msg.embed.description
    cats, dogs = desc.split("**B.**")
    assert "<@101>\N{BRAIN}" in cats and "<@102>" in cats and "<@102>\N{BRAIN}" not in cats  # 101 guessed Cats (won), 102 guessed Dogs
    assert "<@103>" in dogs and "<@200>" in dogs and "<@101>" not in dogs
    assert "<@200>\N{BRAIN}" not in dogs  # no guess, no brain
    assert "guessed the winning answer" in first_msg.embed.footer.text and "lone wolf" in first_msg.embed.footer.text


async def test_final_post_with_a_big_crowd_stays_inside_embed_limits(env):
    emb = importlib.import_module("verdict.embeds")
    cur = {"seq": 1, "question": "q" * 200, "options": ["o" * 40] * 4}
    votes = {str(10**17 + i): i % 4 for i in range(400)}
    e = emb.closed_embed(cur, [100, 100, 100, 100], {0, 1, 2, 3}, ["x" * 1024], votes=votes, readers=set(votes))
    assert len(e.description) <= 4096 and "more" in e.description
    assert len(e.title) + len(e.description) + sum(len(f.name) + len(f.value) for f in e.fields) + len(e.footer.text) <= 6000


async def test_final_post_with_no_votes_has_no_voter_lines(env):
    emb = importlib.import_module("verdict.embeds")
    cur = {"seq": 1, "question": "Q?", "options": ["a", "b"]}
    e = emb.closed_embed(cur, [0, 0], set(), [], votes={})
    assert "<@" not in e.description


# -- private discussion threads ------------------------------------------------

async def test_thread_is_private_voters_only_and_linked_in_the_post(env):
    import discord
    await env.cog.post_daily(env.g, ts(2026, 10, 13))
    [t] = env.chan.threads
    assert t.kw["type"] == discord.ChannelType.private_thread and t.kw["invitable"] is False
    assert t.kw["auto_archive_duration"] == 10080 and t.name.startswith("Verdict #1: ")
    assert (await env.conf.current())["thread_id"] == t.id
    field = next(f for f in env.chan.sent[0].embed.fields if "thread" in f.name.lower())
    assert f"<#{t.id}>" in field.value and "Voters only" in field.value
    assert "Verdict #1" in t.sent[0].content and "already locked in" in t.sent[0].content
    assert t.members == []


async def test_members_are_added_only_after_both_taps(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 13))
    t, cur = env.chan.threads[0], await env.conf.current()
    a, b = Member(env.g, 10), Member(env.g, 11)
    first = Click(env.g, a, f"verdict:a:{cur['qid']}:0")
    await env.cog.on_interaction(first)
    assert t.members == [] and f"<#{t.id}>" not in first.out[0][1]   # answered, has not guessed yet
    second = Click(env.g, a, f"verdict:p:{cur['qid']}:1")
    await env.cog.on_interaction(second)
    assert t.members == [a] and f"<#{t.id}>" in second.out[0][1] and b not in t.members


async def test_failed_add_is_reported_and_a_retap_repairs_it(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 13))
    t, u = env.chan.threads[0], Member(env.g, 10)
    t.fail_add = True
    _, second = await play(env, u, 0, 1)
    assert t.members == [] and "couldn't add you" in second.followups[0]
    t.fail_add = False
    cur = await env.conf.current()
    again = Click(env.g, u, f"verdict:a:{cur['qid']}:0")
    await env.cog.on_interaction(again)
    assert t.members == [u] and f"<#{t.id}>" in again.out[0][1]


async def test_next_post_locks_and_archives_the_old_thread_and_opens_a_new_one(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 13))
    old, first_msg = env.chan.threads[0], env.chan.sent[0]
    await env.cog.post_daily(env.g, ts(2026, 10, 14))
    new = env.chan.threads[-1]
    assert old.archived and old.locked and not new.archived and not new.locked
    assert "Voting is closed" in old.sent[-1].content and str(first_msg.id) in old.sent[-1].content
    assert [t for t in env.chan.threads if not t.locked] == [new]
    yest = next(f for f in env.chan.sent[1].embed.fields if f.name.endswith("Yesterday"))
    assert "<#" not in yest.value   # nobody talked, so there is no public copy to link


async def test_threads_off_posts_without_a_thread_but_still_closes_the_open_one(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 13))
    old = env.chan.threads[0]
    assert "off" in await env.cog._apply_threads(env.g, None, False)
    await env.cog.post_daily(env.g, ts(2026, 10, 14))
    assert len(env.chan.threads) == 1 and old.locked and (await env.conf.current())["thread_id"] is None
    assert not any("thread" in f.name.lower() for f in env.chan.sent[1].embed.fields if "Yesterday" not in f.name)
    assert await env.conf.threads_enabled() is False


async def test_a_failed_thread_does_not_stop_the_post_or_the_voting(env):
    env.chan.fail_create = True
    out = await env.cog.post_daily(env.g, ts(2026, 10, 13))
    assert "Posted" in out and (await env.conf.current())["thread_id"] is None
    assert not any("thread" in f.name.lower() for f in env.chan.sent[0].embed.fields)
    _, second = await play(env, Member(env.g, 10), 0, 1)
    assert "Locked in" in second.out[0][1] and "Discussion thread" not in second.out[0][1] and second.followups == []


async def test_a_thread_that_will_not_lock_is_retried_on_the_next_post(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 13))
    old = env.chan.threads[0]
    old.fail_edit = True
    await env.cog.post_daily(env.g, ts(2026, 10, 14))
    assert not old.locked and await env.conf.thread_cleanup() == [old.id]
    old.fail_edit = False
    await env.cog.post_daily(env.g, ts(2026, 10, 15))
    assert old.locked and old.archived and await env.conf.thread_cleanup() == []
    assert [t for t in env.chan.threads if not t.locked] == [env.chan.threads[-1]]


async def test_thread_is_removed_when_the_post_itself_fails(env):
    from verdict import _testkit

    async def boom(*a, **k):
        raise _testkit.http_error("Forbidden")
    env.chan.send = boom
    out = await env.cog.post_daily(env.g, ts(2026, 10, 13))
    assert "couldn't post" in out and env.chan.threads[0].deleted


async def test_discussion_is_copied_to_a_public_locked_thread_under_the_results(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 13))
    old, results = env.chan.threads[0], env.chan.sent[0]
    ann, bo = Member(env.g, 10), Member(env.g, 11)
    old.say(ann, "obviously a sandwich")
    old.say(bo, "nope\nnot even close", attachments=("https://cdn/x.png",))
    old.say(ann, "", system=True)                      # system lines and bot posts are not copied
    old.say(env.cog.bot.user, "hello", bot=True)
    old.say(bo, "")                                    # empty message with no attachment
    await env.cog.post_daily(env.g, ts(2026, 10, 14))
    pub = next(t for t in env.chan.threads if t.kw.get("public"))
    text = "\n".join(m.content for m in pub.sent)
    assert "user10:** obviously a sandwich" in text and "user11:** nope\nnot even close https://cdn/x.png" in text
    assert "hello" not in text and text.count("user10") == 1
    assert pub.archived and pub.locked and pub.name == old.name
    assert pub.parent is results.channel and pub.kw["auto_archive_duration"] == 10080
    assert [t for t in env.chan.threads if not t.locked] == [env.chan.threads[-1]] and not env.chan.threads[-1].kw.get("public")
    yest = next(f for f in env.chan.sent[1].embed.fields if f.name.endswith("Yesterday"))
    assert f"<#{pub.id}>" in yest.value and "discussion" in yest.value
    assert all(m.kw["allowed_mentions"].users is False for m in pub.sent)


async def test_a_failed_public_copy_leaves_the_private_thread_locked_and_the_post_fine(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 13))
    old = env.chan.threads[0]
    old.say(Member(env.g, 10), "hi")
    env.chan.fail_public = True
    out = await env.cog.post_daily(env.g, ts(2026, 10, 14))
    assert "Posted" in out and old.locked and old.archived
    assert not any(t.kw.get("public") for t in env.chan.threads)
    yest = next(f for f in env.chan.sent[1].embed.fields if f.name.endswith("Yesterday"))
    assert "<#" not in yest.value


async def test_a_public_copy_that_will_not_lock_is_retried(env):
    await env.cog.post_daily(env.g, ts(2026, 10, 13))
    env.chan.threads[0].say(Member(env.g, 10), "hi")
    env.chan.new_public_fail_edit = True
    await env.cog.post_daily(env.g, ts(2026, 10, 14))
    pub = next(t for t in env.chan.threads if t.kw.get("public"))
    assert not pub.locked and await env.conf.thread_cleanup() == [pub.id]
    pub.fail_edit = False
    await env.cog.post_daily(env.g, ts(2026, 10, 15))
    assert pub.locked and pub.archived and await env.conf.thread_cleanup() == []


# ------------------------------------------------------------ settings (the panel's apply methods)

async def test_enable_needs_a_channel_and_hour_is_validated(env):
    await env.conf.channel_id.set(None)
    await env.conf.enabled.set(False)
    with pytest.raises(env.mod.PanelError):
        await env.cog._apply_enabled(env.g, None, True)
    assert await env.conf.enabled() is False
    await env.cog._apply_channel(env.g, None, env.chan)
    assert "on" in await env.cog._apply_enabled(env.g, None, True) and await env.conf.enabled() is True
    assert "off" in await env.cog._apply_enabled(env.g, None, False)
    for bad in ("24", "-1", "x", ""):
        with pytest.raises(env.mod.PanelError):
            await env.cog._apply_hour(env.g, None, {"hour": bad})
    await env.cog._apply_hour(env.g, None, {"hour": "7"})
    assert await env.conf.question_hour() == 7
    with pytest.raises(env.mod.PanelError):
        await env.cog._apply_channel(env.g, None, None)


async def test_roles_and_approvers(env):
    role = env.g.add_role(900, "Pingers")
    await env.cog._apply_ping_role(env.g, None, role)
    await env.cog._apply_mind_reader_role(env.g, None, role)
    assert await env.conf.ping_role_id() == 900 and await env.conf.mind_reader_role_id() == 900
    await env.cog._apply_ping_role(env.g, None, None)
    await env.cog._apply_mind_reader_role(env.g, None, None)
    assert await env.conf.ping_role_id() == 0 and await env.conf.mind_reader_role_id() is None
    a, b = Member(env.g, 111111111111111111), Member(env.g, 222222222222222222)
    msg = await env.cog._apply_approvers(env.g, None, {"ids": "<@111111111111111111>, 222222222222222222 111111111111111111"})
    assert await env.conf.approver_ids() == [a.id, b.id] and "user111111111111111111" in msg
    with pytest.raises(env.mod.PanelError):
        await env.cog._apply_approvers(env.g, None, {"ids": "333333333333333333"})
    assert await env.conf.approver_ids() == [a.id, b.id]
    await env.cog._apply_approvers(env.g, None, {"ids": ""})
    assert await env.conf.approver_ids() == []


async def test_settings_opens_the_panel_for_admins_and_prints_for_mods(env, monkeypatch):
    opened = []

    async def fake_open(ctx, cog, specs, *, title, intro=""):
        opened.append((title, [s.key for s in specs]))
    monkeypatch.setattr(env.mod, "open_panel", fake_open)
    mod_ctx = Ctx(env, Member(env.g, 61, roles=[types.SimpleNamespace(id=426696709780013066)]))
    mod_ctx.author.guild_permissions = types.SimpleNamespace(administrator=False, manage_guild=False)
    await cmd(env, "verdict_settings")(env.cog, mod_ctx)
    assert opened == [] and "Daily Verdict v" in mod_ctx.sent[-1]
    admin_ctx = Ctx(env, Member(env.g, 62, roles=[types.SimpleNamespace(id=426696709780013066)]))
    admin_ctx.author.guild_permissions = types.SimpleNamespace(administrator=False, manage_guild=True)
    await cmd(env, "verdict_settings")(env.cog, admin_ctx)
    assert opened == [("Daily Verdict", ["enabled", "channel", "hour", "ping_role", "threads", "drop_enabled", "review_channel",
                                         "approvers", "mind_reader_role", "acro_enabled", "acro_prize",
                                         "acro_themes", "acro_start", "acro_cancel"])]
    nobody = Ctx(env, Member(env.g, 63))
    await cmd(env, "verdict_settings")(env.cog, nobody)
    assert "Only Staff" in nobody.sent[-1] and len(opened) == 1


async def test_removed_setter_commands_are_gone(env):
    for gone in ("channel", "reviewchannel", "approvers", "hour", "pingrole", "mindreaderrole", "threads", "enable", "disable"):
        assert not hasattr(env.mod.Verdict, f"verdict_{gone}")
    for kept in ("add", "queue", "remove", "post", "settings", "top", "results", "suggest", "version"):
        assert hasattr(env.mod.Verdict, f"verdict_{kept}")


class _EphCtx(Ctx):
    async def send(self, content=None, **kw):
        self.sent.append(content)
        self.kws = getattr(self, "kws", []) + [kw]


async def test_suggest_replies_are_ephemeral_so_slash_users_keep_it_private(env):
    ctx = _EphCtx(env, Member(env.g, 51))
    await cmd(env, "verdict_suggest")(env.cog, ctx, text="just words")           # invalid
    await cmd(env, "verdict_suggest")(env.cog, ctx, text="Q? | a | b")           # accepted
    await cmd(env, "verdict_suggest")(env.cog, ctx, text="Q2? | a | b")          # cooldown
    assert len(ctx.kws) == 3 and all(k.get("ephemeral") is True for k in ctx.kws)


def test_public_slash_commands():
    """Real discord.py: standalone Rabbit Drop and grouped suggestions; the staff and info commands stay prefix-only."""
    import pathlib, re
    src = (pathlib.Path(__file__).parent / "verdict.py").read_text()
    assert '@commands.hybrid_group(name="verdict"' in src
    slash = re.findall(r'@verdict\.command\(name="(\w+)"(?!, with_app_command=False)\)', src)
    assert slash == ["suggest"]
    assert '@commands.hybrid_command(name="rabbitdrop")' in src
    assert len(re.findall(r'with_app_command=False', src)) == 8


def test_daily_post_points_to_private_suggest():
    from verdict import embeds
    e = embeds.question_embed({"seq": 1, "question": "Q?", "options": ["a", "b"]})
    assert "/verdict suggest" in e.footer.text


async def test_drop_pilot(env):
    import asyncio
    tick = env.cog._drop_tick
    await env.conf.threads_enabled.set(False)
    await asyncio.gather(*(tick(env.g, ts(2026, 3, 7)) for _ in range(2)))
    assert len(env.chan.sent) == 1
    assert "/rabbitdrop" in env.chan.sent[0].content
    for day in range(8, 23):
        await tick(env.g, ts(2026, 3, day, 0))
    state = await env.conf.rabbit_drop()
    assert len(state["rounds"]) == 14 and state["finished"]
    assert len(env.chan.sent) == 15


async def test_drop_closes_post_at_pacific_midnight(env, monkeypatch):
    from unittest.mock import AsyncMock
    from verdict import drop

    now = ts(2026, 6, 7, 23, 59)
    monkeypatch.setattr(drop, "time", types.SimpleNamespace(time=lambda: now))
    await env.cog._drop_tick(env.g)
    old = env.chan.sent[0]
    assert [button.label for button in old.view.children] == ["Play", "Leaderboard", "My badges"]
    async with env.conf.rabbit_drop() as state:
        drop.game.record(state["rounds"][0], "42", [0, 1, 2])

    now = ts(2026, 6, 8, 0)
    await env.cog._drop_tick(env.g)
    await env.cog._drop_tick(env.g)
    assert "**Day 1 closed**" in old.content
    assert "**Day 1 results**" in old.content
    assert "/rabbitdrop" not in old.content
    assert [button.label for button in old.view.children] == ["Leaderboard", "My badges"]
    assert len(env.chan.sent) == 2
    assert "Day 1 results" not in env.chan.sent[1].content
    assert env.chan.sent[1].view.children[0].label == "Play"

    for action, expected in (("board", "Movie Marathon"), ("stats", "Curious Rabbit"), ("play", "isn't open")):
        cid = f"verdict:drop:2026-06-07:{action}"
        click = Click(env.g, Member(env.g, 42), cid)
        click.channel_id = env.chan.id
        click.response.defer = AsyncMock()
        await env.cog.handle_drop(click, cid)
        assert expected in click.followups[-1]


async def test_drop_repairs_legacy_post_after_pilot_finished(env):
    from verdict import drop

    r = drop.game.make_round(1, "2026-06-07")
    old = await env.chan.send(
        drop.game.prompt(r), view=drop.controls(r, [("play", "Play"), ("board", "Leaderboard")])
    )
    old.author = env.cog.bot.user
    old.components = [types.SimpleNamespace(children=old.view.children)]
    copy = await env.chan.send(old.content, view=old.view)
    copy.author = types.SimpleNamespace(id=123)
    copy.components = old.components
    await env.conf.rabbit_drop.set({"rounds": [r], "finished": True})
    await env.conf.drop_enabled.set(False)

    async def history(**kwargs):
        assert kwargs["after"].isoformat() == "2026-06-07T00:00:00-07:00"
        assert kwargs["before"].isoformat() == "2026-06-08T00:00:00-07:00"
        yield copy
        yield old

    env.chan.history = history
    await env.cog._drop_tick(env.g, ts(2026, 6, 8))
    assert "**Day 1 closed**" in old.content
    assert "No entries." in old.content
    assert [button.label for button in old.view.children] == ["Leaderboard", "My badges"]
    assert "/rabbitdrop" in copy.content
    assert len(env.chan.sent) == 2


async def test_drop_private_review_race_and_share(env, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from verdict import drop
    now = ts(2026, 6, 7)
    monkeypatch.setattr(drop, "time", types.SimpleNamespace(time=lambda: now))
    await env.cog._drop_tick(env.g)
    user = Member(env.g, 42)

    async def act(action):
        cid = "verdict:drop:2026-06-07:" + action
        click = Click(env.g, user, cid)
        click.channel_id, click.channel = env.chan.id, env.chan
        click.response.defer = AsyncMock()
        click.data["values"] = ["0","1","2"]
        async def receive(text, **kw):
            assert kw["ephemeral"]
            assert "view" not in kw or kw["view"] is not None
            click.followups.append(text)
        click.followup.send = receive
        await env.cog.handle_drop(click,cid)
        return click.followups[0]

    assert "Pick three" in await act("play")
    assert "only attempt" in await act("review")
    assert not (await env.conf.rabbit_drop())["rounds"][0]["entries"]
    await asyncio.gather(act("lock:0:1:2"),act("lock:3:4:5"))
    assert (await env.conf.rabbit_drop())["rounds"][0]["entries"] == {"42":[0,1,2]}
    assert len(env.chan.threads) == 1
    assert env.chan.threads[0].name == "Rabbit Drop #1 · Movies"
    room = env.chan.threads[0]
    assert len(env.chan.sent) == len(room.sent) == 1
    assert user in room.members
    post = room.sent[0]
    assert post.kw["file"].filename == "drop.gif"
    r = (await env.conf.rabbit_drop())["rounds"][0]
    assert r["posts"]["42"] == [room.id, post.id, True]
    assert all(name not in post.content for name, _ in r["items"][:3])
    assert "1 player" in await act("board")
    def offline(*args):
        raise OSError("no GIF")
    monkeypatch.setattr(drop, "animate", offline)
    assert "Curious Rabbit" in await act("play")
    await asyncio.gather(act("share"),act("share"))
    assert len(env.chan.sent) == len(room.sent) == 1
    now = ts(2026, 6, 8)
    assert "isn't open" in await act("lock:1:2:3")
    await env.cog.red_delete_data_for_user(requester="discord_deleted_user",user_id=42)
    r = (await env.conf.rabbit_drop())["rounds"][0]
    assert not r["entries"] and not r["shared"] and not r["posts"]


async def test_drop_pause(env):
    await env.cog._apply_drop(env.g, None, False)
    await env.cog._drop_tick(env.g)
    assert not env.chan.sent


async def test_pacific_midnight_both_posts_preserve_old_acro_anchor(env):
    await env.conf.post_hour.set(9)
    for month in (3, 11):
        for repeat in range(2):
            now = ts(2026, month, 1, 0, 0)
            await env.cog._tick(env.g, now)
            await env.cog._drop_tick(env.g, now)
        assert "12am" in env.chan.sent[-2].embed.footer.text
        assert "/rabbitdrop" in env.chan.sent[-1].content
    assert len(env.chan.sent) == 4
    assert await env.conf.post_hour() == 9


async def test_drop_legacy_thread_and_movie_form(env, monkeypatch):
    from unittest.mock import AsyncMock
    from verdict import drop

    monkeypatch.setattr(drop, "time", types.SimpleNamespace(time=lambda: ts(2026, 6, 7)))
    await env.cog._drop_tick(env.g)
    room = await env.chan.create_thread(name="Verdict #1: Rabbit Drop")
    room.edit = AsyncMock()
    async with env.conf.rabbit_drop() as state:
        state["rounds"][0]["thread_id"] = room.id
    await env.cog._drop_tick(env.g)
    room.edit.assert_awaited_once_with(name="Rabbit Drop #1 · Movies")
    prefix = "verdict:drop:2026-06-07:"
    click = Click(env.g, Member(env.g, 33), prefix+"type")
    click.channel_id = env.chan.id
    click.response.send_modal = AsyncMock()
    await env.cog.handle_drop(click, prefix+"type")
    modal = click.response.send_modal.await_args.args[0]
    assert modal.custom_id == prefix+"titles"
    click.response.defer = AsyncMock()
    click.data = {"components": [{"custom_id": f"film{i}", "value": title}
                                for i, title in enumerate(["Paddington 2", "WALL E", "Dune"])]}
    await env.cog.handle_drop(click, modal.custom_id)
    assert "Paddington 2 + WALL-E + Dune (2021)" in click.followups[-1]
    r = (await env.conf.rabbit_drop())["rounds"][0]
    assert not r["entries"] and len(r["items"]) > 25
    assert len(drop.controls(r, [], select=True).children[0].options) == 25


async def test_drop_picker_shows_animal_clues_and_supports_four_people():
    import random
    from verdict import drop

    animals = drop.game.make_round(5, "2026-12-28", random.Random(5))
    assert animals["title"] == "Animal Weigh-In" and animals["unit"] == "kg"
    assert drop.game.room_name(animals) == "Rabbit Drop #5 · Animals"
    menu = drop.controls(animals, [], select=True).children[0]
    assert menu.min_values == menu.max_values == 3
    assert len(menu.options) == 25
    for option in menu.options:
        name, weight = animals["items"][int(option.value)]
        lower, upper = map(int, option.description.removesuffix(" kg").replace(",", "").split("–"))
        assert option.label == name and lower <= weight <= upper and lower < upper

    age = drop.game.make_round(11, "2027-01-03", random.Random(5))
    menu = drop.controls(age, [], select=True).children[0]
    assert menu.min_values == menu.max_values == 4
    assert all(option.description is None for option in menu.options)


async def test_drop_attachment_denied_falls_back_once(env, monkeypatch):
    from verdict import drop
    from unittest.mock import AsyncMock
    monkeypatch.setattr(drop, "time", types.SimpleNamespace(time=lambda: ts(2026, 6, 7)))
    monkeypatch.setattr(drop, "animate", lambda *args, **kwargs: b"gif")
    await env.cog._drop_tick(env.g)
    original = tk.FakeThread.send

    async def send(room, text, **kwargs):
        if "file" in kwargs:
            raise tk.http_error("Forbidden")
        return await original(room, text, **kwargs)

    monkeypatch.setattr(tk.FakeThread, "send", send)
    cid = "verdict:drop:2026-06-07:lock:0:1:2"
    click = Click(env.g, Member(env.g, 14), cid)
    click.channel_id, click.channel = env.chan.id, env.chan
    click.response.defer = AsyncMock()
    click.followup.send = AsyncMock()
    for _ in range(2):
        await env.cog.handle_drop(click, cid)
        room = env.chan.threads[0]
        assert len(env.chan.sent) == len(room.sent) == 1
        button = click.followup.send.await_args.kwargs["view"].children[-1]
        assert button.label == "View my score"
        assert button.url == f"https://discord.com/channels/{env.g.id}/{room.id}/{room.sent[-1].id}"


async def test_drop_without_thread_saves_score_privately(env, monkeypatch):
    from unittest.mock import AsyncMock
    from verdict import drop

    monkeypatch.setattr(drop, "time", types.SimpleNamespace(time=lambda: ts(2026, 6, 7)))
    monkeypatch.setattr(drop, "animate", lambda *args, **kwargs: b"gif")
    await env.conf.threads_enabled.set(False)
    await env.cog._drop_tick(env.g)
    cid = "verdict:drop:2026-06-07:lock:0:1:2"
    click = Click(env.g, Member(env.g, 14), cid)
    click.channel_id, click.channel = env.chan.id, env.chan
    click.response.defer = AsyncMock()
    click.followup.send = AsyncMock()
    await env.cog.handle_drop(click, cid)
    assert len(env.chan.sent) == 1
    r = (await env.conf.rabbit_drop())["rounds"][0]
    assert r["entries"]["14"] == [0, 1, 2]
    assert r["posts"]["14"] is None
    assert click.followup.send.await_args.kwargs["ephemeral"]
    assert click.followup.send.await_args.kwargs["file"].filename == "drop.gif"
