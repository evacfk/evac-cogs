import asyncio
from io import BytesIO
from types import SimpleNamespace as NS

import discord
import pytest
from PIL import Image

from wonderlandprofile import engine as e, renderer as r, providers as p


@pytest.mark.parametrize("color,choices", [
    ("red",range(4)), ("blue",range(22,26)), ("white",[39]), ("black",[36]),
    ("#06cf7a",range(12,20)), ("#ff45b8",range(29,36))])
def test_match(color, choices):
    assert e.match(Image.new("RGB",(10,10),color))[0] in choices


def test_manual():
    a,b = (Image.new("RGB",(20,20),x) for x in ("red","blue"))
    style = {"name":"#ffffff"}
    assert e.resolve(a,style)["background"] != e.resolve(b,style)["background"]
    assert e.resolve(a,style)["name"] == e.resolve(b,style)["name"]
    assert e.resolve(b,{"background":0})["background"] == 0
    assert style == {"name":"#ffffff"}


def test_no_creation():
    db = NS(configs={})
    cog = NS(db=db, initialized=True)
    member = NS(id=7,guild=NS(id=8,get_member=lambda uid:uid!=99))
    assert not p.level(cog,member) and not db.configs
    db.configs[8] = conf = NS(users={},algorithm=NS(get_xp=lambda n:n*100),
                              prestigedata=True,prestigelevel=10)
    assert not p.level(cog,member) and not conf.users
    conf.users.update({7:NS(xp=110,level=1,prestige=1,stars=2,voice=3600,messages=5),
                       9:NS(xp=700,prestige=0),99:NS(xp=2000,prestige=0)})
    stats=p.level(cog,member)
    assert stats["Rank"]==1 and stats["XP"]==110 and stats["Voice hours"]==1
    assert conf.users[7].xp==110


def test_unlocks():
    assert len(e.RULES)>=60
    assert "Puzzle Master" in e.earned({"Puzzle wins":5})
    assert "Puzzle Master" not in e.earned({"Puzzle wins":4})
    assert "Puzzle Master" in e.earned({},["Puzzle Master"])


@pytest.mark.parametrize("layout", e.LAYOUTS)
def test_preview(layout):
    data={"Level":5,"Rank":9,"XP":144,"Progress":0.4,"Messages":1000,"Stars":5}
    out=r.draw({"layout":layout},data,"A very long username"*4,"Dec 2020",None,None,["Puzzle Master"])
    img=Image.open(BytesIO(out))
    assert img.width>=900 and img.height>=400


def test_gallery():
    assert len(set(e.SCENES))==40
    assert len({r.scene(i).tobytes() for i in range(40)})==40


@pytest.mark.asyncio
async def test_studio_pages():
    import weakref
    from . import views
    cog=NS(live=weakref.WeakSet())
    data={"_owned":list(e.RULES),"_cards":["Card"]}
    editor=views.Studio(cog,NS(id=1),{},data)
    editor.build()
    for option in list(editor.children[0].options):
        editor.tab=option.label
        editor.build()
        assert len(editor.to_components())<=5
    for key in [*views.FORMS,"Upload"]:
        form=views.Form(editor,key)
        assert 1<=len(form.to_components())<=5
    assert views.Public(cog,1).to_components()
    browser = views.Browser(cog, 1, NS(), {**data, "_groups": {}}, {}, "Achievements")
    assert browser.achievement_embed().fields


@pytest.mark.asyncio
async def test_provider_isolation():
    def broken(*a):
        raise RuntimeError()
    bot=NS(get_cog=lambda k:NS(get_puzzle_profile=broken) if k=="Puzzle" else None)
    result=await p.snapshot(bot,NS(id=11,joined_at=None))
    assert "Pieces" not in result


@pytest.mark.asyncio
async def test_auto_no_record():
    from . import views
    import weakref
    cog=NS(live=weakref.WeakSet())
    original={"style":{"background":0,"name":"#ffffff"}}
    editor=views.Studio(cog,NS(id=1),original,{"_owned":[]})
    from unittest.mock import AsyncMock
    editor.refresh=AsyncMock()
    i=NS(response=NS(defer=AsyncMock()))
    await editor.change(i,"Auto")
    assert editor.style=={"name":"#ffffff"}
    await editor.change(i,"Undo")
    assert editor.style["background"]==0
    await editor.change(i,"Redo")
    assert "background" not in editor.style
    assert original["style"]["background"]==0


def test_all_scenes_reachable():
    from colorsys import hsv_to_rgb
    for idx,(hue,value) in enumerate(zip(e.HUES,e.LIGHT)):
        pixel=tuple(round(x*255) for x in hsv_to_rgb(hue/360,.85,value/100))
        assert e.match(Image.new("RGB",(16,16),pixel))[0]==idx
    for i,c in enumerate([0,85,170,255]):
        assert e.match(Image.new("RGB",(16,16),(c,c,c)))[0]==36+i


