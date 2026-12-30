"""Private, one-card-away assistance, with the normal two-party offer as the only transfer path."""
import asyncio

import discord
import pytest

from cardcollect import views
from cardcollect.models import Card, MemberState
from test_cardcollect_smoke import cog  # noqa: F401
from test_trade import TradeInter, setup, set_state


class Click(TradeInter):
    def __init__(self, user, channel):
        super().__init__(user, channel)
        self.private = False

        async def defer(ephemeral=False, **kwargs):
            self.private = ephemeral
            self.done = True

        self.response.defer = defer


async def world(cog):
    guild, a, b, channel, ids = await setup(cog, 830)
    give, get, keep = ids["Rem"], ids["Ram"], ids["Emilia"]
    await set_state(cog, a, collection=[give, give, keep], finishes={give: 2})
    await set_state(cog, b, collection=[get, get], wishlist=[give], finishes={get: 1})
    view = views.CollectionView(cog, a.id, a, own=True)
    await view.render("sets")
    return guild, a, b, channel, give, get, keep, view


async def open_gap(view, a, channel, get):
    select = next(c for c in view.children if isinstance(c, discord.ui.Select))
    assert select.placeholder == "Finish this set…"
    assert [o.value for o in select.options] == [str(get)]
    select._values = [str(get)]
    click = Click(a, channel)
    await select.callback(click)
    assert click.private
    return click.original_edit


async def test_private_preview_before_public_offer_and_both_accepts(cog):
    guild, a, b, channel, give, get, keep, view = await world(cog)
    before = len(channel.sent)
    result = await open_gap(view, a, channel, get)
    assert "Ram" in str(result["embed"].to_dict())
    assert "2/3" in str(result["embed"].to_dict())
    picker = result["view"]
    assert not await picker.interaction_check(Click(b, channel))
    assert not (await cog._member_state(a)).wishlist
    picker.matches._values = [str(b.id)]
    review = Click(a, channel)
    await picker.matches.callback(review)
    assert len(channel.sent) == before and not a.dms and not b.dms
    text = str(review.original_edit["embed"].to_dict())
    assert "Prismatic" in text and "Holo" in text and "plain" in text
    post = next(c for c in review.original_edit["view"].children if c.label == "Post trade")
    await asyncio.gather(*(post.callback(Click(a, channel)) for _ in range(2)))
    assert len(channel.sent) == before + 1
    trade = channel.sent[-1].view
    assert all(o["spare_only"] and not o["coins"] for o in trade.offers.values())
    await trade.accept.callback(Click(a, channel))
    assert not (await cog._member_state(a)).owns(get)
    await trade.accept.callback(Click(b, channel))
    state = await cog._member_state(a)
    assert state.owns(get) and state.finish_of(give) == 2 and state.finish_of(get) == 0
    assert (await cog._member_state(b)).finish_of(get) == 1
    assert len(state.sets_claimed) == 1
    assert (await cog.config.guild(guild).stats())["finish_completed"] == 1


async def test_no_match_add_is_idempotent_even_if_ping_preference_is_off(cog):
    guild, a, b, channel, give, get, keep, view = await world(cog)
    await set_state(cog, b, wishlist=[])
    await set_state(cog, a, wish_pings_off=True)
    first = await open_gap(view, a, channel, get)
    second = await open_gap(view, a, channel, get)
    assert first["view"].matches is None
    for item in (first, second):
        await item["view"].wish.callback(Click(a, channel))
    state = await cog._member_state(a)
    assert state.wishlist == [get] and state.wish_pings_off
    assert (await cog.config.guild(guild).stats())["finish_no_match"] == 2


async def test_stale_offer_cannot_ping_or_transfer(cog):
    guild, a, b, channel, give, get, keep, view = await world(cog)
    picker = (await open_gap(view, a, channel, get))["view"]
    picker.matches._values = [str(b.id)]
    click = Click(a, channel)
    await picker.matches.callback(click)
    post = next(c for c in click.original_edit["view"].children if c.label == "Post trade")
    await set_state(cog, b, collection=[get])
    before = len(channel.sent)
    await post.callback(Click(a, channel))
    assert len(channel.sent) == before and not (await cog._member_state(a)).owns(get)


async def test_other_profiles_and_completed_sets_do_not_offer_actions(cog):
    guild, a, b, channel, give, get, keep, view = await world(cog)
    assert any(isinstance(c, discord.ui.Select) for c in view.children)
    other = views.CollectionView(cog, b.id, a, own=False)
    await other.render("sets")
    assert not any(isinstance(c, discord.ui.Select) for c in other.children)
    await set_state(cog, a, collection=[give, get, keep])
    click = await open_gap(view, a, channel, get)
    assert click["view"] is None
    await view.render("sets")
    assert not any(isinstance(c, discord.ui.Select) for c in view.children)


def test_page_boundaries_and_retired_season():
    from cardcollect.finish_set import page_gaps, availability
    sets = {str(i): [Card(3*i+j, "A", str(i), "common", "") for j in range(3)] for i in range(17)}
    last = sets["16"][-1]
    last.retired, last.limited_until = True, "2025-01-15"
    rows = [(str(i), 3 if i == 0 else 2, 3) for i in range(17)]
    state = MemberState(collection=[i for i in range(51) if i % 3 != 2] + [2])
    assert len(page_gaps(sets, rows, state, 0)) == 14
    assert [c.card_id for c in page_gaps(sets, rows, state, 1)] == [47, 50]
    assert "Trade only" in availability(last)


async def test_lost_set_progress_between_accepts_cancels_swap(cog):
    guild, a, b, channel, give, get, keep, view = await world(cog)
    await cog.send_trade(channel.send, a, b, suggested=(give, get), finish_target=get)
    trade = channel.sent[-1].view
    await trade.accept.callback(Click(a, channel))
    await set_state(cog, a, collection=[give, give])
    await trade.accept.callback(Click(b, channel))
    assert not trade.accepted and not trade.done
    assert (await cog._member_state(a)).collection == [give, give]
    assert (await cog._member_state(b)).collection == [get, get]
    assert not (await cog.config.guild(guild).stats()).get("finish_completed")


async def test_full_wishlist_keeps_every_existing_choice(cog):
    from cardcollect.constants import WISHLIST_MAX
    guild, a, b, channel, give, get, keep, view = await world(cog)
    existing = list(range(100, 100 + WISHLIST_MAX))
    await set_state(cog, a, wishlist=existing)
    note, added = await cog.wish_for_gap(a, get)
    assert not added and "full" in note
    assert (await cog._member_state(a)).wishlist == existing
