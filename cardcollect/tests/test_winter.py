"""Winter 2026 rolls, activation and post-event collection progress."""

import asyncio
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from redbot.core import bank

from cardcollect import engine
from cardcollect.constants import ACTIVITY_TIMEZONE
from cardcollect.engine import today_str
from cardcollect.settings_panel import PanelError
from test_packs import Inter, PrivateReplies
from test_trade import setup, set_state
from test_cardcollect_smoke import FakeAttachment, FakeCtx, _admin, cog, fake_art_bytes  # noqa: F401


def at(monkeypatch, hour, minute):
    moment = datetime(2027, 1, 15, hour, minute, tzinfo=timezone.utc)
    monkeypatch.setattr(engine, "today_str", lambda tz: today_str(tz, now=moment.astimezone(ZoneInfo(tz))))


async def stage_roster(cog, guild, channel):
    admin = _admin(guild.id * 10, guild)
    for index, rarity in enumerate(["common"] * 5 + ["rare"] * 2 + ["epic"]):
        ctx = FakeCtx(admin, guild, channel, attachments=[FakeAttachment(fake_art_bytes())])
        await cog.card_addcard.callback(cog, ctx, rarity, name_and_series=f"Winter Hero {index} | Winter 2026")


@pytest.mark.asyncio
async def test_winter_launch_is_idempotent_and_keeps_the_weekly_feature(cog, monkeypatch):
    guild, a, _b, channel, _ids = await setup(cog, 1901)
    at(monkeypatch, 7, 59)  # January 14, 11:59 p.m. Pacific
    with pytest.raises(PanelError, match="8"):
        await cog._apply_winter_launch(guild, a, None)
    await stage_roster(cog, guild, channel)
    assert len(await cog._pool_cards(guild)) == 3
    results = await asyncio.gather(*(cog._apply_winter_launch(guild, a, None) for _ in range(2)))
    assert sum("launched" in result for result in results) == 1
    assert sum("already live" in result for result in results) == 1
    pool, boosts = await cog._weighted_pool(guild)
    winter = [c for c in pool if c.series == "Winter 2026"]
    assert len(winter) == 8
    assert {card.name for card in winter} == {f"Winter Hero {i}" for i in range(8)}
    assert [c.rarity for c in winter].count("common") == 5
    assert [c.rarity for c in winter].count("rare") == 2
    assert all(cog._read_card_image(guild, c.card_id) for c in winter)
    assert all(boosts[c.card_id] == 3 for c in winter)
    assert await cog.featured_series(guild) == "Re:Zero"

    await cog.config.guild(guild).featured_enabled.set(False)
    _pool, boosts = await cog._weighted_pool(guild)
    assert boosts == {c.card_id: 3 for c in winter}


@pytest.mark.asyncio
async def test_winter_cutoff_and_completion_through_trades(cog, monkeypatch):
    guild, a, b, channel, _ids = await setup(cog, 1902)
    at(monkeypatch, 7, 59)
    await stage_roster(cog, guild, channel)
    await cog._apply_winter_launch(guild, a, None)
    winter = [c for c in await cog._rollable_pool_cards(guild) if c.series == "Winter 2026"]
    ids = [c.card_id for c in winter]
    assert len(ids) == 8
    assert engine.today_str(ACTIVITY_TIMEZONE) == "2027-01-14"

    at(monkeypatch, 8, 0)  # January 15, 12:00 a.m. Pacific
    pool, boosts = await cog._weighted_pool(guild)
    assert all(card.card_id not in ids for card in pool)
    assert not set(boosts) & set(ids)
    assert (await cog._card_by_id(guild, ids[0])).retired
    assert len(await cog.search_pool(guild, b, "Winter 2026", "pool")) == len(ids)
    with pytest.raises(PanelError, match="season ended"):
        await cog.set_card_retired(guild, ids[0], False)
    with pytest.raises(PanelError, match="ended"):
        await cog._apply_winter_launch(guild, a, None)

    await set_state(cog, a, collection=ids[:-1])
    await set_state(cog, b, collection=ids[-1:])
    (checklist,) = await cog.sets_pages(guild, await cog._member_state(a), "Your")
    winter_field = next(f for f in checklist.fields if f.name == "Winter 2026 checklist")
    assert "Retired" in winter_field.value
    assert all(card.name in winter_field.value for card in winter)

    receive = {"cards": ids[-1:], "coins": 0}
    empty = {"cards": [], "coins": 0}
    result = await cog.execute_trade(guild, a, empty, b, receive)
    assert result["set_lines"] and "9,000" in result["set_lines"][0]
    assert (await cog._member_state(a)).sets_claimed == ["Winter 2026"]
    assert bank.balances[guild.id, a.id] == 19_000

    await cog.execute_trade(guild, a, receive, b, empty)
    result = await cog.execute_trade(guild, a, empty, b, receive)
    assert not result["set_lines"]
    assert bank.balances[guild.id, a.id] == 19_000