def test_transparency():
    im=Image.new("RGBA",(36,36),(0,0,0,0))
    assert e.match(im)==e.match(None)
    im.paste((255,0,0,255),(8,8,28,28))
    assert e.match(im)[0] in range(4)


def test_color_stays_manual():
    red,blue=[Image.new("RGB",(30,30),c) for c in ("red","blue")]
    style={"bar":"#123456","background":7}
    a,b=[e.resolve(im,style) for im in (red,blue)]
    assert a["bar"]==b["bar"]=="#123456"
    assert a["accent"]!=b["accent"] and a["border"]!=b["border"]
    assert a["background"]==b["background"]==7


@pytest.mark.asyncio
async def test_durable_profile(config_fr,tmp_path):
    import weakref
    import hashlib
    from .wonderlandprofile import WonderlandProfile
    config_fr.register_member(profile={})
    member=NS(id=7,guild=NS(id=11))
    cog=NS(config=config_fr,locks=weakref.WeakValueDictionary(),folder=lambda *a:tmp_path)
    image=b"test"
    digest=hashlib.sha256(image).hexdigest()
    state={"style":{"background":"upload","file":digest},"earned":["Puzzle Master"]}
    assert not await config_fr.all_members()
    assert await config_fr.member(member).profile()=={}
    assert not await config_fr.all_members()
    await WonderlandProfile.save(cog,member,{},state,{digest:image})
    assert await config_fr.member(member).profile()==state
    assert (tmp_path/(digest+".png")).read_bytes()==image
    with pytest.raises(ValueError):
        await WonderlandProfile.save(cog,member,{},{"style":{}},{})
    assert await config_fr.member(member).profile()==state


def test_frames_and_fonts():
    for frame in e.FRAMES:
        assert e.FRAMES[frame] in e.RULES
        assert r.draw({"frame":frame},{"Level":10},"Fareed","Jan 2020",None,None,["Full House"])
    assert r.samples(e.SCENES[:20],"Fareed",False)
    assert r.samples(list(r.FONTS),"Fareed",True)


def test_shared_style_and_privacy():
    style={"name":"#dddddd","background":"upload","file":"private","title":"private","pins":["Guardian"],"frame":"Crown"}
    assert e.shared_style(style)=={"name":"#dddddd"}
    data={"Coins":10,"Stars":20,"_groups":{"Bank":{"Coins":10},"LevelUp":{"Stars":20}}}
    assert e.visible(data,["Bank"])=={"Stars":20,"_groups":{"LevelUp":{"Stars":20}}}
    assert data["Coins"]==10


@pytest.mark.asyncio
async def test_puzzle_and_cards():
    from unittest.mock import AsyncMock
    puzzle=NS(get_puzzle_profile=AsyncMock(return_value={"pieces_collected":50,"badges":["First Steps"]}))
    result=await p.read("Puzzle",puzzle,NS())
    assert result["Pieces"]==50 and result["_badges"]==["First Steps"]
    member=NS(all=AsyncMock(return_value={"collection":[1,1,2],"showcase_card_ids":[2,1],"finishes":{"1":1,"2":2,"3":2}}))
    guild=NS(pool=AsyncMock(return_value={"1":{"name":"One","rarity":"epic"},"2":{"name":"Two","rarity":"legendary","retired":True}}))
    cog=NS(config=NS(member=lambda m:member,guild=lambda g:guild))
    data=await p.read("CardCollect",cog,NS(guild=1))
    assert data["Unique cards"]==2 and data["Copies"]==3 and data["Active set"]=="1/1"
    assert data["Prismatic"] == 1 and data["Holo"] == 1
    assert data["_cards"] == ["Two", "One"]
    assert data["_card_quality"] == {2: ("legendary", 2), 1: ("epic", 1)}


@pytest.mark.asyncio
async def test_automatic_achievement_archive(config_fr, monkeypatch):
    from unittest.mock import AsyncMock
    from wonderlandprofile.wonderlandprofile import WonderlandProfile
    cog = WonderlandProfile(NS(get_cog=lambda name: None))
    config_fr.register_member(profile={}, achievements=[])
    cog.config = config_fr
    member = NS(id=1, guild=NS(id=2))
    snapshot = AsyncMock(return_value={"Unique cards": 100})
    monkeypatch.setattr(p, "snapshot", snapshot)
    await cog.details(member, {}, archive=False)
    assert not await config_fr.all_members()
    first = await cog.details(member, {}, archive=True)
    assert "Curator" in first["_owned"]
    snapshot.return_value = {"Unique cards": 10}
    after_trade = await cog.details(member, {}, archive=True)
    assert "Curator" in after_trade["_owned"]
    assert await config_fr.member(member).profile() == {}


