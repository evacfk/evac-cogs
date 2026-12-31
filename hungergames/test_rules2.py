"""2.0: shorter weeks, the balance, the crowd vote, group parachutes, allies and saved awards."""
import random

import pytest

from hungergames import _testkit as tk
from hungergames import content, crowd, engine, pools
from hungergames.constants import CHIP_BACKERS, DRAFT_FLOOR, ITEMS, TWISTS
from hungergames.test_hungergames_cog import (  # noqa: F401 - `mod` is a fixture
    CHANNEL, H, SUNDAY, ch, enable, full_week_to_scores, mod, restart, run_until, texts, world,
)

POOL = content.load_events()
NOON = SUNDAY + 50 * H          # Tuesday: scores are out and the shop is open


def edition(n, seed=1, week=True):
    rng = random.Random(seed)
    ed = engine.new_edition(1, engine.test_schedule(0), test=False, channel_id=1, rng=rng)
    for i in range(n):
        t = ed["roster"][str(i)] = engine.new_tribute(f"T{i}", "volunteer")
        t["stats"] = {k: rng.randint(20, 85) for k in (*engine.CHALLENGES, "charisma")}
        t["strategy"] = rng.choice(["hunt", "hide", "forage"])
    if week:
        engine.set_week(ed)
    return ed, rng


# ---------------------------------------------------------------- pure rules


@pytest.mark.parametrize(("n", "shows"), [(4, 2), (6, 2), (7, 2), (8, 3), (9, 3), (10, 4)])
def test_week_length_drops_the_earliest_nights_and_keeps_the_finale(n, shows):
    ed, _ = edition(n, week=False)
    before = [ts for step, ts in ed["schedule"] if step == "broadcast"]
    assert engine.set_week(ed) == shows and engine.set_week(ed) == shows       # running it twice changes nothing
    assert [ts for step, ts in ed["schedule"] if step == "broadcast"] == before[4 - shows:]
    assert ed["schedule"][-1][0] == "finale"


def test_every_week_length_ends_with_one_victor_and_never_early():
    for seed in range(600):
        ed, rng = edition(4 + seed % 7, seed)
        for _ in range(engine.nights(ed)):
            crowd.open_vote(ed, rng)
            crowd.resolve(ed, rng)
            engine.run_broadcast(ed, POOL, rng)
            assert ed["victor"] is None and len(engine.alive_ids(ed)) >= 2
        crowd.open_vote(ed, rng)
        crowd.resolve(ed, rng)
        lines = engine.run_broadcast(ed, POOL, rng)
        assert engine.alive_ids(ed) == [ed["victor"]]
        assert not [i for i in lines if "{" in i.get("text", "")]


def test_an_edition_saved_before_two_point_zero_keeps_its_old_rules():
    ed, rng = edition(8, week=False)
    for key in ("rules", "vote", "twists_used", "voters", "pools", "invited"):
        ed.pop(key)
    ed.update(swap_used=[], swap_requests={})
    assert not crowd.open_vote(ed, rng) and engine.nights(ed) == 4
    arena = engine.Arena(ed, POOL, random.Random(0))
    ed["roster"]["0"].update(strategy="hide", stats={"strength": 50})
    ed["roster"]["0"]["inventory"]["gear"] = ["weapon"]
    arena.rng.uniform = lambda a, b: 0
    assert arena.power("0", "strength") == 80                    # 50 + the old +30
    assert "+30" in engine.item_effect(ed, "weapon")
    for _ in range(5):
        engine.run_broadcast(ed, POOL, rng)
    assert ed["victor"] and engine.edition_report(ed)["nights"] == 4 and engine.recap(ed)


def test_drafted_floor_only_helps_the_drafted():
    ed, _ = edition(2)
    ed["roster"]["0"]["origin"] = "drafted"
    engine.score_challenges(ed["roster"], DRAFT_FLOOR)
    assert ed["roster"]["0"]["total"] == 4 * DRAFT_FLOOR and ed["roster"]["1"]["total"] == 0


def win_rate(change, n=8, runs=700):
    wins = 0
    for seed in range(runs):
        ed, rng = edition(n, seed)
        change(ed)
        for _ in range(engine.nights(ed) + 1):
            engine.run_broadcast(ed, POOL, rng)
        wins += ed["victor"] == "0"
    return wins / runs


