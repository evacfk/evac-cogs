from wonderdecay import engine

NOW = 1_000_000_000.0
D = engine.DAY


def rec(days, warned=False):
    return {"seen": NOW - days * D, "warned": warned}


def test_floor():
    assert engine.decay_amount(20_000, 0.1, 20_000) == 0
    assert engine.decay_amount(5_000, 0.1, 20_000) == 0      # never raised to the floor either
    assert engine.decay_amount(20_500, 0.1, 20_000) == 500   # stops at the floor
    assert engine.decay_amount(1_000_000, 0.1, 20_000) == 100_000


def test_plan_skips_active_and_unknown():
    balances = {1: 100_000, 2: 100_000, 3: 100_000}
    users = {"1": rec(14), "2": rec(6)}
    assert engine.plan(balances, users, NOW, 7, 0.1, 20_000) == [(1, 100_000, 10_000, 14)]


def test_warning():
    assert engine.needs_warning(rec(5), 50_000, NOW, 7, 2, 20_000)
    assert not engine.needs_warning(rec(4), 50_000, NOW, 7, 2, 20_000)
    assert not engine.needs_warning(rec(9, warned=True), 50_000, NOW, 7, 2, 20_000)
    assert not engine.needs_warning(rec(9), 20_000, NOW, 7, 2, 20_000)


def test_backfill():
    users = {"1": rec(2), "4": rec(1)}
    out = engine.backfill([1, 2, 3], users, {1: NOW - 9 * D, 2: NOW - 3 * D}, NOW, 30)
    assert out["1"]["seen"] == NOW - 2 * D     # newer tracked activity wins
    assert out["2"]["seen"] == NOW - 3 * D     # from history
    assert out["3"]["seen"] == NOW - 30 * D    # nothing found
    assert out["4"]["seen"] == NOW - D         # tracked without an account is kept


def test_one_warning_ever():
    users = {"1": rec(20, warned=True)}
    out = engine.backfill([1], users, {1: NOW - D}, NOW, 30)    # came back since the warning
    assert out["1"]["warned"] is True


def test_missing_coverage_protects_unknown_balances():
    from . import engine
    users = engine.backfill([1], {}, {}, 5000000, 30, incomplete=True)
    assert not engine.plan({1: 100000}, users, 5000000, 7, .031, 20000)
