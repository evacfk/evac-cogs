import asyncio
import hashlib
import logging
import random
import weakref
import time
from io import BytesIO
from pathlib import Path

import discord
from redbot.core import Config,commands
from redbot.core.data_manager import cog_data_path
from . import engine, media, providers, renderer, views
from .profile_route import ProfileRoute

log=logging.getLogger("red.wonderlandprofile")
COG_VERSION="1.10.0"


class WonderlandProfile(commands.Cog):
    """Your Wonderland card and personal profile studio."""
    def __init__(self,bot):
        self.bot=bot
        self.config=Config.get_conf(self,identifier=0x575046313030,force_registration=True)
        self.config.register_member(profile={}, achievements=[], reminded_at=0)
        self.config.register_guild(uploads=True, custom_text=True, levelup_channel=None, default_profile=False, profile_roles={}, roles_channel=None)
        self.live=weakref.WeakSet()
        self.locks=weakref.WeakValueDictionary()
        self.workers=asyncio.Semaphore(3)
        self.role_emoji_cache = {}
        self.chat_uploads = set()
        self.profile_route = ProfileRoute(self)

    async def cog_load(self):
        self.bot.add_dynamic_items(views.OpenProfile)
        await asyncio.to_thread(renderer.discover_fonts,self.bot.get_cog("LevelUp"))
        self.profile_route.install()

    def cog_unload(self):
        self.profile_route.uninstall()
        self.bot.remove_dynamic_items(views.OpenProfile)
        for v in list(self.live):
            v.stop()

    @commands.Cog.listener()
    async def on_cog_add(self, cog):
        if cog is self.bot.get_cog("LevelUp"):
            self.profile_route.install()

    @commands.Cog.listener()
    async def on_cog_remove(self, cog):
        if getattr(cog, "qualified_name", None) == "LevelUp" and self.bot.get_cog("LevelUp") is None:
            self.profile_route.uninstall()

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

    async def appearance_art(self, m, style, images, uploads, art_cache=None):
        """Load the avatar and permitted background for either card format."""
        async def read(asset):
            key = str(asset)
            if art_cache is not None and key in art_cache:
                return art_cache[key]
            try:
                raw = await asyncio.wait_for(asset.with_static_format("png").with_size(512).read(), 4)
            except Exception:
                return None
            if art_cache is not None:
                if len(art_cache) >= 4:
                    art_cache.pop(next(iter(art_cache)))
                art_cache[key] = raw
            return raw
        av=await read(m.avatar or m.default_avatar if style.get("global") else m.display_avatar)
        bg=style.get("background")
        raw=None
        if bg=="upload" and uploads:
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
        return av, raw

    async def role_emoji_art(self, emoji):
        if not emoji:
            return None
        if emoji not in self.role_emoji_cache:
            result = await media.role_emoji_art(emoji)
            if result is not None:
                if len(self.role_emoji_cache) >= 80:
                    self.role_emoji_cache.pop(next(iter(self.role_emoji_cache)))
                self.role_emoji_cache[emoji] = result
            return result
        return self.role_emoji_cache[emoji]

    async def card(self,m,style,data,images, *, preview=False, art_cache=None):
        async with self.workers:
            settings=await self.config.guild(m.guild).all()
            style = engine.title_style(style, data["_owned"])
            if not settings["custom_text"]:
                for key in ("title","bio"):
                    style.pop(key,None)
            av, raw = await self.appearance_art(m, style, images, settings["uploads"], art_cache)
            pins = engine.showcase_pins(style, data)
            pinned = [key for key in pins if key is not None]
            data = dict(data, _emoji_art=dict(zip(pinned, await asyncio.gather(*(
                self.role_emoji_art(engine.badge_identity(key, data)[1]) for key in pinned
            )), strict=True)))
            title = engine.equipped_title(style, data)
            if title:
                data["_title_art"] = await self.role_emoji_art(title[2])
            if not engine.frame_allowed(style.get("frame"), data):
                style.pop("frame",None)
            name=m.name if style.get("username") else m.display_name
            joined=m.joined_at.strftime("%b %Y") if m.joined_at else "Unknown"
            signature = providers.signature(data, style.get("signature"))
            featured = None
            if signature and style.get("layout") == "Collector":
                card_id, card_name = signature
                quality = data.get("_card_quality", {}).get(card_id, ("", 0))
                featured = (card_name, await providers.artwork(self.bot, m, card_id), quality)
            result = await asyncio.to_thread(
                renderer.draw, style, data, name, joined, av, raw, pins, featured, preview=preview
            )
            filename = "wonderland-preview.jpg" if preview else "wonderland.png"
            return discord.File(BytesIO(result), filename=filename)

    async def archive_achievements(self, member, data, *, legacy=None):
        return await self.archive_member(member.guild.id, member.id, data, legacy=legacy)

    async def archive_member(self, guild_id, user_id, data, *, legacy=None):
        lock = self.locks.setdefault((guild_id, user_id), asyncio.Lock())
        async with lock:
            stored = self.config.member_from_ids(guild_id, user_id)
            if legacy is None:
                legacy = (await stored.profile()).get("earned", [])
            saved = await stored.achievements()
            owned = engine.earned(data, set(saved) | set(legacy))
            if owned != saved:
                await stored.achievements.set(owned)
            return owned

    async def remind(self, interaction, data):
        status = data.get("_completion")
        if not status or all(status[:2]):
            return
        member = interaction.user
        field = self.config.member(member).reminded_at
        lock = self.locks.setdefault((member.guild.id, member.id), asyncio.Lock())
        async with lock:
            now = int(time.time())
            if now - await field() < 72 * 3600:
                return
            await field.set(now)
        await interaction.followup.send(views.setup_hint(data), ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none())

    async def update_completion(self, member, style, data):
        settings = await self.config.guild(member.guild).all()
        rules = settings.get("profile_roles", {})
        data["_roles_channel"] = settings.get("roles_channel")
        if rules:
            current = member.guild.get_member(member.id)
            roles = [r.id for r in current.roles] if current else []
            data["_completion"] = engine.completion(rules, roles, style, data["_owned"]) if current else None
        else:
            data.pop("_completion", None)

    async def details(self, m, state, *, archive=False):
        data = await providers.snapshot(self.bot, m)
        legacy = state.get("earned", [])
        if archive and not getattr(m, "bot", False):
            owned = await self.archive_achievements(m, data, legacy=legacy)
        else:
            saved = await self.config.member(m).achievements()
            owned = engine.earned(data, set(saved) | set(legacy))
        data["_owned"] = owned
        data["Badges"] = len(owned)
        await self.update_completion(m, state.get("style", {}), data)
        birthday = await providers.birthday(self.bot, m)
        if birthday:
            data["Birthday"] = birthday
        return data

    async def profile_payload(self, member, viewer):
        state = await self.config.member(member).profile()
        if member.id == viewer.id and not state:
            return {"content": "Review who can see your stats before posting your first card.",
                    "view": views.PrivacyPreview(self, member.id)}
        data = await self.details(member, state, archive=member.id == viewer.id)
        view = views.Public(self, member.id)
        try:
            file = await self.card(member, state.get("style", {}),
                                   engine.visible(data, views.hidden_sections(state)), {})
        except (OSError, ValueError, discord.HTTPException):
            log.exception("Couldn't display the full card")
            name = discord.utils.escape_markdown(member.display_name)
            return {"content": f"{name} | {data['Badges']} badges. Open Games for stats.",
                    "view": view, "allowed_mentions": discord.AllowedMentions.none()}
        return {"file": file, "view": view}

    @commands.group(name="wprofile", invoke_without_command=True)
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def wprofile(self, ctx, *, member: discord.Member = None):
        """Show your Wonderland profile or another member's card."""
        async with ctx.typing():
            await ctx.send(**await self.profile_payload(member or ctx.author, ctx.author))

    @wprofile.command(name="route")
    @commands.guild_only()
    @commands.is_owner()
    async def profile_default(self, ctx, setting: str | None = None):
        """Check or switch what .profile and /profile open in this server."""
        config = self.config.guild(ctx.guild).default_profile
        if setting is None:
            current = "Wonderland Profile" if await config() else "the original profile"
            await ctx.send(f"`.profile` and `/profile` are set to open {current}.")
            return
        setting = setting.casefold()
        if setting not in ("on", "off"):
            raise commands.BadArgument("Choose on or off.")
        if setting == "on" and not self.profile_route.install():
            await ctx.send("Couldn't find the existing profile command to route. Check that its cog is loaded.")
            return
        await config.set(setting == "on")
        if setting == "on":
            await ctx.send("`.profile` and `/profile` now open Wonderland Profile here. "
                           "Use `.pf` for the original profile.")
        else:
            await ctx.send("`.profile` and `/profile` now use the original profile here.")

    @wprofile.command(name="settings")
    @commands.admin_or_permissions(manage_guild=True)
    async def settings(self,ctx):
        """Manage custom images, text and profile roles in this server."""
        state = await self.config.guild(ctx.guild).all()
        controls = {key: state[key] for key in ("uploads", "custom_text")}
        await ctx.send("Wonderland Profile settings", view=views.Admin(self, ctx.author.id, controls, state.get("roles_channel")))

    async def member_title_data(self, member, state, roles):
        saved = await self.config.member(member).achievements()
        data = {"_roles": roles}
        data["_owned"] = engine.earned(data, set(saved) | set(state.get("earned", [])))
        await self.update_completion(member, state.get("style", {}), data)
        return data

    async def get_member_title(self, member):
        """Return an opted-in title for another Hana cog's personal reply."""
        state = await self.config.member(member).profile()
        roles = providers.level_roles(self.bot.get_cog("LevelUp"), member)
        data = await self.member_title_data(member, state, roles)
        return engine.spoken_title(state.get("style", {}), data)

    async def levelup_banner(self, member, level, *, preview=False):
        state = await self.config.member(member).profile()
        style = state.get("style", {}).copy()
        rank = None
        if "LevelUp" not in state.get("hidden", []):
            stats = providers.level(self.bot.get_cog("LevelUp"), member)
            rank = stats.get("Rank")
        if not preview and "LevelUp" in state.get("hidden", []):
            return None, None

        name = member.name if style.get("username") else member.display_name
        roles = providers.level_roles(self.bot.get_cog("LevelUp"), member)
        title_data = await self.member_title_data(member, state, roles)
        spoken = engine.spoken_title(style, title_data)
        title = engine.equipped_title(style, title_data) if spoken else None
        rank_line, badge = engine.banner_lines(level, rank, roles)
        description = f"{spoken} {name} reached Level {level:,}" if spoken else f"{name} reached Level {level:,}"
        if rank_line:
            description += f" · {rank_line}"
        if badge:
            _, (_, emoji) = engine.banner_role(level, roles)
            description += f" · {emoji} {badge}"
        path = engine.banner_path(level, roles)
        if path:
            description += f" · {path}"
        async with self.workers:
            try:
                uploads = await self.config.guild(member.guild).uploads()
                avatar, art = await self.appearance_art(member, style, {}, uploads)
                emoji_art = await self.role_emoji_art(emoji) if badge else None
                title_art = await self.role_emoji_art(title[2]) if title else None
                raw, extension = await asyncio.to_thread(
                    renderer.levelup_attachment, style, name, level, rank, avatar, art,
                    roles, emoji_art, gif_limit=getattr(member.guild, "filesize_limit", 8_000_000),
                    title=(*title, title_art) if title else None,
                )
            except (OSError, ValueError, discord.HTTPException):
                log.warning("Could not render a Wonderland level-up banner", exc_info=True)
                return description, None
        return description, discord.File(BytesIO(raw), filename=f"wonderland-level-up.{extension}",
                                         description=description[:1024])

    @commands.Cog.listener()
    async def on_wonderland_badge_progress(self, guild_id, user_id, metrics):
        """Archive a committed snapshot without looking the member up again."""
        await self.archive_member(guild_id, user_id, metrics)

    @commands.Cog.listener()
    async def on_member_levelup(self, *, guild, member, new_level, channel=None, message=None):
        """Consume Vrt-Cogs LevelUp's public level-up event."""
        if member.bot or not isinstance(new_level, int) or new_level < 1:
            return
        try:
            roles = providers.level_roles(self.bot.get_cog("LevelUp"), member)
            await self.archive_achievements(member, {"Level": new_level, "_roles": roles})
        except Exception:
            log.exception("Could not save level %s badges for member %s in guild %s",
                          new_level, member.id, guild.id)

        channel_id = await self.config.guild(guild).levelup_channel()
        if channel_id is None:
            return
        target = guild.get_channel(channel_id)
        if target is None:
            return
        conf, profile = providers.existing(self.bot.get_cog("LevelUp"), member)
        if profile is None or getattr(profile, "ignore_level_up_notification", False):
            return
        try:
            description, banner = await self.levelup_banner(member, new_level)
            if description is None:
                return
            mentions = discord.AllowedMentions.none()
            view = discord.ui.View(timeout=None)
            view.add_item(views.OpenProfile(member.id))
            if banner and target.permissions_for(guild.me).attach_files:
                await target.send(file=banner, view=view, allowed_mentions=mentions)
            else:
                if banner:
                    banner.close()
                await target.send(discord.utils.escape_markdown(description), view=view, allowed_mentions=mentions)
        except discord.HTTPException:
            log.warning("Could not post a Wonderland level-up in guild %s", guild.id, exc_info=True)

    @wprofile.group(name="levelups", invoke_without_command=True)
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def levelups(self, ctx, destination: discord.TextChannel | str | None = None):
        """Set the banner channel, use off to disable, or omit it to check."""
        setting = self.config.guild(ctx.guild).levelup_channel
        if destination is None:
            channel_id = await setting()
            await ctx.send(f"Wonderland level-up banners post in <#{channel_id}>."
                           if channel_id else "Wonderland level-up banners are off.",
                           allowed_mentions=discord.AllowedMentions.none())
            return
        if isinstance(destination, str):
            if destination.lower() != "off":
                raise commands.BadArgument("Mention a text channel or use off.")
            await setting.clear()
            await ctx.send("Wonderland level-up banners are off.")
            return
        permissions = destination.permissions_for(ctx.me)
        if not permissions.send_messages or not permissions.attach_files:
            await ctx.send("Hana needs Send Messages and Attach Files in that channel.")
            return
        await setting.set(destination.id)
        await ctx.send(f"Wonderland level-up banners will post in {destination.mention}.",
                       allowed_mentions=discord.AllowedMentions.none())

    @levelups.command(name="preview")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def levelup_preview(self, ctx, member: discord.Member | None = None, level: int | None = None):
        """Preview a member's next level or a specific level without awarding XP."""
        member = member or ctx.author
        if level is None:
            _, profile = providers.existing(self.bot.get_cog("LevelUp"), member)
            level = getattr(profile, "level", 0) + 1
        if level < 1:
            raise commands.BadArgument("Choose a level of 1 or higher.")
        description, banner = await self.levelup_banner(member, level, preview=True)
        if banner:
            await ctx.send("Level-up preview. No XP awarded.", file=banner)
        else:
            await ctx.send("Level-up preview · " + discord.utils.escape_markdown(description),
                           allowed_mentions=discord.AllowedMentions.none())