def test_gear_helps_but_does_not_buy_the_crown():
    def gear(*items):
        return lambda ed: ed["roster"]["0"]["inventory"]["gear"].extend(items)
    plain, one, three = win_rate(lambda ed: None), win_rate(gear("weapon")), win_rate(
        gear("weapon", "armor", "survival_kit"))
    assert plain + 0.04 < one < 0.35 and one < three < 0.55


def test_allies_step_in_and_share_but_not_in_the_finale():
    ed, _ = edition(8)
    ed["alliances"] = [["0", "1"]]
    arena = engine.Arena(ed, POOL, random.Random(1))
    arena.rng.random = lambda: 0.0
    assert arena.ally_rescue("0", ["0", "5"], "day") == "1"
    assert arena.ally_rescue("0", ["0", "1"], "day") is None and arena.ally_rescue("0", ["0", "5"], "finale") is None
    ed["roster"]["1"]["inventory"]["consumables"] = ["water"]
    assert arena.try_save("0", "heat") and ed["roster"]["1"]["inventory"]["consumables"] == []


def test_vote_weights_changes_ties_and_the_feast():
    ed, rng = edition(10)
    assert not crowd.open_vote(ed, rng)                          # nothing to vote on before the Bloodbath
    engine.run_broadcast(ed, POOL, rng)
    assert crowd.open_vote(ed, rng) and not crowd.open_vote(ed, rng)
    a, b, feast = ed["vote"]["options"]
    assert feast == "feast"
    fallen = next(u for u, t in ed["roster"].items() if not t["alive"])
    assert crowd.cast(ed, "900", b) and crowd.cast(ed, "900", a) and crowd.cast(ed, fallen, b)
    assert not crowd.cast(ed, "901", "nonsense")
    assert crowd.tally(ed) == {a: 1, b: 2, "feast": 0} and ed["voters"] == ["900", fallen]
    assert crowd.resolve(ed, rng) == (b, 2) and ed["twist"] == b
    lines = engine.run_broadcast(ed, POOL, rng)
    scene = next(i for i in lines if i.get("scene") == "arena")
    assert scene["desc"] in POOL["lines"]["arena_intro"][b]


def test_a_week_of_votes_never_repeats_the_feast_or_offers_it_for_the_finale():
    for seed in range(60):
        ed, rng = edition(10, seed)
        for _ in range(4):
            engine.run_broadcast(ed, POOL, rng)
            crowd.open_vote(ed, rng)
            options = ed["vote"]["options"]
            assert len(set(options)) == 3 and set(options) <= set(TWISTS)
            if ed["vote"]["for"] == 5:
                assert "feast" not in options
            crowd.resolve(ed, rng)
        assert ed["twists_used"].count("feast") <= 1


def test_a_night_only_gets_the_twist_people_voted_for():
    for seed in range(40):
        ed, rng = edition(10, seed)
        for number in range(1, 5):
            crowd.open_vote(ed, rng)
            twist, _ = crowd.resolve(ed, rng)
            scenes = [i["scene"] for i in engine.run_broadcast(ed, POOL, rng) if i["t"] == "header"]
            extra = [s for s in scenes if s in ("feast", "arena")]
            assert extra == ([] if twist is None else ["feast" if twist == "feast" else "arena"]), number


def test_pool_limits_and_everyone_who_paid_is_a_sponsor():
    ed, _ = edition(6)
    price = 100_000
    cap = pools.share_cap(price)
    assert cap * CHIP_BACKERS >= price
    assert pools.amount_error(None, "a", cap + 1, price) and pools.amount_error(None, "a", 499, price)
    for who, coins in (("900", cap), ("901", cap), ("902", price - 2 * cap)):
        assert pools.chip_error(ed, who, "0", "weapon", "d") is None
        assert pools.amount_error(ed["pools"].get("0"), who, coins, price) is None
        pool = pools.add_chip(ed, who, "0", "weapon", coins)
    assert pools.raised(pool) == price and pools.room(pool, "903", price) == 0
    assert pools.chip_error(ed, "0", "0", "weapon", "d") and pools.chip_error(ed, "9", "1", "water", "d")
    pools.deliver(ed, "0", "d", 1.0)
    assert ed["roster"]["0"]["inventory"]["gear"] == ["weapon"] and ed["pools"] == {}
    assert engine.total_spend(ed) == price and engine.sponsors_of(ed, "0") == ["900", "901", "902"]
    assert engine.awards(ed)["top_patron"] == ("900", cap)
    assert engine.edition_report(ed)["sponsors"] == 3 and engine.recap(ed)["sponsors"] == 3
    assert engine.purchase_error(ed, "900", "0", "water", "d") is None      # chipping in leaves your own parachute


