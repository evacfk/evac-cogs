"""Card deletion through the staff search page and recovery after a failed write."""

from unittest.mock import AsyncMock

import pytest

from cardcollect import storage
from cardcollect.models import MemberState, SellToken
from test_cardcollect_draw import add_cards, request_setup, state_of
from test_cardcollect_smoke import AdminInteraction, FakeCtx, cog  # noqa: F401


async def setup_card(cog, gid):
    guild, admin, member, _, channel = await request_setup(cog, gid)
    cid, other = await add_cards(cog, guild, admin, channel, ["Delete Me", "Keep Me"])
    return guild, admin, member, channel, cid, other


async def open_cleanup(cog, guild, staff, channel):
    ctx = FakeCtx(staff, guild, channel)
    await cog.card.commands["find"].callback(cog, ctx, query="")
    return ctx.sent[-1]


async def preview(cog, guild, staff, channel, *ids):
    message = await open_cleanup(cog, guild, staff, channel)
    view = message.view
    select = view.select
    select._values = list(map(str, ids))
    await select.callback(AdminInteraction(staff, guild, message))
    inter = AdminInteraction(staff, guild, message)
    await view.review.callback(inter)
    content, payload = inter.followups[-1]
    assert payload["ephemeral"]
    return content, payload["view"]


@pytest.mark.asyncio
async def test_staff_preview_cancel_and_delete(cog):
    guild, admin, member, channel, cid, other = await setup_card(cog, 810)
    token = SellToken("token", cid, "common", 0)
    original = MemberState(
        collection=[cid, cid, other], showcase_card_ids=[cid, other], wishlist=[cid, other],
        finishes={cid: 1, other: 2}, sell_tokens=[token], sets_claimed=["Anime"], daily_streak=8,
    )
    await cog._save_member_state(member, original)
    departed = cog.config.member_from_ids(guild.id, 123)
    await departed.all.set({"collection": [cid], "wishlist": [cid], "favorite_card_id": cid})
    storage.write_render_cache(cog.data_path, guild.id, cid, "art", "variant", b"old render")

    content, prompt = await preview(cog, guild, admin, channel, cid)
    assert prompt.preview.cards[0].card_id == cid
    assert "3 copies" in content and "2 members" in content
    assert await state_of(cog, guild, member) == original
    await prompt.cancel.callback(AdminInteraction(admin, guild))
    assert await cog._card_by_id(guild, cid) is not None

    _, prompt = await preview(cog, guild, admin, channel, cid)
    inter = AdminInteraction(admin, guild)
    await prompt.confirm.callback(inter)
    assert "Deleted" in inter.original_edits[-1]["content"]
    assert await cog._card_by_id(guild, cid) is None
    assert not storage.card_image_exists(cog.data_path, guild.id, cid)
    assert storage.read_render_cache(cog.data_path, guild.id, cid, "art", "variant") is None
    assert await state_of(cog, guild, member) == MemberState(
        collection=[other], showcase_card_ids=[other], wishlist=[other],
        finishes={other: 2}, sell_tokens=[token], sets_claimed=["Anime"], daily_streak=8,
    )
    departed_data = await departed.all()
    assert departed_data["collection"] == departed_data["wishlist"] == []
    assert "favorite_card_id" not in departed_data
    assert await cog._card_by_id(guild, other) is not None


@pytest.mark.asyncio
async def test_delete_role_is_rechecked_and_bystanders_are_blocked(cog):
    guild, admin, member, channel, cid, _ = await setup_card(cog, 811)
    regular = await open_cleanup(cog, guild, member, channel)
    assert regular.view is None
    cog.bot.is_mod = AsyncMock(return_value=True)
    await cog.set_card_retired(guild, cid, True)
    _, prompt = await preview(cog, guild, member, channel, cid)
    assert not await prompt.interaction_check(AdminInteraction(admin, guild))
    cog.bot.is_mod.return_value = False
    inter = AdminInteraction(member, guild)
    await prompt.confirm.callback(inter)
    assert "permission" in inter.original_edits[-1]["content"]
    assert await cog._card_by_id(guild, cid) is not None


@pytest.mark.asyncio
async def test_delete_requires_a_new_confirmation_when_ownership_changes(cog):
    guild, admin, member, channel, cid, _ = await setup_card(cog, 812)
    _, prompt = await preview(cog, guild, admin, channel, cid)
    await cog._save_member_state(member, MemberState(collection=[cid]))
    inter = AdminInteraction(admin, guild)
    await prompt.confirm.callback(inter)
    assert "changed" in inter.original_edits[-1]["content"]
    assert (await state_of(cog, guild, member)).collection == [cid]
    assert await cog._card_by_id(guild, cid) is not None


