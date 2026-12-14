"""2.23.0: the trade-up contract (tokens, spares and last copies), its limits,
fees, series odds, Holo luck and screen."""

import random

import pytest

from cardcollect import tradeup, tradeup_art, tradeup_ui, views
from cardcollect.models import Card, SellToken
from test_cardcollect_smoke import FakeCtx, cog  # noqa: F401  (fixture)
from test_score_tradeup_hype import set_state, setup
from test_trade import TradeInter

RARITY = {1: "common", 2: "common", 3: "common"}


def tokens(cid, n, rarity="common", prefix="t"):
    return [SellToken(f"{prefix}{i}", cid, rarity, 0.0) for i in range(n)]


def keys(n, prefix="t"):
    return [f"t:{prefix}{i}" for i in range(n)]


@pytest.fixture
def bank(monkeypatch):
    """Records withdrawals and deposits; `broke` makes withdrawing fail."""
    log = {"out": [], "in": [], "broke": False}

    async def withdraw(member, amount):
        if log["broke"]:
            raise ValueError("not enough")
        log["out"].append(amount)

    async def deposit(member, amount):
        log["in"].append(amount)

    monkeypatch.setattr(tradeup_ui.bank, "withdraw_credits", withdraw, raising=False)
    monkeypatch.setattr(tradeup_ui.bank, "deposit_credits", deposit, raising=False)
    monkeypatch.setattr(tradeup_ui, "TRADE_UP_REVEAL_SECONDS", 0)
    monkeypatch.setattr(tradeup_ui, "TRADE_UP_HOLO_CHANCE", 0.0)
    return log


def test_finished_and_showcased_cards_keep_their_last_copy():
    units = tradeup.build_units([1, 1, 2, 3], [], {1: 1}, [2], set(), RARITY)
    assert [u.key for u in units] == ["s:1:0", "l:3"]
    assert units[0].kept  # the spare of a Holo is what Prismatic costs


def test_auto_fill_takes_tokens_then_spares_and_never_a_last_copy():
    units = tradeup.build_units([1, 1, 2], tokens(3, 2), {}, [], set(), RARITY)
    assert tradeup.auto_fill(units, [], "common", 5) == ["t:t0", "t:t1", "s:1:0"]
    assert tradeup.auto_fill(units, ["l:2"], "common", 3)[0] == "l:2"  # your own picks stay


def test_series_odds_and_results_follow_the_inputs():
    targets = [Card(10, "a", "Frieren", "rare", ""), Card(11, "b", "Other", "rare", "")]
    shares, rest = tradeup.series_odds(["Frieren"] * 3 + ["None Here"] * 2, targets)
    assert shares == [("Frieren", 0.6)] and rest == pytest.approx(0.4)
    for seed in range(20):
        assert tradeup.pick_result(targets, ["Frieren"] * 5, [], random.Random(seed)).card_id == 10
    assert tradeup.pick_result([], ["Frieren"], [], random.Random(0)) is None


def test_score_change_counts_what_is_lost_for_good():
    targets = [Card(10, "a", "S", "legendary", "")]
    collection = list(range(1, 9))  # eight epics, one copy each
    rarity = {i: "epic" for i in collection}
    copies = {i: 1 for i in collection}
    assert tradeup.score_change(collection, copies, rarity, targets, ["S"] * 8, "legendary") == (-44, -44)


@pytest.mark.asyncio
async def test_five_commons_become_a_rare_and_the_fee_is_taken(cog, bank):
    guild, _ad, a, _b, _c, ids = await setup(cog, 901)
    await set_state(cog, a, sell_tokens=tokens(ids["C1"], 6))
    result = await cog.trade_up(guild, a, "common", keys(5))
    assert result["card"].rarity == "rare" and result["outcome"] == "new"
    state = await cog._member_state(a)
    assert [t.token_id for t in state.sell_tokens] == ["t5"]
    assert bank["out"] == [5000] and state.tradeup_counts == {"rare": 1}
    stats = await cog.config.guild(guild).stats()
    assert stats["trade_ups"] == 1 and stats["coin_trade_fees"] == 5000


@pytest.mark.asyncio
async def test_last_copies_can_be_burned_and_a_holo_one_cannot(cog, bank):
    guild, _ad, a, _b, _c, ids = await setup(cog, 902)
    await set_state(cog, a, collection=[ids["C1"], ids["C2"]], sell_tokens=tokens(ids["C1"], 3),
                    finishes={ids["C2"]: 1})
    refused = await cog.trade_up(guild, a, "common", keys(3) + [f"l:{ids['C1']}", f"l:{ids['C2']}"])
    assert "changed" in refused and bank["out"] == []
    await set_state(cog, a, finishes={})
    result = await cog.trade_up(guild, a, "common", keys(3) + [f"l:{ids['C1']}", f"l:{ids['C2']}"])
    assert result["lost"] == 2
    assert (await cog._member_state(a)).collection == [result["card"].card_id]


