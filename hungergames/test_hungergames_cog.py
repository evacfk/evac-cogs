"""Behaviour tests for the HungerGames cog against fakes (redbot faked, real discord.py when installed).

Proves: the weekly start, the draft rules (Lurkers, bots, opt-outs, last week's tributes, too few messages),
volunteering, the one-swap rule with a single ping, withdrawals handing the seat to a requester, the 9 PM
top-up, cancelling when under 4, training threads and recorded results, scoring, the shop (charging, limits,
no charge on refusal), live posting, the Crowning (prize floor, Victor role, Hall, member totals), restart
resumption mid-broadcast and the test run (no coins, no pings).

It does NOT prove live Discord behaviour: real buttons and selects, ephemeral timing, thread permissions,
pins, persistent views after a real restart, or the bank against the live currency.
"""
import importlib
import random
import sys
import types

from datetime import datetime

import discord
import pytest

from hungergames import _testkit as tk
from hungergames.constants import HOME_TZ

SUNDAY = datetime(2026, 11, 22, 10, 0, 30, tzinfo=HOME_TZ).timestamp()
H = 3600
CHANNEL, PING, VICTOR, TEASER, TESTCH, LURKER = 1573436403134505040, 1573436099127283955, 1573436201820618823, 777, 778, 555


@pytest.fixture
def mod(monkeypatch, tmp_path):
    bank = tk.FakeBank()
    tk.install(monkeypatch, bank=bank, data_path=tmp_path)
    tk.install_ui(monkeypatch)
    names = [n for n in sys.modules if n.startswith("hungergames.") and n.split(".")[1] in
             ("hungergames", "views", "embeds", "settings_panel", "panel", "predictions")]
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    m = importlib.import_module("hungergames.hungergames")
    m._bank = bank
    monkeypatch.setattr(m, "CANNON_BEAT", 0)                     # no real waiting between cannons in tests
    yield m
    for name in ("hungergames.hungergames", "hungergames.views", "hungergames.embeds", "hungergames.panel",
                 "hungergames.settings_panel", "hungergames.predictions"):
        sys.modules.pop(name, None)


class FakePulse:
    def __init__(self, counts):
        self.counts = counts

    async def _days(self, gid, start, end):
        return {start.isoformat(): {"u": {str(k): v for k, v in self.counts.items()}}}


class FakeLurker:
    def __init__(self):
        conf = tk.FakeConfig()
        conf.register_guild(lurker_role_id=LURKER)
        self.config = conf


def world(mod, *, members=16, counts=None, lurkers=(), bots=()):
    guild = tk.FakeGuild(1)
    guild.add_channel(CHANNEL, "hunger-games")
    guild.add_channel(TEASER, "cuddle")
    guild.add_channel(TESTCH, "hg-test")
    ping = guild.add_role(PING, "HG pings")
    victor = guild.add_role(VICTOR, "Victor")
    lurk = guild.add_role(LURKER, "Lurker")
    people = []
    for i in range(members):
        uid = 100 + i
        roles = [lurk] if uid in lurkers else []
        people.append(tk.FakeMember(guild, uid, None, roles=roles, bot=uid in bots, name=f"m{uid}"))
    counts = counts if counts is not None else {p.id: 50 for p in people}
    bot = tk.FakeBot(guild, cogs={"ServerPulse": FakePulse(counts), "Lurker": FakeLurker()})
    cog = mod.HungerGames(bot)
    return cog, guild, people, (ping, victor)


async def enable(cog, guild, **extra):
    conf = cog.config.guild(guild)
    await conf.enabled.set(True)
    await conf.teaser_channel_id.set(TEASER)
    for k, v in extra.items():
        await getattr(conf, k).set(v)


def ch(guild, cid=CHANNEL):
    return guild.get_channel(cid)


def texts(channel):
    return [m.content or "" for m in channel.sent]


async def run_until(cog, guild, start, end, step=30):
    t = start
    while t <= end:
        await cog._tick(guild, now=t)
        t += step
    return t


# ---------------------------------------------------------------------------------------------- reaping


async def test_reaping_starts_on_sunday_and_draws_four_eligible(mod):
    cog, guild, people, (ping, _v) = world(mod, members=12, lurkers=(100,), bots=(101,),
                                           counts={**{100 + i: 50 for i in range(12)}, 102: 3})
    await enable(cog, guild, last_tributes=["103"])
    await cog.config.member(people[4]).opt_out.set(True)          # 104 opted out
    await cog._tick(guild, now=SUNDAY - 120)                      # Saturday night: nothing yet
    assert await cog.config.guild(guild).current() == {}
    await cog._tick(guild, now=SUNDAY)
    ed = await cog.config.guild(guild).current()
    assert ed["edition"] == 1 and len(ed["roster"]) == 4
    assert not {"100", "101", "102", "103", "104"} & set(ed["roster"])   # lurker, bot, quiet, last week, opted out
    msg = ch(guild).sent[0]
    assert msg.pinned and f"<@&{PING}>" in msg.content
    assert any("Reaping is open" in t for t in texts(ch(guild, TEASER)))
    await cog._tick(guild, now=SUNDAY + 60)                       # never starts twice in one week
    assert (await cog.config.guild(guild).current())["roster"] == ed["roster"]