@pytest.mark.asyncio
async def test_delete_recovers_after_a_cleanup_failure(cog, monkeypatch):
    from cardcollect import deletion

    guild, admin, member, channel, cid, _ = await setup_card(cog, 813)
    await cog._save_member_state(member, MemberState(collection=[cid]))
    _, prompt = await preview(cog, guild, admin, channel, cid)
    def failed_delete(*_):
        raise OSError("disk unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "delete_card_image", failed_delete)
        inter = AdminInteraction(admin, guild)
        await prompt.confirm.callback(inter)
    assert "retry" in inter.original_edits[-1]["content"]
    assert await cog._card_by_id(guild, cid) is None
    assert storage.card_image_exists(cog.data_path, guild.id, cid)
    cog._pending_deletion_guilds.clear()
    await deletion.resume(cog, discover=True)
    assert not storage.card_image_exists(cog.data_path, guild.id, cid)
    assert str(cid) not in await cog.config.guild(guild).pool()


@pytest.mark.asyncio
async def test_select_many_across_pages_and_delete_only_those_cards(cog):
    guild, admin, member, channel, cid, other = await setup_card(cog, 814)
    extra = await add_cards(cog, guild, admin, channel, [f"Import {n}" for n in range(20)])
    message = await open_cleanup(cog, guild, admin, channel)
    view = message.view
    select = view.select
    assert len(select.options) == 20
    assert [int(option.value) for option in select.options][:2] == [cid, other]
    select._values = [str(cid), str(extra[0])]
    await select.callback(AdminInteraction(admin, guild, message))
    await view.next_page.callback(AdminInteraction(admin, guild, message))
    select = view.select
    assert str(extra[-1]) in [option.value for option in select.options]
    select._values = [str(extra[-1])]
    await select.callback(AdminInteraction(admin, guild, message))
    await view.prev_page.callback(AdminInteraction(admin, guild, message))
    assert [int(option.value) for option in view.select.options if option.default] == [cid, extra[0]]
    inter = AdminInteraction(admin, guild, message)
    await view.review.callback(inter)
    prompt = inter.followups[-1][1]["view"]
    assert [card.card_id for card in prompt.preview.cards] == [cid, extra[0], extra[-1]]
    await prompt.confirm.callback(AdminInteraction(admin, guild))
    assert {card.card_id for card in await cog._pool_cards(guild)} == {other, *extra[1:-1]}


@pytest.mark.asyncio
async def test_review_flags_wishlist_showcase_and_both_finishes_and_can_keep_them(cog):
    guild, admin, member, channel, cid, other = await setup_card(cog, 815)
    wanted, prismatic = await add_cards(cog, guild, admin, channel, ["Wanted Card", "Prismatic Card"])
    await cog._save_member_state(
        member, MemberState(collection=[cid, prismatic], wishlist=[wanted], showcase_card_ids=[cid],
                            finishes={cid: 1, prismatic: 2}),
    )
    content, prompt = await preview(cog, guild, admin, channel, cid, wanted, prismatic, other)
    assert "Keep flagged cards" in content
    lines = prompt.card_list().description.splitlines()
    assert any(f"#{cid}" in line and "Showcase 1" in line and "Holo 1" in line for line in lines)
    assert any(f"#{wanted}" in line and "Wishlist 1" in line for line in lines)
    assert any(f"#{prismatic}" in line and "Prismatic 1" in line for line in lines)
    await prompt.keep_flagged.callback(AdminInteraction(admin, guild))
    assert prompt.browser.selected == {other}
    assert {card.card_id for card in await cog._pool_cards(guild)} == {cid, other, wanted, prismatic}
    inter = AdminInteraction(admin, guild)
    await prompt.browser.review.callback(inter)
    fresh_prompt = inter.followups[-1][1]["view"]
    await fresh_prompt.confirm.callback(AdminInteraction(admin, guild))
    assert {card.card_id for card in await cog._pool_cards(guild)} == {cid, wanted, prismatic}


@pytest.mark.asyncio
async def test_browse_hides_wishlists_showcases_and_upgrades_without_hiding_ordinary_copies(cog):
    guild, admin, member, channel, wanted, ordinary = await setup_card(cog, 816)
    showcased, holo, prismatic, legacy = await add_cards(
        cog, guild, admin, channel, ["Showcased", "Holo", "Prismatic", "Legacy showcase"],
    )
    await cog._save_member_state(
        member, MemberState(collection=[ordinary, showcased, holo, prismatic], wishlist=[wanted],
                            showcase_card_ids=[showcased], finishes={holo: 1, prismatic: 2}),
    )
    await cog.config.member_from_ids(guild.id, 123).all.set({"collection": [legacy], "favorite_card_id": legacy})
    message = await open_cleanup(cog, guild, admin, channel)
    view = message.view
    old_select = view.select
    old_select._values = [str(wanted), str(ordinary)]
    await old_select.callback(AdminInteraction(admin, guild, message))
    await view.toggle_flagged.callback(AdminInteraction(admin, guild, message))
    assert [option.value for option in view.select.options] == [str(ordinary)]
    assert view.selected == {ordinary}
    await old_select.callback(AdminInteraction(admin, guild, message))
    assert view.selected == {ordinary}
    await view.toggle_flagged.callback(AdminInteraction(admin, guild, message))
    assert {int(option.value) for option in view.select.options} == {wanted, ordinary, showcased, holo, prismatic, legacy}
    assert view.selected == {ordinary}


@pytest.mark.asyncio
async def test_browse_sorts_by_copy_count_and_rarity_and_preserves_selection(cog):
    guild, admin, member, channel, older, newer = await setup_card(cog, 817)
    rare_old, rare_new = await add_cards(cog, guild, admin, channel, ["Old Rare", "New Rare"], rarity="rare")
    legendary, = await add_cards(cog, guild, admin, channel, ["Legendary"], rarity="legendary")
    await cog._save_member_state(member, MemberState(collection=[older, older, newer, rare_old, legendary]))
    message = await open_cleanup(cog, guild, admin, channel)
    view = message.view
    select = view.select
    select._values = [str(rare_old)]
    await select.callback(AdminInteraction(admin, guild, message))
    for order, expected in (
        ("owned", [rare_new, newer, rare_old, legendary, older]),
        ("common", [older, newer, rare_old, rare_new, legendary]),
        ("legendary", [legendary, rare_old, rare_new, older, newer]),
        ("oldest", [older, newer, rare_old, rare_new, legendary]),
    ):
        view.sort_menu._values = [order]
        inter = AdminInteraction(admin, guild, message)
        await view.sort_menu.callback(inter)
        assert [int(option.value) for option in view.select.options] == expected
        assert [int(option.value) for option in view.select.options if option.default] == [rare_old]
        assert "2 owned" in inter.original_edits[-1]["embed"].description


@pytest.mark.asyncio
async def test_duplicate_browser_compares_one_group_and_can_delete_just_one_version(cog):
    guild, admin, member, channel, single, _ = await setup_card(cog, 818)
    older, other_first = await add_cards(cog, guild, admin, channel, ["Nami", "Vivi"], series="One Piece")
    newer, other_second = await add_cards(cog, guild, admin, channel, ["Nami", "Vivi"], series="One Piece")
    await cog._save_member_state(member, MemberState(wishlist=[older]))
    message = await open_cleanup(cog, guild, admin, channel)
    view = message.view
    select = view.select
    select._values = [str(single)]
    await select.callback(AdminInteraction(admin, guild, message))

    inter = AdminInteraction(admin, guild, message)
    await view.toggle_duplicates.callback(inter)
    assert view.selected == set()
    assert view.page_count == 2
    assert [int(option.value) for option in view.select.options] == [older, newer]
    assert inter.original_edits[-1]["embed"].image.url == "attachment://pool.png"
    await view.next_page.callback(AdminInteraction(admin, guild, message))
    assert [int(option.value) for option in view.select.options] == [other_first, other_second]

    await view.toggle_flagged.callback(AdminInteraction(admin, guild, message))
    await view.next_page.callback(AdminInteraction(admin, guild, message))
    assert [int(option.value) for option in view.select.options] == [newer]
    await view.toggle_flagged.callback(AdminInteraction(admin, guild, message))
    assert [int(option.value) for option in view.select.options] == [older, newer]
    select = view.select
    select._values = [str(newer)]
    await select.callback(AdminInteraction(admin, guild, message))
    inter = AdminInteraction(admin, guild, message)
    await view.review.callback(inter)
    prompt = inter.followups[-1][1]["view"]
    await prompt.confirm.callback(AdminInteraction(admin, guild))
    assert await cog._card_by_id(guild, newer) is None
    assert await cog._card_by_id(guild, older) is not None
    assert [int(option.value) for option in view.select.options] == [other_first, other_second]


@pytest.mark.asyncio
async def test_duplicate_groups_over_twenty_span_pages_without_mixing(cog):
    from cardcollect.models import Card

    guild, admin, _, channel, _, _ = await setup_card(cog, 819)
    pool = {str(cid): Card(cid, "Large group" if cid < 22 else "Other group", "Series", "common", "").to_dict()
            for cid in range(1, 24)}
    await cog.config.guild(guild).pool.set(pool)
    message = await open_cleanup(cog, guild, admin, channel)
    view = message.view
    await view.toggle_duplicates.callback(AdminInteraction(admin, guild, message))
    assert view.page_count == 3
    assert [int(option.value) for option in view.select.options] == list(range(1, 21))
    await view.next_page.callback(AdminInteraction(admin, guild, message))
    assert [int(option.value) for option in view.select.options] == [21]
    await view.next_page.callback(AdminInteraction(admin, guild, message))
    assert [int(option.value) for option in view.select.options] == [22, 23]


async def run_duplicate_preview(cog, guild, staff, channel):
    ctx = FakeCtx(staff, guild, channel)
    await cog.card.commands["duplicates"].callback(cog, ctx)
    return ctx.sent[-1]


async def run_duplicate_confirm(cog, guild, staff, channel, code):
    ctx = FakeCtx(staff, guild, channel)
    command = cog.card.commands["duplicates"].commands["confirm"]
    await command.callback(cog, ctx, code)
    return ctx.sent[-1].content


def preview_code(message):
    import re

    return re.search(r"`\.card duplicates confirm ([a-f0-9]+)`", message.content)[1]


@pytest.mark.asyncio
async def test_unowned_duplicate_command_previews_and_confirms_more_than_twenty_five(cog):
    from cardcollect.models import Card

    guild, admin, member, channel, _, _ = await setup_card(cog, 820)
    cards = [Card(cid, "Batch", "Series", "common", "") for cid in range(1, 30)]
    cards.extend([
        Card(30, "Other duplicate", "Series", "common", ""),
        Card(31, "Other duplicate", "Series", "common", ""),
        Card(32, "Unique", "Series", "common", ""),
        Card(33, "Wanted duplicate", "Series", "common", ""),
        Card(34, "Wanted duplicate", "Series", "common", ""),
    ])
    await cog.config.guild(guild).pool.set({str(card.card_id): card.to_dict() for card in cards})
    await cog._save_member_state(member, MemberState(collection=[30], wishlist=[33]))

    denied = await run_duplicate_preview(cog, guild, member, channel)
    assert "permission" in denied.content
    message = await run_duplicate_preview(cog, guild, admin, channel)
    code = preview_code(message)
    assert "30" in message.content
    report = message.files[0].fp.getvalue().decode()
    assert "KEEP\t#29\tBatch" in report
    assert "KEEP\t#30\tOther duplicate" in report
    assert "KEEP\t#33\tWanted duplicate" in report
    assert "DELETE\t#31\tOther duplicate" in report
    assert len(await cog._pool_cards(guild)) == 34

    assert "Deleted 30" in await run_duplicate_confirm(cog, guild, admin, channel, code)
    assert {card.card_id for card in await cog._pool_cards(guild)} == {29, 30, 32, 33}
    assert await state_of(cog, guild, member) == MemberState(collection=[30], wishlist=[33])
    assert "No valid" in await run_duplicate_confirm(cog, guild, admin, channel, code)


@pytest.mark.asyncio
async def test_unowned_duplicate_command_requires_a_new_plan_if_a_card_gains_an_owner(cog):
    guild, admin, member, channel, _, _ = await setup_card(cog, 821)
    first, = await add_cards(cog, guild, admin, channel, ["Version"])
    second, = await add_cards(cog, guild, admin, channel, ["Version"])
    message = await run_duplicate_preview(cog, guild, admin, channel)
    code = preview_code(message)
    await cog._save_member_state(member, MemberState(collection=[first]))

    result = await run_duplicate_confirm(cog, guild, admin, channel, code)
    assert "changed" in result
    assert await cog._card_by_id(guild, first) is not None
    assert await cog._card_by_id(guild, second) is not None
    assert (await state_of(cog, guild, member)).collection == [first]