def test_signature_resolves_owned_card_id():
    data = {"_showcase": [(1, "Rose"), (2, "Rose")]}
    assert p.signature(data, 2) == (2, "Rose")
    assert p.signature(data, "Rose") == (1, "Rose")
    assert p.signature(data, 3) is None


@pytest.mark.asyncio
async def test_private_browser_attachments_and_navigation():
    import weakref
    from unittest.mock import AsyncMock
    from . import views

    member = NS(id=1, display_name="Explorer", display_avatar=NS(url="https://example.com/avatar.png"))
    cog = NS(live=weakref.WeakSet(), bot=NS(get_cog=lambda name: NS(
        character_build_art=lambda guild, card_id: r.pack(Image.new("RGB", (40, 60), "pink"))
    )))
    member.guild = NS(id=2)
    data = {"_owned": [], "_groups": {
        "CardCollect": {"Active set": "2/8", "Unique cards": 2, "_showcase": [(1, "Rose")],
                        "_card_quality": {1: ("legendary", 2)}},
        "Puzzle": {"Puzzle wins": 3},
    }}
    interaction = NS(edit_original_response=AsyncMock(), response=NS(defer=AsyncMock()))
    browser = views.Browser(cog, 2, member, data, {}, "Collections")
    await browser.render(interaction)
    result = interaction.edit_original_response.call_args.kwargs
    assert len(result["attachments"]) == 1
    assert "25%" in result["embed"].description
    assert "Legendary · Prismatic" in result["embed"].fields[-1].value
    assert sum(button.disabled for button in browser.children) == 1

    await browser.open_tab(interaction, "Games")
    result = interaction.edit_original_response.call_args.kwargs
    assert result["view"] is browser and result["attachments"] == []
    assert result["embed"].title == "Puzzle"
    assert result["embed"].fields[0].value == "3"


@pytest.mark.asyncio
async def test_import_levelup_uses_saved_settings(tmp_path):
    from . import media

    image = r.pack(Image.new("RGB", (30, 40), "blue"))
    (tmp_path / "look.png").write_bytes(image)
    member = NS(id=1, guild=NS(id=2))
    saved = NS(style="gaming", show_displayname=True, blur=True, statcolor="white",
               namecolor="#554433", barcolor="#40bcda", font="DejaVuSans.ttf",
               background="upload:look.png")
    cog = NS(db=NS(configs={2: NS(users={1: saved})}), user_backgrounds=tmp_path)
    style, artwork, notes = await media.import_style(NS(get_cog=lambda key: cog), member)
    assert not notes and artwork
    assert (style["layout"], style["background"], style["font"]) == ("Gaming", "upload", "Book")
    assert style["bar"] == "#40bcda" and saved.background == "upload:look.png"


def test_tenure_uses_calendar_anniversary():
    from datetime import date
    joined = date(2023, 12, 25)
    assert e.tenure_label(joined, date(2026, 12, 24)) == "2 years"
    assert e.tenure_label(joined, date(2026, 12, 25)) == "3 years"
    assert e.tenure_label(date(2024, 2, 29), date(2025, 2, 28)) == "1 year"
    assert e.tenure_label(date(2026, 12, 24), date(2026, 12, 25)) == "New member"

    assert e.tenure_label(date(2026, 9, 24), date(2026, 10, 23)) == "New member"
    assert e.tenure_label(date(2026, 9, 24), date(2026, 10, 24)) == "1 month"
    assert e.tenure_label(date(2026, 9, 24), date(2026, 12, 24)) == "3 months"
    assert e.tenure_label(date(2025, 12, 25), date(2026, 12, 24)) == "11 months"
    assert e.tenure_label(date(2026, 1, 31), date(2026, 2, 28)) == "1 month"


def test_badge_rules_and_next_unlock():
    assert e.badge_requirement("Dream Chaser") == "Reach level 30."
    assert e.badge_requirement("Archivist") == "Collect 250 unique cards."
    assert all(e.badge_requirement(name).endswith(".") for name in e.RULES)
    assert e.next_badges({"Level": 24, "Pieces": 20}, ["Cotton Core", "Pixel Rider", "Rainbow Racer", "First Steps"])[:2] == ["Dream Chaser", "Dedicated Collector"]


@pytest.mark.asyncio
async def test_showcase_explains_pinned_badges():
    import weakref
    from . import views

    cog = NS(live=weakref.WeakSet())
    member = NS(id=1)
    studio = views.Studio(cog, member, {"style": {"pins": ["Archivist"]}},
                          {"_owned": ["Dream Chaser", "Archivist"]})
    studio.tab = "Showcase"
    studio.build()
    selector = next(item for item in studio.children if getattr(item, "placeholder", "") == "Choose the left badge")
    assert [option.description for option in selector.options] == [
        "Leave only this position empty.", "Reach level 30.", "Pinned · Collect 250 unique cards."
    ]
    assert any(getattr(child, "label", None) == "Badge guide" for child in studio.children)