@pytest.mark.asyncio
async def test_launch_after_cutoff_cannot_add_winter_cards(cog, monkeypatch):
    guild, a, _b, _channel, _ids = await setup(cog, 1903)
    at(monkeypatch, 8, 0)
    with pytest.raises(PanelError, match="ended"):
        await cog._apply_winter_launch(guild, a, None)
    assert len(await cog._pool_cards(guild)) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("hour", "minute", "active"), [(7, 59, True), (8, 0, False)])
async def test_drop_daily_and_pack_share_the_cutoff(cog, monkeypatch, hour, minute, active):
    guild, a, b, channel, ids = await setup(cog, 1904)
    winter_id = ids["Rem"]
    async with cog.config.guild(guild).pool() as pool:
        pool[str(winter_id)].update(series="Winter 2026", limited_until="2027-01-15")
    await cog.config.guild(guild).featured_enabled.set(False)
    at(monkeypatch, hour, minute)
    calls = []

    def observe(roll):
        def wrapper(pool, *args, boosts, **kwargs):
            calls.append((any(card.card_id == winter_id for card in pool), boosts.get(winter_id)))
            return roll(pool, *args, boosts=boosts, **kwargs)
        return wrapper

    monkeypatch.setattr(engine, "build_drop", observe(engine.build_drop))
    monkeypatch.setattr(engine, "roll_daily", observe(engine.roll_daily))
    monkeypatch.setattr(engine, "roll_pack", observe(engine.roll_pack))
    assert await cog._post_drop(channel, guild, is_test=True) is None
    assert isinstance(await cog.daily_pull(guild, a), tuple)
    assert isinstance(await cog.open_bonus_pack(guild, b), dict)
    assert calls == [
        (active, 5 if active else None),  # ambient drop
        (active, 3 if active else None),  # daily pull
        (active, 3 if active else None),  # pack
    ]


@pytest.mark.asyncio
async def test_winter_pack_is_three_distinct_cards_once_per_day(cog, monkeypatch):
    guild, a, _b, channel, _ids = await setup(cog, 1905)
    at(monkeypatch, 7, 59)
    await stage_roster(cog, guild, channel)
    await cog._apply_winter_launch(guild, a, None)
    bank.balances[guild.id, a.id] = 250_000
    await set_state(cog, a, pack_pity=3, legendary_pity=6)

    results = await asyncio.gather(cog.open_winter_pack(guild, a), cog.open_winter_pack(guild, a))
    result = next(r for r in results if isinstance(r, dict))
    assert "already" in next(r for r in results if isinstance(r, str))
    assert result["price"] == 100_000
    assert {card.series for card, _, _ in result["entries"]} == {"Winter 2026"}
    assert len({card.card_id for card, _, _ in result["entries"]}) == 3
    assert bank.balances[guild.id, a.id] == 150_000
    state = await cog._member_state(a)
    assert (state.pack_date, state.pack_pity, state.legendary_pity) == ("", 3, 6)
    assert state.winter_pack_date == "2027-01-14"
    assert not await cog.winter_pack_offer(guild, a)

    at(monkeypatch, 8, 0)
    assert "ended" in await cog.open_winter_pack(guild, a)
    assert bank.balances[guild.id, a.id] == 150_000


