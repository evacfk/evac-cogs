"""Short-lived views. Every visitor gets their own pages and editor."""
import asyncio
from copy import deepcopy
from io import BytesIO
import hashlib
import logging
import random
from uuid import uuid4

import discord

from . import engine as e, media, providers, renderer

log=logging.getLogger("red.wonderlandprofile")


async def fail(i,error):
    if isinstance(error,ValueError):
        msg=str(error)[:250]
    else:
        log.error("Interaction failed",exc_info=error)
        msg="Couldn't finish that action. Try another image or reopen your profile."
    send=i.followup.send if i.response.is_done() else i.response.send_message
    await send(msg,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())


class Panel(discord.ui.View):
    def __init__(self,cog,owner=None):
        super().__init__(timeout=600)
        self.cog=cog
        self.owner=owner
        self.lock=asyncio.Lock()
        cog.live.add(self)

    async def interaction_check(self,i):
        if self.owner and self.owner!=i.user.id:
            await i.response.send_message("Open your own profile to edit it.",ephemeral=True)
            return False
        return True

    async def on_error(self,i,error,item):
        await fail(i,error)

    def button(self,label,action,row=0,style=discord.ButtonStyle.secondary, *, emoji=None, disabled=False):
        namespace = getattr(self, "control_namespace", None)
        custom_id = f"{namespace}:button:{label}" if namespace else None
        b=discord.ui.Button(label=label,row=row,style=style,emoji=emoji,disabled=disabled,custom_id=custom_id)
        async def click(i):
            await action(i,label)
        b.callback=click
        self.add_item(b)

    def select(self,label,values,action,row=0,count=1, *, descriptions=None, control_key=None, display=None):
        options = [discord.SelectOption(label=str(display(value) if display else value)[:90], value=str(index),
                                        description=descriptions.get(value) if descriptions else None)
                   for index, value in enumerate(values)]
        if not options:
            return
        namespace = getattr(self, "control_namespace", None)
        custom_id = f"{namespace}:select:{row}:{control_key or label}" if namespace else None
        menu = discord.ui.Select(placeholder=label, options=options, row=row, max_values=min(count, len(values)),
                                 **({"custom_id": custom_id} if custom_id else {}))
        async def choose(i):
            selected=[values[int(j)] for j in i.data["values"]]
            await action(i,selected[0] if count==1 else selected)
        menu.callback=choose
        self.add_item(menu)


class RoleSettings(Panel):
    groups = {"age": "Four adult age ranges", "restricted": "Under 18 / restricted",
              "region": "Regions", "optional": "Optional roles for bonus points"}

    def __init__(self, cog, owner, rules):
        super().__init__(cog, owner)
        self.original = rules
        self.rules = deepcopy(rules)
        for row, (key, label) in enumerate(self.groups.items()):
            menu = discord.ui.RoleSelect(
                placeholder=label, row=row, min_values=0, max_values=4 if key == "age" else 25,
                default_values=[discord.Object(id=r, type=discord.Role) for r in rules.get(key, [])])

            async def choose(i, group=key):
                self.rules[group] = [int(v) for v in i.data["values"]]
                await i.response.edit_message(content=self.summary())

            menu.callback = choose
            self.add_item(menu)
        self.button("Save roles", self.save, 4, discord.ButtonStyle.success)
        self.button("Staff report", self.report, 4)

    def summary(self):
        lines = ["**Profile roles** · Choose each group, then save. Only existing roles are read."]
        for key, label in self.groups.items():
            roles = self.rules.get(key, [])
            lines.append(f"{label} · " + (" ".join(f"<@&{r}>" for r in roles) or "None"))
        return "\n".join(lines)[:1950]

    async def save(self, i, label):
        if len(self.rules.get("age", [])) != 4 or not all(self.rules.get(k) for k in ("restricted", "region")):
            raise ValueError("Select four adult age ranges, the restricted role and at least one region.")
        ids = [r for key in self.groups for r in self.rules.get(key, [])]
        if len(set(ids)) != len(ids) or any(r == i.guild.id or not i.guild.get_role(r) for r in ids):
            raise ValueError("Choose existing roles in only one group each. Exclude @everyone.")
        field = self.cog.config.guild(i.guild).profile_roles
        lock = self.cog.locks.setdefault((i.guild.id, "profile_roles"), asyncio.Lock())
        async with lock:
            if await field() != self.original:
                raise ValueError("Settings changed. Reopen the panel.")
            await field.set(self.rules)
        self.stop()
        await i.response.edit_message(content="Saved. New profile views use these roles.", view=None)

    async def report(self, i, label):
        await i.response.defer(ephemeral=True, thinking=True)
        rules = await self.cog.config.guild(i.guild).profile_roles()
        if not rules:
            raise ValueError("Save the role groups first.")
        missing = []
        complete = 0
        for member in i.guild.members:
            if member.bot:
                continue
            status = e.completion(rules, (r.id for r in member.roles), {}, [])
            if status is None:
                continue
            age, region, _ = status
            if age and region:
                complete += 1
            else:
                checks = [k for k, ok in (("age", age), ("region", region)) if not ok]
                missing.append(f"{member.id}  {member}  {' + '.join(checks)}")
        files = []
        if missing:
            files.append(discord.File(BytesIO("\n".join(missing).encode()), filename="check-roles.txt"))
        await i.edit_original_response(content=f"Saved groups · {complete} complete · {len(missing)} to review. "
                                       "Cached members only. Bots and restricted members excluded.", attachments=files)