def test_xp_bar_label_matches_current_level_progress():
    member = NS(id=1, guild=NS(id=2, get_member=lambda uid: True))
    conf = NS(
        users={1: NS(level=33, xp=112317, prestige=0, stars=51, voice=0, messages=32430)},
        algorithm=NS(get_xp=lambda level: 100 * level**2),
        prestigedata={},
        prestigelevel=0,
    )
    data = p.level(NS(db=NS(configs={2: conf})), member)
    assert data["Progress"] == pytest.approx(3417 / 6700)
    assert r.xp_label(data) == "3,417 / 6,700 XP · 112,317 total"


def test_levelup_banner_uses_rank_and_correct_badge():

    assert e.banner_lines(34, 6) == ("Server Rank #6", "Next badge · Star Guardian at Level 40")
    assert e.banner_lines(50, 6) == ("Server Rank #6", "Badge unlocked · Candy Crusader")
    assert e.banner_lines(101, None) == (None, None)
    raw = r.draw_levelup({}, "evac", 34, 6, None, None)
    assert Image.open(BytesIO(raw)).size == (1080, 390)


@pytest.mark.asyncio
async def test_levelup_event_routes_and_respects_opt_out(monkeypatch):
    from unittest.mock import AsyncMock
    from .wonderlandprofile import WonderlandProfile

    target = NS(send=AsyncMock(), permissions_for=lambda member: NS(attach_files=True))
    guild = NS(id=11, me=NS(), get_channel=lambda key: target if key == 9 else None)
    member = NS(id=7, bot=False)
    settings = NS(levelup_channel=AsyncMock(return_value=9))
    profile = NS(ignore_level_up_notification=True)
    monkeypatch.setattr(p, "existing", lambda cog, member: (NS(), profile))
    cog = NS(config=NS(guild=lambda value: settings), bot=NS(get_cog=lambda name: NS()),
             archive_achievements=AsyncMock(),
             levelup_banner=AsyncMock(return_value=("evac reached Level 34 · Server Rank #6", None)))

    await WonderlandProfile.on_member_levelup(cog, guild=guild, member=member, new_level=34)
    cog.levelup_banner.assert_not_awaited()
    profile.ignore_level_up_notification = False
    await WonderlandProfile.on_member_levelup(cog, guild=guild, member=member, new_level=34)
    cog.levelup_banner.assert_awaited_once_with(member, 34)
    assert target.send.call_args.args == ("evac reached Level 34 · Server Rank #6",)
    assert target.send.call_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}
    settings.levelup_channel.return_value = None
    await WonderlandProfile.on_member_levelup(cog, guild=guild, member=member, new_level=35)
    assert target.send.await_count == 1


@pytest.mark.asyncio
async def test_studio_responds_to_click_during_render():
    import weakref
    from unittest.mock import AsyncMock
    from . import views

    studio = views.Studio(NS(live=weakref.WeakSet()), NS(id=1), {}, {"_owned": []})
    interaction = NS(response=NS(defer=AsyncMock(), send_message=AsyncMock()))
    async with studio.lock:
        await asyncio.wait_for(studio.change(interaction, "Mirror"), timeout=0.1)
    interaction.response.send_message.assert_awaited_once()
    assert not studio.style


@pytest.mark.asyncio
async def test_studio_keeps_draft_when_preview_fails():
    import weakref
    from unittest.mock import AsyncMock
    from . import views

    cog = NS(live=weakref.WeakSet(), card=AsyncMock(side_effect=OSError("Image unavailable")))
    studio = views.Studio(cog, NS(id=1), {}, {"_owned": []})
    interaction = NS(response=NS(defer=AsyncMock()), edit_original_response=AsyncMock())
    await studio.change(interaction, "Mirror")
    assert studio.style["mirror"]
    result = interaction.edit_original_response.call_args.kwargs
    assert "draft is still intact" in result["content"]
    assert result["attachments"] == []
    assert not studio.is_finished()


