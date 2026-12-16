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
from test_trade import setup, set_state
from test_cardcollect_smoke import cog  # noqa: F401 (fixture)


def at(monkeypatch, hour, minute):
    moment = datetime(2027, 1, 15, hour, minute, tzinfo=timezone.utc)
    monkeypatch.setattr(engine, "today_str", lambda tz: today_str(tz, now=moment.astimezone(ZoneInfo(tz))))


@pytest.mark.asyncio
async def test_winter_launch_is_idempotent_and_keeps_the_weekly_feature(cog, monkeypatch):
    guild, a, _b, _channel, _ids = await setup(cog, 1901)
    at(monkeypatch, 7, 59)  # January 14, 11:59 p.m. Pacific
    results = await asyncio.gather(*(cog._apply_winter_launch(guild, a, None) for _ in range(2)))
    assert sum("launched" in result for result in results) == 1
    assert sum("already live" in result for result in results) == 1
    pool, boosts = await cog._weighted_pool(guild)
    winter = [c for c in pool if c.series == "Winter 2026"]
    assert len(winter) == 8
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
    guild, a, b, _channel, _ids = await setup(cog, 1902)
    at(monkeypatch, 7, 59)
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
    checklist = await cog.sets_embed(guild, await cog._member_state(a), "Your")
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
    assert calls == [(active, 3 if active else None)] * 3
