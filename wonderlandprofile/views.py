"""Short-lived views. Every visitor gets their own pages and editor."""
import asyncio
from copy import deepcopy
from io import BytesIO
import hashlib
import logging
import random

import discord

from . import engine as e, media,renderer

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

    def button(self,label,action,row=0,style=discord.ButtonStyle.secondary):
        b=discord.ui.Button(label=label,row=row,style=style)
        async def click(i):
            await action(i,label)
        b.callback=click
        self.add_item(b)

    def select(self,label,values,action,row=0,count=1):
        options=[discord.SelectOption(label=str(v)[:90],value=str(j)) for j,v in enumerate(values)]
        if not options:
            return
        menu=discord.ui.Select(placeholder=label,options=options,row=row,max_values=min(count,len(values)))
        async def choose(i):
            selected=[values[int(j)] for j in i.data["values"]]
            await action(i,selected[0] if count==1 else selected)
        menu.callback=choose
        self.add_item(menu)


class Admin(Panel):
    def __init__(self,cog,owner,state):
        super().__init__(cog,owner)
        self.state=state
        self.build()

    def build(self):
        self.clear_items()
        for k,v in self.state.items():
            self.button(k+" "+("on" if v else "off"),self.toggle)

    async def toggle(self,i,label):
        k=label.split()[0]
        self.state[k]=not self.state[k]
        await self.cog.config.guild(i.guild).get_attr(k).set(self.state[k])
        self.build()
        await i.response.edit_message(view=self)


class Public(Panel):
    def __init__(self,cog,uid):
        super().__init__(cog)
        self.uid=uid
        for label in ("Achievements","Collections","Games","Seasons","Customize"):
            self.button(label,self.open,style=discord.ButtonStyle.primary if label=="Customize" else discord.ButtonStyle.secondary)

    async def open(self,i,label):
        m=i.guild.get_member(self.uid)
        if not m:
            raise ValueError("Run .wprofile to customize your own card.")
        await i.response.defer(ephemeral=True,thinking=True)
        state=await self.cog.config.member(m).profile()
        data=await self.cog.details(m,state)
        if label=="Customize" and self.uid!=i.user.id:
            if not state.get("sharing"):
                raise ValueError("Only the owner can edit this card. Open .wprofile to edit yours.")
            source=e.shared_style(state.get("style",{}))
            m=i.user
            state=await self.cog.config.member(m).profile()
            editor=Studio(self.cog,m,state,await self.cog.details(m,state))
            editor.undo.append(editor.style)
            editor.style={**{k:v for k,v in editor.style.items() if k in ("bio","title","pins","signature","slots","frame")},**source}
            editor.notice="Shared theme on your own profile. Save to apply or Cancel to discard."
            return await editor.refresh(i)
        if label=="Customize":
            await asyncio.to_thread(renderer.discover_fonts,self.cog.bot.get_cog("LevelUp"))
            editor=Studio(self.cog,m,state,data)
            return await editor.refresh(i)
        if self.uid!=i.user.id:
            data=e.visible(data,state.get("hidden",[]))
        if label=="Achievements":
            pages=Library(self.cog,i.user.id,data)
            return await i.edit_original_response(embed=pages.embed(),view=pages)
        embed=discord.Embed(title=f"{m.display_name} | {label}",color=0x98b8ff)
        if label=="Seasons":
            puzzle=self.cog.bot.get_cog("Puzzle")
            boards=await puzzle.config.guild(i.guild).seasons() if puzzle else {}
            for month,board in sorted(boards.items(),reverse=True)[:13]:
                row=board.get(str(m.id))
                if row:
                    embed.add_field(name=month,value=f"{row.get('points',0)} pts / {row.get('pieces_collected',0)} pieces / {row.get('puzzles_won',0)} wins",inline=False)
            embed.description="Puzzle seasons (Pacific)" if puzzle else "Puzzle is unavailable."
        else:
            for name,row in data["_groups"].items():
                if (name=="CardCollect")!=(label=="Collections"):
                    continue
                lines=[f"**{k}**  {v}" for k,v in row.items() if not k.startswith("_") and k not in ("Next","Progress")]
                if lines:
                    embed.add_field(name=name,value="\n".join(lines)[:650],inline=False)
        if not embed.fields:
            embed.description="No results available yet."
        await i.edit_original_response(embed=embed)