@pytest.mark.asyncio
async def test_switching_between_color_forms_keeps_one_draft():
    import weakref
    from unittest.mock import AsyncMock
    from . import views

    user = NS(id=7)
    cog = NS(live=weakref.WeakSet(), card=AsyncMock(return_value=NS()))
    studio = views.Studio(cog, user, {}, {"_owned": []})
    studio.tab = "Colors"
    studio.build()
    button_ids = {child.label: child.custom_id for child in studio.children if hasattr(child, "label")}
    response = NS(defer=AsyncMock(), send_message=AsyncMock())
    interaction = NS(user=user, response=response, edit_original_response=AsyncMock())
    for index in range(8):
        for label, field in (("Text colors", "name"), ("Detail colors", "bar")):
            form = views.Form(studio, label)
            assert {"Text colors", "Detail colors"} <= button_ids.keys()
            for name, box in form.boxes.items():
                box._value = f"#{index:02x}bbff" if name == field else ""
            await form.on_submit(interaction)
            assert {child.label: child.custom_id for child in studio.children
                    if hasattr(child, "label")} == button_ids

    assert studio.style == {"name": "#07bbff", "bar": "#07bbff"}
    assert cog.card.await_count == 16
    assert cog.card.call_args.kwargs["art_cache"] is studio.art_cache
    assert cog.card.call_args.kwargs["preview"] is True
    assert interaction.edit_original_response.await_count == 16


def test_role_milestones_and_legacy_badges():
    assert e.banner_lines(1, None) == (None, "Badge unlocked · Mint Sprout")
    assert e.LEVEL_EMOJIS["Mint Sprout"] == "🌱"
    assert e.earned({}, ["Noobling"]) == ["Mint Sprout"]
    assert e.role_badge_style({"pins": ["Noobling"]}, ["Mint Sprout"])["pins"] == ["Mint Sprout"]
    assert e.banner_lines(2, 149) == ("Server Rank #149", "Next badge · Bubble Blaster at Level 5")
    assert e.banner_lines(5, 149) == ("Server Rank #149", "Badge unlocked · Bubble Blaster")
    assert e.banner_role(2) == (5, ("Bubble Blaster", "🌸"))
    for name in e.LEVEL_EMOJIS:
        assert r.badge_art(name).size == (72, 72)
    assert e.banner_lines(36, 4) == ("Server Rank #4", "Next badge · Star Guardian at Level 40")
    assert e.banner_lines(40, 4) == ("Server Rank #4", "Badge unlocked · Star Guardian")
    badges = e.earned({"Level": 2}, ["Adventurer", "Guardian"])
    assert {"Mint Sprout", "Bubble Blaster", "Cotton Core", "Pixel Rider", "Rainbow Racer", "Guardian"} <= set(badges)
    assert "Dream Chaser" not in badges
    assert "Adventurer" not in badges
    assert e.role_badge_style({"pins": ["Adventurer", "Guardian"], "title": "Knight"}, ["Candy Crusader"]) == {
        "pins": ["Rainbow Racer", "Guardian"], "title": "Candy Crusader"
    }


@pytest.mark.asyncio
async def test_levelup_archives_badges_when_announcements_are_disabled(config_fr, monkeypatch):
    from unittest.mock import AsyncMock
    from .wonderlandprofile import WonderlandProfile

    config_fr.register_member(profile={}, achievements=[])
    config_fr.register_guild(levelup_channel=None)
    guild = NS(id=11)
    member = NS(id=7, bot=False, guild=guild)
    cog = WonderlandProfile(NS(get_cog=lambda name: None))
    cog.config = config_fr
    stored = config_fr.member(member)
    style = {"style": {"pins": ["Guardian"]}, "earned": ["Guardian"]}
    await stored.profile.set(style)

    await asyncio.gather(
        cog.on_member_levelup(guild=guild, member=member, new_level=31),
        cog.on_member_levelup(guild=guild, member=member, new_level=15),
    )
    assert {"Guardian", "Dream Chaser", "Rainbow Racer", "Mint Sprout"} <= set(await stored.achievements())
    assert "Star Guardian" not in await stored.achievements()
    assert await stored.profile() == style

    monkeypatch.setattr(p, "snapshot", AsyncMock(return_value={"Level": 2}))
    data = await cog.details(member, style)
    assert "Dream Chaser" in data["_owned"]


def test_role_names_sync_without_losing_earned_milestones():
    role = NS(name="Level 1 | 🌱 Clover Sprout")
    guild = NS(id=1, get_role=lambda role_id: role)
    levelup = NS(db=NS(configs={1: NS(users={}, levelroles={1: 123, 12: 456})}))
    member = NS(id=2, guild=guild)
    current = p.level_roles(levelup, member)
    assert e.badge_identity("Mint Sprout", {"_roles": current}) == ("Clover Sprout", "🌱")
    assert e.banner_lines(1, 6, current)[1] == "Badge unlocked · Clover Sprout"
    earned = e.earned({"Level": 12, "_roles": current})
    assert "level:12" in earned and "Mint Sprout" in earned
    assert "level:12" in e.earned({}, earned)


def test_highest_pins_are_optional_and_do_not_overwrite_the_originals():
    data = {"_owned": ["Mint Sprout", "Cotton Core", "Dream Chaser", "Guardian"]}
    style = {"pins": ["Mint Sprout", "Cotton Core", "Guardian"], "highest_pins": True}
    assert e.showcase_pins(style, data) == ["Dream Chaser", None, "Guardian"]
    assert style["pins"] == ["Mint Sprout", "Cotton Core", "Guardian"]
    style["highest_pins"] = False
    assert e.showcase_pins(style, data) == style["pins"]