def setup_hint(data):
    age, region, _ = data["_completion"]
    needed = " and ".join(name for name, ok in (("one age range", age), ("a region", region)) if not ok)
    channel = data.get("_roles_channel")
    destination = f"<#{channel}>" if channel else "the server role menu"
    return f"Finish your profile by selecting {needed} in {destination}."


class Admin(Panel):
    def __init__(self,cog,owner,state,channel=None):
        self.channel = channel
        super().__init__(cog,owner)
        self.state=state
        self.build()

    def build(self):
        self.clear_items()
        for k,v in self.state.items():
            self.button(k+" "+("on" if v else "off"),self.toggle)

        self.button("Profile roles", self.roles)
        picker = discord.ui.ChannelSelect(
            placeholder="Role menu channel for private reminders (optional)", row=1,
            channel_types=[discord.ChannelType.text], min_values=0, max_values=1,
            default_values=[discord.Object(id=self.channel, type=discord.TextChannel)] if self.channel else [])
        picker.callback = self.channel_selected
        self.add_item(picker)

    async def channel_selected(self, i):
        self.channel = next((int(v) for v in i.data["values"]), None)
        await self.cog.config.guild(i.guild).roles_channel.set(self.channel)
        self.build()
        await i.response.edit_message(view=self)

    async def roles(self, i, label):
        rules = await self.cog.config.guild(i.guild).profile_roles()
        panel = RoleSettings(self.cog, self.owner, rules)
        await i.response.send_message(panel.summary(), view=panel, ephemeral=True)

    async def toggle(self,i,label):
        k=label.split()[0]
        self.state[k]=not self.state[k]
        await self.cog.config.guild(i.guild).get_attr(k).set(self.state[k])
        self.build()
        await i.response.edit_message(view=self)


TABS = {"Achievements": "🏅", "Collections": "🃏", "Games": "🎮", "Seasons": "🌙"}
GAME_NAMES = {"Puzzle": "Puzzle", "DailyQuests": "Daily quests", "Duel": "Duels",
              "MinigameHub": "Minigames", "WonderPet": "WonderPet", "BumpReward": "Server bumps",
              "HungerGames": "Hunger Games", "Verdict": "Verdict", "Casino": "Casino"}


PRIVATE_STATS = {"Bank": "Wondercoins", "Casino": "casino stats", "Duel": "duel stats",
                 "LevelUp": "level and activity", "Birthday": "birthday"}


def hidden_sections(state):
    # Existing saved looks have already had access to the Privacy tab.
    defaults = [] if state else [key for key in PRIVATE_STATS if key != "Birthday"]
    hidden = list(state.get("hidden", defaults))
    if not state.get("show_birthday", True) and "Birthday" not in hidden:
        hidden.append("Birthday")
    return hidden


class PrivacyPreview(Panel):
    def __init__(self, cog, owner):
        super().__init__(cog, owner)
        self.button("Review privacy privately", self.open, emoji="🔒")

    async def open(self, interaction, label):
        await interaction.response.defer(ephemeral=True, thinking=True)
        member = interaction.user
        state = await self.cog.config.member(member).profile()
        data = await self.cog.details(member, state, archive=True)
        studio = Studio(self.cog, member, state, data)
        studio.tab = "Privacy"
        studio.notice = "Choose which stats to share, then Save. Open .wprofile again to post your card."
        await studio.refresh(interaction)


