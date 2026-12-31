"""All Pillow work runs on a worker. Never fetch remote data from this module."""
from functools import lru_cache
from io import BytesIO
from math import cos, pi, sin
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageFilter, ImageEnhance, ImageColor
from . import engine as e

ASSETS=Path(__file__).parent/"assets"
FONTS={"Bold":ASSETS/"DejaVuSans-Bold.ttf","Book":ASSETS/"DejaVuSans.ttf","Royal":ASSETS/"DejaVuSerif-Bold.ttf"}


@lru_cache(2)
def atlas(n):
    return Image.open(ASSETS/("dusk.jpg" if n else "dawn.jpg")).convert("RGB")


@lru_cache(40)
def scene(i):
    art=atlas(i//20)
    w,h=art.width/4,art.height/5
    x,y=i%4,i%20//4
    return art.crop((round(x*w)+4,round(y*h)+6,round((x+1)*w)-4,round((y+1)*h)-6))


def decode(raw):
    if not raw:
        return None
    im=Image.open(BytesIO(raw),formats=["JPEG","PNG","GIF","WEBP"])
    if im.width*im.height>12500000 or max(im.size)>8192:
        raise ValueError("Image too large. Use up to 12 megapixels.")
    return ImageOps.exif_transpose(im).convert("RGBA")


def pack(image):
    buffer=BytesIO()
    image.save(buffer,format="PNG")
    return buffer.getvalue()


def normalize(raw):
    im=decode(raw)
    im.thumbnail((1600,1200))
    return pack(im.convert("RGB"))


def font(key,size):
    try:
        return ImageFont.truetype(str(FONTS.get(key,FONTS["Bold"])),size)
    except OSError:
        return ImageFont.truetype(str(FONTS["Bold"]),size)


def short(n):
    if not isinstance(n,(int,float)):
        return str(n)
    for d,s in [(1e9,"B"),(1e6,"M"),(1e4,"K")]:
        if abs(n)>=d:
            return f"{n/(1000 if s=='K' else d):.1f}{s}"
    return f"{n:,}"


def xp_label(data):
    if "_level_xp" in data:
        return f'{data["_level_xp"]:,} / {data["_level_goal"]:,} XP · {data["XP"]:,} total'
    if "XP" in data:
        return f'{data["XP"]:,} total XP'
    return "Level progress unavailable"


def draw(style,data,display,joined,avatar,custom,pins,featured=None, *, preview=False):
    av=decode(avatar)
    s=e.resolve(av,style)
    layout=s.get("layout","Wonderland")
    hero={"Classic":260,"Minimal":240,"Gaming":295,"Showcase":500,"Collector":390}.get(layout,335)
    w=1080
    h=hero+491
    key=s["background"]
    if custom and key in ("upload","banner"):
        art=decode(custom).convert("RGB")
    elif key=="gradient":
        ramp=Image.linear_gradient("L").resize((w,hero))
        art=ImageOps.colorize(ramp,s.get("top","#071026"),s.get("bottom",s["accent"]))
    else:
        art=scene(key if isinstance(key,int) else e.match(av)[0])
    if s.get("mirror"):
        art=ImageOps.mirror(art)
    zoom=s.get("zoom",100)/100
    x,y=s.get("x",50)/100,s.get("y",50)/100
    art=ImageOps.fit(art,(int(w*zoom),int(hero*zoom)),centering=(x,y))
    left,top=int((art.width-w)*x),int((art.height-hero)*y)
    art=art.crop((left,top,left+w,top+hero))
    for field,cls in [("brightness",ImageEnhance.Brightness),("contrast",ImageEnhance.Contrast),("saturation",ImageEnhance.Color)]:
        if field in s:
            art=cls(art).enhance(s[field]/100)
    if s.get("blur"):
        art=art.filter(ImageFilter.GaussianBlur(s["blur"]/5))
    accent=s["accent"]
    dark=tuple(v//14+6 for v in ImageColor.getrgb(accent))
    base=Image.new("RGB",(w,h),dark)
    shade=Image.linear_gradient("L").rotate(90).resize((w,hero)).point(lambda v:int((.16+.84*v/255)*(100-s.get("shade",10))*2.55))
    right=s.get("right",False)
    base.paste(art,(0,0),ImageOps.mirror(shade) if right else shade)
    d=ImageDraw.Draw(base)
    def txt(x,y,value,size,width,color=None,face=None,anchor="mm", *, measure=False):
        value=str(value).replace("\n"," ")[:90]
        size=int(size*s.get("scale",100)/100)
        face=face or s.get("statsfont","Bold")
        f=font(face,size)
        length=d.textlength(value,font=f)
        if length>width:
            f=font(face,max(21,int(size*width/length)))
            if d.textlength(value,font=f)>width:
                while value and d.textlength(value+"...",font=f)>width:
                    value=value[:-1]
                value+="..."
        if measure:
            return d.textbbox((x,y), value, font=f, anchor=anchor, stroke_width=s.get("outline",1))
        d.text((x,y),value,font=f,fill=color or s["stats"],anchor=anchor,
               stroke_width=s.get("outline",1),stroke_fill="#080d1c")
        return round(d.textlength(value, font=f))
    size=min(hero-50,s.get("size",196))
    mask=Image.new("L",(size,size))
    md=ImageDraw.Draw(mask)
    shape=s.get("shape","Circle")
    if shape=="Hexagon":
        md.regular_polygon((size//2,size//2,size//2),6,fill=255)
    else:
        md.rounded_rectangle((0,0,size-1,size-1),{"Circle":size//2,"Square":0}.get(shape,32),fill=255)
    ax=w-55-size if right else 55
    ay=(hero-size)//2
    base.paste(s["border"],(ax-6,ay-6,ax+size+6,ay+size+6),mask.resize((size+12,size+12)))
    if av:
        base.paste(ImageOps.fit(av,(size,size)),(ax,ay),mask)
    else:
        txt(ax+size//2,hero//2,display[:1],75,100)
    start=55 if right else ax+size+38
    mid=hero//2
    title = e.equipped_title(s, data)
    if title:
        key, title_name, emoji = title
        icon = badge_art(key, emoji, data.get("_title_art")).resize((31, 31), Image.Resampling.LANCZOS)
        base.paste(icon, (start, mid-94), icon)
        txt(start+40, mid-79, title_name, 25, w-size-190, s["titlecolor"], "Bold", "lm")
    else:
        txt(start,mid-79,"W O N D E R L A N D",22,460,accent,"Bold","lm")
    txt(start,mid-23,display,62,w-size-160,s["name"],s.get("font","Royal"),"lm")
    birthday = data.get("Birthday")
    detail = s.get("bio") or ("Joined "+joined if s.get("title") else "")
    subtitle = s.get("title") or "Member since "+joined
    title_font = s.get("titlefont", "Bold")
    inline = False
    if birthday:
        # Measure the last occupied line and leave a gap above the header divider.
        if detail:
            last = txt(start, mid+81, detail, 25, 670, face="Book", anchor="lm", measure=True)
        else:
            last = txt(start, mid+37, subtitle, 32, 655, face=title_font, anchor="lm", measure=True)
        _, top, _, bottom = txt(0, 0, birthday, 26, 110, face="Bold", anchor="lm", measure=True)
        birthday_y = max(mid + (125 if detail else 81), last[3] + 8 - min(top, -16))
        inline = birthday_y + max(bottom, 13) > hero - 12

    subtitle_width = min(655, w-size-190) - 180 if inline else 655
    used = txt(start, mid+37, subtitle, 32, subtitle_width, s["titlecolor"], title_font, "lm")
    if detail:
        txt(start, mid+81, detail, 25, 670, s["labels"], "Book", "lm")
    if birthday:
        cake = badge_art("Birthday", "🎂").resize((29, 29), Image.Resampling.LANCZOS)
        x, y = (start+used+26, mid+37) if inline else (start, birthday_y)
        base.paste(cake, (x, y-16), cake)
        txt(x+39, y, birthday, 26, 110, s["titlecolor"], "Bold", "lm")
    d.line((0,hero,w,hero),accent,3)
    stats = []
    if "Level" in data:
        stats.append(f'Level {data["Level"]}')
    if "Rank" in data:
        stats.append(f'Rank #{data["Rank"]}')
    if data.get("Prestige", 0) > 0:
        stats.append(f'Prestige {data["Prestige"]}')
    badges = [*stats, data.get("_tenure", "Join date unknown")]
    for index, label in enumerate(badges):
        center = int((index + .5) * w / len(badges))
        if index == len(stats):
            pill_width = min(230, w // len(badges) - 28)
            d.rounded_rectangle((center - pill_width//2, hero+25, center + pill_width//2, hero+79),
                                radius=23, fill="#253247", outline=accent, width=2)
            badge = medal(12).resize((38, 38), Image.Resampling.LANCZOS)
            base.paste(badge, (center - pill_width//2 + 8, hero+33), badge)
            txt(center+18, hero+52, label, 28, pill_width-56, accent)
        else:
            txt(center, hero+53, label, 39, min(310, w//len(badges)-30))
    ratio=data.get("Progress",0)
    d.rounded_rectangle((60,hero+96,1020,hero+115),9,"#344054")
    if ratio:
        d.rounded_rectangle((60,hero+96,60+max(18,int(960*ratio)),hero+115),9,s["bar"])
    txt(540, hero+149, xp_label(data), 27, 820, s["labels"])
    slots = s.get("slots", e.DEFAULT_STATS)
    for j,k in enumerate(slots):
        cx=int((j+.5)*w/len(slots))
        txt(cx,hero+223,short(data.get(k,"-")),44,230)
        txt(cx,hero+270,e.stat_label(k),28,245,s["labels"],"Book")
    d.line((55,h-175,w-55,h-175),"#45546c",2)
    entries = []
    for key in pins[:3]:
        if key is None:
            entries.append(None)
        else:
            name, emoji = e.badge_identity(key, data)
            entries.append((name, badge_art(key, emoji, data.get("_emoji_art", {}).get(key))))
    if featured:
        label, artwork, quality = featured
        entries = [(label, card_tile(artwork, (126, 94)) or medal(1))] + entries[:2]
    for i, entry in enumerate(entries):
        if entry is None:
            continue
        label, badge = entry
        cx = int((i + .5) * w / 3)
        base.paste(badge, (cx - badge.width // 2, h - 117 - badge.height // 2), badge)
        if featured and i == 0 and e.card_quality_label(quality):
            txt(cx, h-48, label, 25, 325, accent)
            txt(cx, h-24, e.card_quality_label(quality), 19, 325, rarity_color(quality[0]))
        else:
            txt(cx,h-48,label,28,325,accent)
    if not any(entries):
        txt(w//2,h-60,"WONDERLAND    /    "+joined,26,800,accent)
    if layout != "Minimal":
        inset = 9
        # Paint the margin behind the frame so full-bleed artwork cannot peek out.
        for gutter in ((0, 0, w-1, inset-1), (0, h-inset, w-1, h-1),
                       (0, inset, inset-1, h-inset-1), (w-inset, inset, w-1, h-inset-1)):
            d.rectangle(gutter, fill=dark)
        d.rectangle((inset, inset, w-1-inset, h-1-inset), outline=s["border"], width=4)
        for x in (24,w-24):
            for y in (24,h-24):
                d.regular_polygon((x,y,13),4,rotation=45,fill=s["border"])
    if layout=="Gaming":
        for j in range(6):
            x=42+j*25
            d.polygon([(x,hero+3),(x+15,hero+3),(x+25,hero+18),(x+10,hero+18)],fill=accent)
    frame=s.get("frame")
    if frame in e.FRAMES or (frame == e.LIVE_FRAME and e.frame_allowed(frame, data)):
        n=[*e.FRAMES, e.LIVE_FRAME].index(frame)
        ink=["#ffd276","#ff7294","#9cddff","#e9bc4c","#ffffb4","#ce95ff","#ff905a","#e7ebff","#fab977","#a2fff2","#ffaad6"][n]
        d.rounded_rectangle((16,16,w-17,h-17),26,outline=ink,width=3)
        for x in (45,w-45):
            for y in (45,h-45):
                d.regular_polygon((x,y,20),3+n%6,rotation=n*11,fill=dark,outline=ink,width=4)
                d.ellipse((x-6,y-6,x+6,y+6),fill=ink)
    if preview:
        base.thumbnail((840, 840), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        base.save(buffer, format="JPEG", quality=85)
        return buffer.getvalue()
    return pack(base)


@lru_cache(16)
def medal(index):
    sheet=Image.open(ASSETS/"medals.jpg")
    x,y=index%4,index//4
    image=sheet.crop((x*sheet.width//4,y*sheet.height//4,(x+1)*sheet.width//4,(y+1)*sheet.height//4)).resize((84,84))
    mask=Image.new("L",image.size)
    ImageDraw.Draw(mask).ellipse((4,4,80,80),fill=255)
    image.putalpha(mask)
    return image


@lru_cache(maxsize=24)
def badge_art(label, emoji=None, artwork=None):
    if artwork:
        tile = card_tile(artwork, (72, 72))
        if tile is not None:
            return tile
    if emoji is None:
        emoji = e.LEVEL_EMOJIS.get(label, "")
    if emoji and not emoji.startswith("<"):
        path = ASSETS / "role-emoji" / f"{ord(emoji[0]):x}.png"
        if path.is_file():
            with Image.open(path) as image:
                return image.convert("RGBA")
    return medal(icon(label))


def icon(label):
    if label not in e.RULES:
        return 1
    metric=e.RULES[label].metric
    return {"Unique cards":1,"Sets":1,"Prismatic":1,"Pet best":2,"Duel wins":3,
            "Stars":4,"Level":5,"Quest sets":6,"Quest best":6,"Voice hours":7,
            "Messages":8,"Arena wins":9,"Arena awards":9,"Predictions":10,"Minigame wins":11,
            "Days here":12,"Prestige":13,"Badges":14,"Bumps":15}.get(metric,0)


def discover_fonts(cog):
    """Read LevelUp's installed font catalog without changing it."""
    found={}
    for attr in ("fonts","custom_fonts"):
        root=getattr(cog,attr,None)
        if root and Path(root).is_dir():
            for p in sorted(Path(root).iterdir()):
                if p.suffix.lower() in (".ttf",".otf") and p.is_file() and p.stat().st_size<=10000000:
                    found[p.stem[:80]]=p
    FONTS.update(found)


def samples(names,display,typography):
    height=90 if typography else 156
    sheet=Image.new("RGB",(1000,((len(names)+1)//2)*height),"#111827")
    d=ImageDraw.Draw(sheet)
    for j,n in enumerate(names):
        x,y=j%2*500,j//2*height
        if typography:
            d.text((x+20,y+4),display[:14],font=font(n,36),fill="white")
        else:
            sheet.paste(scene(e.SCENES.index(n)).resize((490,116)),(x+5,y))
        d.text((x+20,y+height-38),n[:29],fill="#c8d4ec",font=font("Book",24))
    return pack(sheet)


def card_tile(raw, size):
    try:
        image = decode(raw)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    if image is not None:
        return ImageOps.fit(image, size)


def rarity_color(rarity):
    return {"common": "#95a5a6", "rare": "#70b9ff", "epic": "#ce9bff",
            "legendary": "#f1c40f"}.get(rarity, "#9abaff")


def showcase_sheet(cards):
    """Render card art with separate rarity and finish labels."""
    tiles = [(name, card_tile(raw, (296, 360)), quality) for name, raw, quality in cards]
    if not any(tile for _, tile, _ in tiles):
        return None
    image = Image.new("RGB", (24 + 324 * len(tiles), 464), "#10182b")
    draw = ImageDraw.Draw(image)
    for index, (name, tile, (rarity, finish)) in enumerate(tiles):
        left = 24 + 324 * index
        color = rarity_color(rarity)
        draw.rounded_rectangle((left-2, 18, left+302, 445), 8, fill="#1c2941", outline=color, width=3)
        if tile:
            image.paste(tile, (left+2, 22), tile)
        else:
            badge = medal(1)
            image.paste(badge, (left+108, 150), badge)
        draw.text((left+150, 401), name[:22], font=font("Bold", 20), fill="white", anchor="mm")
        quality_label = e.card_quality_label((rarity, finish))
        if quality_label:
            draw.text((left+150, 428), quality_label, font=font("Bold", 18), fill=color, anchor="mm")
    return pack(image)


def _levelup_canvas(style, name, level, rank, avatar, custom, roles=None, emoji_art=None, title=None):
    width, height = 1080, 390
    av = decode(avatar)
    look = e.resolve(av, style)
    accent = look["accent"]
    background = look["background"]
    if custom:
        art = decode(custom)
    elif background == "gradient":
        art = ImageOps.colorize(Image.linear_gradient("L"), look.get("top", "#071026"),
                                look.get("bottom", accent))
    else:
        art = scene(background if isinstance(background, int) else e.match(av)[0])
    backdrop = ImageOps.fit(art.convert("RGB"), (width, height))
    canvas = Image.blend(backdrop, Image.new("RGB", backdrop.size, "#080f20"), 0.68)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((11, 11, width-12, height-12), outline=accent, width=3)
    for x in (24, width-25):
        for y in (24, height-25):
            draw.regular_polygon((x, y, 12), 4, fill=accent)

    disk_size = 205
    disk = Image.new("L", (disk_size, disk_size))
    ImageDraw.Draw(disk).ellipse((0, 0, disk_size-1, disk_size-1), fill=255)
    draw.ellipse((44, 86, 259, 301), fill=accent)
    if av:
        canvas.paste(ImageOps.fit(av.convert("RGB"), disk.size), (49, 91), disk)
    else:
        draw.text((151, 195), name[:1], font=font("Royal", 90), fill="#0a1427", anchor="mm")

    def label(y, text, size, color, face="Bold", x=292, max_width=735):
        face_font = font(face, size)
        length = draw.textlength(text, font=face_font)
        if length > max_width:
            face_font = font(face, max(22, int(size * max_width / length)))
        if draw.textlength(text, font=face_font) > max_width:
            while text and draw.textlength(text + "…", font=face_font) > max_width:
                text = text[:-1]
            text += "…"
        draw.text((x, y), text, font=face_font, fill=color, anchor="lm",
                  stroke_width=1, stroke_fill="#080f20")

    rank_line, badge = e.banner_lines(level, rank, roles)
    if title:
        key, title_name, title_emoji, art = title
        icon = badge_art(key, title_emoji, art).resize((34, 34), Image.Resampling.LANCZOS)
        canvas.paste(icon, (292, 49), icon)
        label(66, title_name, 25, "#f3f6ff", x=336, max_width=689)
    else:
        label(66, "W O N D E R L A N D", 24, "#f3f6ff")
    label(119, name.replace("\n", " ")[:40], 46, "#ffffff", "Royal")
    label(192, f"Reached Level {level:,}", 64, "#ffffff", "Royal")
    if rank_line:
        label(254, rank_line, 32, "#e5edff")
    if badge:
        draw.line((292, 288, 1025, 288), fill=accent, width=2)
        target, (_, emoji) = e.banner_role(level, roles)
        icon = badge_art(e.level_badge_key(target), emoji, emoji_art).resize((42, 42), Image.Resampling.LANCZOS)
        canvas.paste(icon, (292, 307), icon)
        path = e.banner_path(level, roles)
        label(319 if path else 328, badge, 26, "#f3f6ff", x=349, max_width=675)
        if path:
            label(353, path, 21, "#d9e6ff", face="Book", x=349, max_width=675)
    return canvas, accent


def draw_levelup(style, name, level, rank, avatar, custom, roles=None, emoji_art=None):
    canvas, _ = _levelup_canvas(style, name, level, rank, avatar, custom, roles, emoji_art)
    return pack(canvas)


# Palette and particle shape for the current Wonderland milestones. Custom role tiers
# get the same reveal with their member's accent when no paired effect was configured.
_MILESTONE_EFFECTS = {
    1: ("#7ddda7", "leaf"), 5: ("#f9accd", "petal"), 10: ("#ff83b7", "petal"),
    15: ("#73d8fa", "pixel"), 20: ("#b99aff", "rainbow"), 30: ("#ed9afa", "star"),
    40: ("#ffdb77", "star"), 50: ("#ff86bd", "candy"), 60: ("#ffc27d", "petal"),
    70: ("#ffd16e", "star"), 80: ("#bb84f0", "pixel"), 90: ("#f9de8c", "star"),
    100: ("#ff81ac", "rainbow"),
}
_GIF_BUDGET = 2_500_000
_BANNER_SCALE = 0.8


def _banner_particle(draw, x, y, size, color, shape):
    if shape == "leaf":
        draw.ellipse((x-size, y-size/2, x+size, y+size/2), fill=color)
        draw.line((x-size, y+size/3, x+size, y-size/3), fill="#d8fff0")
    elif shape == "petal":
        draw.ellipse((x-size/2, y-size, x+size/2, y+size), fill=color)
    elif shape == "candy":
        draw.ellipse((x-size, y-size, x+size, y+size), fill=color)
        draw.line((x-size/2, y-size/2, x+size/2, y+size/2), fill="#fff4fa", width=2)
    elif shape == "pixel":
        draw.rectangle((x-size, y-size, x+size, y+size), fill=color)
    else:
        draw.polygon([(x, y-size), (x+size/3, y-size/3), (x+size, y), (x+size/3, y+size/3),
                      (x, y+size), (x-size/3, y+size/3), (x-size, y), (x-size/3, y-size/3)], fill=color)


def _animate_levelup(canvas, accent, level, roles):
    role = e.banner_role(level, roles)
    milestone = role is not None and level == role[0]
    color, shape = _MILESTONE_EFFECTS.get(level, (accent, "star")) if milestone else (accent, "star")
    size = tuple(round(value * _BANNER_SCALE) for value in canvas.size)
    # A fixed palette lets GIF encoding retain the unchanged background between frames.
    rainbow = ("#fba6c9", "#ffe589", "#b2f0ad", "#92caff", "#c4a5fb")
    palette_source = canvas.resize(size, Image.Resampling.LANCZOS)
    swatches = ImageDraw.Draw(palette_source)
    for index, ink in enumerate((color, "#d8fff0", "#fff4fa", *rainbow)):
        swatches.rectangle((index * 18, 0, index * 18 + 17, 10), fill=ink)
    palette = palette_source.quantize(colors=256)
    frames = []
    for frame_no in range(15):
        phase = frame_no / 14
        frame = canvas.copy()
        draw = ImageDraw.Draw(frame)
        # The moving streak stays within the frame ornament. Text and rank remain static.
        head = 25 + 1028 * phase
        if 0 < phase < 1:
            draw.line((max(25, head - 96), 11, head, 11), fill=color, width=4)
            if role:
                end = 292 + 733 * phase
                draw.line((max(292, end - 130), 288, end, 288), fill=color, width=3)
        if milestone and 0 < phase < 1:
            strength = sin(pi * phase)
            count = 10
            for index in range(count):
                angle = (index / count + phase / 6) * 2 * pi
                radius = 111 + 16 * phase
                x = 151 + radius * cos(angle)
                y = 194 + radius * sin(angle)
                ink = rainbow[index % len(rainbow)] if shape == "rainbow" else color
                _banner_particle(draw, x, y, 2 + strength * (4 + index % 3), ink, shape)
        resized = frame.resize(size, Image.Resampling.LANCZOS)
        frames.append(resized.quantize(palette=palette, dither=Image.Dither.NONE))
    buffer = BytesIO()
    # Omit the GIF loop extension so clients that honor it finish on the still frame.
    frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:],
                   duration=[80] * 14 + [850], optimize=True, disposal=1)
    return buffer.getvalue()


def levelup_attachment(style, name, level, rank, avatar, custom, roles=None, emoji_art=None, *,
                       gif_limit=_GIF_BUDGET, title=None):
    canvas, accent = _levelup_canvas(style, name, level, rank, avatar, custom, roles, emoji_art, title)
    try:
        animation = _animate_levelup(canvas, accent, level, roles)
    except (OSError, ValueError):
        return pack(canvas), "png"
    if len(animation) > min(gif_limit, _GIF_BUDGET):
        return pack(canvas), "png"
    return animation, "gif"