# ---------------------------------------------------------------- in the cog


async def shop_day(mod, **kw):  # noqa: F811
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await full_week_to_scores(cog, guild, people)
    await cog._tick(guild, now=SUNDAY + 38 * H)
    await cog._tick(guild, now=NOON)
    cog._now = lambda: NOON + 60
    fans = people[10:]
    for p in fans:
        mod._bank.balances[p.id] = 50_000
    return cog, guild, people, fans


async def cur(cog, guild):
    return await cog.config.guild(guild).current()


async def test_invited_volunteers_count_and_full_roster_says_so(mod):  # noqa: F811
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await cog._tick(guild, now=SUNDAY)
    ed = await cur(cog, guild)
    assert {o.id for o in ch(guild).sent[0].kw["allowed_mentions"].users} == set(map(int, ed["invited"]))
    first = [guild.get_member(int(u)) for u in ed["invited"]]
    rest = [p for p in people if p not in first]
    for p in first + rest[:6]:
        await cog.on_volunteer(tk.FakeInteraction(guild, p))
    late = tk.FakeInteraction(guild, rest[6])
    await cog.on_volunteer(late)
    assert any("All 10 seats" in t for t in late.texts())
    r = engine.edition_report(await cur(cog, guild))
    assert (r["invited"], r["joined"], r["volunteers"]) == (4, 4, 10)


async def test_drafted_can_confirm_or_leave_and_a_short_roster_is_refilled(mod):  # noqa: F811
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await cog._tick(guild, now=SUNDAY)
    await cog._tick(guild, now=SUNDAY + 11 * H)
    one, two, *_ = (await cur(cog, guild))["roster"]
    await cog.on_volunteer(tk.FakeInteraction(guild, guild.get_member(int(one))))
    await cog._do_withdraw(tk.FakeInteraction(guild, guild.get_member(int(two))), never=True)
    ed = await cur(cog, guild)
    assert ed["roster"][one]["tag"] is False and two not in ed["roster"] and len(ed["roster"]) == 6


async def test_six_tributes_play_two_nights_with_votes_and_awards_are_saved(mod):  # noqa: F811
    cog, guild, people, _ = world(mod, members=20)
    await enable(cog, guild)
    await cog._tick(guild, now=SUNDAY)
    for p in people[:6]:
        await cog.on_volunteer(tk.FakeInteraction(guild, p))
    t, voted = SUNDAY + 11 * H, set()
    while t < SUNDAY + 6 * 24 * H + 12 * H and await cur(cog, guild):
        await cog._tick(guild, now=t)
        ed = await cur(cog, guild)
        if ed and crowd.is_open(ed) and ed["vote"]["for"] not in voted:
            voted.add(ed["vote"]["for"])
            press = tk.FakeInteraction(guild, people[15])
            await cog.on_vote(press)
            view = press.response.sent[-1][1]["view"]
            await view.on_pick(tk.FakeInteraction(guild, people[15]), ed["vote"]["options"][0])
            assert (await cur(cog, guild))["vote"]["votes"] == {str(people[15].id): ed["vote"]["options"][0]}
        t += 45 if ed and engine.broadcasting(ed) else 900
    assert await cur(cog, guild) == {} and voted == {2, 3}
    sent = texts(ch(guild))
    assert sum("is starting now" in x for x in sent) == 3 and sum("The crowd has chosen" in x for x in sent) == 2
    report = (await cog.config.guild(guild).reports())[-1]
    assert report["crowd_voters"] == 1 and report["nights"] == 2
    winner = (await cog.config.guild(guild).hall())[0]["uid"]
    everyone = await cog.config.all_members(guild)
    assert sum(sum(m["awards"].values()) for m in everyone.values()) >= 2
    hits = {a[1]: a[2] for e, *a in cog.bot.dispatched if e == "wonderland_badge_progress"}
    assert hits[int(winner)]["Arena wins"] == 1 and any("Arena awards" in h for h in hits.values())
    stats = tk.FakeInteraction(guild, next(p for p in people if everyone.get(p.id, {}).get("awards")))
    await cog.on_my_stats(stats)
    assert any(f.name.startswith("Awards") for f in stats.response.sent[0][1]["embed"].fields)


