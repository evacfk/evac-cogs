

def test_stable_case_ids_and_paging():
    from hungergames.payment_review import page, case_id
    rows = {str(i): dict(uid=1, amount=200, kind="refund") for i in range(8)}
    code = case_id("7", rows["7"])
    assert code in page(rows, 2, {})
    assert code not in page(rows, 1, {})
    assert code not in page(rows, 2, {code: 123})
    assert code in page(rows, 1, {code: 123}, closed=True)
