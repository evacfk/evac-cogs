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
    assert views.Library(cog,1,data).embed().fields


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
    member=NS(all=AsyncMock(return_value={"collection":[1,1,2],"showcase_card_ids":[2],"finishes":{"2":2}}))
    guild=NS(pool=AsyncMock(return_value={"1":{"name":"One"},"2":{"name":"Two","retired":True}}))
    cog=NS(config=NS(member=lambda m:member,guild=lambda g:guild))
    data=await p.read("CardCollect",cog,NS(guild=1))
    assert data["Unique cards"]==2 and data["Copies"]==3 and data["Active set"]=="1/1"
    assert data["Prismatic"]==1 and data["_cards"]==["Two"]