@pytest.mark.asyncio
async def test_epic_results_stop_at_three_a_day_and_reset_the_next(cog, bank):
    guild, _ad, a, _b, _c, ids = await setup(cog, 903)
    ctx_card = Card(900, "E1", "Show", "epic", "")
    async with cog.config.guild(guild).pool() as pool:
        pool["900"] = {**pool[str(ids["R1"])], "name": "E1", "rarity": ctx_card.rarity}
    await set_state(cog, a, sell_tokens=tokens(ids["R1"], 20, "rare"))
    for i in range(3):
        used = [f"t:t{j}" for j in range(i * 5, i * 5 + 5)]
        assert not isinstance(await cog.trade_up(guild, a, "rare", used), str)
    last = [f"t:t{j}" for j in range(15, 20)]
    assert "midnight" in await cog.trade_up(guild, a, "rare", last)
    await set_state(cog, a, tradeup_date="2000-01-01")
    assert not isinstance(await cog.trade_up(guild, a, "rare", last), str)


@pytest.mark.asyncio
async def test_nothing_is_spent_without_the_fee_or_when_it_changed(cog, bank):
    guild, _ad, a, _b, _c, ids = await setup(cog, 904)
    await set_state(cog, a, sell_tokens=tokens(ids["C1"], 5))
    assert "changed" in await cog.trade_up(guild, a, "common", keys(5), expected_fee=1)
    bank["broke"] = True
    assert "enough" in await cog.trade_up(guild, a, "common", keys(5))
    assert len((await cog._member_state(a)).sell_tokens) == 5


@pytest.mark.asyncio
async def test_a_failed_save_refunds_the_fee(cog, bank, monkeypatch):
    guild, _ad, a, _b, _c, ids = await setup(cog, 905)
    await set_state(cog, a, sell_tokens=tokens(ids["C1"], 5))

    async def boom(*args, **kwargs):
        raise RuntimeError("disk")

    monkeypatch.setattr(cog, "_save_member_state", boom)
    assert "Nothing was spent" in await cog.trade_up(guild, a, "common", keys(5))
    assert bank["out"] == [5000] and bank["in"] == [5000]


@pytest.mark.asyncio
async def test_holo_luck_marks_the_new_card(cog, bank, monkeypatch):
    guild, _ad, a, _b, _c, ids = await setup(cog, 906)
    monkeypatch.setattr(tradeup_ui, "TRADE_UP_HOLO_CHANCE", 1.0)
    await set_state(cog, a, sell_tokens=tokens(ids["C1"], 5))
    result = await cog.trade_up(guild, a, "common", keys(5))
    assert result["holo"] and (await cog._member_state(a)).finish_of(result["card"].card_id) == 1


@pytest.mark.asyncio
async def test_the_screen_goes_from_sell_to_confirm_to_a_revealed_card(cog, bank):
    guild, _ad, a, _b, channel, ids = await setup(cog, 907)
    await set_state(cog, a, collection=[ids["C2"]], sell_tokens=tokens(ids["C1"], 4))
    sell = views.SellView(cog, a)
    await sell.start(FakeCtx(a, guild, channel))
    press = TradeInter(a, channel)
    await sell.trade_up_button.callback(press)
    view = press.original_edit["view"]
    assert isinstance(view, tradeup_ui.TradeUpView)

    def button(label):
        return next(c for c in view.children if getattr(c, "label", "") == label)

    await button("Auto-fill").callback(TradeInter(a, channel))
    assert len(view.picks) == 4 and button("Trade up").disabled  # the fifth is a last copy
    view.fodder._values = view.picks + [f"l:{ids['C2']}"]
    await view.fodder.callback(TradeInter(a, channel))
    press = TradeInter(a, channel)
    await button("Trade up").callback(press)
    assert "LAST COPY" not in press.original_edit["embed"].description
    assert "last copy" in press.original_edit["embed"].description
    await button("Confirm trade-up").callback(TradeInter(a, channel))
    assert "traded up 5 cards" in channel.sent[-1].content
    assert (await cog._member_state(a)).sell_tokens == []


def test_the_pictures_render():
    from test_cardcollect_smoke import fake_art_bytes

    card = Card(1, "Rem", "Re:Zero", "common", "")
    art = fake_art_bytes()
    assert tradeup_art.render_board([(card, art, True)], 8, "legendary").getvalue()[:4] == b"\x89PNG"
    assert tradeup_art.render_reel([(card, art)] * 25).getvalue()[:3] == b"GIF"


@pytest.mark.asyncio
async def test_the_settings_panel_saves_fees_and_limits(cog):
    guild, admin, *_ = await setup(cog, 908)
    await cog._apply_trade_up(guild, admin, {"fee_rare": "1", "fee_epic": "2", "fee_legendary": "3",
                                             "cap_epic": "4", "cap_legendary": "0"})
    assert await cog.config.guild(guild).tradeup_fees() == {"rare": 1, "epic": 2, "legendary": 3}
    assert await cog.config.guild(guild).tradeup_caps() == {"epic": 4, "legendary": 0}


@pytest.mark.asyncio
async def test_confirm_works_with_the_live_bots_empty_rng(cog, bank):
    # live bug: the cog's _rng is None outside tests, so Confirm crashed
    guild, _ad, a, _b, channel, ids = await setup(cog, 909)
    cog._rng = None
    await set_state(cog, a, sell_tokens=tokens(ids["C1"], 5))
    result = await cog.trade_up(guild, a, "common", keys(5))
    assert result["card"].rarity == "rare"
    assert await cog._trade_up_reel(guild, result["card"]) is not None
