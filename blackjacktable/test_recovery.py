"""Exercise the real command, table and bank adapter against isolated balances."""
import asyncio
import copy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from redbot.core.errors import BalanceTooHigh

from . import blackjacktable as mod
from .models import Card, Rank, Suit
from .test_settings import Group


@pytest.fixture
def game(monkeypatch):
    members = {i: NS(id=i, display_name=str(i)) for i in (1, 2, 3)}
    guild = NS(id=8, get_member=members.get)
    bot = NS(guilds=[guild], dispatch=lambda *a: None)
    conf = Group()
    def register(**values):
        if not conf.vals:
            conf.__init__(**copy.deepcopy(values))
    cfg = NS(register_guild=register, guild=lambda g: conf)
    monkeypatch.setattr(mod.Config, "get_conf", lambda *a, **kw: cfg)
    cog = mod.BlackjackTable(bot)
    ctx = NS(guild=guild, author=members[1], channel=NS(id=mod.DEFAULT_CHANNEL_ID),
             bot=bot, send=AsyncMock())
    balances = {1: 1000, 2: 1000, 3: 1000}
    async def debit(member, amount):
        balances[member.id] -= amount
    async def credit(member, amount):
        balances[member.id] += amount
    monkeypatch.setattr(mod.bank, "can_spend", AsyncMock(return_value=True))
    monkeypatch.setattr(mod.bank, "withdraw_credits", debit)
    monkeypatch.setattr(mod.bank, "deposit_credits", credit)

    async def run(session):
        async def play(ctx, message, table, adapter, settings):
            table.add_seat(2, "two")
            table.add_seat(3, "three")
            table.open_betting()
            for uid in members:
                await table.place_bet(uid, 100)
            table._rng.seed(42)
            await session(table)
        cog._run_table_session = play
        await mod.BlackjackTable.wonderjack_table.callback(cog, ctx)
    return NS(**locals())


@pytest.mark.parametrize("stage", ["part_deal", "all_dealt", "double"])
async def test_broken_session_returns_only_withdrawn_stakes(game, stage):
    g = game
    async def stop(table):
        if stage == "part_deal":
            async def fail(member, amount):
                if member.id == 2:
                    raise ValueError("funds changed")
                await g.debit(member, amount)
            g.monkeypatch.setattr(mod.bank, "withdraw_credits", fail)
        await table.deal()
        if stage == "double":
            await table.double(1)
            assert g.balances[1] == 800
        raise asyncio.CancelledError
    with pytest.raises((ValueError, asyncio.CancelledError)):
        await g.run(stop)
    assert g.balances == {1: 1000, 2: 1000, 3: 1000}
    assert not g.cog.active_tables


async def test_restart_restores_stakes_without_touching_live_table(game):
    g = game
    async def stop(table):
        await table.deal()
        await table.double(1)
        assert (await g.conf.all()).get("escrow")
        await g.cog._wagers.recover(g.guild)
        assert g.balances == {1: 800, 2: 900, 3: 900}
        # Fresh cog, same persisted state. No old session finally block has run.
        fresh = mod.BlackjackTable(g.bot)
        await asyncio.gather(fresh._wagers.recover(g.guild), fresh._wagers.recover(g.guild))
        assert g.balances == {1: 1000, 2: 1000, 3: 1000}
    await g.run(stop)
    assert not await g.conf.escrow()


async def test_missing_member_and_full_balance_retried_once(game):
    g = game
    async def interrupted(table):
        await table.deal()
        g.members.pop(2)
        async def capped(member, amount):
            if member.id == 3:
                raise BalanceTooHigh(member, 1000, "wc")
            await g.credit(member, amount)
        g.monkeypatch.setattr(mod.bank, "deposit_credits", capped)
        raise RuntimeError("session lost")
    with pytest.raises(RuntimeError, match="session lost"):
        await g.run(interrupted)
    assert g.balances == {1: 1000, 2: 900, 3: 900}
    g.members[2] = NS(id=2)
    g.monkeypatch.setattr(mod.bank, "deposit_credits", g.credit)
    for _ in range(2):
        await g.cog._wagers.recover(g.guild)
    assert set(g.balances.values()) == {1000}


