"""Read-only adapters. Each returns detached values and can fail independently."""
import asyncio
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .engine import RETIRED_PUZZLE_GUESS_METRIC, RULES, tenure_label

from redbot.core import bank

log=logging.getLogger("red.wonderlandprofile")


def existing(cog,m):
    if cog and getattr(cog,"initialized",True):
        conf=cog.db.configs.get(m.guild.id)
        if conf and getattr(conf,"enabled",True):
            return conf,conf.users.get(m.id)
    return None,None


def level_roles(cog, member):
    conf, _ = existing(cog, member)
    roles = {}
    for threshold, role_id in getattr(conf, "levelroles", {}).items():
        if not isinstance(threshold, int) or threshold < 1:
            continue
        role = member.guild.get_role(role_id)
        if role is None:
            continue
        name = role.name.strip()
        prefix, delimiter, suffix = name.partition("|")
        if delimiter and prefix.strip().lower().startswith("level "):
            name = suffix.strip()
        token, _, title = name.partition(" ")
        emoji = ""
        if title and (token.startswith(("<:", "<a:")) or (ord(token[0]) > 127 and not token[0].isalnum())):
            emoji, name = token, title.strip()
        roles[threshold] = (name or f"Level {threshold}", emoji)
    return roles


def level(cog,m):
    conf,u=existing(cog,m)
    if u is None:
        return {}
    res={"Level":u.level,"XP":int(u.xp),"Messages":u.messages,"Stars":u.stars,
         "Voice hours":round(u.voice/3600,2),"Prestige":u.prestige}
    get=conf.algorithm.get_xp
    start = get(u.level)
    level_goal = max(1, int(get(u.level + 1) - start))
    level_xp = min(level_goal, max(0, int(u.xp - start)))
    res.update(Progress=level_xp / level_goal, _level_xp=level_xp, _level_goal=level_goal)
    bonus=get(conf.prestigelevel) if conf.prestigedata and conf.prestigelevel else 0
    score=u.xp+u.prestige*bonus
    rank=1
    before=True
    for uid,row in conf.users.items():
        if uid==m.id:
            before=False
            continue
        points=row.xp+row.prestige*bonus
        if (points>score or (points==score and before)) and m.guild.get_member(uid):
            rank+=1
    return dict(res, Rank=rank)


async def read(key,c,m):
    if key=="Bank":
        return {"Coins":await bank.get_balance(m)}
    if not c:
        return {}
    if key=="LevelUp":
        return level(c,m)
    if key=="Puzzle":
        row=await c.get_puzzle_profile(m)
        fields=["pieces_collected","puzzles_won","trades","team","near","half","underdog","tasks"]
        labels=["Pieces","Puzzle wins","Trades","Team wins","Near misses","Halfway","Late wins","Puzzle tasks"]
        badges = set(row.get("badges", []))
        badges.update(name for name, rule in RULES.items()
                      if rule.metric == RETIRED_PUZZLE_GUESS_METRIC and row.get("detective", 0) >= rule.target)
        return dict(zip(labels,[row.get(k,0) for k in fields]),_badges=sorted(badges))
    if key=="DailyQuests":
        summary=await c.quest_summary(m) or {}
        data={"Quest streak":summary.get("streak",0),"Quest best":summary.get("best",0),
              "Quest sets":summary.get("sets",0)}
        for item in await c.day_status(m):
            if item["key"]=="quests":
                data["Today"]=f'{item["count"]}/{item["total"]}' if item["total"] else "Not dealt"
        return data
    if key=="Casino":
        group=c.config.user(m) if await c.casino_is_global() else c.config.member(m)
        row=await group.all()
        return {"Casino wins":sum(row.get("Won",{}).values()),"Casino games":sum(row.get("Played",{}).values())}
    row=await c.config.member(m).all()
    if key=="CardCollect":
        cards=row.get("collection",[])
        ids=set(map(str,cards))
        pool=await c.config.guild(m.guild).pool()
        active={str(k) for k,v in pool.items() if not v.get("retired")}
        entries = [
            (int(key), pool[str(key)]["name"])
            for key in row.get("showcase_card_ids", [])
            if str(key) in ids and str(key) in pool and not pool[str(key)].get("deletion_pending")
        ]
        showcase = [name for _, name in entries]
        finishes = {str(key): int(value) for key, value in (row.get("finishes") or {}).items()
                    if str(key) in ids and str(value) in ("1", "2")}
        qualities = {card_id: (pool[str(card_id)].get("rarity", ""), finishes.get(str(card_id), 0))
                     for card_id, _ in entries}
        return {"Unique cards":len(ids),"Copies":len(cards),"Active set":f"{len(active & ids)}/{len(active)}",
                "Sets":len(row.get("sets_claimed",[])),"Pull streak":row.get("daily_streak",0),
                "Holo": sum(value == 1 for value in finishes.values()),
                "Prismatic": sum(value == 2 for value in finishes.values()),
                "Showcase": ", ".join(showcase) or "None", "_cards": showcase,
                "_showcase": entries, "_card_quality": qualities}
    if key=="WonderPet":
        weeks=await c.config.guild(m.guild).week_carers()
        return {"Pet best":row.get("best_streak",0),"Recent care":sum(w.get(str(m.id),0) for w in weeks.values())}
    if key=="MinigameHub":
        games=row.get("games",{})
        return {"Minigame wins":sum(g.get("good",0) for g in games.values()),
                **{k:f'{g.get("good",0)} won, best streak {g.get("highest_streak",0)}' for k,g in games.items()}}
    if key=="Duel":
        wins,losses=row.get("wins",0),row.get("losses",0)
        return {"Duel wins":wins,"Losses":losses,"Win rate":f"{wins/max(1,wins+losses):.0%}",
                "Duel net":row.get("coins_won",0)-row.get("coins_lost",0)}
    if key=="HungerGames":
        return {"Arena wins":row.get("wins",0),"Arena awards":sum((row.get("awards") or {}).values()),"Kills":row.get("kills",0),"Editions":row.get("editions",0)}
    if key=="Verdict":
        return {"Predictions":row.get("correct",0),"Rounds":row.get("played",0),"Verdict best":row.get("best_streak",0)}
    return {"Bumps":row.get("total_bumps",0)}


