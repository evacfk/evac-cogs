

def test_stable_case_ids_and_paging():
    from blackjacktable.payment_review import page, case_id
    rows = {str(i): dict(uid=1, amount=200, kind="refund") for i in range(8)}
    code = case_id("7", rows["7"])
    assert code in page(rows, 2, {})
    assert code not in page(rows, 1, {})
    assert code not in page(rows, 2, {code: 123})
    assert code in page(rows, 1, {code: 123}, closed=True)


async def test_real_config_review_acknowledges_without_erasing(config_fr):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from blackjacktable.payment_review import review_spec, case_id
    config_fr.register_guild(payment_done={}, bank_reviews={})
    guild = SimpleNamespace(id=22, name="Review test")
    cog = SimpleNamespace(config=config_fr)
    member = SimpleNamespace(send=AsyncMock())
    row = dict(kind="credit", uid=10, amount=200)
    await config_fr.guild(guild).bank_reviews.set({"round": row})
    spec = review_spec("Table", "bank_reviews")
    code = case_id("round", row)
    await spec.apply(cog, guild, member, {"request": "1"})
    assert code in member.send.await_args.args[0]
    await spec.apply(cog, guild, member, {"request": "ack", "code": code})
    await spec.apply(cog, guild, member, {"request": "1"})
    assert "0 records" in member.send.await_args.args[0]
    assert (await config_fr.guild(guild).bank_reviews())["round"] == row