@pytest.mark.asyncio
async def test_regular_pack_promo_uses_separate_slots_then_restores_guild_settings(cog, monkeypatch):
    guild, a, b, channel, _ids = await setup(cog, 1906)
    at(monkeypatch, 7, 59)
    conf = cog.config.guild(guild)
    await conf.pack_price.set(70_000)
    await conf.extra_pack_cap.set(2)
    assert await cog.pack_offer(guild, a) == 70_000
    await stage_roster(cog, guild, channel)
    await cog._apply_winter_launch(guild, a, None)
    assert await cog.pack_offer(guild, a) == 10_000
    assert "price changed" in await cog.gift_pack(guild, a, b, expected_price=70_000)
    assert bank.balances[guild.id, a.id] == 10_000
    await set_state(cog, a, daily_pull_date="2027-01-14", daily_streak=7)
    assert await cog.pack_offer(guild, a) == 10_000
    bank.balances[guild.id, a.id] = 75_000
    daily = await cog.open_pack(guild, a)
    assert daily["price"] == 10_000 and daily["extras_left"] == 1 and daily["extra_price"] == 50_000
    assert await cog.pack_offer(guild, a) == 50_000
    assert "already used" in await cog.gift_pack(guild, a, b)
    attempts = await asyncio.gather(*(cog.open_pack(guild, a, expected_price=50_000) for _ in range(2)))
    assert [r["price"] for r in attempts if isinstance(r, dict)] == [50_000]
    assert await cog.pack_offer(guild, a) is None
    assert "already used" in await cog.open_pack(guild, a)
    assert await cog.winter_pack_offer(guild, a) == 100_000
    assert await conf.pack_price() == 70_000 and await conf.extra_pack_cap() == 2
    at(monkeypatch, 8, 0)
    assert await cog.pack_offer(guild, a) == 70_000
    assert await cog.extra_packs_left(guild, await cog._member_state(a), "2027-01-15") == 2


@pytest.mark.asyncio
async def test_winter_pack_that_crosses_cutoff_after_withdrawal_is_refunded(cog, monkeypatch):
    guild, a, _b, channel, _ids = await setup(cog, 1907)
    at(monkeypatch, 7, 59)
    await stage_roster(cog, guild, channel)
    await cog._apply_winter_launch(guild, a, None)
    bank.balances[guild.id, a.id] = 100_000
    withdraw = bank.withdraw_credits

    async def cross_midnight(*args):
        await withdraw(*args)
        at(monkeypatch, 8, 0)

    monkeypatch.setattr(bank, "withdraw_credits", cross_midnight)
    assert "refunded" in await cog.open_winter_pack(guild, a)
    assert bank.balances[guild.id, a.id] == 100_000
    state = await cog._member_state(a)
    assert not state.collection and not state.winter_pack_date


@pytest.mark.asyncio
async def test_hub_winter_pack_confirmation_reveals_in_the_public_channel(cog, monkeypatch):
    guild, a, _b, channel, _ids = await setup(cog, 1908)
    at(monkeypatch, 7, 59)
    await stage_roster(cog, guild, channel)
    await cog._apply_winter_launch(guild, a, None)
    bank.balances[guild.id, a.id] = 100_000
    ctx = FakeCtx(a, guild, channel)
    ctx.reply_privately = private = PrivateReplies()
    await cog.card_daily.callback(cog, ctx)
    _, kwargs, private_message = private.replies[0]
    view = kwargs["view"]
    assert "10,000" in view.button.label and "100,000" in view.winter_button.label
    press = Inter(a, channel, message=private_message)
    await view.winter_button.callback(press)
    assert press.response.messages[-1][1] is True
    confirm = press.sent_views[-1]
    await confirm.confirm.callback(Inter(a, channel))
    assert any("opened a Winter Pack" in (msg.content or "") and msg.files for msg in channel.sent)
    assert view.winter_button.disabled and not view.button.disabled


