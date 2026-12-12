"""`.card grant @member 1,2`: an admin hands out any pool card, without owning it."""

import pytest
from redbot.core import bank

from test_cardcollect_smoke import FakeCtx, cog  # noqa: F401  (fixture)
from test_trade import set_state, setup


async def grant(cog, guild, admin, member, channel, arg):
    ctx = FakeCtx(admin, guild, channel)
    await cog.card.commands["grant"].callback(cog, ctx, member, card_arg=arg)
    return ctx


@pytest.mark.asyncio
async def test_grant_needs_no_ownership(cog):
    guild, a, b, channel, ids = await setup(cog, 801)
    await grant(cog, guild, a, b, channel, "Rem")
    assert (await cog._member_state(b)).collection == [ids["Rem"]]
    assert (await cog._member_state(a)).collection == []


@pytest.mark.asyncio
async def test_grant_stops_at_two_copies_and_never_makes_a_token(cog):
    guild, a, b, channel, ids = await setup(cog, 802)
    rem = ids["Rem"]
    ctx = await grant(cog, guild, a, b, channel, f"{rem},{rem},{rem}")
    state = await cog._member_state(b)
    assert state.collection == [rem, rem] and state.sell_tokens == []
    assert any("Skipped" in (m.content or "") for m in ctx.sent)


@pytest.mark.asyncio
async def test_one_unknown_card_grants_nothing(cog):
    guild, a, b, channel, ids = await setup(cog, 803)
    ctx = await grant(cog, guild, a, b, channel, f"{ids['Rem']},9999")
    assert (await cog._member_state(b)).collection == []
    assert "9999" in ctx.sent[-1].content


@pytest.mark.asyncio
async def test_granting_a_full_set_pays_its_bonus_once(cog):
    guild, a, b, channel, ids = await setup(cog, 804)
    before = bank.balances.get((guild.id, b.id), 0)
    everything = ",".join(str(i) for i in ids.values())
    await grant(cog, guild, a, b, channel, everything)
    paid = bank.balances[(guild.id, b.id)]
    assert paid > before
    await grant(cog, guild, a, b, channel, everything)
    assert bank.balances[(guild.id, b.id)] == paid
