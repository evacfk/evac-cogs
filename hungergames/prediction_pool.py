"""Pure rules for the Hunger Games prediction pool."""
from .engine import payers
from .constants import PREDICTION_MINIMUM, PREDICTION_TAX


def lock_time(edition):
    return next(timestamp for step, timestamp in edition["schedule"] if step == "broadcast")


def is_open(edition, now):
    if not edition or "predictions" not in edition or edition.get("victor") or edition.get("prediction_cancel_requested"):
        return False
    steps = [step for step, _ in edition["schedule"][:edition["step"]]]
    return "scores" in steps and "broadcast" not in steps and now < lock_time(edition)


def wager_error(edition, member, tribute, amount):
    predictions = edition["predictions"]
    if member in edition["roster"]:
        return "Only spectators can wager."
    if member in predictions["bets"]:
        return "You already have a wager in this edition."
    if member in predictions["debits_under_review"]:
        return "Your first wager needs a bank review."
    if type(amount) is not int or amount < PREDICTION_MINIMUM:
        return f"The minimum is {PREDICTION_MINIMUM:,} Wondercoins."
    if (member in edition.get("pools", {}).get(tribute, {}).get("chips", {}) or
            any(member in payers(row) and row["tribute"] == tribute for row in edition["ledger"])):
        return "You already sponsored that tribute."
    if [member, tribute] in edition.get("held_pairs", []):
        return "Your sponsorship of that tribute needs a bank review."
    return None


def settle(bets, victor, *, uncertain=False):
    gross = sum(row["amount"] for row in bets.values())
    winning = {uid: row["amount"] for uid, row in bets.items() if row["tribute"] == victor}
    reason = None
    if victor is None:
        reason = "cancelled"
    elif uncertain:
        reason = "wager under bank review"
    elif len({row["tribute"] for row in bets.values()}) < 2:
        reason = "one-sided"
    elif not winning:
        reason = "no winning wagers"
    burn = 0
    if reason:
        amounts = {uid: row["amount"] for uid, row in bets.items()}
    else:
        burn = gross * PREDICTION_TAX // 100
        net, winning_stake = gross - burn, sum(winning.values())
        shares = {uid: divmod(net * stake, winning_stake) for uid, stake in winning.items()}
        amounts = {uid: whole for uid, (whole, _) in shares.items()}
        order = sorted(shares, key=lambda uid: (-shares[uid][1], int(uid)))
        for uid in order[:net - sum(amounts.values())]:
            amounts[uid] += 1
    return dict(gross=gross, burn=burn, distributed=gross - burn, reason=reason), amounts


def pot_total(edition):
    return sum(row["amount"] for row in edition.get("predictions", {}).get("bets", {}).values())


def participation(edition):
    predictions = edition.get("predictions")
    if not predictions:
        return None
    bets = predictions["bets"]
    sponsors = {uid for row in edition["ledger"] for uid in payers(row)}
    return dict(free=len(predictions["free"]), bettors=len(bets),
                both=len(bets.keys() & sponsors), largest=max((row["amount"] for row in bets.values()), default=0),
                gross=pot_total(edition),
                result=edition.get("prediction_result"))
