"""Import images once. Only public HTTPS destinations and bounded downloads."""
import asyncio
import ipaddress
import re
from pathlib import Path
import aiohttp
from yarl import URL
from PIL import ImageColor
from . import providers,renderer

LIMIT=5*1024*1024


class PublicDNS(aiohttp.resolver.ThreadedResolver):
    async def resolve(self,*args,**kwargs):
        rows=await super().resolve(*args,**kwargs)
        for row in rows:
            address=ipaddress.ip_address(row["host"])
            if not address.is_global or address.is_multicast:
                raise ValueError("Use a public image host.")
        return rows


async def download(url):
    u=URL(url)
    if u.scheme!="https" or u.port!=443 or u.user or u.password or not u.host:
        raise ValueError("Use a direct HTTPS image link.")
    try:
        ipaddress.ip_address(u.host)
    except ValueError:
        pass
    else:
        raise ValueError("Use a public hostname.")
    if ":" in u.host or "%" in u.host:
        raise ValueError("Invalid host.")
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicDNS()),
                                    timeout=aiohttp.ClientTimeout(total=8),auto_decompress=False) as session:
        async with session.get(u,allow_redirects=False) as resp:
            if resp.status!=200 or not resp.content_type.startswith("image/"):
                raise ValueError("Use a direct image file or upload it.")
            raw=bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                raw.extend(chunk)
                if len(raw)>LIMIT:
                    raise ValueError("Images must be under 5 MB.")
    return bytes(raw)


def color(value):
    return "#%02x%02x%02x"%ImageColor.getrgb(value)[:3]


async def import_style(bot,m):
    cog=bot.get_cog("LevelUp")
    _,u=providers.existing(cog,m)
    if not u:
        raise ValueError("No old profile style was found to import.")
    style={"layout":{"gaming":"Gaming","minimal":"Minimal"}.get(u.style,"Classic"),
           "username":not u.show_displayname,"blur":15 if u.blur else 0}
    notes=[]
    for key,value in [("stats",u.statcolor),("name",u.namecolor),("bar",u.barcolor)]:
        if value:
            try:
                style[key]=color(value)
            except ValueError:
                notes.append(key+" color")
    if u.font:
        face=next((k for k,p in renderer.FONTS.items() if p.name==u.font),None)
        if face:
            style["font"]=style["statsfont"]=face
        else:
            notes.append("font")
    bg=u.background
    raw=None
    try:
        if bg=="default":
            style["background"]="banner"
        elif bg=="random":
            style["background"]="random"
        elif bg.startswith("https://"):
            raw=await download(bg)
        else:
            roots=[cog.user_backgrounds] if bg.startswith("upload:") else [cog.backgrounds,cog.custom_backgrounds]
            name=bg.removeprefix("upload:")
            def read():
                for folder in roots:
                    for path in Path(folder).iterdir():
                        if name in (path.stem,path.name) and not path.is_symlink() and path.is_file() and path.stat().st_size<=LIMIT:
                            return path.read_bytes()
                raise ValueError()
            raw=await asyncio.to_thread(read)
        if raw:
            raw=await asyncio.to_thread(renderer.normalize,raw)
            style["background"]="upload"
    except Exception:
        notes.append("background")
        raw=None
    return style,raw,notes


async def role_emoji_art(emoji):
    """Read a missing role glyph from the Discord CDN or the pinned Twemoji set."""
    if not emoji:
        return None
    custom = re.fullmatch(r"<a?:[A-Za-z0-9_]+:([0-9]+)>", emoji)
    if custom:
        url = f"https://cdn.discordapp.com/emojis/{custom[1]}.png?size=96"
    elif emoji.startswith("<"):
        return None
    else:
        code = "-".join(f"{ord(char):x}" for char in emoji.replace("\ufe0f", ""))
        path = renderer.ASSETS / "role-emoji" / f"{code}.png"
        if path.is_file():
            return None
        url = f"https://cdn.jsdelivr.net/gh/jdecked/twemoji@v16.0.1/assets/72x72/{code}.png"
    try:
        raw = await asyncio.wait_for(download(url), 2)
        return raw if len(raw) <= 128 * 1024 else None
    except (OSError, ValueError, aiohttp.ClientError):
        return None