async def test_interrupted_settlement_keeps_payouts_and_losses(game):
    g = game
    async def interrupted(table):
        await table.deal()
        def cards(rank):
            return [Card(Rank.TEN, Suit.CLUBS), Card(rank, Suit.HEARTS)]
        table.dealer_hand.cards = cards(Rank.EIGHT)
        for seat, rank in zip(table.seats, (Rank.NINE, Rank.SEVEN, Rank.EIGHT)):
            seat.hand.cards, seat.hand.status = cards(rank), "stood"
        async def crash(member, amount):
            await g.credit(member, amount)
            if member.id == 1:
                raise asyncio.CancelledError
        g.monkeypatch.setattr(mod.bank, "deposit_credits", crash)
        await table.settle()
    with pytest.raises(asyncio.CancelledError):
        await g.run(interrupted)
    assert g.balances == {1: 1100, 2: 900, 3: 1000}
    await g.cog._wagers.recover(g.guild)
    assert g.balances == {1: 1100, 2: 900, 3: 1000}
    assert len(await g.conf.bank_reviews()) == 1


async def test_ambiguous_withdrawal_is_never_guessed(game):
    g = game
    async def crash(member, amount):
        await g.debit(member, amount)
        if member.id == 2:
            raise asyncio.CancelledError
    g.monkeypatch.setattr(mod.bank, "withdraw_credits", crash)
    with pytest.raises(asyncio.CancelledError):
        await g.run(lambda table: table.deal())
    assert g.balances == {1: 1000, 2: 900, 3: 1000}
    assert len(await g.conf.bank_reviews()) == 1


async def test_lobby_send_failure_releases_channel(game):
    game.ctx.send.side_effect = RuntimeError("no permission")
    with pytest.raises(RuntimeError):
        await game.run(None)
    assert not game.cog.active_tables


async def test_bet_cannot_change_during_deal(game):
    from .table import TableError
    g = game
    async def play(table):
        async def late_bet(member, amount):
            if member.id == 1:
                with pytest.raises(TableError):
                    await table.place_bet(1, 500)
            await g.debit(member, amount)
        g.monkeypatch.setattr(mod.bank, "withdraw_credits", late_bet)
        await table.deal()
        assert table.seats[0].hand.bet == 100
    await g.run(play)


async def test_double_click_while_withdrawal_pending_cannot_charge_twice(game):
    from .table import TableError
    g = game
    async def play(table):
        await table.deal()
        pending, release = asyncio.Event(), asyncio.Event()
        async def slow(member, amount):
            pending.set()
            await release.wait()
            await g.debit(member, amount)
        g.monkeypatch.setattr(mod.bank, "withdraw_credits", slow)
        first = asyncio.create_task(table.double(1))
        await pending.wait()
        second = asyncio.create_task(table.double(1))
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
        assert results[0] is None and isinstance(results[1], TableError)
        assert g.balances[1] == 800
    await g.run(play)


async def test_unload_returns_live_stakes_and_blocks_late_double(game):
    g = game
    async def play(table):
        await table.deal()
        await g.cog.cog_unload()
        assert set(g.balances.values()) == {1000}
        with pytest.raises((ValueError, RuntimeError)):
            await table.double(1)
    await g.run(play)
    assert not await g.conf.escrow()


async def test_recovery_bank_error_after_credit_is_flagged_not_replayed(game):
    g = game
    async def late_error(member, amount):
        await g.credit(member, amount)
        if member.id == 1:
            raise ValueError("metadata write after balance update")
    g.monkeypatch.setattr(mod.bank, "deposit_credits", late_error)
    async def abort(table):
        await table.deal()
        raise asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await g.run(abort)
    assert set(g.balances.values()) == {1000}
    await g.cog._wagers.recover(g.guild)
    assert set(g.balances.values()) == {1000}
    assert len(await g.conf.bank_reviews()) == 1


async def test_debit_error_after_balance_write_needs_review(game):
    g = game
    async def late_error(member, amount):
        await g.debit(member, amount)
        raise ValueError("metadata write after balance update")
    g.monkeypatch.setattr(mod.bank, "withdraw_credits", late_error)
    with pytest.raises(ValueError):
        await g.run(lambda table: table.deal())
    assert g.balances[1] == 900 and (await g.conf.all()).get("bank_reviews")
