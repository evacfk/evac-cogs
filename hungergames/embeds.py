"""Embed builders for hungergames. Rendering only: no Config, no game rules."""
from __future__ import annotations

import time

import discord

from . import crowd, engine, pools, prediction_pool
from .constants import BANNER_BASE, CHALLENGE_LABEL, CHALLENGES, GROUP, ITEMS, MAX_TRIBUTES, PHASE_LABEL, STRATEGIES, TOPUP_TARGET, TWISTS

GOLD = 0xD4A017
RED = 0xB22222
GREEN = 0x2E8B57
GREY = 0x5865F2


def _embed(title, description="", color=GOLD):
    return discord.Embed(title=title, description=description, color=discord.Color(color))


def ts(t: float, style: str = "R") -> str:
    return f"<t:{int(t)}:{style}>"


def roster_lines(ed: dict, *, scores: bool = False, mentions: bool = True) -> list:
    out = []
    hidden = engine.pending_deaths(ed)
    order = engine.ranking(ed["roster"]) if scores else list(ed["roster"])
    for uid in order:
        t = ed["roster"][uid]
        who = t["name"] if t.get("fake") or not mentions else f"<@{uid}>"
        bits = [who]
        if scores:
            bits.append(f"**{t['score']}**")
        if t["origin"] == "volunteer":
            bits.append("🙋 volunteer")
        elif t.get("tag"):
            bits.append("🎲 drafted, not confirmed")
        else:
            bits.append("🎲 drafted")
        if not t["alive"] and uid not in hidden:
            bits.append("💀")
        out.append(" · ".join(bits))
    return out


def reaping_embed(ed: dict, *, closed: bool = False, now: float | None = None) -> "discord.Embed":
    """The Reaping post. A step that has already happened reads "done" (a relative timestamp would keep
    counting up, "31 seconds ago"), and once the roster locks the post says so."""
    now = time.time() if now is None else now
    sched = ed["schedule"]
    seats = MAX_TRIBUTES - len(ed["roster"])
    second = engine.step_ts(sched, "second_reaping")
    lock = engine.step_ts(sched, "lock")
    if closed:
        desc = "The Reaping is closed and the roster is locked. See you in training!\n\n"
    else:
        desc = (
            "The Reaping is open! Press **I Volunteer** to take a seat.\n\n"
            f"🎲 Second Reaping (Hana drafts only if fewer than {TOPUP_TARGET} have joined): {'✅ done' if second <= now else ts(second)}\n"
            f"🔒 Roster locks: {ts(lock)}\n"
        )
    desc += f"🏋️ Training: {ts(engine.step_ts(sched, 'training'), 'F')}\n"
    e = _embed(f"🎯 {engine.edition_title(ed)} — The Reaping", desc)
    lines = roster_lines(ed)
    e.add_field(name=f"Tributes ({len(ed['roster'])}/{MAX_TRIBUTES}" + ("" if closed else f", {seats} open") + ")",
                value="\n".join(lines) or "Nobody yet.", inline=False)
    if not closed:
        e.set_footer(text="Drafted and don't want to play? Press Withdraw. Never want to be drafted? Never draft me.")
    return e


def signup_embed(reaping_ts: float) -> "discord.Embed":
    """The pinned sign-up post: what the game is, when it starts, and the two opt buttons under it."""
    desc = (
        "A weekly arena game. Volunteer as a tribute, train, sponsor your favorites with Wondercoin and watch the "
        "live broadcasts. One Victor is crowned every Saturday.\n\n"
        f"🗓️ **Next Reaping:** {ts(reaping_ts, 'F')} ({ts(reaping_ts)})\n"
        "🙋 Sun: the Reaping (volunteer or get drafted)\n"
        "🏋️ Mon: training challenges\n"
        "💰 Tue: scores and sponsorship open\n"
        "📺 Up to Fri, 7 PM PT: 2 to 4 live arena nights, depending on how many join\n"
        "🗳️ Between shows: vote on what the arena does next (fallen tributes count double)\n"
        "👑 Sat, 7 PM PT: the Finale and the Crowning\n\n"
        "🔔 **Hunger Games pings** gets you a ping for the Reaping, the broadcasts and the Crowning. Press it again to turn them off.\n"
        f"🚫 Hana invites a few active members each week, and drafts some only if fewer than {TOPUP_TARGET} join. Press **Never draft me** to opt out of both (you can still "
        "volunteer). Press it again to opt back in."
    )
    e = _embed("🎯 The Hunger Games", desc)
    e.set_footer(text="May the odds be ever in your favor! Full guide: .wld")
    return e


