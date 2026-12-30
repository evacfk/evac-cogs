"""Needs real Red (TESTING.md env C). Discord and the bank are faked."""
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from wonderdecay import constants as C
from wonderdecay import wonderdecay as wd

D = 86_400


class Value:
    def __init__(self, data, key):
        self.data, self.key = data, key

    def __call__(self):
        value = self

        class Ctx:
            def __await__(self):
                async def get():
                    return value.data[value.key]
                return get().__await__()

            async def __aenter__(self):
                return value.data[value.key]

            async def __aexit__(self, *exc):
                return False
        return Ctx()

    async def set(self, new):
        self.data[self.key] = new


class Group:
    def __init__(self, data):
        self.data = data

    def __getattr__(self, key):
        return Value(self.data, key)

    async def all(self):
        return self.data


@pytest.fixture
def setup(monkeypatch):
    now = time.time()
    data = {k: (v.copy() if isinstance(v, (dict, list)) else v) for k, v in C.GUILD_DEFAULTS.items()}
    data["users"] = {str(u): {"seen": now - days * D, "warned": False} for u, days in ((1, 20), (2, 20), (3, 1))}
    data["backfilled"] = True
    balances = {1: 1_000_000, 2: 500_000, 3: 1_000_000}
    member = SimpleNamespace(id=1, bot=False, roles=[], display_name="one")
    guild = SimpleNamespace(id=9, chunked=True, get_channel=lambda c: None,
                            get_member=lambda u: {1: member}.get(u))          # 2 has left

    def from_ids(_, uid):
        async def set_(value):
            balances[uid] = value
        value = AsyncMock(side_effect=lambda: balances[uid])
        value.set = set_
        return SimpleNamespace(balance=value)

    async def set_balance(m, value):
        balances[m.id] = value

    monkeypatch.setattr(wd.bank, "_config", SimpleNamespace(
        all_members=AsyncMock(side_effect=lambda g: {u: {"balance": b} for u, b in balances.items()}),
        member_from_ids=from_ids), raising=False)
    monkeypatch.setattr(wd.bank, "get_balance", AsyncMock(side_effect=lambda m: balances[m.id]))
    monkeypatch.setattr(wd.bank, "set_balance", set_balance)
    cog = wd.WonderDecay.__new__(wd.WonderDecay)
    cog.bot, cog._seen, cog._locks = MagicMock(), {}, {}
    cog.config = SimpleNamespace(guild=lambda g: Group(data), guild_from_id=lambda i: Group(data))
    ctx = SimpleNamespace(guild=guild, send=AsyncMock())
    return cog, ctx, data, balances


async def test_onetime_runs_once_and_covers_departed(setup):
    cog, ctx, data, balances = setup
    await wd.WonderDecay.onetime_confirm.callback(cog, ctx)
    assert balances == {1: 900_000, 2: 450_000, 3: 1_000_000}
    await wd.WonderDecay.onetime_confirm.callback(cog, ctx)
    assert balances[1] == 900_000


async def test_onetime_preview_changes_nothing(setup):
    cog, ctx, data, balances = setup
    await wd.WonderDecay.onetime_group.callback(cog, ctx)
    assert balances[1] == 1_000_000 and data["onetime_done"] is False


async def test_daily_runs_once_a_day_only_when_enabled(setup):
    cog, ctx, data, balances = setup
    await cog._run_day(ctx.guild, "2027-01-01")
    assert balances[1] == 1_000_000
    data.update(enabled=True, notify=False)
    await cog._run_day(ctx.guild, "2027-01-01")
    await cog._run_day(ctx.guild, "2027-01-01")
    assert balances == {1: 969_000, 2: 484_500, 3: 1_000_000}


async def test_activity_resets_before_a_run(setup):
    cog, ctx, data, balances = setup
    cog._mark(ctx.guild, SimpleNamespace(id=1, bot=False))
    await wd.WonderDecay.onetime_confirm.callback(cog, ctx)
    assert balances[1] == 1_000_000


def test_ledger_counts_only_self_started(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE changes (ts REAL, guild_id INT, user_id INT, delta INT, action TEXT)")
    con.executemany("INSERT INTO changes VALUES (?,?,?,?,?)", [
        (10, 9, 1, 2500, ".payday"),
        (11, 9, 2, -100, ".bank transfer"),
        (11, 9, 3, 100, ".bank transfer"),    # received coins
        (12, 9, 4, -100, ".bank set"),        # an admin did it
    ])
    con.commit()
    con.close()
    assert wd.ledger_activity(path, 9, 0) == {1: 10, 2: 11}


async def test_coming_back_keeps_the_warned_flag(setup):
    cog, ctx, data, balances = setup
    data["users"]["1"]["warned"] = True
    cog._mark(ctx.guild, SimpleNamespace(id=1, bot=False))
    await cog._flush()
    assert data["users"]["1"]["warned"] is True


async def test_activity_between_preview_and_debit(setup):
    cog, ctx, data, balances = setup
    rows = await cog._plan(ctx.guild, 7, .031)
    cog._seen = {9: {1: time.time()}}
    await cog._apply(ctx.guild, rows, .031)
    assert balances[1] == 1000000
