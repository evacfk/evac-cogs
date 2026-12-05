"""2.21.0: extra packs after today's, legendary pity, unowned cards in the guaranteed slot."""

import random

import pytest
from redbot.core import bank

from cardcollect import engine, views
from cardcollect.constants import LEGENDARY_PITY_AFTER, PACK_SIZE
from test_cardcollect_smoke import FakeCtx, cog  # noqa: F401  (fixture)
from test_packs import DAILY, pool_of, setup


def test_the_guaranteed_slot_prefers_a_card_not_owned():
    pool = pool_of({"rare": 6})
    owned = {1, 2, 3, 4, 5}
    for seed in range(100):
        cards = engine.roll_pack(pool, DAILY, 1, "rare", rng=random.Random(seed), owned=owned)
        assert cards[0].card_id == 6
    assert engine.roll_pack(pool, DAILY, PACK_SIZE, "rare", rng=random.Random(1), owned=set(range(1, 7)))


@pytest.mark.asyncio
async def test_three_extras_at_100k_then_no_more(cog):
    guild, _a, member, _c = await setup(cog, 501, balance=1_000_000)
    assert (await cog.open_pack(guild, member))["price"] == 30000
    for left in (2, 1, 0):
        assert await cog.pack_offer(guild, member) == 100000
        result = await cog.open_pack(guild, member)
        assert result["extra"] and result["price"] == 100000 and result["extras_left"] == left
    assert await cog.pack_offer(guild, member) is None
    assert "already used" in await cog.open_pack(guild, member)
    assert bank.balances[(guild.id, member.id)] == 670_000
    assert (await cog._member_state(member)).extra_packs_total == 3


@pytest.mark.asyncio
async def test_extras_cannot_be_gifted_and_a_stale_price_is_not_charged(cog):
    guild, admin, member, _c = await setup(cog, 502, balance=1_000_000)
    await cog.open_pack(guild, member)
    assert "gifted" in await cog.gift_pack(guild, member, admin)
    assert "price changed" in await cog.open_pack(guild, member, expected_price=30000)
    assert bank.balances[(guild.id, member.id)] == 970_000


@pytest.mark.asyncio
async def test_the_twentieth_pack_without_a_legendary_has_one(cog):
    guild, _a, member, _c = await setup(cog, 503, balance=1_000_000)
    await cog.config.guild(guild).daily_weights.set({"common": 1, "rare": 1, "epic": 0, "legendary": 0})
    state = await cog._member_state(member)
    state.legendary_pity = LEGENDARY_PITY_AFTER
    await cog._save_member_state(member, state)
    result = await cog.open_pack(guild, member)
    assert result["legendary_pity_used"] and result["entries"][-1][0].rarity == "legendary"
    assert result["legendary_pity"] == 0


@pytest.mark.asyncio
async def test_the_extra_button_has_no_gift_option(cog):
    guild, _a, member, channel = await setup(cog, 504, balance=1_000_000)
    await cog.open_pack(guild, member)
    ctx = FakeCtx(member, guild, channel)
    await cog.card.commands["daily"].callback(cog, ctx)
    view = ctx.sent[-1].view
    assert isinstance(view, views.PackView) and view.button.label == "Open an extra pack · 100,000"
    assert view.gift_button not in view.children