def roster_embed(ed: dict, title: str, desc: str = "") -> "discord.Embed":
    e = _embed(title, desc)
    e.add_field(name=f"Tributes ({len(ed['roster'])})", value="\n".join(roster_lines(ed)) or "—", inline=False)
    return e


def training_intro(ed: dict, uid: str) -> str:
    close = engine.step_ts(ed["schedule"], "training_close")
    return (
        f"<@{uid}>, welcome to the Training Center! You have until {ts(close, 'F')} ({ts(close)}).\n"
        "Each challenge is **one attempt**, timed from the moment it starts, so start when you're ready. "
        "Everyone can watch your results here. The Interview is judged by the crowd: answer it early to collect cheers."
    )


def training_left(tribute: dict) -> list:
    """Labels of what this tribute hasn't touched. A started challenge counts as used."""
    left = [f"{CHALLENGE_LABEL[k][1]} {CHALLENGE_LABEL[k][0]}" for k in CHALLENGES if k not in tribute["challenges"]]
    if not tribute.get("interview"):
        left.append("🎤 Interview")
    return left


def training_reminder(ed: dict, uid: str, left: list) -> str:
    close = engine.step_ts(ed["schedule"], "training_close")
    return (f"⏰ <@{uid}>, training closes {ts(close)} and you still haven't done: {' · '.join(left)}.\n"
            "Use the buttons at the top of this thread before it's too late.")


def challenge_menu_line() -> str:
    return " · ".join(f"{CHALLENGE_LABEL[k][1]} {CHALLENGE_LABEL[k][0]}" for k in CHALLENGES) + " · 🎤 Interview"


def _next_show(ed: dict) -> str:
    for kind, at in ed["schedule"][ed["step"]:]:
        if kind in ("broadcast", "finale"):
            label = "Finale" if kind == "finale" else f"Broadcast {ed['broadcasts_done'] + 1}"
            return f"📺 **{label}** · {ts(at, 'F')} ({ts(at)})"
    return ""


def scores_embed(ed: dict) -> "discord.Embed":
    if ed["broadcasts_done"]:
        desc = "Sponsorship is paused during broadcasts. Use the latest arena board between shows."
    else:
        desc = (_next_show(ed) + "\n🪂 Sponsorship is **open**. Tap **Sponsor** to send a parachute.\n"
                "Tributes: tap **📋 My plan** to choose how you play each night.")
    if "predictions" in ed:
        desc += ("\n🔮 **Predictions** · See your free pick. Wager with `.hg wager` in #bot-commands."
                 if not ed["broadcasts_done"] else "\n🔮 **Predictions** · Check your free pick.")
        desc += f"\nWager pool: **{prediction_pool.pot_total(ed):,} Wondercoins**"
    e = _embed(f"📊 {engine.edition_title(ed)} — Training Scores", desc)
    rows = []
    for uid in engine.ranking(ed["roster"]):
        t = ed["roster"][uid]
        st = t["stats"]
        rows.append(f"**{t['score']:>2}** · {t['name']} — "
                    f"🏃{st.get('agility', 0)} 🥊{st.get('strength', 0)} 🧠{st.get('endurance', 0)} "
                    f"📡{st.get('intellect', 0)} 🎤{st.get('charisma', 0)}")
    e.add_field(name="Scores (1-12)", value="\n".join(rows) or "—", inline=False)
    e.set_footer(text="🏃 agility · 🥊 strength · 🧠 endurance · 📡 intellect · 🎤 charisma (crowd cheers)")
    return e