async def test_group_parachute_fills_once_and_charges_exactly(mod):  # noqa: F811
    cog, guild, people, fans = await shop_day(mod)
    target = str(people[0].id)
    price = ITEMS["med_kit"][2]
    cap = pools.share_cap(price)
    await cog.chip(tk.FakeInteraction(guild, fans[0]), 1, target, "med_kit", cap)
    post = ch(guild).sent[-1]
    assert "Group parachute" in post.content and mod._bank.balances[fans[0].id] == 50_000 - cap
    more = tk.FakeInteraction(guild, fans[0])
    await cog.chip(more, 1, target, "med_kit", 500)
    assert mod._bank.balances[fans[0].id] == 50_000 - cap and any("Nothing was charged" in t for t in more.texts())
    button = tk.FakeInteraction(guild, fans[1], message=post)
    await cog.on_chip(button)
    await button.response.modal._submit(tk.FakeInteraction(guild, fans[1]), f"{cap:,}")
    await cog.chip(tk.FakeInteraction(guild, fans[2]), 1, target, "med_kit", price - 2 * cap)
    ed = await cur(cog, guild)
    assert ed["pools"] == {} and ed["roster"][target]["inventory"]["consumables"] == ["med_kit"]
    assert sum(a for _, a in mod._bank.withdrawals) == price == engine.total_spend(ed)
    m = await cog.config.member(fans[1]).all()
    assert m["items_sent"] == 1 and m["coins_spent"] == cap
    await cog._act_cancel(guild, people[0], None)                 # and every backer is made whole
    assert all(mod._bank.balances[f.id] == 50_000 for f in fans[:3])


async def test_unfilled_pool_is_refunded_once_even_across_a_crash(mod, monkeypatch):  # noqa: F811
    cog, guild, people, fans = await shop_day(mod)
    target = str(people[0].id)
    await cog.chip(tk.FakeInteraction(guild, fans[0]), 1, target, "weapon", 20_000)
    await cog.chip(tk.FakeInteraction(guild, fans[1]), 1, target, "weapon", 700)
    async with cog.config.guild(guild).current() as ed:
        ed["roster"][target]["alive"] = False
    s = await cog.config.guild(guild).all()
    original = tk._Val.set

    async def lost(self, value):                                 # the bot dies before the pool's removal is saved
        if self.key == "current":
            monkeypatch.setattr(tk._Val, "set", original)
            raise RuntimeError("power loss")
        await original(self, value)
    monkeypatch.setattr(tk._Val, "set", lost)
    with pytest.raises(RuntimeError, match="power loss"):        # refunds queued, pool not yet removed
        await cog._return_pools(guild, s, s["current"])
    cog = restart(mod, cog)
    for i in range(4):
        await cog._tick(guild, now=NOON + 120 + i * 5)
    assert (await cur(cog, guild))["pools"] == {}
    assert mod._bank.balances[fans[0].id] == 50_000 and mod._bank.balances[fans[1].id] == 50_000
    assert len(mod._bank.deposits) == 2


async def test_pool_money_stays_put_while_a_broadcast_would_spoil_it_and_comes_back_by_the_finale(mod):  # noqa: F811
    cog, guild, people, fans = await shop_day(mod)
    for p in people[:10]:                                        # a small chip on everyone: 9 of them will fall
        await cog.chip(tk.FakeInteraction(guild, fans[0]), 1, str(p.id), "armor", 500)
    assert mod._bank.balances[fans[0].id] == 45_000
    t = SUNDAY + 57 * H
    while not engine.broadcasting(await cur(cog, guild)):
        await cog._tick(guild, now=t)
        t += 30
    await cog._tick(guild, now=t)
    assert not mod._bank.deposits and len((await cur(cog, guild))["pools"]) == 10
    await run_until(cog, guild, t, SUNDAY + 6 * 24 * H + 12 * H, step=45)
    await cog._tick(guild, now=SUNDAY + 6 * 24 * H + 13 * H)
    assert await cur(cog, guild) == {} and mod._bank.balances[fans[0].id] == 50_000
    assert await cog.config.guild(guild).chip_refunds() == []