async def snapshot(bot,m):
    async def safe(key,c):
        try:
            return key,await asyncio.wait_for(read(key,c,m),2)
        except Exception:
            log.warning("Profile reader failed for %s",key,exc_info=True)
            return key,{}
    pairs={"LevelUp":bot.get_cog("LevelUp"),"Bank":None,"CardCollect":bot.get_cog("CardCollect"),
           "Puzzle":bot.get_cog("Puzzle"),"DailyQuests":bot.get_cog("DailyQuests"),
           "Duel":bot.get_cog("Duel"),"MinigameHub":bot.get_cog("MinigameHub"),
           "WonderPet":bot.get_cog("WonderPet"),"BumpReward":bot.get_cog("BumpReward"),
           "HungerGames":bot.get_cog("HungerGames"),"Verdict":bot.get_cog("Verdict"),
           "Casino":bot.get_cog("Casino")}
    groups=dict(await asyncio.gather(*(safe(k,v) for k,v in pairs.items())))
    data={k:v for row in groups.values() for k,v in row.items()}
    if m.joined_at:
        data["Days here"]=(datetime.now(timezone.utc)-m.joined_at).days
    pacific = ZoneInfo("America/Los_Angeles")
    joined = m.joined_at.astimezone(pacific).date() if m.joined_at else None
    data["_tenure"] = tenure_label(joined, datetime.now(pacific).date())
    data["_roles"] = level_roles(pairs["LevelUp"], m)
    data["_groups"]=groups
    return data


def signature(data, selection):
    """Resolve stable card IDs and migrate existing name-based selections on read."""
    for card_id, name in data.get("_showcase", []):
        if selection == card_id or selection == name:
            return card_id, name
    return None


async def artwork(bot, member, card_id):
    cardcollect = bot.get_cog("CardCollect")
    read = getattr(cardcollect, "character_build_art", None)
    if read is not None:
        try:
            return await asyncio.wait_for(asyncio.to_thread(read, member.guild, card_id), 2)
        except (TimeoutError, OSError, ValueError):
            log.debug("Could not read featured card artwork", exc_info=True)
    return None


async def birthday(bot, member):
    """Read Celebrations without copying a year or inferring age."""
    cog = bot.get_cog("Celebrations")
    if cog is None:
        return None
    try:
        record = await cog.config.member(member).all()
        month, day = record.get("month"), record.get("day")
        if month and day:
            date = datetime(2000, month, day)
            return f"{date:%b} {date.day}"
    except (TypeError, ValueError, OverflowError):
        return None
    except Exception:
        log.warning("Could not read Celebrations birthday", exc_info=True)
    return None