@pytest.mark.asyncio
async def test_banner_button_uses_private_preview_and_applies_privacy():
    from unittest.mock import AsyncMock
    from . import views

    member = NS(id=7)
    data = {"Coins": 123, "_owned": [], "_groups": {"Bank": {"Coins": 123}}}
    cog = NS(config=NS(member=lambda user: NS(profile=AsyncMock(return_value={}))),
             live=__import__("weakref").WeakSet(), details=AsyncMock(return_value=data),
             card=AsyncMock(return_value=NS()))
    interaction = NS(
        client=NS(get_cog=lambda name: cog), guild=NS(get_member=lambda uid: member),
        response=NS(defer=AsyncMock()), edit_original_response=AsyncMock(),
    )
    button = views.OpenProfile(7)
    await button.callback(interaction)
    assert button.item.custom_id == "wprofile:open:7"
    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert "Coins" not in cog.card.call_args.args[2]


@pytest.mark.asyncio
async def test_game_snapshot_archives_without_opening_profile(config_fr):
    from .wonderlandprofile import WonderlandProfile
    config_fr.register_member(profile={}, achievements=[])
    cog = WonderlandProfile(NS())
    cog.config = config_fr
    await asyncio.gather(
        cog.on_wonderland_badge_progress(11, 7, {"Unique cards": 250}),
        cog.on_wonderland_badge_progress(11, 7, {"Duel wins": 10}),
        cog.on_wonderland_badge_progress(11, 7, {"Unique cards": 249}),
    )
    saved = await config_fr.member_from_ids(11, 7).achievements()
    assert {"Archivist", "Duelist"} <= set(saved)


@pytest.mark.asyncio
async def test_first_profile_offers_privacy_before_public_image():
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock
    import weakref
    from . import views
    from .wonderlandprofile import WonderlandProfile

    @asynccontextmanager
    async def typing():
        yield

    member = NS(id=7)
    ctx = NS(author=member, typing=typing, send=AsyncMock())
    cog = NS(
        config=NS(member=lambda user: NS(profile=AsyncMock(return_value={}))),
        details=AsyncMock(), card=AsyncMock(), live=weakref.WeakSet(),
    )
    async def payload(member, viewer):
        return await WonderlandProfile.profile_payload(cog, member, viewer)
    cog.profile_payload = payload
    await WonderlandProfile.wprofile.callback(cog, ctx)
    cog.card.assert_not_awaited()
    assert isinstance(ctx.send.call_args.kwargs["view"], views.PrivacyPreview)


def test_every_role_has_a_banner_transition():
    milestones = list(e.LEVEL_ROLES)
    assert e.banner_path(1) is None
    for previous, target in zip(milestones, milestones[1:]):
        expected = f"{e.LEVEL_ROLES[previous][0]} (Lv {previous}) → {e.LEVEL_ROLES[target][0]} (Lv {target})"
        assert e.banner_path(previous + 1) == expected
        assert e.banner_path(target) == expected
    assert e.banner_path(101) is None


@pytest.mark.parametrize("level", [2, 5])
def test_animated_banner_and_static_fallback(level):
    raw, extension = r.levelup_attachment({}, "evac", level, 6, None, None)
    with Image.open(BytesIO(raw)) as animation:
        assert extension == "gif"
        assert animation.n_frames >= 10
        assert animation.width == 864
    raw, extension = r.levelup_attachment({}, "evac", level, 6, None, None, gif_limit=1)
    with Image.open(BytesIO(raw)) as fallback:
        assert extension == "png"
        assert fallback.format == "PNG"
        assert fallback.size == (1080, 390)


def test_default_highlights_and_coin_label_preserve_custom_keys(monkeypatch):
    drawn = []
    from PIL import ImageDraw

    real_text = ImageDraw.ImageDraw.text

    def record_text(draw, position, value, *args, **kwargs):
        drawn.append(value)
        return real_text(draw, position, value, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record_text)
    metrics = {"Coins": 196700, "Stars": 51, "Badges": 24}
    r.draw({}, metrics, "evac", "Sep 2015", None, None, [])
    assert "Badges earned" in drawn and "24" in drawn
    assert "Wondercoins" in drawn and "196.7K" in drawn
    assert "Stars" not in drawn

    drawn.clear()
    r.draw({"slots": ["Stars", "Coins"]}, metrics, "evac", "Sep 2015", None, None, [])
    assert "Stars" in drawn and "51" in drawn
    assert "Wondercoins" in drawn and "196.7K" in drawn
    assert "Badges earned" not in drawn