SCENE_COLOR = {
    "bloodbath": 0xB22222, "day": 0xE6B422, "night": 0x2C3E91, "feast": 0xA0522D,
    "arena": 0x8E44AD, "finale": 0xD4A017,
}
LINE_ICON = {"death": "💀", "save": "🪂", "boost": "💪", "gift": "🎁", "find": "🎒", "victor": "👑"}
CARD_LIMIT = 3600                                  # an embed description holds 4096; start a new card before it


def header_embed(item: dict) -> "discord.Embed":
    return _embed(item["title"], item.get("desc", ""), SCENE_COLOR.get(item.get("scene"), GREY))


def scene_line(item: dict) -> str:
    who = item.get("credit")
    credit = f" *(🪂 from {'a group of sponsors' if who == GROUP else f'<@{who}>'})*" if who else ""
    return f"{LINE_ICON.get(item.get('kind'), '▫️')} {item['text']}{credit}"


def progress_text(bn: int, of: int = 4) -> str:
    """"Broadcast 2 of 4 ▰▰▱▱▱" for the footer of a scene card; the Finale is the last segment."""
    if not bn:
        return ""
    bar = "▰" * bn + "▱" * (of + 1 - bn)
    return f"The Finale  {bar}" if bn > of else f"Broadcast {bn} of {of}  {bar}"


def scene_embed(head: dict, lines: list, next_ts: float | None = None, flavor: str = "") -> "discord.Embed":
    """One scene card: a phase header and the lines posted under it so far, with the scene banner at the bottom.
    No thumbnail: member avatars belong on the Fallen wall and the Victor card. Items from an older queue,
    without a kind, still render, just without icons."""
    desc = head.get("desc", "")
    body = "\n".join(scene_line(i) for i in lines)
    e = _embed(head["title"], f"*{desc}*\n\n{body}" if desc and body else (f"*{desc}*" if desc else body),
               SCENE_COLOR.get(head.get("scene"), GREY))
    if head.get("scene") in SCENE_COLOR:
        e.set_image(url=f"{BANNER_BASE}/{head['scene']}.png")
    if head.get("bn"):
        e.set_footer(text=progress_text(head["bn"], head.get("of", 4)))
    if next_ts is not None:
        e.description = (e.description or "") + f"\n\n⏳ *{flavor or 'The broadcast continues.'}* Next update {ts(next_ts)}"
    return e


def scene_text_len(head: dict, lines: list) -> int:
    return len(head.get("desc", "")) + sum(len(scene_line(i)) + 1 for i in lines)


def fallen_embed(ed: dict, item: dict, avatar_for=None, shown: int | None = None, image: str = "") -> "discord.Embed":
    """The cannons. `shown` reveals them one at a time (the cog edits the card as each one sounds); None shows all.
    `image` is an attachment:// URL for the Fallen wall."""
    names = [ed["roster"][u]["name"] for u in item["uids"] if u in ed["roster"]]
    if item.get("night") is None:
        title = "💥 The final cannons"
    else:
        title = f"💥 The fallen — night {item['night']}"
    if not names:
        return _embed(title, "No cannons tonight. The Gamemakers are *not* pleased.", RED)
    total = len(names)
    k = total if shown is None else max(1, min(shown, total))
    desc = "\n".join(f"💥 *BOOM.* **{n}**" for n in names[:k])
    if k == total:
        alive = len(engine.alive_ids(ed))
        desc += f"\n\n{total} cannon{'s' if total != 1 else ''}. **{alive}** remain."
    else:
        desc += "\n\n*…and the sky is not quiet yet.*"
    e = _embed(title, desc, RED)
    if avatar_for is not None:
        for u in item["uids"][:k]:
            url = avatar_for(u)
            if url:
                e.set_thumbnail(url=url)
                break
    if image and k == total:
        e.set_image(url=image)
    return e