class Library(Panel):
    def __init__(self,cog,owner,data):
        super().__init__(cog,owner)
        self.data=data
        self.owned=data["_owned"]
        self.page=0
        self.mode="All"
        self.select("Filter badges",["All","Earned","In progress","Epic","Legendary"],self.navigate)
        for name in ("Previous","Next"):
            self.button(name,self.navigate,1)

    async def navigate(self,i,label):
        if label in ("Previous","Next"):
            self.page+=1 if label=="Next" else -1
        else:
            self.mode=label
            self.page=0
        await i.response.edit_message(embed=self.embed(),view=self)

    def embed(self):
        rows=[n for n in e.order(self.data,self.owned) if self.mode in
              ("All",e.RULES[n].rarity,"Earned" if n in self.owned else "In progress")]
        total=max(1,(len(rows)+5)//6)
        self.page%=total
        card=discord.Embed(title=f"Achievements   {len(self.owned)}/{len(e.RULES)}  ({len(self.owned)/len(e.RULES):.0%})",color=0xfbc572)
        for name in rows[self.page*6:self.page*6+6]:
            rule=e.RULES[name]
            metric=self.data.get(rule.metric)
            status="Earned" if name in self.owned else ("Unavailable" if metric is None else f"{metric}/{rule.target}")
            card.add_field(name=name+"  /  "+rule.rarity,value=f"{rule.metric} · {rule.target}    |    {status}",inline=False)
        card.set_footer(text=f"{self.mode} · Page {self.page+1}/{total} · Pin badges in Customize")
        return card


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
        self.style=state.get("style",{}).copy()
        self.hidden=list(state.get("hidden",[]))
        self.sharing=state.get("sharing",False)
        self.presets=deepcopy(state.get("presets",{}))
        self.undo=[]
        self.redo=[]
        self.images={}
        self.fontpage=0
        self.tab="Background"
        self.notice=""

    def build(self):
        self.clear_items()
        self.select("Studio / "+self.tab,["Background","Adjust","Colors","Typography","Identity","Layout","Statistics","Showcase","Rewards","Looks","Privacy"],self.switch)
        def choices(key,label,items,row=1,count=1):
            async def choose(i,value):
                await self.change(i,key,value)
            self.select(label,items,choose,row,count)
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
            buttons(["Import LevelUp","Randomize","Reset"],2)
        elif self.tab=="Statistics":
            choices("slots","Choose up to four statistics",e.STATS,1,4)
        elif self.tab=="Showcase":
            badges=self.data["_owned"]
            for idx in range(3):
                choices("addpin","Pin or unpin a badge / "+str(idx+1),badges[idx*25:idx*25+25],idx+1)
            if len(badges)<=50:
                choices("signature","Collector layout signature",self.data.get("_cards",[])[:25],3)
        elif self.tab=="Rewards":
            choices("frame","Unlocked frames",["Default"]+[k for k,v in e.FRAMES.items() if v in self.data["_owned"]])
            choices("earnedtitle","Equip achievement title",self.data["_owned"][:25],2)
            buttons(["Requirements"],3)
        elif self.tab=="Privacy":
            buttons([("Show " if k in self.hidden else "Hide ")+k for k in ("Bank","Casino","Duel","LevelUp")],1)
            buttons(["Stop sharing" if self.sharing else "Share theme"],2)
        elif self.tab=="Looks":
            choices("preset","Save draft in slot",list("12345"))
            choices("load","Load a saved look",list(self.presets),2)
            choices("history","Restore a previous appearance",[str(j+1) for j in range(len(self.original.get("history",[])))],3)
        buttons(["Undo","Redo","Cancel"],4)
        self.button("Save",self.click,4,discord.ButtonStyle.success)

    async def refresh(self,i):
        self.build()
        file=await self.cog.card(self.member,self.style,e.visible(self.data,self.hidden),self.images)
        bg=self.style.get("background","auto")
        text=f'**Profile Studio**  /  {self.style.get("layout","Wonderland")}  /  {e.SCENES[bg] if isinstance(bg,int) else bg}'
        text+="\n"+(self.notice or "Private preview. Save to apply your look and keep earned badges.")
        await i.edit_original_response(content=text,attachments=[file],view=self)

    async def switch(self,i,tab):
        self.tab=tab
        self.build()
        await i.response.edit_message(view=self)

    async def click(self,i,label):
        if label=="Requirements":
            return await i.response.send_message("\n".join(f"**{k}**  /  {v}" for k,v in e.FRAMES.items()),ephemeral=True)
        if label=="Next fonts":
            self.fontpage=(self.fontpage+1)%((len(renderer.FONTS)+24)//25)
            return await self.switch(i,self.tab)
        if label in ("Warm gallery","Cool gallery","Font samples"):
            await i.response.defer(thinking=True,ephemeral=True)
            start=25*self.fontpage
            names={"Warm gallery":e.SCENES[:20],"Cool gallery":e.SCENES[20:],"Font samples":list(renderer.FONTS)[start:start+25]}[label]
            image=await asyncio.to_thread(renderer.samples,names,self.member.display_name,label=="Font samples")
            return await i.edit_original_response(attachments=[discord.File(BytesIO(image),filename="samples.png")])
        if label in FORMS or label=="Upload":
            return await i.response.send_modal(Form(self,label))
        await self.change(i,label)

    async def change(self,i,key,val=None,attachment=None):
        await i.response.defer()
        async with self.lock:
            if self.is_finished():
                return
            self.notice=""
            s=self.style.copy()
            if key in ("Save","Cancel"):
                if key=="Save":
                    state={"style":s,"hidden":self.hidden,"sharing":self.sharing,"presets":self.presets,"earned":self.data["_owned"],
                           "history":([self.original.get("style",{})]+self.original.get("history",[]))[:5]}
                    await self.cog.save(self.member,self.original,state,self.images)
                self.stop()
                return await i.edit_original_response(content="Saved. Run .wprofile for your new card." if key=="Save" else "Draft discarded.",view=None,attachments=[])
            if key in ("Undo","Redo"):
                a,b=(self.undo,self.redo) if key=="Undo" else (self.redo,self.undo)
                if a:
                    b.append(self.style)
                    self.style=a.pop()
                return await self.refresh(i)
            raw=None
            if key.startswith(("Show ","Hide ")):
                section=key.split()[1]
                if section in self.hidden:
                    self.hidden.remove(section)
                else:
                    self.hidden.append(section)
                self.notice="Applies to public Wonderland cards and statistics. Achievements remain visible."
            elif key in ("Share theme","Stop sharing"):
                self.sharing=not self.sharing
                self.notice="Visitors can preview your theme on themselves using Customize." if self.sharing else "Theme sharing disabled."
            elif key=="Import LevelUp":
                s,raw,notes=await media.import_style(self.cog.bot,self.member)
                self.notice="LevelUp preview. "+("Skipped "+", ".join(notes) if notes else "Save to copy this look.")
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
            elif key=="earnedtitle":
                s["title"]=val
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
            elif key=="addpin":
                pins=list(s.get("pins",self.data["_owned"][:3]))
                if val in pins:
                    pins.remove(val)
                else:
                    pins=(pins+[val])[-3:]
                s["pins"]=pins
            elif key=="Randomize":
                s.update(background=random.randrange(40),layout=random.choice(e.LAYOUTS),font=random.choice(list(renderer.FONTS)))
            elif key=="Reset":
                s={}
            elif key=="preset":
                self.presets[val]=s.copy()
                self.notice=f"Slot {val} updated in draft. Press Save to keep it."
            elif key=="load":
                s=self.presets[val].copy()
            elif key=="history":
                s=self.original["history"][int(val)-1].copy()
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