class OpenProfile(discord.ui.DynamicItem[discord.ui.Button], template=r"wprofile:open:(?P<uid>[0-9]+)"):
    """Restore the banner button from its member ID after a reload."""

    def __init__(self, uid):
        super().__init__(discord.ui.Button(label="Open profile", emoji="🪪", custom_id=f"wprofile:open:{uid}"))
        self.uid = uid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["uid"]))

    async def callback(self, interaction):
        cog = interaction.client.get_cog("WonderlandProfile")
        member = interaction.guild.get_member(self.uid) if interaction.guild else None
        if not cog or not member:
            await interaction.response.send_message("That server profile is unavailable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        state = await cog.config.member(member).profile()
        data = await cog.details(member, state)
        data = e.visible(data, hidden_sections(state))
        try:
            card = await cog.card(member, state.get("style", {}), data, {}, preview=True)
        except (OSError, ValueError, discord.HTTPException):
            await interaction.edit_original_response(content="Couldn't render the card. The detail tabs are available.",
                                                     view=Public(cog, member.id))
        else:
            await interaction.edit_original_response(attachments=[card], view=Public(cog, member.id))


class Public(Panel):
    def __init__(self,cog,uid):
        super().__init__(cog)
        self.uid=uid
        for label, emoji in {**TABS, "Customize": "🎨"}.items():
            self.button(label, self.open, emoji=emoji,
                        style=discord.ButtonStyle.primary if label=="Customize" else discord.ButtonStyle.secondary)

    async def open(self,i,label):
        m=i.guild.get_member(self.uid)
        if not m:
            raise ValueError("Run .wprofile to customize your own card.")
        await i.response.defer(ephemeral=True,thinking=True)
        state=await self.cog.config.member(m).profile()
        data=await self.cog.details(m,state,archive=m.id == i.user.id)
        if label=="Customize" and self.uid!=i.user.id:
            if not state.get("sharing"):
                raise ValueError("Only the owner can edit this card. Open .wprofile to edit yours.")
            source=e.shared_style(state.get("style",{}))
            m=i.user
            state=await self.cog.config.member(m).profile()
            editor=Studio(self.cog,m,state,await self.cog.details(m,state,archive=True))
            editor.undo.append(editor.style)
            editor.style={**{k:v for k,v in editor.style.items() if k in ("bio","title","earned_title","title_in_replies","pins","signature","slots","frame")},**source}
            editor.notice="Shared theme on your own profile. Save to apply or Cancel to discard."
            return await editor.refresh(i)
        if label=="Customize":
            await asyncio.to_thread(renderer.discover_fonts,self.cog.bot.get_cog("LevelUp"))
            editor=Studio(self.cog,m,state,data)
            return await editor.refresh(i)
        if self.uid!=i.user.id:
            data=e.visible(data,hidden_sections(state))
        browser = Browser(self.cog, i.user.id, m, data, state.get("style", {}), label)
        await browser.render(i)
        if m.id == i.user.id:
            await self.cog.remind(i, data)


class Browser(Panel):
    """Swap tabs in a single private message with artwork and readable stats."""
    def __init__(self, cog, viewer, member, data, style, tab):
        super().__init__(cog, viewer)
        self.data = data
        self.owned = data["_owned"]
        self.page = 0
        self.mode = "All"
        self.member = member
        self.style = style
        self.tab = tab
        self.game = None
        self.gallery = None
        self.gallery_read = False
        self.seasons = None
        self.games = [key for key in GAME_NAMES if data["_groups"].get(key)]

    def build(self):
        self.clear_items()
        for tab, emoji in TABS.items():
            active = tab == self.tab
            self.button(tab, self.open_tab, emoji=emoji, disabled=active,
                        style=discord.ButtonStyle.primary if active else discord.ButtonStyle.secondary)
        if self.tab == "Achievements":
            self.select(f"Filter · {self.mode}", ["All", "Earned", "In progress", "Epic", "Legendary"],
                        self.navigate, 1)
            for label in ("Previous", "Next"):
                self.button(label, self.navigate, 2)
        elif self.tab == "Games":
            self.select(GAME_NAMES.get(self.game, "Choose a game"), [GAME_NAMES[k] for k in self.games],
                        self.select_game, 1)

    async def open_tab(self, interaction, tab):
        await interaction.response.defer()
        async with self.lock:
            self.tab = tab
            await self.render(interaction)

    async def select_game(self, interaction, label):
        await interaction.response.defer()
        async with self.lock:
            self.game = next(key for key in self.games if GAME_NAMES[key] == label)
            await self.render(interaction)

    async def navigate(self, interaction, label):
        await interaction.response.defer()
        async with self.lock:
            if label in ("Previous", "Next"):
                self.page += 1 if label == "Next" else -1
            else:
                self.mode = label
                self.page = 0
            await self.render(interaction)

    def achievement_embed(self):
        rules = e.achievement_rules(self.data, self.owned)
        rows=[n for n in e.order(self.data,self.owned) if self.mode in
              ("All",rules[n].rarity,"Earned" if n in self.owned else "In progress")]
        total=max(1,(len(rows)+5)//6)
        self.page%=total
        card=discord.Embed(title=f"Achievements   {len(self.owned)}/{len(rules)}  ({len(self.owned)/len(rules):.0%})",color=0xfbc572)
        if self.mode in ("All", "In progress"):
            upcoming = e.next_badges(self.data, self.owned)[:3]
            if upcoming:
                card.description = "**Closest unlocks**\n" + "\n".join(
                    f"• **{e.badge_identity(name, self.data)[0]}** · {e.badge_requirement(name, self.data)}" for name in upcoming)
        if not rows:
            card.description = "No badges match this filter."
        for name in rows[self.page*6:self.page*6+6]:
            rule=rules[name]
            metric=self.data.get(rule.metric)
            status = ("✓ Earned" if name in self.owned else
                      ("Progress unavailable" if metric is None else f"{metric:,} / {rule.target:,}"))
            if metric is not None and name not in self.owned:
                fill = round(10 * min(1, max(0, metric / rule.target)))
                status += "\n`" + "━" * fill + "─" * (10-fill) + "`"
            credit, emoji = e.badge_identity(name, self.data)
            card.add_field(name=f"{emoji} {credit} / {rule.rarity}".strip(),value=f"{e.badge_requirement(name, self.data)}\n{status}",inline=False)
        card.set_footer(text=f"{self.mode} · Page {self.page+1}/{total} · Pin badges in Customize")
        return card
    async def render(self, interaction):
        self.build()
        if self.tab == "Achievements":
            embed = self.achievement_embed()
        else:
            embed = discord.Embed(title=self.tab, color=0x98b8ff)
        embed.set_author(name=self.member.display_name, icon_url=self.member.display_avatar.url)
        if self.style.get("accent"):
            embed.colour = discord.Colour(int(self.style["accent"][1:], 16))
        attachments = []
        if self.tab == "Collections":
            row = self.data["_groups"].get("CardCollect", {})
            if row:
                have, total = (int(part) for part in row["Active set"].split("/"))
                fraction = have / total if total else 0
                fill = round(fraction * 12)
                embed.description = (
                    f"**Active collection · {have:,}/{total:,} ({fraction:.0%})**\n"
                    f"`{'━' * fill}{'─' * (12-fill)}`"
                )
                self.add_stats(embed, row, ["Unique cards", "Copies", "Sets", "Pull streak", "Holo", "Prismatic"])
                cards = row.get("_showcase", [])[:3]
                if cards:
                    qualities = row.get("_card_quality", {})
                    rows = []
                    for key, name in cards:
                        quality = e.card_quality_label(qualities.get(key, ("", 0)))
                        text = discord.utils.escape_markdown(name)
                        rows.append(f"{text} · **{quality}**" if quality else text)
                    embed.add_field(name="Showcase", value="\n".join(rows)[:1024], inline=False)
                    if not self.gallery_read:
                        art = await asyncio.gather(*(providers.artwork(self.cog.bot, self.member, key) for key, _ in cards))
                        self.gallery = await asyncio.to_thread(
                            renderer.showcase_sheet,
                            [(name, raw, qualities.get(key, ("", 0)))
                             for (key, name), raw in zip(cards, art, strict=True)],
                        )
                        self.gallery_read = True
                    if self.gallery:
                        attachments.append(discord.File(BytesIO(self.gallery), filename="showcase.png"))
                        embed.set_image(url="attachment://showcase.png")
            else:
                embed.description = "CardCollect data is unavailable."
        elif self.tab == "Games":
            if self.games:
                key = self.game or self.games[0]
                embed.title = GAME_NAMES[key]
                self.add_stats(embed, self.data["_groups"][key])
            else:
                embed.description = "Game stats are unavailable."
        elif self.tab == "Seasons":
            if self.seasons is None:
                self.seasons = await season_history(self.cog.bot.get_cog("Puzzle"), self.member)
            embed.title = "Puzzle season history"
            embed.description = ("Monthly Puzzle results (Pacific time). See Games > Puzzle for lifetime totals."
                                 if self.seasons else "No monthly Puzzle results yet. See Games > Puzzle for lifetime totals.")
            if self.seasons is None:
                embed.description = "Season history is temporarily unavailable. Reopen Seasons to retry."
            for month, row in self.seasons or []:
                embed.add_field(name=month, value=(f"**{row.get('points', 0):,} points** · "
                                f"{row.get('pieces_collected', 0):,} pieces · {row.get('puzzles_won', 0):,} wins"),
                                inline=False)
        await interaction.edit_original_response(embed=embed, view=self, attachments=attachments,
                                                 allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    def add_stats(embed, row, keys=None):
        for key in keys or [k for k in row if not k.startswith("_")]:
            value = row.get(key)
            if value is not None:
                embed.add_field(name=key[:256], value=(f"{value:,}" if isinstance(value, (int, float)) else str(value))[:180], inline=True)


COLORS=["name","titlecolor","stats","labels","accent","bar","border"]
FORMS={
    "Identity":{"title":32,"bio":68},
    "Text colors":dict.fromkeys(COLORS[:4],"color"),
    "Detail colors":dict.fromkeys(COLORS[4:],"color"),
    "Gradient":{"top":"color","bottom":"color"},
    "Position":{"zoom":(100,250),"x":(0,100),"y":(0,100),"size":(130,220)},
    "Lighting":{"shade":(0,100),"blur":(0,100),"brightness":(20,180),"contrast":(20,180),"saturation":(0,200)},
    "Text size":{"scale":(80,115),"outline":(0,5)},
    "Image link":{"url":1000},
}


class Form(discord.ui.Modal):
    def __init__(self,studio,label):
        super().__init__(title=label,timeout=300)
        self.studio=studio
        studio.cog.live.add(self)
        self.boxes={}
        if label=="Upload":
            if not hasattr(discord.ui,"FileUpload"):
                raise ValueError("Use Image link on this bot version.")
            self.upload=discord.ui.FileUpload(min_values=1,max_values=1)
            self.add_item(discord.ui.Label(text="Your image, up to 5 MB",component=self.upload))
        for k,kind in FORMS.get(label,{}).items():
            hint=f" ({kind[0]}-{kind[1]})" if isinstance(kind,tuple) else (" (#hex or blank for auto)" if kind=="color" else "")
            box=discord.ui.TextInput(label=k.title()+hint,default=str(studio.style.get(k,"")),required=False,max_length=kind if isinstance(kind,int) else 24)
            self.boxes[k]=box
            self.add_item(box)

    async def on_error(self,i,error):
        await fail(i,error)

    async def on_submit(self,i):
        if self.studio.is_finished() or i.user.id!=self.studio.owner:
            raise ValueError("Reopen Customize.")
        await self.studio.change(i,self.title,{k:b.value.strip() for k,b in self.boxes.items()},
                                 self.upload.values[0] if self.title=="Upload" else None)


class Studio(Panel):
    def __init__(self,cog,m,state,data):
        super().__init__(cog,m.id)
        self.member=m
        self.original=state
        self.data=data
        self.style = e.title_style(state.get("style", {}), data["_owned"])
        self.badge_page = 0
        self.badge_slot = 0
        self.title_page = 0
        self.hidden = list(hidden_sections(state))
        self.sharing=state.get("sharing",False)
        self.presets=deepcopy(state.get("presets",{}))
        self.undo=[]
        self.redo=[]
        self.images={}
        self.art_cache = {}
        self.control_namespace = uuid4().hex[:16]
        self.fontpage=0
        self.tab="Background"
        self.notice=""

    def build(self):
        self.clear_items()
        self.select("Studio / "+self.tab,["Background","Adjust","Colors","Typography","Identity","Layout","Statistics","Showcase","Featured card","Rewards","Looks","Privacy"],self.switch,control_key="studio-tab")
        def choices(key,label,items,row=1,count=1, *, display=None):
            async def choose(i,value):
                await self.change(i,key,value)
            self.select(label,items,choose,row,count,display=display)
        def buttons(names,row):
            for n in names:
                self.button(n,self.click,row)
        if self.tab=="Background":
            choices("scene","Warm and green landscapes",e.SCENES[:20])
            choices("scene","Blue, pink and neutral landscapes",e.SCENES[20:],2)
            buttons(["Auto","Upload","Image link","Banner","Random"],3)
        elif self.tab=="Adjust":
            buttons(["Position","Lighting","Mirror","Gradient"],1)
            buttons(["Warm gallery","Cool gallery"],2)
        elif self.tab=="Colors":
            buttons(["Text colors","Detail colors","Avatar colors","Role color"],1)
        elif self.tab=="Typography":
            start=self.fontpage*25
            choices("font","Name font",list(renderer.FONTS)[start:start+25])
            choices("statsfont","Statistics font",list(renderer.FONTS)[start:start+25],2)
            buttons(["Font samples","Next fonts","Match title"],3)
        elif self.tab=="Identity":
            buttons(["Identity","Use username","Global avatar","Text size"],1)
            choices("shape","Avatar shape",["Circle","Square","Rounded","Hexagon"],2)
            buttons(["Move avatar"],3)
        elif self.tab=="Layout":
            choices("layout","Card layout",e.LAYOUTS)
            buttons(["Import old profile","Randomize","Reset"],2)
        elif self.tab=="Statistics":
            choices("slots","Choose up to four statistics",e.STATS,1,4,display=e.stat_label)
        elif self.tab == "Showcase":
            badges = self.data["_owned"]
            slots = self.badge_positions()
            if self.badge_slot >= len(slots):
                self.badge_slot = 0
            selected = self.badge_slot
            for index, position in enumerate(slots):
                self.button(f"{position} badge", self.click, 1,
                            style=discord.ButtonStyle.primary if index == selected else discord.ButtonStyle.secondary)
            pins = e.saved_badge_slots(self.style, self.data)
            descriptions = {None: "Leave only this position empty."}
            for name in badges:
                marker = "Pinned · " if name in pins else ""
                descriptions[name] = (marker + e.badge_requirement(name, self.data))[:100]

            async def pin(interaction, name):
                await self.change(interaction, "replace_badge", (selected, name))

            start = self.badge_page * 24
            self.select(f"Choose the {slots[selected].lower()} badge",
                        [None, *badges[start:start + 24]], pin, 2, descriptions=descriptions,
                        control_key=f"badge-{selected}-page-{self.badge_page}",
                        display=lambda key: e.badge_identity(key, self.data)[0] if key else "Empty slot")
            labels = []
            if len(badges) > 24:
                labels.append("More badges")
            if "pins" in self.style:
                labels.append("Automatic badges")
                labels.append("Keep original tiers" if self.style.get("highest_pins") else "Use highest tiers")
            buttons(labels, 3)
        elif self.tab == "Featured card":
            entries = self.data.get("_showcase", [])
            if entries:
                labels = {f"{name[:68]} · #{card_id}": card_id for card_id, name in entries[:24]}
                async def pick_card(interaction, label):
                    await self.change(interaction, "signature", labels.get(label))
                self.select("Featured card for the left slot", ["None", *labels], pick_card, 1)
                if self.style.get("layout") != "Collector":
                    buttons(["Use Collector layout"], 2)
            else:
                buttons(["Add cards with .card showcase add"], 1)
        elif self.tab=="Rewards":
            frames = ["Default", *(name for name, key in e.FRAMES.items() if key in self.data["_owned"])]
            frame_details = {"Default": "Use the standard frame."}
            for name in frames[1:]:
                key = e.FRAMES[name]
                title, _ = e.badge_identity(key, self.data)
                frame_details[name] = f"{title} · {e.badge_requirement(key, self.data)}"[:100]

            if e.frame_allowed(e.LIVE_FRAME, self.data):
                frames.append(e.LIVE_FRAME)
                frame_details[e.LIVE_FRAME] = "Complete profile and three personalization points."

            async def equip_frame(interaction, frame):
                await self.change(interaction, "frame", frame)

            self.select("Unlocked frames", frames, equip_frame, 1, descriptions=frame_details)
            async def equip_title(interaction, key):
                await self.change(interaction, "earnedtitle", key)
            owned = e.available_titles(self.data)
            start = self.title_page * 24
            def title_label(key):
                title = e.equipped_title({"earned_title": key}, self.data)
                return f"{title[2]} {title[1]}" if title else "No title"

            self.select(f"Equip title · Page {self.title_page + 1}", [None, *owned[start:start + 24]],
                        equip_title, 2, display=title_label,
                        descriptions={None: "Show the Wonderland heading.",
                                      **{key: e.badge_requirement(key, self.data)[:100] for key in owned}})
            labels = ["Requirements"]
            if len(owned) > 24:
                labels.append("More titles")
            if self.style.get("earned_title"):
                labels.append("Card only" if self.style.get("title_in_replies", True) else "Use title in replies")
            buttons(labels, 3)
        elif self.tab=="Privacy":
            buttons([("Show " if key in self.hidden else "Hide ") + label
                     for key, label in PRIVATE_STATS.items()], 1)
            buttons(["Stop sharing" if self.sharing else "Share theme"],2)
        elif self.tab=="Looks":
            choices("preset","Save draft in slot",list("12345"))
            choices("load","Load a saved look",list(self.presets),2)
            choices("history","Restore a previous appearance",[str(j+1) for j in range(len(self.original.get("history",[])))],3)
        buttons(["Undo","Redo","Cancel"],4)
        self.button("Save",self.click,4,discord.ButtonStyle.success)
        if self.tab == "Showcase":
            self.button("Badge guide", self.click, 4, emoji="🏅")
        elif self.tab == "Background":
            self.button("Paste in chat", self.click, 4)

    def badge_positions(self):
        if self.style.get("layout") == "Collector" and providers.signature(self.data, self.style.get("signature")):
            return ("Middle", "Right")
        return ("Left", "Middle", "Right")

    def studio_text(self):
        bg = self.style.get("background", "auto")
        layout = self.style.get("layout", "Wonderland")
        text = f'**Profile Studio** / {layout} / {e.SCENES[bg] if isinstance(bg, int) else bg}'
        if self.tab == "Showcase":
            slots = self.badge_positions()
            badges = e.showcase_pins(self.style, self.data)
            labels = [(position, e.badge_identity(key, self.data)[0] if key else "Empty")
                      for position, key in zip(slots, badges)]
            if len(slots) == 2:
                labels.insert(0, ("Left", "Featured card"))
            text += "\n" + " · ".join(f"**{key}:** {discord.utils.escape_markdown(name)}" for key, name in labels)
            text += "\nChoose a position, then pick an earned badge or leave the slot empty."
        elif self.tab == "Featured card":
            featured = providers.signature(self.data, self.style.get("signature"))
            text += "\nShows a card from your Collections showcase in the left slot of the Collector layout."
            text += "\n" + (f"Selected: **{discord.utils.escape_markdown(featured[1])}**." if featured else "No card selected.")
            if layout != "Collector":
                text += " Switch to Collector to preview it."
        if self.tab == "Privacy":
            birthday = self.data.get("Birthday")
            visibility = "Hidden" if "Birthday" in self.hidden else "Visible (month and day only)"
            text += (f"\nBirthday · {birthday} · {visibility}. Save to apply."
                     if birthday else "\nNo birthday available. Set one with `.birthday set March 14`.")
        status = self.data.get("_completion")
        if status:
            age, region, points = status
            text += f"\n**Profile · {50 * (age + region)}%** · {'✓' if age else '○'} Age range · {'✓' if region else '○'} Region"
            if not (age and region):
                text += "\n" + setup_hint(self.data)
            elif self.tab == "Rewards":
                text += (f"\n**{points} personalization points** · Wonderland Muse title at 1 · Bloom frame at 3."
                         "\nEarn one per optional role, plus one each for a background, custom or earned title, and appearance changes. Muse cannot count toward its own unlock. "
                         "Perks pause if you no longer qualify.")
        return text + "\n" + (self.notice or "Private preview. Save to apply your look and keep earned badges.")

    async def refresh(self,i):
        if "_completion" in self.data:
            await self.cog.update_completion(self.member, self.style, self.data)
        self.build()
        text = self.studio_text()
        attachments = []
        try:
            file = await self.cog.card(self.member, self.style, e.visible(self.data, self.hidden),
                                       self.images, preview=True, art_cache=self.art_cache)
            attachments.append(file)
        except (OSError, ValueError, discord.HTTPException):
            log.warning("Profile Studio could not render a preview", exc_info=True)
            text += "\nThe preview couldn't load. Your draft is still intact. You can keep editing or save."
        await i.edit_original_response(content=text, attachments=attachments, view=self)

    async def editor_busy(self, interaction):
        if self.lock.locked():
            await interaction.response.send_message(
                "Still updating your preview. Try that again when the card refreshes.", ephemeral=True
            )
            return True
        return False

    async def switch(self,i,tab):
        if await self.editor_busy(i):
            return
        async with self.lock:
            self.tab=tab
            if tab == "Rewards" and "_completion" in self.data:
                await self.cog.update_completion(self.member, self.style, self.data)
            self.build()
            await i.response.edit_message(view=self, content=self.studio_text())

    async def paste_background(self, interaction):
        if await self.editor_busy(interaction):
            return
        if not await self.cog.config.guild(interaction.guild).uploads():
            raise ValueError("Custom uploads are disabled.")
        key = (interaction.user.id, interaction.channel_id)
        if key in self.cog.chat_uploads:
            raise ValueError("I'm already waiting for your image in this channel.")
        self.cog.chat_uploads.add(key)

        def check(message):
            return (message.author.id == key[0] and message.channel.id == key[1]
                    and bool(message.attachments))

        waiter = None
        try:
            await interaction.response.defer()
            waiter = asyncio.ensure_future(self.cog.bot.wait_for("message", check=check, timeout=90))
            await interaction.followup.send(
                "Paste an image into this channel and send it within 90 seconds. "
                "Anyone with channel access can see that message. I’ll load the first attachment "
                "into your private draft. Use Upload if you want to keep the image private.",
                ephemeral=True,
            )
            message = await waiter
            await self.change(interaction, "Upload", attachment=message.attachments[0], acknowledged=True)
        except TimeoutError:
            await interaction.followup.send("No image received. Try Paste in chat again.", ephemeral=True)
        finally:
            if waiter is not None:
                waiter.cancel()
            self.cog.chat_uploads.discard(key)

    async def click(self,i,label):
        if label == "Paste in chat":
            return await self.paste_background(i)
        if label == "Badge guide":
            await i.response.defer(ephemeral=True, thinking=True)
            browser = Browser(self.cog, self.owner, self.member, self.data, self.style, "Achievements")
            await browser.render(i)
            return
        if label == "Add cards with .card showcase add":
            return await i.response.send_message("Add a card to your CardCollect showcase, then reopen Customize.", ephemeral=True)
        if label == "Requirements":
            lines = []
            if self.data.get("_completion"):
                lines.append("**Bloom** · Complete profile and three current personalization points.")
            for frame, key in e.FRAMES.items():
                title, _ = e.badge_identity(key, self.data)
                lines.append(f"**{frame}** · {discord.utils.escape_markdown(title)} · {e.badge_requirement(key, self.data)}")
            return await i.response.send_message("\n".join(lines), ephemeral=True,
                                                 allowed_mentions=discord.AllowedMentions.none())
        if label in ("Left badge", "Middle badge", "Right badge"):
            if await self.editor_busy(i):
                return
            async with self.lock:
                self.badge_slot = self.badge_positions().index(label.removesuffix(" badge"))
                self.badge_page = 0
                self.build()
                return await i.response.edit_message(view=self, content=self.studio_text())
        if label == "More titles":
            if await self.editor_busy(i):
                return
            async with self.lock:
                pages = max(1, (len(e.available_titles(self.data)) + 23) // 24)
                self.title_page = (self.title_page + 1) % pages
                self.build()
                return await i.response.edit_message(view=self)
        if label == "More badges":
            if await self.editor_busy(i):
                return
            async with self.lock:
                pages = (len(self.data["_owned"]) + 23) // 24
                self.badge_page = (self.badge_page + 1) % pages
                self.build()
                return await i.response.edit_message(view=self)
        if label=="Next fonts":
            if await self.editor_busy(i):
                return
            async with self.lock:
                self.fontpage=(self.fontpage+1)%((len(renderer.FONTS)+24)//25)
                self.build()
                return await i.response.edit_message(view=self)
        if label in ("Warm gallery","Cool gallery","Font samples"):
            await i.response.defer(thinking=True,ephemeral=True)
            start=25*self.fontpage
            names={"Warm gallery":e.SCENES[:20],"Cool gallery":e.SCENES[20:],"Font samples":list(renderer.FONTS)[start:start+25]}[label]
            image=await asyncio.to_thread(renderer.samples,names,self.member.display_name,label=="Font samples")
            return await i.edit_original_response(attachments=[discord.File(BytesIO(image),filename="samples.png")])
        if label in FORMS or label=="Upload":
            if await self.editor_busy(i):
                return
            return await i.response.send_modal(Form(self,label))
        await self.change(i,label)

    async def change(self,i,key,val=None,attachment=None, *, acknowledged=False):
        if not acknowledged and await self.editor_busy(i):
            return
        async with self.lock:
            if self.is_finished():
                send = i.followup.send if acknowledged else i.response.send_message
                await send("This editor is closed. Reopen Customize.", ephemeral=True)
                return
            if not acknowledged:
                await i.response.defer()
            self.notice=""
            s=self.style.copy()
            if key in ("Save","Cancel"):
                if key=="Save":
                    if "_completion" in self.data:
                        await self.cog.update_completion(self.member, s, self.data)
                    state={"style":s,"hidden":self.hidden,"show_birthday":"Birthday" not in self.hidden,"sharing":self.sharing,"presets":self.presets,"earned":self.data["_owned"],
                           "history":([self.original.get("style",{})]+self.original.get("history",[]))[:5]}
                    await self.cog.save(self.member,self.original,state,self.images)
                self.stop()
                greeting = e.spoken_title(s, self.data) if key == "Save" else None
                if key == "Save":
                    text = f"Saved, {discord.utils.escape_markdown(greeting)}." if greeting else "Saved."
                    text += " Run .wprofile for your new card."
                else:
                    text = "Draft discarded."
                return await i.edit_original_response(content=text, view=None, attachments=[],
                                                      allowed_mentions=discord.AllowedMentions.none())
            if key in ("Undo","Redo"):
                a,b=(self.undo,self.redo) if key=="Undo" else (self.redo,self.undo)
                if a:
                    b.append(self.style)
                    self.style=a.pop()
                return await self.refresh(i)
            raw=None
            if key.startswith(("Show ","Hide ")):
                label = key.split(" ", 1)[1]
                section = next(name for name, text in PRIVATE_STATS.items() if text == label)
                if section in self.hidden:
                    self.hidden.remove(section)
                else:
                    self.hidden.append(section)
                self.notice="Applies to public Wonderland cards and statistics. Achievements remain visible."
            elif key in ("Share theme","Stop sharing"):
                self.sharing=not self.sharing
                self.notice="Visitors can preview your theme on themselves using Customize." if self.sharing else "Theme sharing disabled."
            elif key=="Import old profile":
                s,raw,notes=await media.import_style(self.cog.bot,self.member)
                self.notice="Old profile preview. "+("Skipped "+", ".join(notes) if notes else "Save to copy this look.")
            elif key in ("Upload","Image link"):
                if not await self.cog.config.guild(i.guild).uploads():
                    raise ValueError("Custom uploads are disabled.")
                if attachment and attachment.size>media.LIMIT:
                    raise ValueError("Use an image under 5 MB.")
                content=await attachment.read() if attachment else await media.download(val["url"])
                raw=await asyncio.to_thread(renderer.normalize,content)
            elif key in FORMS:
                if key=="Identity" and not await self.cog.config.guild(i.guild).custom_text():
                    raise ValueError("Custom text is disabled.")
                for field,kind in FORMS[key].items():
                    value=val[field]
                    if not value:
                        s.pop(field,None)
                    elif kind=="color":
                        s[field]=media.color(value)
                    elif isinstance(kind,tuple):
                        if not value.isdecimal() or not kind[0]<=int(value)<=kind[1]:
                            raise ValueError(f"{field} must be between {kind[0]} and {kind[1]}.")
                        s[field]=int(value)
                    else:
                        s[field]=value
                if key=="Gradient":
                    s["background"]="gradient"
            elif key=="Match title":
                s["titlefont"]=s.get("font","Royal")
            elif key in ("Keep original tiers", "Use highest tiers"):
                s["highest_pins"] = key == "Use highest tiers"
                self.notice = "Pins from the same achievement line can share one slot."
            elif key in ("Card only", "Use title in replies"):
                s["title_in_replies"] = key == "Use title in replies"
            elif key == "earnedtitle":
                if val is not None and val not in e.available_titles(self.data):
                    raise ValueError("Choose a title you've already earned.")
                if val == e.LIVE_TITLE and s.get("earned_title") in self.data["_owned"] and not s.get("title") and e.perk_points(self.data) == 1:
                    raise ValueError("Replacing your earned title would remove your only point. Customize your background or appearance first.")
                s["earned_title"] = val
                self.notice = "Your title appears above your name. Save to equip it."
            elif key=="scene":
                s["background"]=e.SCENES.index(val)
            elif key in ("Banner","Random"):
                s["background"]=key.lower()
            elif key=="Auto":
                s.pop("background",None)
            elif key=="Avatar colors":
                for k in COLORS:
                    s.pop(k,None)
            elif key=="Role color":
                for k in ("bar","accent","border","titlecolor"):
                    s[k]=str(self.member.color)
            elif key in ("Mirror","Global avatar","Use username","Move avatar"):
                k={"Mirror":"mirror","Global avatar":"global","Use username":"username","Move avatar":"right"}[key]
                s[k]=not s.get(k)
            elif key == "replace_badge":
                index, badge = val
                s["pins"] = e.replace_showcase_badge(s, self.data, index, badge)
            elif key == "Automatic badges":
                s.pop("pins", None)
                s.pop("highest_pins", None)
            elif key == "Use Collector layout":
                s["layout"] = "Collector"
            elif key=="Randomize":
                s.update(background=random.randrange(40),layout=random.choice(e.LAYOUTS),font=random.choice(list(renderer.FONTS)))
            elif key=="Reset":
                s={}
            elif key=="preset":
                self.presets[val]=s.copy()
                self.notice=f"Slot {val} updated in draft. Press Save to keep it."
            elif key=="load":
                s = e.title_style(self.presets[val], self.data["_owned"])
            elif key=="history":
                s = e.title_style(self.original["history"][int(val)-1], self.data["_owned"])
            else:
                s[key]=val
            if raw:
                if not await self.cog.config.guild(i.guild).uploads():
                    raise ValueError("Uploads disabled. Choose a gallery background.")
                if len(self.images)>=6:
                    raise ValueError("Save and reopen Studio before adding more images.")
                digest=hashlib.sha256(raw).hexdigest()
                self.images[digest]=raw
                s.update(background="upload",file=digest)
            if s.get("background")!="upload":
                s.pop("file",None)
            if s!=self.style:
                self.undo=(self.undo+[self.style])[-15:]
                self.redo=[]
                self.style=s
            await self.refresh(i)


async def season_history(puzzle, member):
    if puzzle is None:
        return None
    try:
        boards = await asyncio.wait_for(puzzle.config.guild(member.guild).seasons(), 2)
        return [(month, board[str(member.id)]) for month, board in sorted(boards.items(), reverse=True)
                if str(member.id) in board][:13]
    except Exception:
        log.debug("Could not load Puzzle seasons", exc_info=True)
        return None