async def test_volunteer_then_full_roster_swap_pings_once(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await cog._tick(guild, now=SUNDAY)
    ed = await cog.config.guild(guild).current()
    free = [p for p in people if str(p.id) not in ed["roster"]]
    for p in free[:8]:
        await cog.on_volunteer(tk.FakeInteraction(guild, p))
    ed = await cog.config.guild(guild).current()
    assert len(ed["roster"]) == 12 and ed["counts"]["volunteers"] == 8
    drafted = next(u for u, t in ed["roster"].items() if t["origin"] == "drafted")
    a, b = free[8], free[9]
    before = len(ch(guild).sent)
    await cog._swap_request(tk.FakeInteraction(guild, a), drafted)
    await cog._swap_request(tk.FakeInteraction(guild, b), drafted)
    new = ch(guild).sent[before:]
    assert len(new) == 1                                          # one message, so one ping
    assert new[0].kw["allowed_mentions"].users[0].id == int(drafted)
    assert new[0].edits and f"<@{b.id}>" in new[0].edits[-1]["content"]
    second = tk.FakeInteraction(guild, a)
    await cog._swap_request(second, drafted)                      # a has used their one request
    assert any("can't send a swap" in t for t in second.texts())
    ed = await cog.config.guild(guild).current()
    assert ed["swap_requests"][drafted]["volunteers"] == [str(a.id), str(b.id)]


async def test_withdraw_hands_the_seat_to_the_first_requester(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await cog._tick(guild, now=SUNDAY)
    ed = await cog.config.guild(guild).current()
    free = [p for p in people if str(p.id) not in ed["roster"]]
    for p in free[:8]:
        await cog.on_volunteer(tk.FakeInteraction(guild, p))
    drafted = next(u for u, t in (await cog.config.guild(guild).current())["roster"].items() if t["origin"] == "drafted")
    await cog._swap_request(tk.FakeInteraction(guild, free[8]), drafted)
    leaver = guild.get_member(int(drafted))
    await cog._do_withdraw(tk.FakeInteraction(guild, leaver), never=True)
    ed = await cog.config.guild(guild).current()
    assert drafted not in ed["roster"] and str(free[8].id) in ed["roster"]
    assert ed["roster"][str(free[8].id)]["origin"] == "volunteer"
    assert await cog.config.member(leaver).opt_out() is True


async def test_keep_my_spot_clears_the_tag_and_requests(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await cog._tick(guild, now=SUNDAY)
    ed = await cog.config.guild(guild).current()
    free = [p for p in people if str(p.id) not in ed["roster"]]
    for p in free[:8]:
        await cog.on_volunteer(tk.FakeInteraction(guild, p))
    drafted = next(u for u, t in (await cog.config.guild(guild).current())["roster"].items() if t["origin"] == "drafted")
    await cog._swap_request(tk.FakeInteraction(guild, free[8]), drafted)
    await cog.on_keep(tk.FakeInteraction(guild, guild.get_member(int(drafted))))
    ed = await cog.config.guild(guild).current()
    assert ed["roster"][drafted]["tag"] is False and drafted not in ed["swap_requests"]


async def test_lurkers_cant_volunteer(mod):
    cog, guild, people, _ = world(mod, members=10, lurkers=(109,))
    await enable(cog, guild)
    await cog._tick(guild, now=SUNDAY)
    inter = tk.FakeInteraction(guild, guild.get_member(109))
    await cog.on_volunteer(inter)
    assert "109" not in (await cog.config.guild(guild).current())["roster"]


async def test_second_reaping_tops_up_to_eight_and_lock_commits_the_number(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await cog._tick(guild, now=SUNDAY)
    await cog._tick(guild, now=SUNDAY + 11 * H)                  # 9 PM
    ed = await cog.config.guild(guild).current()
    assert len(ed["roster"]) == 8 and engine_phase(ed) == "second_reaping"
    await cog._tick(guild, now=SUNDAY + 14 * H)                  # past 11:59 PM
    assert await cog.config.guild(guild).edition_number() == 1
    m = await cog.config.member_from_ids(1, int(next(iter(ed["roster"])))).all()
    assert m["editions"] == 1 and m["drafted"] == 1


async def test_too_few_tributes_cancels_without_using_the_number(mod):
    cog, guild, people, _ = world(mod, members=5, counts={100 + i: (50 if i < 3 else 0) for i in range(5)})
    await enable(cog, guild)
    await cog._tick(guild, now=SUNDAY)
    await cog._tick(guild, now=SUNDAY + 11 * H)
    await cog._tick(guild, now=SUNDAY + 14 * H)
    assert await cog.config.guild(guild).current() == {}
    assert await cog.config.guild(guild).edition_number() == 0
    assert any("cancel" in t for t in texts(ch(guild)))


def engine_phase(ed):
    from hungergames import engine
    return engine.current_phase(ed)


# ---------------------------------------------------------------------------------------------- the whole week


async def full_week_to_scores(cog, guild, people):
    await cog._tick(guild, now=SUNDAY)
    await cog._tick(guild, now=SUNDAY + 11 * H)
    await cog._tick(guild, now=SUNDAY + 14 * H)                  # lock
    await cog._tick(guild, now=SUNDAY + 22 * H)                  # Monday 8 AM: training
    ed = await cog.config.guild(guild).current()
    return ed


async def test_training_threads_results_and_scores(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    ed = await full_week_to_scores(cog, guild, people)
    assert engine_phase(ed) == "training"
    assert len(ed["threads"]) == 8
    uid = next(iter(ed["roster"]))
    await cog.finish_challenge(guild, int(uid), "agility", {"acc": 70, "time": 10, "finished": True})
    other = list(ed["roster"])[1]
    await cog.finish_challenge(guild, int(other), "agility", {"acc": 70, "time": 20, "finished": True})
    await cog._tick(guild, now=SUNDAY + 38 * H)                  # Monday 11:59 PM: close
    ed = await cog.config.guild(guild).current()
    assert ed["roster"][uid]["stats"]["agility"] == 100 and ed["roster"][other]["stats"]["agility"] == 85
    assert ed["roster"][uid]["stats"]["charisma"] == 50          # nobody cheered: everyone gets 50
    late = list(ed["roster"])[2]
    await cog.finish_challenge(guild, int(late), "strength", {"acc": 70, "time": 5, "finished": True})
    assert "strength" not in (await cog.config.guild(guild).current())["roster"][late]["challenges"]


async def test_one_attempt_per_challenge_and_own_thread_only(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    ed = await full_week_to_scores(cog, guild, people)
    thread_id, uid = next(iter(ed["threads"].items()))
    thread = guild.get_channel(int(thread_id))
    member = guild.get_member(int(uid))
    stranger = next(p for p in people if str(p.id) not in ed["roster"])
    wrong = tk.FakeInteraction(guild, stranger, channel=thread)
    await cog.on_train(wrong, "agility")
    assert any("own training thread" in t for t in wrong.texts())
    first = tk.FakeInteraction(guild, member, channel=thread)
    await cog.on_train(first, "agility")
    assert first.response.sent and first.response.sent[0][1].get("ephemeral")
    again = tk.FakeInteraction(guild, member, channel=thread)
    await cog.on_train(again, "agility")
    assert any("One attempt" in t for t in again.texts())


async def test_shop_charges_enforces_limits_and_never_charges_on_refusal(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await full_week_to_scores(cog, guild, people)
    await cog._tick(guild, now=SUNDAY + 38 * H)
    await cog._tick(guild, now=SUNDAY + 50 * H)                  # Tuesday noon: scores, shop opens
    ed = await cog.config.guild(guild).current()
    assert ed["messages"].get("scores")
    tributes = list(ed["roster"])
    sponsor = next(p for p in people if str(p.id) not in ed["roster"])
    mod._bank.balances[sponsor.id] = 200_000
    now = SUNDAY + 50 * H + 60
    cog._now = lambda: now
    await cog.buy(tk.FakeInteraction(guild, sponsor), tributes[0], "water")
    assert mod._bank.withdrawals == [(sponsor.id, 1500)]
    refused = tk.FakeInteraction(guild, sponsor)
    await cog.buy(refused, tributes[0], "bread")                 # one per tribute per sponsor
    assert len(mod._bank.withdrawals) == 1 and any("already sent" in t for t in refused.texts())
    await cog.buy(tk.FakeInteraction(guild, sponsor), tributes[1], "weapon")
    assert mod._bank.withdrawals[-1] == (sponsor.id, 100000)
    poor = next(p for p in people if str(p.id) not in ed["roster"] and p.id != sponsor.id)
    broke = tk.FakeInteraction(guild, poor)
    await cog.buy(broke, tributes[2], "med_kit")
    assert any("You need" in t for t in broke.texts())
    ed = await cog.config.guild(guild).current()
    assert ed["roster"][tributes[1]]["inventory"]["gear"] == ["weapon"] and len(ed["ledger"]) == 2
    m = await cog.config.member(sponsor).all()
    assert m["items_sent"] == 2 and m["coins_spent"] == 101500
    assert any("silver parachute" in t for t in texts(ch(guild)))
    assert [(e, a[1:]) for e, *a in getattr(cog.bot, "dispatched", []) if e == "wonderland_quest"] == [("wonderland_quest", ["sponsor", 1])] * 2   # refused buys don't count


async def test_broadcasts_post_live_then_crown_the_victor(mod):
    cog, guild, people, (ping, victor_role) = world(mod, members=20)
    await enable(cog, guild)
    await full_week_to_scores(cog, guild, people)
    await cog._tick(guild, now=SUNDAY + 38 * H)
    await cog._tick(guild, now=SUNDAY + 50 * H)
    ed = await cog.config.guild(guild).current()
    sponsor = next(p for p in people if str(p.id) not in ed["roster"])
    mod._bank.balances[sponsor.id] = 500_000
    cog._now = lambda: SUNDAY + 50 * H + 60
    await cog.buy(tk.FakeInteraction(guild, sponsor), next(iter(ed["roster"])), "med_kit")
    # Tuesday 7 PM onward: run ticks every 45 s through Saturday night
    await run_until(cog, guild, SUNDAY + 57 * H, SUNDAY + 6 * 24 * H + 12 * H, step=45)
    assert await cog.config.guild(guild).current() == {}
    hall = await cog.config.guild(guild).hall()
    assert len(hall) == 1 and hall[0]["title"] == "The 1st Hunger Games"
    winner = guild.get_member(int(hall[0]["uid"]))
    assert victor_role in winner.roles
    assert (int(hall[0]["uid"]), 10000) in mod._bank.deposits    # 15% of 20,000 = 3,000 < the 10,000 floor
    assert (await cog.config.member(winner).all())["wins"] == 1
    reports = await cog.config.guild(guild).reports()
    assert reports[-1]["spent"] == 20000 and reports[-1]["minted"] == 7000
    sent = texts(ch(guild))
    assert sum("is starting now" in t for t in sent) == 5        # four broadcasts and the finale
    assert any("Victor of" in t for t in sent)
    assert all("{tribute" not in t for t in sent)
    assert await cog.config.guild(guild).last_tributes() == list(ed["roster"])


async def test_training_threads_lock_at_close_and_are_deleted_after_the_crowning(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    ed = await full_week_to_scores(cog, guild, people)
    threads = [guild.get_channel(int(t)) for t in ed["threads"]]
    starters = [ch(guild).get_partial_message(m) for m in ed["starters"].values()]
    assert len(threads) == 8 and len(starters) == 8
    assert not any(t.locked for t in threads)
    await cog._tick(guild, now=SUNDAY + 38 * H)                  # Monday 11:59 PM: training closes
    assert all(t.locked for t in threads) and not any(t.deleted for t in threads)   # readable, not deleted
    await cog._tick(guild, now=SUNDAY + 50 * H)
    await run_until(cog, guild, SUNDAY + 57 * H, SUNDAY + 6 * 24 * H + 12 * H, step=45)
    assert await cog.config.guild(guild).current() == {}
    assert all(t.deleted for t in threads) and all(m.deleted for m in starters)


async def test_reaping_post_says_done_instead_of_counting_up_and_closes_at_the_lock(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await cog._tick(guild, now=SUNDAY)
    ed = await cog.config.guild(guild).current()
    from hungergames import embeds
    second = ed["schedule"][1][1]
    assert "✅ done" not in embeds.reaping_embed(ed, now=second - 60).description
    after = embeds.reaping_embed(ed, now=second + 60)
    assert "✅ done" in after.description and f"<t:{int(second)}:R>" not in after.description
    closed = embeds.reaping_embed(ed, closed=True, now=second + 3600)
    assert "closed" in closed.description and "Roster locks" not in closed.description
    await cog._tick(guild, now=SUNDAY + 11 * H)
    await cog._tick(guild, now=SUNDAY + 14 * H)                  # the lock re-renders the post as closed
    reaping = ch(guild).get_partial_message((await cog.config.guild(guild).current())["messages"]["reaping"])
    last = reaping.edits[-1]
    assert last["view"] is None and "closed" in last["embed"].description


async def test_crowning_shows_the_victors_avatar_and_total_wins(mod, monkeypatch):
    monkeypatch.setattr(mod, "arena_art", None)                  # text card: the avatar is the thumbnail
    cog, guild, people, _ = world(mod, members=20)
    for p in people:
        p.display_avatar = types.SimpleNamespace(url=f"https://cdn.example/{p.id}.png")
    await enable(cog, guild)
    await full_week_to_scores(cog, guild, people)
    await cog._tick(guild, now=SUNDAY + 38 * H)
    await cog._tick(guild, now=SUNDAY + 50 * H)
    ed = await cog.config.guild(guild).current()
    uids = [u for u in ed["roster"] if u.isdigit()]
    for u in uids:                                               # whoever wins already has 2 wins on record
        await cog.config.member_from_ids(1, int(u)).wins.set(2)
    await run_until(cog, guild, SUNDAY + 57 * H, SUNDAY + 6 * 24 * H + 12 * H, step=45)
    crown = next(m.embed for m in ch(guild).sent if m.embed is not None and "Victor of" in (m.embed.title or ""))
    winner = (await cog.config.guild(guild).hall())[0]["uid"]
    assert crown.thumbnail.url == f"https://cdn.example/{winner}.png"
    fields = {f.name: f.value for f in crown.fields}
    assert fields["Total wins"] == "3"                           # 2 before + this one


async def test_victor_card_is_unpinned_when_the_next_reaping_opens(mod, monkeypatch):
    monkeypatch.setattr(mod, "arena_art", None)
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await full_week_to_scores(cog, guild, people)
    await cog._tick(guild, now=SUNDAY + 38 * H)
    await cog._tick(guild, now=SUNDAY + 50 * H)
    await run_until(cog, guild, SUNDAY + 57 * H, SUNDAY + 6 * 24 * H + 12 * H, step=45)
    crown = next(m for m in ch(guild).sent if m.embed is not None and "Victor of" in (m.embed.title or ""))
    assert crown.pinned                                          # the winner stays on show all week
    assert (await cog.config.guild(guild).last_crown())["message"] == crown.id
    await cog._tick(guild, now=SUNDAY + 7 * 24 * H)              # the next Sunday: the Reaping opens
    reaping = next(m for m in reversed(ch(guild).sent) if m.embed is not None and "Reaping" in (m.content or ""))
    assert reaping.pinned and not crown.pinned                   # one pin replaces the other
    assert not await cog.config.guild(guild).last_crown()


async def test_signup_message_posts_pins_and_refreshes_in_place(mod):
    cog, guild, people, _ = world(mod, members=5)
    cog._now = lambda: SUNDAY - 2 * 24 * H                       # the Friday before
    msg = await cog._act_signup(guild, people[0], None)
    assert "Posted and pinned" in msg
    posted = [m for m in ch(guild).sent if m.embed is not None]
    assert len(posted) == 1 and posted[0].pinned
    assert {c.custom_id for c in posted[0].view.children} == {"hg:pings", "hg:optout"}
    assert "Next Reaping" in posted[0].embed.description
    again = await cog._act_signup(guild, people[0], None)        # pressing again edits, never double-posts
    assert "Refreshed" in again and len([m for m in ch(guild).sent if m.embed is not None]) == 1
    assert posted[0].edits
    await cog.config.guild(guild).channel_id.set(0)
    with pytest.raises(mod.PanelError):
        await cog._act_signup(guild, people[0], None)


async def test_restart_mid_broadcast_resumes_without_rerolling(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await full_week_to_scores(cog, guild, people)
    await cog._tick(guild, now=SUNDAY + 38 * H)
    await cog._tick(guild, now=SUNDAY + 50 * H)
    t = SUNDAY + 57 * H
    await cog._tick(guild, now=t)                                # generates broadcast 1
    for i in range(1, 4):
        await cog._tick(guild, now=t + 45 * i)
    ed = await cog.config.guild(guild).current()
    queue, pos = ed["broadcast"]["queue"], ed["broadcast"]["pos"]
    assert 0 < pos < len(queue)
    cog2 = mod.HungerGames(cog.bot)                              # "restart": same Config, new cog
    cog2.config = cog.config
    due = ed["broadcast"]["next_ts"]
    await cog2._tick(guild, now=due - 1)
    assert (await cog2.config.guild(guild).current())["broadcast"]["pos"] == pos
    scores = ch(guild).get_partial_message(ed["messages"]["scores"])
    assert "paused" in scores.embed.description and scores.view is None
    await cog2._tick(guild, now=due)
    ed2 = await cog2.config.guild(guild).current()
    assert ed2["broadcast"]["queue"] == queue and ed2["broadcast"]["pos"] == pos + 1


async def test_test_run_moves_no_coins_and_pings_nobody(mod):
    cog, guild, people, _ = world(mod, members=20)
    await cog.config.guild(guild).test_channel_id.set(TESTCH)
    admin = people[0]
    start = SUNDAY + 3 * 24 * H                                  # a Wednesday
    cog._now = lambda: start
    msg = await cog._act_test(guild, admin, None)
    assert "Test run started" in msg
    ed = await cog.config.guild(guild).current()
    assert ed["test"] and str(admin.id) in ed["roster"] and len(ed["roster"]) == 5
    await run_until(cog, guild, start, start + 1500, step=3)
    assert await cog.config.guild(guild).current() == {}
    assert mod._bank.deposits == [] and mod._bank.withdrawals == []
    assert await cog.config.guild(guild).hall() == [] and await cog.config.guild(guild).edition_number() == 0
    for m in guild.get_channel(TESTCH).sent:
        am = m.kw.get("allowed_mentions")
        assert am is None or not getattr(am, "roles", False)
    assert ch(guild).sent == [] and ch(guild, TEASER).sent == []


async def test_cancel_refunds_sponsors(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await full_week_to_scores(cog, guild, people)
    await cog._tick(guild, now=SUNDAY + 38 * H)
    await cog._tick(guild, now=SUNDAY + 50 * H)
    ed = await cog.config.guild(guild).current()
    sponsor = next(p for p in people if str(p.id) not in ed["roster"])
    mod._bank.balances[sponsor.id] = 10_000
    cog._now = lambda: SUNDAY + 50 * H + 60
    await cog.buy(tk.FakeInteraction(guild, sponsor), next(iter(ed["roster"])), "water")
    out = await cog._act_cancel(guild, people[0], None)
    assert "Refunded 1,500" in out and mod._bank.balances[sponsor.id] == 10_000
    assert await cog.config.guild(guild).current() == {}


async def test_panel_specs_match_cog_methods(mod):
    from hungergames import panel
    cog, guild, people, _ = world(mod)
    for spec in panel.build_specs():
        for fn in (spec.get, spec.apply):
            if fn is not None:
                assert callable(fn)
    names = {"_apply_enabled", "_apply_channel", "_apply_ping_role", "_apply_victor_role", "_apply_teaser",
             "_apply_test_channel", "_apply_prize", "_apply_prices", "_act_preview", "_act_advance", "_act_cancel",
             "_act_test", "_act_report", "_status_get"}
    assert all(hasattr(cog, n) for n in names)
    assert "Turned on" in await cog._apply_enabled(guild, people[0], True)
    assert "15%" in await cog._apply_prize(guild, people[0], {"share": "15", "floor": "10,000"})


async def _first_broadcast(mod, *, avatars=False):
    import types
    cog, guild, people, _ = world(mod, members=20)
    if avatars:
        for p in people:
            p.display_avatar = types.SimpleNamespace(url=f"https://cdn.example/{p.id}.png")
    await enable(cog, guild)
    await full_week_to_scores(cog, guild, people)
    await cog._tick(guild, now=SUNDAY + 38 * H)
    await cog._tick(guild, now=SUNDAY + 50 * H)
    return cog, guild, people, SUNDAY + 57 * H


def _cards(guild):
    return [m for m in ch(guild).sent if m.embed is not None and "is starting now" not in (m.content or "")]


async def test_a_broadcast_is_a_few_edited_scene_cards_not_a_message_per_line(mod):
    cog, guild, people, t = await _first_broadcast(mod)
    start = len(ch(guild).sent)
    queue = []
    for k in range(0, 4 * H, 30):
        await cog._tick(guild, now=t + k)
        b = (await cog.config.guild(guild).current()).get("broadcast")
        if b:
            queue = b["queue"]
    assert queue                                                 # captured before the cog cleared it
    new = ch(guild).sent[start:]
    plain = [m for m in new if not m.embed and "is starting now" not in (m.content or "")]
    assert plain == []                                           # no loose one-line messages any more
    posted = [m for m in new if m.embed is not None]
    n_lines = sum(1 for i in queue if i["t"] == "line")
    assert n_lines >= 6 and len(posted) <= 5                     # a few cards plus the fallen, not a post per line
    assert any(m.edits for m in posted)                          # the cards were edited as lines arrived
    assert all("Next update" not in (m.embed.description or "") for m in posted)   # finished cards drop the countdown
    body = "\n".join(m.embed.description or "" for m in posted)
    assert all(i["text"] in body for i in queue if i["t"] == "line")               # every line made it into a card


async def test_mid_scene_card_shows_the_lines_so_far_and_a_live_countdown(mod):
    cog, guild, people, t = await _first_broadcast(mod)
    await cog._tick(guild, now=t)                                # generates the broadcast
    await run_until(cog, guild, t + 10, t + 700, step=10)
    ed = await cog.config.guild(guild).current()
    b = ed["broadcast"]
    assert 2 < b["pos"] < len(b["queue"])
    card = next(m for m in reversed(ch(guild).sent) if m.embed is not None)
    d = card.embed.description
    assert f"<t:{int(b['next_ts'])}:R>" in d and "Next update" in d and "⏳" in d
    lines = [i for i in b["queue"][:b["pos"]] if i["t"] == "line"]
    assert lines and lines[0]["text"] in d or lines[-1]["text"] in d


async def test_story_lines_wait_three_to_five_minutes_between_each_other(mod):
    cog, guild, people, t = await _first_broadcast(mod)
    await cog._tick(guild, now=t)
    await run_until(cog, guild, t + 10, t + 400, step=5)
    b = (await cog.config.guild(guild).current())["broadcast"]
    assert b["pos"] <= 4                                         # ~6 minutes in: a header and two or three lines
    ed = await cog.config.guild(guild).current()
    nxt_gap = ed["broadcast"]["next_ts"] - (t + 400)
    assert nxt_gap <= 300


async def test_a_deleted_card_is_replaced_and_no_line_is_lost(mod):
    cog, guild, people, t = await _first_broadcast(mod)
    await cog._tick(guild, now=t)
    await run_until(cog, guild, t + 10, t + 200, step=5)
    card = next(m for m in reversed(ch(guild).sent) if m.embed is not None)
    ch(guild).sent.remove(card)                                  # a mod deletes the live card
    real = ch(guild).get_partial_message
    ch(guild).get_partial_message = lambda mid: (_ for _ in ()).throw(mod.discord.NotFound(
        types.SimpleNamespace(status=404, reason="x"), "gone")) if mid == card.id else real(mid)
    before = len(ch(guild).sent)
    await run_until(cog, guild, t + 205, t + 700, step=5)
    assert len(ch(guild).sent) > before                          # the next line made a fresh card
    new = ch(guild).sent[before]
    ed = await cog.config.guild(guild).current()
    b = ed["broadcast"]
    done = [i["text"] for i in b["queue"][:b["pos"]] if i["t"] == "line"]
    assert done and done[-1] in "".join(m.embed.description or "" for m in ch(guild).sent[before:] if m.embed)


async def test_scene_cards_have_no_member_avatar_thumbnail(mod):
    cog, guild, people, t = await _first_broadcast(mod, avatars=True)
    await run_until(cog, guild, t, t + 6 * H, step=30)
    scenes = [m.embed for m in ch(guild).sent if m.embed is not None and m.embed.image and m.embed.image.url
              and "/" in m.embed.image.url and m.embed.image.url.endswith(".png") and "attachment://" not in m.embed.image.url]
    assert scenes                                                # the day/night banner cards were posted
    assert all(not (getattr(e, "thumbnail", None) and e.thumbnail.url) for e in scenes)


async def test_status_does_not_spoil_deaths_from_a_broadcast_still_posting(mod):
    cog, guild, people, t = await _first_broadcast(mod)
    await cog._tick(guild, now=t)
    ed = await cog.config.guild(guild).current()
    from hungergames import engine as eng, embeds as emb
    assert eng.pending_deaths(ed) and all(ed["roster"][u]["alive"] is False for u in eng.pending_deaths(ed))
    shown = emb.status_embed(ed, [], t, None, False)
    marks = shown.fields[0].value
    assert "💀" not in marks                                     # nobody visibly dead mid-broadcast
    ed["broadcast"]["pos"] = len(ed["broadcast"]["queue"])       # the broadcast finished posting
    assert eng.pending_deaths(ed) == set()
    assert "💀" in emb.status_embed(ed, [], t, None, False).fields[0].value


async def _drain_broadcast(cog, guild, t, hours=3, step=5):
    """Tick until the first broadcast has posted everything; returns (seconds taken, queue, the board of the night)."""
    queue = None
    done_at = None
    for k in range(0, hours * H, step):
        await cog._tick(guild, now=t + k)
        b = (await cog.config.guild(guild).current()).get("broadcast")
        if b:
            queue = b["queue"]
            if b["pos"] >= len(queue) and done_at is None:
                done_at = k
    return done_at, queue


async def test_a_night_lasts_about_thirty_minutes_whatever_the_line_count(mod):
    cog, guild, people, t = await _first_broadcast(mod)
    done_at, queue = await _drain_broadcast(cog, guild, t, hours=2)
    assert done_at is not None and queue
    assert 18 * 60 <= done_at <= 40 * 60, done_at / 60


async def test_the_feast_night_is_allowed_to_run_longer(mod):
    cog, guild, people, t = await _first_broadcast(mod)
    await cog._tick(guild, now=t)
    ed = await cog.config.guild(guild).current()
    assert ed["broadcast"]["gap"] >= 45
    from hungergames.constants import BROADCAST_SECONDS, FEAST_SECONDS, FINALE_SECONDS
    assert FEAST_SECONDS > BROADCAST_SECONDS and FINALE_SECONDS == BROADCAST_SECONDS


async def test_a_fresh_board_goes_at_the_bottom_each_night_and_the_old_one_is_removed(mod):
    cog, guild, people, t = await _first_broadcast(mod)
    start = len(ch(guild).sent)
    await _drain_broadcast(cog, guild, t, hours=2)
    boards = [m for m in ch(guild).sent[start:] if m.embed is not None and "The Arena" in (m.embed.title or "")]
    assert len(boards) == 1 and boards[0].pinned and boards[0].view is not None
    assert ch(guild).sent[-1] is boards[0]                      # the last thing in the channel
    assert "Still standing" in boards[0].embed.fields[0].name
    # the next night: a new board, the old one deleted
    t2 = t + 24 * H
    await _drain_broadcast(cog, guild, t2, hours=2)
    boards = [m for m in ch(guild).sent if m.embed is not None and "The Arena" in (m.embed.title or "")]
    assert len(boards) == 2 and boards[0].deleted and not boards[1].deleted and boards[1].pinned
    assert ch(guild).sent[-1] is boards[1]


async def test_the_cannons_sound_one_at_a_time_and_the_fallen_wall_is_attached(mod, monkeypatch):
    monkeypatch.setattr(mod, "CANNON_BEAT", 0.001)
    cog, guild, people, t = await _first_broadcast(mod)
    start = len(ch(guild).sent)
    await _drain_broadcast(cog, guild, t, hours=2)
    fallen = next(m for m in ch(guild).sent[start:] if m.embed is not None and "The fallen" in (m.embed.title or ""))
    assert len(fallen.edits) >= 2                               # revealed in steps, then the wall
    final = fallen.embed
    assert "remain" in final.description and final.image.url == "attachment://fallen.png"
    assert fallen.edits[-1]["attachments"][0].filename == "fallen.png"
    assert fallen.view is None                                  # the Sponsor button lives on the board now


async def test_the_crowning_has_a_victor_banner_a_recap_and_falls_back_to_text(mod, monkeypatch):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await full_week_to_scores(cog, guild, people)
    await cog._tick(guild, now=SUNDAY + 38 * H)
    await cog._tick(guild, now=SUNDAY + 50 * H)
    await run_until(cog, guild, SUNDAY + 57 * H, SUNDAY + 6 * 24 * H + 12 * H, step=45)
    sent = ch(guild).sent
    crown = next(m for m in sent if m.embed is not None and "Victor of" in (m.embed.title or ""))
    assert crown.embed.image.url == "attachment://victor.png" and crown.kw["file"].filename == "victor.png"
    assert "<@&" in (crown.content or "")                       # the Hunger Games role is pinged at the Crowning
    recap = next(m for m in sent if m.embed is not None and "in numbers" in (m.embed.title or ""))
    assert sent.index(recap) > sent.index(crown) and recap.embed.fields[0].name == "The arena"
    assert not any(m.embed is not None and "The Arena" in (m.embed.title or "") and not m.deleted for m in sent)

    # Attach Files refused: the card still goes out as text
    cog2, guild2, people2, _ = world(mod, members=20)
    await enable(cog2, guild2)
    real = ch(guild2).send

    async def no_files(content=None, **kw):
        if kw.get("file") is not None:
            raise mod.discord.Forbidden(types.SimpleNamespace(status=403, reason="x"), "no")
        return await real(content, **kw)
    ch(guild2).send = no_files
    await full_week_to_scores(cog2, guild2, people2)
    await cog2._tick(guild2, now=SUNDAY + 38 * H)
    await cog2._tick(guild2, now=SUNDAY + 50 * H)
    await run_until(cog2, guild2, SUNDAY + 57 * H, SUNDAY + 6 * 24 * H + 12 * H, step=45)
    crown2 = next(m for m in ch(guild2).sent if m.embed is not None and "Victor of" in (m.embed.title or ""))
    assert crown2.embed.image.url is None and "file" not in crown2.kw


async def test_each_broadcast_gets_its_own_time_target_normal_feast_and_finale(mod, monkeypatch):
    from hungergames.constants import BROADCAST_SECONDS, FEAST_SECONDS, FINALE_SECONDS
    targets = []
    real = mod.engine.line_gap
    monkeypatch.setattr(mod.engine, "line_gap", lambda queue, target: targets.append(target) or real(queue, target))
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await full_week_to_scores(cog, guild, people)
    await cog._tick(guild, now=SUNDAY + 38 * H)
    await cog._tick(guild, now=SUNDAY + 50 * H)
    await run_until(cog, guild, SUNDAY + 57 * H, SUNDAY + 6 * 24 * H + 12 * H, step=45)
    assert len(targets) == 5 and targets[-1] == FINALE_SECONDS      # four nights and the Finale
    assert targets.count(FEAST_SECONDS) == 1 and set(targets) <= {BROADCAST_SECONDS, FEAST_SECONDS, FINALE_SECONDS}


async def test_recap_card_shows_what_was_spent_but_not_what_was_burned(mod):
    ed = mod.engine.new_edition(1, mod.engine.test_schedule(0), test=False, channel_id=1, rng=random.Random(1))
    for i in range(3):
        ed["roster"][str(i)] = mod.engine.new_tribute(f"T{i}", "drafted")
    ed["ledger"] = [{"sponsor": "900", "tribute": "0", "item": "water", "price": 1000,
                     "day": "2026-11-24", "ts": 0.0, "used": False}]
    card = mod.embeds.recap_embed(ed, mod.engine.recap(ed), "wondercoin")
    capitol = next(f.value for f in card.fields if f.name == "The Capitol")
    assert "1,000 wondercoin spent" in capitol
    assert "burned" not in " ".join(f.value for f in card.fields)


async def test_the_pinned_a_message_notice_is_deleted_for_our_pins_only(mod):
    cog, guild, people, _ = world(mod, members=5)
    cog.bot.user = types.SimpleNamespace(id=999)
    channel = ch(guild)
    ours = await channel.send("the Victor card")
    await cog._pin(channel, ours, {"messages": {}})
    theirs = await channel.send("a mod pinned this")

    def notice(pinned, author=999, kind=discord.MessageType.pins_add):
        m = tk.FakeMessage(channel, "")
        m.type, m.reference, m.author = kind, types.SimpleNamespace(message_id=pinned.id), types.SimpleNamespace(id=author)
        return m

    for skipped in (notice(theirs), notice(ours, author=42), notice(ours, kind=discord.MessageType.default)):
        await cog.on_message(skipped)
        assert not skipped.deleted                                # not ours, not Hana's, or not a pin notice
    ours_note = notice(ours)
    await cog.on_message(ours_note)
    assert ours_note.deleted


async def test_the_signup_message_pin_notice_is_deleted_too(mod):
    cog, guild, people, _ = world(mod, members=5)
    cog.bot.user = types.SimpleNamespace(id=999)
    cog._now = lambda: SUNDAY - 2 * 24 * H
    await cog._act_signup(guild, people[0], None)
    posted = next(m for m in ch(guild).sent if m.embed is not None)
    note = tk.FakeMessage(ch(guild), "")
    note.type, note.reference, note.author = (discord.MessageType.pins_add, types.SimpleNamespace(message_id=posted.id),
                                              types.SimpleNamespace(id=999))
    await cog.on_message(note)
    assert note.deleted


async def test_training_reminder_pings_only_unfinished_tributes_once(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    ed = await full_week_to_scores(cog, guild, people)
    (done_tid, done), (part_tid, part), (idle_tid, idle) = list(ed["threads"].items())[:3]
    for kind in ("agility", "strength", "endurance", "intellect"):
        await cog.finish_challenge(guild, int(done), kind, {"acc": 70, "time": 10, "finished": True})
    current = await cog.config.guild(guild).current()
    current["roster"][done]["interview"] = {"q": "q", "a": "a", "message_id": None}
    await cog.config.guild(guild).current.set(current)
    await cog.finish_challenge(guild, int(part), "agility", {"acc": 70, "time": 10, "finished": True})

    def reminders(tid):
        return [m.content for m in guild.get_channel(int(tid)).sent if (m.content or "").startswith("⏰")]

    close = dict(ed["schedule"])["training_close"]
    await cog._tick(guild, now=close - 3 * 3600 - 1)
    assert not reminders(idle_tid)
    await cog._tick(guild, now=close - 3 * 3600)
    await cog._tick(guild, now=close - 1800)
    assert reminders(done_tid) == []
    assert len(reminders(idle_tid)) == 1 and f"<@{idle}>" in reminders(idle_tid)[0]
    assert "Interview" in reminders(idle_tid)[0]
    assert len(reminders(part_tid)) == 1 and "Interview" in reminders(part_tid)[0]
    from hungergames.constants import CHALLENGE_LABEL
    assert CHALLENGE_LABEL["agility"][0] not in reminders(part_tid)[0]


async def shop_world(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await full_week_to_scores(cog, guild, people)
    await cog._tick(guild, now=SUNDAY + 38 * H)
    await cog._tick(guild, now=SUNDAY + 50 * H)
    cog._now = lambda: SUNDAY + 51 * H
    ed = await cog.config.guild(guild).current()
    sponsor = next(p for p in people if str(p.id) not in ed["roster"])
    mod._bank.balances[sponsor.id] = 5000
    return cog, guild, sponsor, next(iter(ed["roster"]))


def restart(mod, cog):
    new = mod.HungerGames(cog.bot)
    new.config, new._now = cog.config, cog._now
    return new


@pytest.mark.parametrize("change", ["midnight", "settings"])
async def test_shop_quote_must_match_confirmation(mod, change):
    cog, guild, sponsor, uid = await shop_world(mod)
    midnight = datetime(2026, 11, 25, tzinfo=HOME_TZ).timestamp()
    cog._now = lambda: midnight - 1
    selection = tk.FakeInteraction(guild, sponsor)
    await cog.render_shop(selection, uid, "water")
    old = selection.response.edits[-1]["view"]
    if change == "midnight":
        cog._now = lambda: midnight + 1
    else:
        async with cog.config.guild(guild).prices() as prices:
            prices["water"] = 2100
    click = tk.FakeInteraction(guild, sponsor)
    await old._buy(click)
    assert not mod._bank.withdrawals
    assert any("price" in text.lower() for text in click.texts())
    fresh = tk.FakeInteraction(guild, sponsor)
    await cog.render_shop(fresh, uid, "water")
    await fresh.response.edits[-1]["view"]._buy(tk.FakeInteraction(guild, sponsor))
    assert mod._bank.withdrawals == [(sponsor.id, 1700 if change == "midnight" else 2100)]


def interrupt_write(monkeypatch, key):
    original = tk._Val.set
    async def fail_once(self, value):
        await original(self, value)
        if self.key == key:
            monkeypatch.setattr(tk._Val, "set", original)
            raise RuntimeError("power loss")
    monkeypatch.setattr(tk._Val, "set", fail_once)


async def test_interrupted_purchase_replays_delivery_once(mod, monkeypatch):
    cog, guild, sponsor, uid = await shop_world(mod)
    interrupt_write(monkeypatch, "items_sent")
    with pytest.raises(RuntimeError, match="power loss"):
        await cog.buy(tk.FakeInteraction(guild, sponsor), uid, "water")
    cog = restart(mod, cog)
    for _ in range(2):
        await cog._tick(guild)
    ed = await cog.config.guild(guild).current()
    assert len(ed["ledger"]) == 1 and ed["roster"][uid]["parachutes"] == 1
    assert mod._bank.withdrawals == [(sponsor.id, 1500)]
    assert await cog.config.member(sponsor).items_sent() == 1
    assert await cog.config.member(sponsor).coins_spent() == 1500
    assert len([e for e in cog.bot.dispatched if e[0] == "wonderland_quest"]) == 1


async def test_uncertain_debit_blocks_second_charge(mod, monkeypatch):
    import asyncio
    cog, guild, sponsor, uid = await shop_world(mod)
    withdraw = mod._bank.withdraw_credits
    async def crash(*args):
        await withdraw(*args)
        raise asyncio.CancelledError()
    with monkeypatch.context() as patch:
        patch.setattr(mod._bank, "withdraw_credits", crash)
        with pytest.raises(asyncio.CancelledError):
            await cog.buy(tk.FakeInteraction(guild, sponsor), uid, "water")
    cog = restart(mod, cog)
    await cog._tick(guild)
    await cog.buy(tk.FakeInteraction(guild, sponsor), uid, "water")
    assert len(mod._bank.withdrawals) == 1
    assert not (await cog.config.guild(guild).current())["ledger"]
    assert "1,500" in await cog._act_report(guild, sponsor, None)


async def finale_world(mod, monkeypatch):
    monkeypatch.setattr(mod, "arena_art", None)
    cog, guild, _, uid = await shop_world(mod)
    ed = await cog.config.guild(guild).current()
    ed.update(victor=uid, step=len(ed["schedule"]), broadcast={
        "queue": [{"t": "victor", "uid": uid}], "pos": 0, "next_ts": 0})
    ed["roster"][uid]["kills"] = 2
    await cog.config.guild(guild).current.set(ed)
    return cog, guild, int(uid)


@pytest.mark.parametrize("stage", ["before_crown", "wins", "hall", "reports", "last_tributes"])
async def test_interrupted_finale_recovers_once(mod, monkeypatch, stage):
    cog, guild, winner = await finale_world(mod, monkeypatch)
    if stage == "before_crown":
        async def fail(*args):
            raise RuntimeError("power loss")
        monkeypatch.setattr(cog, "_crown", fail)
    else:
        interrupt_write(monkeypatch, stage)
    with pytest.raises(RuntimeError, match="power loss"):
        await cog._tick(guild)
    cog = restart(mod, cog)
    await cog._tick(guild)
    await cog._tick(guild)
    conf = cog.config.guild(guild)
    assert not await conf.current()
    assert len(await conf.hall()) == len(await conf.reports()) == 1
    assert mod._bank.deposits == [(winner, 10000)]
    member = cog.config.member_from_ids(guild.id, winner)
    assert await member.wins() == 1 and await member.kills() == 2
    assert sum("is the Victor of" in msg for msg in texts(ch(guild))) == 1
    await cog._tick(guild, now=SUNDAY + 7 * 24 * H)
    assert (await conf.current())["edition"] == 2


async def test_uncertain_prize_never_repaid(mod, monkeypatch):
    import asyncio
    cog, guild, winner = await finale_world(mod, monkeypatch)
    deposit = mod._bank.deposit_credits
    async def crash(*args):
        await deposit(*args)
        raise asyncio.CancelledError()
    monkeypatch.setattr(mod._bank, "deposit_credits", crash)
    with pytest.raises(asyncio.CancelledError):
        await cog._tick(guild)
    cog = restart(mod, cog)
    await cog._tick(guild)
    assert not await cog.config.guild(guild).current()
    assert mod._bank.deposits == [(winner, 10000)]
    assert "10,000" in await cog._act_report(guild, None, None)


async def test_legacy_finale_does_not_pay_or_award_again(mod, monkeypatch):
    cog, guild, winner = await finale_world(mod, monkeypatch)
    conf = cog.config.guild(guild)
    async with conf.current() as ed:
        ed["broadcast"]["pos"] = 1
    await conf.hall.set([{"edition": 1, "uid": str(winner), "prize": 10000}])
    await cog._tick(guild)
    assert not await conf.current()
    assert not mod._bank.deposits and len(await conf.hall()) == 1
    assert (await conf.reports())[0]["prize"] == 10000


async def test_uncertain_prize_report_does_not_claim_burn(mod, monkeypatch):
    cog, guild, winner = await finale_world(mod, monkeypatch)
    async def unavailable(*args):
        raise RuntimeError("bank unavailable")
    monkeypatch.setattr(mod._bank, "deposit_credits", unavailable)
    await cog._tick(guild)
    report = await cog._act_report(guild, None, None)
    assert "10,000" in report and "burned" not in report
    assert not mod._bank.deposits and not await cog.config.guild(guild).current()


async def test_legacy_finale_without_payment_evidence_requires_review(mod, monkeypatch):
    cog, guild, winner = await finale_world(mod, monkeypatch)
    conf = cog.config.guild(guild)
    async with conf.current() as ed:
        ed["broadcast"] = None
    await cog._tick(guild)
    assert not await conf.current() and not mod._bank.deposits
    report = await cog._act_report(guild, None, None)
    assert "legacy finale" in report and "burned" not in report


async def test_shop_quote_expires_on_unload(mod):
    cog, guild, sponsor, uid = await shop_world(mod)
    selection = tk.FakeInteraction(guild, sponsor)
    await cog.render_shop(selection, uid, "water")
    view = selection.response.edits[-1]["view"]
    cog.cog_unload()
    assert view.is_finished()
    await view._buy(tk.FakeInteraction(guild, sponsor))
    assert not mod._bank.withdrawals


async def test_participation_comparison_survives_restart_test_run_and_finish_retry(mod, monkeypatch):
    cog, guild, winner = await finale_world(mod, monkeypatch)
    conf = cog.config.guild(guild)
    async with conf.current() as ed:
        ed["edition"] = 2
        ed["cheers"] = {str(winner): ["600000001", "600000002"]}
        mod.engine.apply_purchase(ed, "600000002", str(winner), "water", 1500, "2026-12-16", 1)
    await conf.last_participation.set({"edition": 1, "members": ["600000002"], "sponsors": ["600000002"]})
    interrupt_write(monkeypatch, "last_tributes")
    with pytest.raises(RuntimeError, match="power loss"):
        await cog._tick(guild)
    cog = restart(mod, cog)
    await cog._tick(guild)
    reports = await conf.reports()
    assert len(reports) == 1 and reports[0]["returning"] == reports[0]["returning_sponsors"] == 1
    assert "600000002" not in str(reports)
    previous = await conf.last_participation()
    assert previous == {"edition": 2, "members": ["600000001", "600000002"], "sponsors": ["600000002"]}
    test = mod.engine.new_edition(0, mod.engine.test_schedule(0), test=True, channel_id=TESTCH, rng=random.Random())
    await cog._finish(guild, await conf.all(), test)
    assert await conf.last_participation() == previous
    assert "Edition 2" in await cog._act_report(guild, None, None)
    await cog.red_delete_data_for_user(requester="discord_deleted_user", user_id=600000002)
    assert "600000002" not in str(await conf.last_participation())


async def test_participation_live_panel_keeps_legacy_counts_and_bank_review_private(mod):
    cog, guild, sponsor, uid = await shop_world(mod)
    conf = cog.config.guild(guild)
    old = dict(edition=0, test=False, tributes=9, volunteers=5, swap_requests=1, swaps=0, withdrawals=0,
               challenges_done={"strength": 2}, cheer_voters=8, sponsors=14, items=30, spent=416300,
               burned=353855, prize=62445, minted=0, unique_members=24)
    await conf.reports.set([old])
    await conf.bank_reviews.set([dict(edition=1, uid="987654321", amount=1500, kind="debit")])
    async with conf.current() as ed:
        ed["held_pairs"] = [["987654321", uid]]
    await cog.buy(tk.FakeInteraction(guild, sponsor), uid, "water")
    text = await cog._act_report(guild, sponsor, None)
    assert "Participants: 1" in text and "returning: unavailable" in text
    assert "100%" in text and "Delivery reviews: 1" in text
    assert "987654321" not in text and "Legacy interactions: 24" in text
    assert "353,855" in text and "pressed any button" not in text
    assert "burned" not in text.split("**Edition 0")[0]


async def test_participation_interview_prompt_is_not_a_submission(mod):
    cog, guild, people, _ = world(mod)
    await enable(cog, guild)
    ed = await full_week_to_scores(cog, guild, people)
    thread, uid = next(iter(ed["threads"].items()))
    member = guild.get_member(int(uid))
    click = tk.FakeInteraction(guild, member, channel=guild.get_channel(int(thread)))
    await cog.on_train(click, "interview")
    assert "Participants: 0" in await cog._act_report(guild, member, None)
    await cog.submit_interview(tk.FakeInteraction(guild, member), "Question", "Answer")
    assert "Participants: 1" in await cog._act_report(guild, member, None)


async def test_participation_explicit_default_plan_counts_once(mod):
    cog, guild, people, _ = world(mod)
    await enable(cog, guild)
    ed = await full_week_to_scores(cog, guild, people)
    uid = next(iter(ed["roster"]))
    member = guild.get_member(int(uid))
    for value in ("invalid", "hide", "hide"):
        await cog._set_strategy(tk.FakeInteraction(guild, member), value)
        expected = 0 if value == "invalid" else 1
        assert f"Participants: {expected} " in await cog._act_report(guild, member, None)


async def test_participation_panel_fits_live_three_real_editions_and_reviews(mod):
    from hungergames import panel, settings_panel
    cog, guild, sponsor, uid = await shop_world(mod)
    conf = cog.config.guild(guild)
    await cog.buy(tk.FakeInteraction(guild, sponsor), uid, "water")
    ed = await conf.current()
    ed["edition"] = 4
    await conf.current.set(ed)
    report = mod.engine.edition_report(ed)
    await conf.reports.set([dict(report, edition=n) for n in (1, 2, 3)] + [dict(report, test=True, edition=0)])
    await conf.bank_reviews.set([dict(edition=n, uid="123456789", amount=10000, kind="legacy finale")
                                 for n in (1, 2, 3)])
    view = settings_panel.SettingsPanel(cog, guild, sponsor, panel.build_specs(), title="HG", intro=panel.INTRO)
    view.tab = "Run"
    view.note = await cog._act_report(guild, sponsor, None)
    assert view.note.count("Participants: 1") == 4 and "Test run" not in view.note
    assert view.build_embed().description.endswith(view.note)


async def test_spectator_board_first_countdown_then_live_scores_retire_controls(mod):
    cog, guild, _, t = await _first_broadcast(mod)
    scores = ch(guild).sent[-1]
    ed = await cog.config.guild(guild).current()
    start = mod.engine.step_ts(ed["schedule"], "broadcast")
    assert "Broadcast 1" in scores.embed.description and f"<t:{int(start)}:R>" in scores.embed.description
    await cog._tick(guild, now=t)
    assert "paused" in scores.embed.description and scores.view is None
    assert "open" not in (scores.content or "").lower()
    assert "Scores" in scores.embed.fields[0].name


async def test_spectator_board_recap_and_live_survivors_hide_simulated_results(mod):
    cog, guild, _, t = await _first_broadcast(mod)
    await _drain_broadcast(cog, guild, t, hours=1, step=30)
    board = ch(guild).sent[-1]
    ed = await cog.config.guild(guild).current()
    alive = len(mod.engine.alive_ids(ed))
    text = board.embed.description
    assert f"{alive} of {len(ed['roster'])} standing" in text
    assert f"Night 1 · {len(ed['roster']) - alive} fallen" in text
    second = mod.engine.step_ts(ed["schedule"], "broadcast", 2)
    assert "Broadcast 2" in text and f"<t:{int(second)}:F>" in text
    before = [(f.name, f.value) for f in board.embed.fields]
    await cog._tick(guild, now=t + 24 * H)
    assert "Broadcast 2 live" in board.embed.description and "paused" in board.embed.description
    assert board.view is None
    assert [(f.name, f.value) for f in board.embed.fields] == before
    cog = restart(mod, cog)
    await cog._tick(guild, now=t + 24 * H + 1)
    assert [(f.name, f.value) for f in board.embed.fields] == before


async def test_spectator_board_drained_queue_finale_and_no_future_event(mod):
    cog, guild, _, t = await _first_broadcast(mod)
    ed = await cog.config.guild(guild).current()
    ed["step"] = len(ed["schedule"]) - 1
    ed["broadcasts_done"] = 4
    ed["broadcast"] = {"queue": [{"t": "fallen"}], "pos": 1}
    assert mod.engine.shop_open(ed)
    desc = mod.embeds.board_embed(ed).description
    assert "Finale" in desc and "open" in desc and "Night 4 · 0 fallen" in desc
    ed["step"] += 1
    ed["broadcasts_done"] += 1
    ed["victor"] = next(iter(ed["roster"]))
    ed["broadcast"]["pos"] = 0
    desc = mod.embeds.board_embed(ed).description
    assert "Finale live" in desc and "closed" in desc and "open" not in desc and "<t:" not in desc


async def test_spectator_board_refreshes_purchases_once_and_retires_on_cancel(mod):
    cog, guild, _, t = await _first_broadcast(mod)
    await _drain_broadcast(cog, guild, t, hours=1, step=30)
    board = ch(guild).sent[-1]
    async with cog.config.guild(guild).current() as ed:
        uid = mod.engine.alive_ids(ed)[0]
        mod.engine.apply_purchase(ed, "999", uid, "water", 1500, "today", t + H)
    await cog._tick(guild, now=t + H)
    assert "🪂1" in board.embed.fields[0].value
    count = len(board.edits)
    await cog._tick(guild, now=t + H + 10)
    assert len(board.edits) == count and ch(guild).sent[-1] is board
    await cog._act_cancel(guild, None, None)
    assert board.deleted


async def test_spectator_board_restart_after_final_cannon_restores_missing_board_once(mod):
    cog, guild, _, t = await _first_broadcast(mod)
    await cog._tick(guild, now=t)
    async with cog.config.guild(guild).current() as ed:
        ed["broadcast"]["pos"] = len(ed["broadcast"]["queue"])
    cog = restart(mod, cog)
    await cog._tick(guild, now=t + H)
    board = ch(guild).sent[-1]
    assert board.pinned and board.view is not None and "Night 1" in board.embed.description
    cog = restart(mod, cog)
    await cog._tick(guild, now=t + H + 30)
    assert ch(guild).sent[-1] is board


async def test_spectator_board_edit_failure_backs_off_without_blocking_story(mod, monkeypatch):
    cog, guild, _, t = await _first_broadcast(mod)
    scores = ch(guild).sent[-1]
    attempts = []
    original = scores.edit

    async def unavailable(**kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            raise discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"), "no edit")
        await original(**kwargs)

    monkeypatch.setattr(scores, "edit", unavailable)
    await cog._tick(guild, now=t)
    await cog._tick(guild, now=t + 10)
    assert len(attempts) == 1
    assert (await cog.config.guild(guild).current())["broadcast"]["pos"] == 1
    await cog._tick(guild, now=t + 65)
    assert len(attempts) == 2 and scores.view is None


async def test_spectator_board_deleted_message_replaced_on_reload(mod, monkeypatch):
    cog, guild, _, t = await _first_broadcast(mod)
    await _drain_broadcast(cog, guild, t, hours=1, step=30)
    old = ch(guild).sent[-1]

    async def missing(**kwargs):
        raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "deleted")

    monkeypatch.setattr(old, "edit", missing)
    cog = restart(mod, cog)
    await cog._tick(guild, now=t + H)
    fresh = ch(guild).sent[-1]
    assert fresh is not old and fresh.pinned and fresh.view is not None
    assert (await cog.config.guild(guild).current())["messages"]["board"] == fresh.id


async def prediction_world(mod):
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild, prediction_pilot_through=2)
    guild.add_channel(779, "bot-commands")
    await full_week_to_scores(cog, guild, people)
    await cog._tick(guild, now=SUNDAY + 38 * H)
    await cog._tick(guild, now=SUNDAY + 50 * H)
    cog._now = lambda: SUNDAY + 51 * H
    ed = await cog.config.guild(guild).current()
    spectators = [person for person in people if str(person.id) not in ed["roster"]]
    for person in spectators:
        mod._bank.balances[person.id] = 500_000
    return cog, guild, ed, spectators


async def test_predictions_recheck_channel_cutoff_and_sponsorship_in_both_directions(mod):
    cog, guild, ed, spectators = await prediction_world(mod)
    a, b = list(ed["roster"])[:2]
    member, other = spectators[:2]
    paid = tk.FakeInteraction(guild, member, channel=ch(guild, 779))
    wrong_channel = tk.FakeInteraction(guild, member, channel=ch(guild, TEASER))
    await cog._save_prediction(wrong_channel, ed["edition"], a, amount=10_000)
    assert not mod._bank.withdrawals
    await cog.buy(paid, a, "water")
    await cog._save_prediction(paid, ed["edition"], a, amount=10_000)
    assert len(mod._bank.withdrawals) == 1
    assert any("already sponsored" in text for text in paid.texts())
    await cog._save_prediction(paid, ed["edition"], b, amount=125_000)
    await cog.buy(paid, b, "water")
    assert mod._bank.withdrawals[-1] == (member.id, 125_000)
    assert len(mod._bank.withdrawals) == 2
    assert any("can't sponsor" in text for text in paid.texts())
    await cog._save_prediction(paid, ed["edition"], a)
    current = await cog.config.guild(guild).current()
    assert current["predictions"]["free"] == {str(member.id): a}
    cog._now = lambda: mod.engine.step_ts(ed["schedule"], "broadcast")
    late = tk.FakeInteraction(guild, other, channel=ch(guild, 779))
    await cog._save_prediction(late, ed["edition"], a, amount=10_000)
    assert len(mod._bank.withdrawals) == 2


async def test_predictions_cancel_refunds_full_stakes_and_sponsorship_once(mod):
    cog, guild, ed, spectators = await prediction_world(mod)
    a, b = list(ed["roster"])[:2]
    member = spectators[0]
    paid = tk.FakeInteraction(guild, member, channel=ch(guild, 779))
    await cog._save_prediction(paid, ed["edition"], a, amount=20_000)
    await cog.buy(paid, b, "water")
    spent = sum(amount for _, amount in mod._bank.withdrawals)
    await cog._act_cancel(guild, member, None)
    cog = restart(mod, cog)
    await cog._tick(guild)
    await cog._tick(guild)
    assert mod._bank.deposits == [(member.id, spent)]
    assert mod._bank.balances[member.id] == 500_000
    assert await cog.config.guild(guild).prediction_payments() == {}
    assert (await cog.config.member(member).prediction_receipt())["status"] == "refunded"


async def test_predictions_crowning_recovery_never_replays_an_uncertain_deposit(mod, monkeypatch):
    cog, guild, ed, spectators = await prediction_world(mod)
    a, b = list(ed["roster"])[:2]
    winner, loser = spectators[:2]
    for member, tribute, amount in ((winner, a, 100_000), (loser, b, 400_000)):
        paid = tk.FakeInteraction(guild, member, channel=ch(guild, 779))
        await cog._save_prediction(paid, ed["edition"], tribute, amount=amount)
    conf = cog.config.guild(guild)
    current = await conf.current()
    await cog._queue_prediction_payments(guild, current, a)
    assert current["prediction_result"]["burn"] == 50_000
    deposit = mod._bank.deposit_credits

    # A BaseException here models a dead process, bypassing ordinary review handling.
    class ProcessStopped(BaseException):
        pass

    async def interrupted(member, amount):
        await deposit(member, amount)
        raise ProcessStopped

    monkeypatch.setattr(mod._bank, "deposit_credits", interrupted)
    with pytest.raises(ProcessStopped):
        await cog._pay_predictions(guild, ed["edition"], await conf.prediction_payments())
    monkeypatch.setattr(mod._bank, "deposit_credits", deposit)
    cog = restart(mod, cog)
    await cog._tick(guild)
    await cog._tick(guild)
    assert mod._bank.deposits == [(winner.id, 450_000)]
    assert (await conf.bank_reviews())[-1]["amount"] == 450_000
    assert (await cog.config.member(winner).prediction_receipt())["status"] == "review"
    assert (await cog.config.member(loser).prediction_receipt())["status"] == "lost"


async def test_predictions_wager_panel_keeps_pick_and_amount_private(mod):
    from types import SimpleNamespace

    cog, guild, ed, spectators = await prediction_world(mod)
    member, outsider = spectators[:2]
    channel = ch(guild, 779)
    public = []

    async def send(text, **kwargs):
        public.append((text, kwargs))

    ctx = SimpleNamespace(channel=channel, author=member, send=send)
    await cog._wager_launcher(ctx)
    assert len(public) == 1
    button = public[0][1]["view"].children[0]
    denied = tk.FakeInteraction(guild, outsider, channel=channel)
    await button.callback(denied)
    assert denied.response.sent[0][1]["ephemeral"]
    assert "own panel" in denied.texts()[0]

    opened = tk.FakeInteraction(guild, member, channel=channel)
    await button.callback(opened)
    assert opened.response.sent[0][1]["ephemeral"]
    pick_view = opened.response.sent[0][1]["view"]
    picked = tk.FakeInteraction(guild, member, channel=channel)
    await pick_view.on_pick(picked, next(iter(ed["roster"])))
    submitted = tk.FakeInteraction(guild, member, channel=channel)
    await picked.response.modal._submit(submitted, "125,000")
    assert submitted.response.sent[0][1]["ephemeral"]
    assert not mod._bank.withdrawals
    confirm = submitted.response.sent[0][1]["view"]
    await confirm.children[0].callback(tk.FakeInteraction(guild, member, channel=channel))
    assert mod._bank.withdrawals == [(member.id, 125_000)]
    assert len(public) == 1


async def test_predictions_large_payout_keeps_balance_cap_remainder_after_restart(mod, monkeypatch):
    cog, guild, ed, spectators = await prediction_world(mod)
    member = spectators[0]
    conf = cog.config.guild(guild)
    await conf.prediction_payments.set({
        "1": {str(member.id): {"amount": 100_000, "status": "pending", "label": "paid"}},
    })
    mod._bank.balances[member.id] = 90_000

    async def cap(guild):
        return 100_000

    monkeypatch.setattr(mod._bank, "get_max_balance", cap)
    await cog._tick(guild)
    assert mod._bank.deposits == [(member.id, 10_000)]
    assert (await cog.config.member(member).prediction_receipt())["amount"] == 90_000
    cog = restart(mod, cog)
    await cog._tick(guild)
    assert len(mod._bank.deposits) == 1
    mod._bank.balances[member.id] = 0
    await cog._tick(guild)
    assert mod._bank.deposits == [(member.id, 10_000), (member.id, 90_000)]
    assert (await cog.config.member(member).prediction_receipt())["status"] == "paid"