async def test_uncertain_debit_goes_to_review_and_blocks_a_second_charge(mod, monkeypatch):  # noqa: F811
    cog, guild, people, fans = await shop_day(mod)
    target = str(people[0].id)

    async def boom(*a):
        raise RuntimeError("bank timeout")
    with monkeypatch.context() as patch:
        patch.setattr(mod._bank, "withdraw_credits", boom)
        await cog.chip(tk.FakeInteraction(guild, fans[0]), 1, target, "weapon", 1000)
    reviews = await cog.config.guild(guild).bank_reviews()
    assert [r["kind"] for r in reviews] == ["group parachute debit"] and (await cur(cog, guild))["pools"] == {}
    again = tk.FakeInteraction(guild, fans[0])
    await cog.chip(again, 1, target, "weapon", 1000)
    assert mod._bank.withdrawals == [] and any("staff review" in t for t in again.texts())


async def test_chip_refused_when_broke_or_closed_costs_nothing(mod):  # noqa: F811
    cog, guild, people, fans = await shop_day(mod)
    target = str(people[0].id)
    mod._bank.balances[fans[0].id] = 100
    broke = tk.FakeInteraction(guild, fans[0])
    await cog.chip(broke, 1, target, "weapon", 5000)
    assert (await cur(cog, guild))["pools"] == {} and any("Nothing was charged" in t for t in broke.texts())
    await cog.chip(tk.FakeInteraction(guild, fans[1]), 2, target, "weapon", 5000)      # another edition
    assert mod._bank.withdrawals == []


async def test_shop_offers_the_group_button_and_the_board_shows_vote_pools_and_allies(mod):  # noqa: F811
    from hungergames import embeds, views
    cog, guild, people, fans = await shop_day(mod)
    target = str(people[0].id)
    pick = tk.FakeInteraction(guild, fans[0])
    await cog.render_shop(pick, target, "weapon")
    labels = [getattr(c, "label", None) for c in pick.response.edits[-1]["view"].children]
    assert "Start a group parachute" in labels
    await cog.chip(tk.FakeInteraction(guild, fans[0]), 1, target, "weapon", 1000)
    ed = await cur(cog, guild)
    ed["alliances"] = [[target, str(people[1].id)]]
    engine.run_broadcast(ed, POOL, random.Random(1))
    ed["roster"][target]["alive"] = True
    crowd.open_vote(ed, random.Random(1))
    text = embeds.board_embed(ed).description
    assert "What happens next" in text and "1,000 from 1 backer" in text
    ids = {c.custom_id for c in views.ArenaView(cog, shop=True, predictions=False, vote=True).children}
    assert ids == {"hg:sponsor", "hg:plan", "hg:vote"}


async def test_a_one_nine_edition_resumes_and_finishes_after_the_update(mod):  # noqa: F811
    cog, guild, people, fans = await shop_day(mod)
    async with cog.config.guild(guild).current() as ed:
        for key in ("rules", "vote", "twists_used", "voters", "pools", "invited", "nights"):
            ed.pop(key, None)
        ed.update(swap_used=[], swap_requests={}, feast_broadcast=2, arena_broadcast=3)
        ed["counts"].update(swaps=0, swap_requests=0)
    await cog.buy(tk.FakeInteraction(guild, fans[0]), str(people[0].id), "water")
    no = tk.FakeInteraction(guild, fans[0])
    await cog.open_chip(no, str(people[0].id), "weapon")
    assert any("next edition" in t for t in no.texts())
    await run_until(cog, guild, SUNDAY + 57 * H, SUNDAY + 6 * 24 * H + 12 * H, step=45)
    assert await cur(cog, guild) == {} and len(await cog.config.guild(guild).hall()) == 1
    assert not any("crowd has chosen" in t for t in texts(ch(guild)))