def board_embed(ed: dict) -> "discord.Embed":
    """Show only completed nights, even when restoring a board mid-broadcast."""
    live = engine.broadcasting(ed)
    number = ed["broadcasts_done"]
    completed = number - int(live)
    roster = ed["roster"]
    hidden = engine.pending_deaths(ed)
    kills = {u: engine.shown_kills(ed, u, hidden) for u in roster}
    alive = [u for u in roster if roster[u]["alive"] or u in hidden]
    alive.sort(key=lambda u: (-kills[u], -roster[u]["parachutes"], roster[u]["name"].lower()))
    fallen = [u for u in roster if u not in alive]
    fallen.sort(key=lambda u: -(roster[u].get("death") or {}).get("broadcast", 0))

    lines = []
    if live:
        label = "Finale" if number > engine.nights(ed) else f"Broadcast {number}"
        lines.append(f"🔴 **{label} live** · Results after the cannons")
    elif upcoming := _next_show(ed):
        lines.append(upcoming)
    if engine.shop_open(ed):
        lines.append("🪂 Sponsorship **open** · Tap **Sponsor** to send a parachute.")
    elif live and number <= engine.nights(ed):
        lines.append("🪂 Sponsorship **paused** until the broadcast ends.")
    else:
        lines.append("🪂 Sponsorship **closed**.")
    if "predictions" in ed:
        lines.append(f"🔮 **Predictions** · Check your free pick. "
                     f"Wager pool: **{prediction_pool.pot_total(ed):,} Wondercoins**.")
    if completed:
        lost = sum((roster[u].get("death") or {}).get("broadcast") == completed for u in fallen)
        lines.append(f"Night {completed} · {lost} fallen · **{len(alive)} of {len(roster)} standing**")
    if crowd.is_open(ed):
        points = crowd.tally(ed)
        lines.append("🗳️ **What happens next?** " + " · ".join(
            f"{TWISTS[k][1]} {TWISTS[k][0]} **{n}**" for k, n in points.items()))
        lines.append("Tap **Vote on the next twist**. Fallen tributes count double.")
    if not live:
        for uid, pool in ed.get("pools", {}).items():
            n = len(pool["chips"])
            lines.append(f"🪙 Group {ITEMS[pool['item']][1]} {ITEMS[pool['item']][0]} for **{roster[uid]['name']}**: "
                         f"{pools.raised(pool):,} from {n} backer{'s' if n != 1 else ''}")
        for group in ed["alliances"]:
            lines.append("🤝 Allies: " + " & ".join(roster[u]["name"] for u in group))
    e = _embed(f"🏟️ The Arena — {engine.edition_title(ed)}", "\n".join(lines), GOLD)
    rows = [f"🟢 **{roster[u]['name']}** · 🗡️{kills[u]} · 🪂{roster[u]['parachutes']} · score {roster[u]['score']}"
            for u in alive]
    e.add_field(name=f"Still standing ({len(alive)})", value="\n".join(rows) or "—", inline=False)
    if fallen:
        out = [f"💀 {roster[u]['name']} · night {(roster[u].get('death') or {}).get('broadcast', '?')}" for u in fallen]
        e.add_field(name=f"Fallen ({len(fallen)})", value="\n".join(out), inline=False)
    return e