def test_automatic_pins_choose_highest_earned_tier_in_each_line():
    data = {"_owned": ["Archivist", "Bubble Blaster", "Challenger", "Cotton Core", "Dream Chaser"]}
    assert e.showcase_pins({}, data) == ["Archivist", "Dream Chaser", "Challenger"]
    assert e.showcase_pins({"pins": ["Bubble Blaster"]}, data) == ["Bubble Blaster", None, None]


def test_earned_title_migrates_without_overwriting_custom_subtitles():
    owned = ["Archivist", "Dream Chaser"]
    data = {"_owned": owned, "_roles": {30: ("Night Chaser", "🦄")}}
    style = e.title_style({"title": "Dream Chaser", "bio": "Hi"}, owned)
    assert style == {"earned_title": "Dream Chaser", "bio": "Hi"}
    assert e.equipped_title(style, data) == ("Dream Chaser", "Night Chaser", "🦄")
    assert e.spoken_title(style, data) == "🦄 Night Chaser"
    assert e.spoken_title({**style, "title_in_replies": False}, data) is None
    assert e.equipped_title({"earned_title": "Grandmaster"}, data) is None
    assert e.title_style({"title": "Cards forever"}, owned) == {"title": "Cards forever"}


@pytest.mark.asyncio
async def test_title_picker_includes_earned_titles_beyond_the_first_page():
    import weakref
    from unittest.mock import AsyncMock
    from . import views

    member = NS(id=1)
    data = {"_owned": sorted(e.RULES)}
    studio = views.Studio(NS(live=weakref.WeakSet()), member, {}, data)
    studio.tab = "Rewards"
    studio.build()
    interaction = NS(response=NS(edit_message=AsyncMock()))
    await studio.click(interaction, "More titles")
    selector = next(item for item in studio.children if str(getattr(item, "placeholder", "")).startswith("Equip title"))
    assert selector.options[0].label == "No title"
    assert selector.options[1].description == e.badge_requirement(data["_owned"][24])
    assert any(option.label.endswith(data["_owned"][24]) for option in selector.options)


def test_custom_art_stops_at_the_outer_frame():
    raw = r.pack(Image.new("RGB", (1000, 390), "#f3feff"))
    card = r.draw({"background": "upload", "border": "#ffffff"},
                  {"Badges": 0}, "evac", "Sep 2015", None, raw, [])
    with Image.open(BytesIO(card)) as image:
        assert image.getpixel((700, 0)) == image.getpixel((700, 8))
        assert image.getpixel((700, 9)) == (255, 255, 255)
        assert image.getpixel((700, 20)) != image.getpixel((700, 0))
    minimal = r.draw({"background": "upload", "layout": "Minimal"},
                     {"Badges": 0}, "evac", "Sep 2015", None, raw, [])
    with Image.open(BytesIO(minimal)) as image:
        assert image.getpixel((700, 0)) != (255, 255, 255)


@pytest.mark.asyncio
async def test_paste_in_chat_accepts_only_the_editors_attachment():
    import weakref
    from unittest.mock import AsyncMock
    from . import views

    member, channel, guild = NS(id=1), NS(id=2), NS(id=3)
    attachment = NS()
    message = NS(author=member, channel=channel, attachments=[attachment])

    async def wait_for(event, *, check, timeout):
        assert event == "message" and timeout == 90
        assert not check(NS(author=NS(id=5), channel=channel, attachments=[attachment]))
        assert not check(NS(author=member, channel=NS(id=5), attachments=[attachment]))
        assert not check(NS(author=member, channel=channel, attachments=[]))
        assert check(message)
        return message

    cog = NS(live=weakref.WeakSet(), chat_uploads=set(), bot=NS(wait_for=wait_for),
             config=NS(guild=lambda guild: NS(uploads=AsyncMock(return_value=True))))
    studio = views.Studio(cog, member, {}, {"_owned": []})
    studio.change = AsyncMock()
    interaction = NS(guild=guild, user=member, channel_id=2,
                     response=NS(defer=AsyncMock()), followup=NS(send=AsyncMock()))
    await studio.paste_background(interaction)
    studio.change.assert_awaited_once_with(interaction, "Upload", attachment=attachment, acknowledged=True)
    assert not cog.chat_uploads
    assert interaction.followup.send.call_args.kwargs["ephemeral"]


