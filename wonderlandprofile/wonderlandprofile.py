import asyncio
import hashlib
import logging
import random
import weakref
from io import BytesIO
from pathlib import Path

import discord
from redbot.core import Config,commands
from redbot.core.data_manager import cog_data_path
from . import engine,providers,renderer,views

log=logging.getLogger("red.wonderlandprofile")
COG_VERSION="1.1.0"


class WonderlandProfile(commands.Cog):
    """Your Wonderland card and personal profile studio."""
    def __init__(self,bot):
        self.bot=bot
        self.config=Config.get_conf(self,identifier=0x575046313030,force_registration=True)
        self.config.register_member(profile={}, achievements=[])
        self.config.register_guild(uploads=True,custom_text=True)
        self.live=weakref.WeakSet()
        self.locks=weakref.WeakValueDictionary()
        self.workers=asyncio.Semaphore(3)

    async def cog_load(self):
        await asyncio.to_thread(renderer.discover_fonts,self.bot.get_cog("LevelUp"))

    def cog_unload(self):
        for v in list(self.live):
            v.stop()

    def folder(self,gid,uid):
        return cog_data_path(self)/str(gid)/str(uid)

    async def red_delete_data_for_user(self,*,requester,user_id):
        import shutil
        for gid,rows in (await self.config.all_members()).items():
            if user_id not in rows:
                continue
            await self.config.member_from_ids(gid,user_id).clear()
        for folder in cog_data_path(self).glob("*/"+str(user_id)):
            if folder.parent.name.isdigit():
                await asyncio.to_thread(shutil.rmtree,folder)

    async def save(self,m,previous,state,images):
        lock=self.locks.setdefault((m.guild.id,m.id),asyncio.Lock())
        async with lock:
            field=self.config.member(m).profile
            if await field()!=previous:
                raise ValueError("This profile changed. Reopen Customize for the latest version.")
            root=self.folder(m.guild.id,m.id)
            looks=[state.get("style",{}),*state.get("history",[]),*state.get("presets",{}).values()]
            keep={s.get("file") for s in looks}
            def write():
                for digest,raw in images.items():
                    if digest in keep and hashlib.sha256(raw).hexdigest()==digest:
                        root.mkdir(parents=True,exist_ok=True)
                        tmp=root/(digest+".tmp")
                        tmp.write_bytes(raw)
                        tmp.replace(root/(digest+".png"))
            await asyncio.to_thread(write)
            await field.set(state)
            for f in root.glob("*.png"):
                if f.stem not in keep:
                    f.unlink(missing_ok=True)

    async def card(self,m,style,data,images):
        async with self.workers:
            settings=await self.config.guild(m.guild).all()
            style=style.copy()
            if not settings["custom_text"]:
                for key in ("title","bio"):
                    style.pop(key,None)
            async def read(asset):
                try:
                    return await asyncio.wait_for(asset.with_static_format("png").with_size(512).read(),4)
                except Exception:
                    return None
            av=await read(m.avatar or m.default_avatar if style.get("global") else m.display_avatar)
            bg=style.get("background")
            raw=None
            if bg=="upload" and settings["uploads"]:
                digest=style.get("file","")
                raw=images.get(digest)
                if raw is None and len(digest)==64 and digest.isalnum():
                    path=self.folder(m.guild.id,m.id)/(digest+".png")
                    if path.is_file():
                        raw=await asyncio.to_thread(path.read_bytes)
            if bg=="banner":
                try:
                    banner=(await asyncio.wait_for(self.bot.fetch_user(m.id),4)).banner
                    if banner:
                        raw=await read(banner)
                except Exception:
                    pass
            if bg=="random":
                style["background"]=random.randrange(40)
            pins=[n for n in style.get("pins",data["_owned"][:3]) if n in data["_owned"]]
            if engine.FRAMES.get(style.get("frame")) not in data["_owned"]:
                style.pop("frame",None)
            name=m.name if style.get("username") else m.display_name
            joined=m.joined_at.strftime("%b %Y") if m.joined_at else "Unknown"
            signature = providers.signature(data, style.get("signature"))
            featured = None
            if signature and style.get("layout") == "Collector":
                featured = (signature[1], await providers.artwork(self.bot, m, signature[0]))
            result = await asyncio.to_thread(renderer.draw, style, data, name, joined, av, raw, pins, featured)
            return discord.File(BytesIO(result),filename="wonderland.png")

    async def details(self, m, state, *, archive=False):
        data = await providers.snapshot(self.bot, m)
        field = self.config.member(m).achievements
        legacy = state.get("earned", [])
        if archive and not getattr(m, "bot", False):
            lock = self.locks.setdefault((m.guild.id, m.id), asyncio.Lock())
            async with lock:
                saved = await field()
                owned = engine.earned(data, set(saved) | set(legacy))
                if owned != saved:
                    await field.set(owned)
        else:
            owned = engine.earned(data, set(await field()) | set(legacy))
        data["_owned"] = owned
        data["Badges"] = len(owned)
        return data

    @commands.group(name="wprofile",invoke_without_command=True)
    @commands.guild_only()
    @commands.cooldown(1,5,commands.BucketType.user)
    async def wprofile(self,ctx,*,member:discord.Member=None):
        """Show your Wonderland profile or another member's card."""
        m=member or ctx.author
        async with ctx.typing():
            state=await self.config.member(m).profile()
            data = await self.details(m, state, archive=m.id == ctx.author.id)
            view=views.Public(self,m.id)
            try:
                file=await self.card(m,state.get("style",{}),engine.visible(data,state.get("hidden",[])),{})
                await ctx.send(file=file,view=view)
            except Exception:
                log.exception("Couldn't display the full card")
                await ctx.send(f"{discord.utils.escape_markdown(m.display_name)} | {data['Badges']} badges. Open Games for stats.",
                               view=view,allowed_mentions=discord.AllowedMentions.none())

    @wprofile.command(name="settings")
    @commands.admin_or_permissions(manage_guild=True)
    async def settings(self,ctx):
        """Manage custom images and text in this server."""
        await ctx.send("Wonderland Profile settings",view=views.Admin(self,ctx.author.id,await self.config.guild(ctx.guild).all()))