def pool_text(ed: dict, tribute: str, price: int) -> str:
    pool = ed["pools"][tribute]
    name, emoji = ITEMS[pool["item"]][:2]
    got, n = pools.raised(pool), len(pool["chips"])
    filled = min(10, got * 10 // max(1, price))
    return (f"🪂 **Group parachute for {ed['roster'][tribute]['name']}**: {emoji} {name}\n"
            f"{'▰' * filled}{'▱' * (10 - filled)} **{got:,}** of {price:,} · {n} backer{'s' if n != 1 else ''}\n"
            f"Tap **Chip in** to help. Nobody can pay more than a third, the price rises each day, and everyone is "
            "refunded if it doesn't fill.")


def recap_embed(ed: dict, r: dict, currency: str, *, test: bool = False) -> "discord.Embed":
    """The Games in numbers, posted after the Crowning."""
    roster = ed["roster"]
    e = _embed(f"📊 {engine.edition_title(ed)} — in numbers", "", GOLD)
    rows = [f"💥 **{r['cannons']}** cannons across **{r['tributes']}** tributes", f"🗡️ **{r['kills']}** kills"]
    if r["deadliest"]:
        night, n = r["deadliest"]
        rows.append(f"☠️ Deadliest: {'the Finale' if night > r['nights'] else f'night {night}'} ({n} fell)")
    e.add_field(name="The arena", value="\n".join(rows), inline=False)
    if r["underdog"] in roster:
        u = roster[r["underdog"]]
        e.add_field(name="🐺 Underdog", value=f"**{u['name']}** (training score {u['score']}) outlasted the odds", inline=False)
    if r["parachutes"]:
        value = f"🪂 **{r['parachutes']}** parachutes from **{r['sponsors']}** sponsors"
        if not test:
            value += f"\n💰 {r['spent']:,} {currency} spent"
        e.add_field(name="The Capitol", value=value, inline=False)
    if result := ed.get("prediction_result"):
        rows = [f"{result['free_correct']} correct free picks"]
        if result["gross"]:
            rows.append(f"{result['gross']:,} {currency} wagered")
            if result["reason"]:
                rows.append(f"Full refunds queued · {result['reason']}")
            else:
                rows.append(f"{result['burn']:,} burned · {result['distributed']:,} in scheduled payouts")
        if ed["predictions"]["debits_under_review"]:
            rows.append("Unverified charges need bank review.")
        e.add_field(name="Predictions", value="\n".join(rows), inline=False)
    e.set_footer(text="See you at the next Reaping, Sunday 10 AM PT.")
    return e


AWARD_LABEL = {
    "most_kills": "🗡️ Most Kills", "darling": "💝 Capitol's Darling", "top_patron": "💰 Top Patron",
    "fan_favorite": "👏 Fan Favorite", "top_class": "🎓 Top of the Class", "money_pit": "🪂 Money Pit",
    "spread": "🤝 Spread the Love", "loudest_fan": "📣 Loudest Fan", "runner_up": "🥈 Runner-Up",
    "pacifist": "🕊️ Pacifist", "underdog": "🐺 Underdog",
}


def crowning_embed(ed: dict, guild, prize: int, currency: str, awards: dict, wins: int | None = None,
                   image: str = "") -> "discord.Embed":
    uid = ed["victor"]
    t = ed["roster"][uid]
    e = _embed(f"🏆 Victor of {engine.edition_title(ed)}", f"## {t['name']}", GOLD)
    member = guild.get_member(int(uid)) if not t.get("fake") and uid.isdigit() else None
    if image:   # the Victor banner already carries their avatar
        e.set_image(url=image)
    elif member is not None and getattr(member, "display_avatar", None) is not None:
        e.set_thumbnail(url=member.display_avatar.url)
    sponsors = engine.sponsors_of(ed, uid)
    e.add_field(name="Training Score", value=str(t["score"]), inline=True)
    e.add_field(name="Kills", value=str(t["kills"]), inline=True)
    e.add_field(name="Prize", value=f"{prize:,} {currency}" if prize else "—", inline=True)
    if wins:
        e.add_field(name="Total wins", value=f"{wins:,}", inline=True)
    e.add_field(name="Sponsors", value=", ".join(f"<@{s}>" for s in sponsors[:40]) or "Nobody. A self-made Victor.", inline=False)
    notes = {   # what goes in the brackets for the award's number
        "most_kills": lambda n: f"{n:,} kills",
        "darling": lambda n: f"{n:,} parachutes",
        "top_patron": lambda n: f"{n:,} {currency}",
        "fan_favorite": lambda n: f"{n:,} cheers",
        "top_class": lambda n: f"training score {n}",
        "money_pit": lambda n: f"{n:,} parachutes, still fell",
        "spread": lambda n: f"backed {n} tributes",
        "loudest_fan": lambda n: f"cheered {n} tributes",
        "runner_up": lambda n: f"fell in {'the Finale' if n > engine.nights(ed) else f'night {n}'}",
        "pacifist": lambda n: "won without a kill",
    }
    rows = []
    for key, say in notes.items():
        if key in awards:
            who, n = awards[key]
            name = ed["roster"][who]["name"] if who in ed["roster"] else f"<@{who}>"
            rows.append(f"{AWARD_LABEL[key]}: {name} ({say(n)})")
    if rows:
        e.add_field(name="Awards", value="\n".join(rows)[:1024], inline=False)
    return e


def status_embed(ed: dict | None, hall: list, now: float, next_reaping: float | None, shop: bool) -> "discord.Embed":
    if not ed:
        desc = f"Next Reaping: {ts(next_reaping, 'F')} ({ts(next_reaping)})" if next_reaping else "The Games are switched off."
        e = _embed("🏹 The Hunger Games", desc)
        if hall:
            last = hall[-1]
            e.add_field(name="Reigning Victor", value=f"{last['name']} — {last['title']}", inline=False)
        return e
    phase = engine.current_phase(ed)
    e = _embed(f"🏹 {engine.edition_title(ed)}", PHASE_LABEL.get(phase, phase))
    if ed["step"] < len(ed["schedule"]):
        nxt, at = ed["schedule"][ed["step"]]
        e.description += f"\nNext: **{PHASE_LABEL.get(nxt, nxt)}** {ts(at)}"
    scored = any(t["score"] for t in ed["roster"].values())
    lines = []
    hidden = engine.pending_deaths(ed)   # deaths in a broadcast that hasn't finished posting stay secret
    for uid in (engine.ranking(ed["roster"]) if scored else list(ed["roster"])):
        t = ed["roster"][uid]
        mark = "🟢" if t["alive"] or uid in hidden else "💀"
        score = f" · {t['score']}" if scored else ""
        shown = engine.shown_kills(ed, uid, hidden)
        kills = f" · 🗡️{shown}" if shown else ""
        lines.append(f"{mark} {t['name']}{score}{kills}")
    e.add_field(name="Tributes", value="\n".join(lines) or "—", inline=False)
    if shop:
        e.add_field(name="🪂 Sponsorship", value="Open now. Tap Sponsor below.", inline=False)
    return e


def shop_embed(ed: dict, tribute: str | None, prices: dict, blocked: dict) -> "discord.Embed":
    e = _embed("🪂 Sponsor a tribute", "One parachute per tribute from you for the whole Games. "
               "Each tribute can get 3 a day. Prices rise each day of the Games."
               + ("\n🪙 Too expensive? Pick a tribute and a bigger item, then start a **group parachute**. Chipping in "
                  "doesn't use up your own parachute." if engine.rules(ed) > 1 else ""))
    if tribute:
        t = ed["roster"][tribute]
        inv = t["inventory"]
        held = [ITEMS[i][1] + " " + ITEMS[i][0] for i in inv["gear"] + inv["consumables"]]
        e.add_field(name=f"{t['name']} · score {t['score']}", value="Holding: " + (", ".join(held) or "nothing"), inline=False)
    rows = []
    for key, (name, emoji, _base, _kind, _effect) in ITEMS.items():
        line = f"{emoji} **{name}** — {prices[key]:,} · {engine.item_effect(ed, key)}"
        if key in blocked:
            line = f"~~{emoji} {name}~~ — {blocked[key]}"
        rows.append(line)
    e.add_field(name="Items", value="\n".join(rows), inline=False)
    return e


def plan_text(t: dict, ed: dict | None = None) -> str:
    label, emoji, _effect = STRATEGIES[t["strategy"]]
    return f"Your plan: {emoji} **{label}** ({engine.plan_effect(ed, t['strategy'])})."


def stats_embed(name: str, m: dict) -> "discord.Embed":
    e = _embed(f"🏹 {name} in the Hunger Games")
    e.add_field(name="As a tribute", value=(
        f"Games played: {m['editions']}\nVictories: {m['wins']}\nKills: {m['kills']}\nFallen: {m['deaths']}\n"
        f"Best Training Score: {m['best_score'] or '—'}"), inline=True)
    e.add_field(name="As a sponsor", value=f"Parachutes sent: {m['items_sent']}\nCoins spent: {m['coins_spent']:,}", inline=True)
    if awards := m.get("awards"):
        e.add_field(name=f"Awards ({sum(awards.values())})", value="\n".join(
            f"{label} x{awards[key]}" for key, label in AWARD_LABEL.items() if awards.get(key)) or "—", inline=False)
    e.set_footer(text="Draft opt-out: on" if m["opt_out"] else "Draft opt-out: off")
    return e


def hall_embed(hall: list) -> "discord.Embed":
    e = _embed("🏛️ Hall of Victors")
    rows = [f"**{h['title']}** — {h['name']} (score {h['score']}, {h['kills']} kills)" for h in reversed(hall[-20:])]
    e.description = "\n".join(rows) or "No Victors yet. Will it be you?"
    return e


def leaderboard_embed(rows: list) -> "discord.Embed":
    e = _embed("🏹 Hunger Games leaderboard")
    e.description = "\n".join(
        f"{i}. {name} — {w} win{'s' if w != 1 else ''}, {k} kills" for i, (name, w, k) in enumerate(rows, 1)
    ) or "Nobody has played yet."
    return e


def report_text(r: dict, currency: str, *, live: bool = False) -> str:
    title = "Test run" if r["test"] else f"Edition {r['edition']}"
    lines = [f"**{title}** · {r['tributes']} tributes · {r['volunteers']} direct volunteers · "
             + (f"{r['joined']}/{r['invited']} invited joined · {r['nights']} arena nights · " if "invited" in r else
                f"{r['swaps']}/{r['swap_requests']} swaps accepted · ") + f"{r['withdrawals']} withdrawals"]
    ch = ", ".join(f"{k} {v}" for k, v in r["challenges_done"].items())
    if "training" not in r:
        lines.extend([f"Legacy interactions: {r['unique_members']} members · {r['cheer_voters']} cheer voters",
                      f"Training attempts: {ch}", f"Sponsors: {r['sponsors']} · {r['items']} parachutes"])
    else:
        def returns(key):
            return "unavailable" if r[key] is None else str(r[key])

        def route(key):
            group = r["training"][key]
            return f"{group['started']}/{group['complete']}/{group['seats']}"

        top = f"{r['top_spend'] / r['spent']:.1%}".replace(".0%", "%") if r["spent"] else "—"
        lines.extend([
            f"Participants: {r['unique_members']} · returning: {returns('returning')} · {r['cheer_voters']} cheer voters",
            f"Training (started/full/seats) · volunteers {route('volunteer')} · drafted {route('drafted')}",
            f"Finished: {ch}",
            f"Sponsors: {r['sponsors']} · returning: {returns('returning_sponsors')} · "
            f"{r['multi_sponsors']} sent 2+ · largest share {top}",
            f"{r['items']} parachutes · Delivery reviews: {r['delivery_reviews']}",
        ])
        if r.get("invited") is not None:
            lines.append(f"Crowd voters: {r['crowd_voters']} · group parachutes: {r['group_parachutes']}")
        if r.get("partial_history"):
            lines.append("Updated mid-edition. Some earlier plans and alliances may be missing.")
    money = f"{r['spent']:,} {currency} spent"
    if r["test"]:
        money += " (simulated)"
    elif r.get("prize_review"):
        money += " · prize and burn pending bank review"
    elif not live:
        money += f" · {r['burned']:,} burned · prize {r['prize']:,} ({r['minted']:,} newly minted)"
    lines.append(money)
    if picks := r.get("predictions"):
        top_bet = f"{picks['largest'] / picks['gross']:.1%}" if picks["gross"] else "—"
        lines.append(f"Predictions: {picks['free']} free · {picks['bettors']} bettors · {picks['both']} also sponsored · "
                     f"{picks['gross']:,} {currency} wagered · largest wager {top_bet}")
        if result := picks["result"]:
            lines.append(f"Pool: {result['burn']:,} burned · {result['distributed']:,} owed"
                         + (f" as refunds ({result['reason']})" if result["reason"] else " in payouts"))
    return "\n".join(lines)