@pytest.mark.asyncio
async def test_default_profile_routes_prefix_and_slash_with_legacy_and_rollback():
    from unittest.mock import AsyncMock
    from redbot.core import commands
    from .profile_route import ProfileRoute

    class LevelUp(commands.Cog):
        @commands.hybrid_command(name="profile", aliases=["pf"])
        async def profile(self, ctx, *, user: discord.Member | None = None):
            await ctx.send("Old card")

    legacy = LevelUp()
    command = legacy.get_commands()[0]
    command.cog = legacy
    original_prefix, original_slash = command.callback, command.app_command._callback
    setting = AsyncMock(return_value=True)
    bot = NS(
        get_command=lambda name: command,
        get_cog=lambda name: legacy,
        tree=NS(get_command=lambda name: command.app_command),
    )
    cog = NS(bot=bot, config=NS(guild=lambda guild: NS(default_profile=setting)),
             profile_payload=AsyncMock(return_value={"content": "New card"}))
    route = ProfileRoute(cog)
    assert route.install() and route.install()
    member, other = NS(id=1), NS(id=2)
    ctx = NS(guild=NS(id=19), author=member, invoked_with="profile", interaction=None,
             send=AsyncMock(), defer=AsyncMock())
    await command.callback(legacy, ctx, user=other)
    cog.profile_payload.assert_awaited_once_with(other, member)
    ctx.send.assert_awaited_with(content="New card")
    ctx.invoked_with = "pf"
    await command.callback(legacy, ctx)
    ctx.send.assert_awaited_with("Old card")

    ctx.interaction = NS()
    await command.app_command._callback(legacy, ctx, user=other)
    ctx.defer.assert_awaited_with(ephemeral=True)
    ctx.send.assert_awaited_with(content="New card", ephemeral=True)
    setting.return_value = False
    await command.app_command._callback(legacy, ctx)
    ctx.send.assert_awaited_with("Old card")

    route.uninstall()
    assert command.callback is original_prefix
    assert command.app_command._callback is original_slash


def test_achievement_requirements_read_like_player_instructions():
    assert e.badge_requirement("Hello World") == "Send 100 messages in the server."
    assert e.badge_requirement("Listener") == "Spend 5 hours in server voice channels."
    assert e.badge_requirement("First Light") == "Receive 1 star from other members."
    assert e.badge_requirement("Ascended") == "Reach prestige 1."
    assert all("LevelUp" not in e.badge_requirement(key) for key in e.RULES)


def test_badge_slot_replacement_swap_and_clear_preserve_positions():
    data = {"_owned": ["Archivist", "Dream Chaser", "Challenger", "Guardian"]}
    style = {"pins": ["Archivist", "Dream Chaser", "Challenger"]}
    assert e.replace_showcase_badge(style, data, 1, "Guardian") == ["Archivist", "Guardian", "Challenger"]
    assert e.replace_showcase_badge(style, data, 2, "Archivist") == ["Challenger", "Dream Chaser", "Archivist"]
    pins = e.replace_showcase_badge(style, data, 1, None)
    assert pins == ["Archivist", None, "Challenger"]
    assert e.showcase_pins({"pins": pins}, data) == pins


@pytest.mark.asyncio
async def test_featured_card_and_reward_controls_explain_their_source():
    import weakref
    from . import views

    cog = NS(live=weakref.WeakSet())
    data = {"_owned": ["Full House", "Dream Chaser"], "_showcase": [(1, "Frieren")]}
    studio = views.Studio(cog, NS(id=1), {"style": {"signature": 1}}, data)
    studio.tab = "Featured card"
    studio.build()
    assert "left slot of the Collector layout" in studio.studio_text()
    assert any(getattr(child, "label", None) == "Use Collector layout" for child in studio.children)
    assert studio.badge_positions() == ("Left", "Middle", "Right")
    studio.style["layout"] = "Collector"
    assert studio.badge_positions() == ("Middle", "Right")
    studio.tab = "Rewards"
    studio.build()
    frames = next(item for item in studio.children if getattr(item, "placeholder", "") == "Unlocked frames")
    thorn = next(option for option in frames.options if option.label == "Thorns")
    assert thorn.description == "Full House · Complete 1 card set."


async def test_retired_puzzle_achievements_preserve_earned_badges():
    from types import SimpleNamespace

    from wonderlandprofile import engine, providers

    async def profile(member):
        return {"detective": 5, "badges": ["Detective"]}

    data = await providers.read("Puzzle", SimpleNamespace(get_puzzle_profile=profile), None)
    assert "First guesses" not in data
    assert engine.earned(data) == ["Detective", "Sleuth"]
    assert "Inspector" not in engine.achievement_rules(data, engine.earned(data))
    assert "Sleuth" not in engine.achievement_rules()
    assert "retired" in engine.badge_requirement("Sleuth").lower()


@pytest.mark.asyncio
async def test_season_outage_can_retry():
    from wonderlandprofile.views import season_history
    from unittest.mock import AsyncMock
    member = NS(id=1, guild=NS())
    assert await season_history(None, member) is None
    read = AsyncMock(side_effect=[TimeoutError(), {}])
    cog = NS(config=NS(guild=lambda g: NS(seasons=read)))
    assert await season_history(cog, member) is None
    assert await season_history(cog, member) == []
