import pytest

from hungergames import prediction_pool as pool


def test_payout_splits_the_net_pool_by_winning_stake():
    bets = {
        "1": {"tribute": "a", "amount": 100_000},
        "2": {"tribute": "a", "amount": 300_000},
        "3": {"tribute": "b", "amount": 600_000},
    }
    result, amounts = pool.settle(bets, "a")
    assert result == {"gross": 1_000_000, "burn": 100_000, "distributed": 900_000, "reason": None}
    assert amounts == {"1": 225_000, "2": 675_000}


@pytest.mark.parametrize(("targets", "victor", "uncertain", "reason"), [
    ("aa", "a", False, "one-sided"),
    ("ab", "c", False, "no winning wagers"),
    ("ab", None, False, "cancelled"),
    ("ab", "a", True, "wager under bank review"),
])
def test_void_pool_refunds_full_stakes_without_burn(targets, victor, uncertain, reason):
    bets = {str(i): {"tribute": target, "amount": 10_001 + i} for i, target in enumerate(targets)}
    result, amounts = pool.settle(bets, victor, uncertain=uncertain)
    assert result == {"gross": 20_003, "burn": 0, "distributed": 20_003, "reason": reason}
    assert amounts == {"0": 10_001, "1": 10_002}


def test_whole_coin_remainder_has_stable_tiebreak():
    bets = {
        "20": {"tribute": "a", "amount": 10_000},
        "2": {"tribute": "a", "amount": 10_000},
        "30": {"tribute": "b", "amount": 10_001},
    }
    result, amounts = pool.settle(bets, "a")
    assert result["burn"] == 3_000
    assert amounts == {"2": 13_501, "20": 13_500}