@pytest.mark.asyncio
async def test_wonderland_shows_both_packs_before_launch_at_the_correct_price(cog, monkeypatch):
    guild, a, _b, channel, _ids = await setup(cog, 93284396739604480)
    at(monkeypatch, 7, 59)
    await set_state(cog, a, daily_pull_date="2027-01-14", daily_streak=7)
    bank.balances[guild.id, a.id] = 250_000
    ctx = FakeCtx(a, guild, channel)
    await cog.card_daily.callback(cog, ctx)
    view = ctx.sent[-1].view
    assert view.button.label == "Regular Pack · 10,000" and not view.button.disabled
    assert view.winter_button.disabled and "opens at launch" in view.winter_button.label

    press = Inter(a, channel)
    await view.button.callback(press)
    await press.sent_views[-1].confirm.callback(Inter(a, channel))
    assert view.button.label == "Extra Regular Pack · 50,000" and not view.button.disabled
    ctx = FakeCtx(a, guild, channel)
    await cog.card_daily.callback(cog, ctx)
    view = ctx.sent[-1].view
    assert view.button.label == "Extra Regular Pack · 50,000" and not view.button.disabled
    assert view.winter_button.disabled
    assert "price changed" in await cog.open_pack(guild, a, expected_price=100_000)
    assert bank.balances[guild.id, a.id] == 240_000 + engine.set_bonus(3)

    await stage_roster(cog, guild, channel)
    await cog._apply_winter_launch(guild, a, None)
    ctx = FakeCtx(a, guild, channel)
    await cog.card_daily.callback(cog, ctx)
    view = ctx.sent[-1].view
    assert view.button.label == "Extra Regular Pack · 50,000" and not view.button.disabled
    assert view.winter_button.label == "Winter Pack · 100,000" and not view.winter_button.disabled
    assert (await cog.open_pack(guild, a, expected_price=50_000))["extra"]
    assert (await cog.open_winter_pack(guild, a))["price"] == 100_000
    assert await cog.pack_offer(guild, a) is None
    assert await cog.winter_pack_offer(guild, a) is None
    await cog.card_daily.callback(cog, ctx)
    view = ctx.sent[-1].view
    assert view.button.disabled and "Extra Regular Pack" in view.button.label
    assert view.winter_button.disabled


@pytest.mark.asyncio
async def test_original_winter_draft(cog, monkeypatch):
    from cardcollect import panel

    guild, admin, _b, channel, _ids = await setup(cog, 1950)
    at(monkeypatch, 7, 59)
    specs = {s.key: s for s in panel.build_specs()}
    assert "winteroriginal" in specs
    stage = specs["winteroriginal"].apply
    launch = specs["winter2026"].apply
    with pytest.raises(PanelError, match="original"):
        await launch(cog, guild, admin, None)
    await stage(cog, guild, admin, None)
    conf = cog.config.guild(guild)
    draft = await conf.winter_draft()
    assert len(draft) == 8
    assert sorted(c["rarity"] for c in draft.values()) == ["common"] * 5 + ["epic", "rare", "rare"]
    assert await cog.winter_pack_offer(guild, admin) is None
    assert len(await cog._pool_cards(guild)) == 3
    await cog._stage_winter_card(guild, admin, "Frieren (Winter)", "rare", FakeAttachment(fake_art_bytes()))
    edited = await conf.winter_draft()
    with pytest.raises(PanelError, match="draft"):
        await stage(cog, guild, admin, None)
    assert await conf.winter_draft() == edited
    await launch(cog, guild, admin, None)
    assert await cog.winter_pack_offer(guild, admin) == 100_000
    assert not await conf.winter_draft()
    with pytest.raises(PanelError, match="live"):
        await stage(cog, guild, admin, None)
    at(monkeypatch, 8, 0)
    with pytest.raises(PanelError, match="ended"):
        await stage(cog, guild, admin, None)


@pytest.mark.asyncio
async def test_old_daily_confirmations_leave_extra_available_after_gifting(cog, monkeypatch):
    guild, a, b, channel, _ids = await setup(cog, 93284396739604480)
    at(monkeypatch, 7, 59)
    bank.balances[guild.id, a.id] = 200_000
    ctx = FakeCtx(a, guild, channel)
    await cog.card_daily.callback(cog, ctx)
    view = ctx.sent[-1].view
    press = Inter(a, channel)
    await view.button.callback(press)
    purchase = press.sent_views[-1]
    gifts = []
    for _ in range(2):
        await view.gift_button.callback(press)
        gift = press.sent_views[-1]
        gift.recipient = b
        gifts.append(gift)
    for gift in gifts:
        await gift.send.callback(Inter(a, channel))
    await purchase.confirm.callback(Inter(a, channel))
    assert bank.balances[guild.id, a.id] == 190_000
    assert view.button.label == "Extra Regular Pack · 50,000" and not view.button.disabled
    assert view.gift_button not in view.children
    assert await cog.pack_offer(guild, b) == 10_000
