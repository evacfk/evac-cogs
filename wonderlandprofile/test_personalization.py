from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from . import engine as e, providers, views

RULES = {"age": [1, 2, 3, 4], "restricted": [5], "region": [6], "optional": [7, 8, 9]}


def test_live_perks():
    style = {"earned_title": "Wonderland Muse", "frame": "Bloom"}
    data = {"_owned": []}
    for roles, title, frame in [
        ([1, 6, 7, 8, 9], True, True), ([1, 6, 7], True, False),
        ([1, 6], False, False), ([6, 7, 8, 9], False, False),
        ([1, 2, 6, 7], False, False), ([1, 6, 7, 8, 9], True, True),
    ]:
        data["_completion"] = e.completion(RULES, roles, style, [])
        assert bool(e.spoken_title(style, data)) == title
        assert e.frame_allowed("Bloom", data) == frame
    assert data["_owned"] == []
    assert e.completion(RULES, [1, 5, 6, 7], style, []) is None
    assert e.completion({}, [], {}, []) is None
    assert e.completion(RULES, [1], {}, []) == (True, False, 0)
    custom = {"background": 0, "earned_title": "Guardian", "mirror": True}
    assert e.completion(RULES, [2, 6], custom, ["Guardian"]) == (True, True, 3)


@pytest.mark.asyncio
async def test_birthday_privacy():
    stored = AsyncMock(return_value={"month": 2, "day": 29, "year": 2000})
    bot = NS(get_cog=lambda name: NS(config=NS(member=lambda m: NS(all=stored))))
    birthday = await providers.birthday(bot, NS())
    assert birthday == "Feb 29"
    data = {"Birthday": birthday}
    for state in ({}, {"hidden": []}, {"style": {}}, {"hidden": ["Bank"]}):
        assert e.visible(data, views.hidden_sections(state))["Birthday"] == birthday
    assert set(views.hidden_sections({})) == {"Bank", "Casino", "Duel", "LevelUp"}
    for state in ({"hidden": ["Birthday"]}, {"show_birthday": False},
                  {"show_birthday": False, "hidden": ["Birthday"]}):
        assert "Birthday" not in e.visible(data, views.hidden_sections(state))
    assert e.visible(data, views.hidden_sections({"show_birthday": True, "hidden": []}))["Birthday"] == birthday
    stored.return_value = {"month": 2, "day": 30}
    assert await providers.birthday(bot, NS()) is None
    assert await providers.birthday(NS(get_cog=lambda name: None), NS()) is None


@pytest.mark.asyncio
async def test_role_panel_and_rewards():
    import weakref
    cog = NS(live=weakref.WeakSet())
    panel = views.RoleSettings(cog, 1, RULES)
    assert len(panel.to_components()) <= 5
    studio = views.Studio(cog, NS(id=1), {}, {"_owned": [], "_completion": (True, True, 3)})
    studio.tab = "Rewards"
    studio.build()
    labels = [o.label for menu in studio.children for o in getattr(menu, "options", [])]
    assert "Bloom" in labels and any("Wonderland Muse" in label for label in labels)
    assert "100%" in studio.studio_text()


@pytest.mark.asyncio
async def test_private_reminder_cooldown(config_fr):
    import asyncio
    from .wonderlandprofile import WonderlandProfile
    cog = WonderlandProfile(NS())
    cog.config = config_fr
    config_fr.register_member(reminded_at=0)
    member = NS(id=33, guild=NS(id=44))
    interaction = NS(user=member, followup=NS(send=AsyncMock()))
    await cog.remind(interaction, {"_completion": None})
    await cog.remind(interaction, {"_completion": (True, True, 0)})
    interaction.followup.send.assert_not_awaited()
    data = {"_completion": (True, False, 0), "_roles_channel": 123}
    await asyncio.gather(cog.remind(interaction, data), cog.remind(interaction, data))
    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.call_args.kwargs["ephemeral"]
    assert "<#123>" in interaction.followup.send.call_args.args[0]


@pytest.mark.asyncio
async def test_saved_perks_follow_live_roles(config_fr, monkeypatch):
    from .wonderlandprofile import WonderlandProfile
    from . import renderer
    from io import BytesIO
    from PIL import Image
    config_fr.register_member(profile={}, achievements=[])
    config_fr.register_guild(profile_roles={})
    cog = WonderlandProfile(NS(get_cog=lambda name: None))
    cog.config = config_fr
    member = NS(id=42, guild=NS(id=55, get_member=lambda uid: member))
    await config_fr.guild(member.guild).profile_roles.set(RULES)
    state = {"style": {"frame": "Bloom", "earned_title": "Wonderland Muse"}}
    await config_fr.member(member).profile.set(state)
    monkeypatch.setattr(providers, "snapshot", AsyncMock(side_effect=lambda *_: {}))
    cards = []
    for ids in ([1, 6, 7, 8, 9], [1, 6], [1, 6, 7, 8, 9]):
        member.roles = [NS(id=v) for v in ids]
        data = await cog.details(member, state, archive=True)
        assert bool(await cog.get_member_title(member)) == (7 in ids)
        assert not data["_owned"]
        card = renderer.draw(state["style"], data, "Member", "Jan 2025", None, None, [])
        cards.append(Image.open(BytesIO(card)).getpixel((100, 16)))
    assert cards[0] == cards[2] != cards[1]
    assert await config_fr.member(member).profile() == state


def test_cake_stays_in_header():
    from . import renderer
    from io import BytesIO
    from PIL import Image, ImageChops
    style = {"title": "A very long custom subtitle " * 2, "right": True, "scale": 130}
    def card(data):
        return Image.open(BytesIO(renderer.draw(style, data, "Alice", "Mar 2021", None, None, [])))
    changed = ImageChops.difference(card({}), card({"Birthday": "Sep 29"})).getbbox()
    assert changed and changed[3] < 335 and changed[2] < 810


@pytest.mark.parametrize("layout,mid", [("Minimal", 120), ("Classic", 130), ("Gaming", 147),
                                          ("Wonderland", 167), ("Collector", 195), ("Showcase", 250)])
def test_birthday_uses_free_line_and_preserves_bio_and_join_date(layout, mid):
    from io import BytesIO
    from PIL import Image, ImageChops
    from . import renderer

    for extra in ({}, {"bio": "Movie night regular"}, {"title": "Rabbit"}):
        def card(data):
            raw = renderer.draw({"layout": layout, **extra}, data, "Alice", "Sep 2015", None, None, [])
            return Image.open(BytesIO(raw))

        left, top, right, bottom = ImageChops.difference(card({}), card({"Birthday": "Nov 24"})).getbbox()
        if extra and mid < 167:
            assert bottom < mid + 60
        elif extra:
            assert mid + 100 < top < bottom <= 2 * mid - 12
            assert 275 < left < 300 and right < 460
        else:
            assert top > mid + 60 and bottom < 2 * mid
            assert 275 < left < 300 and right < 460
