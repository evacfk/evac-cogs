import discord

from . import engine as e


def positions(values):
    return ", ".join(str(n+1) for n in sorted(values)) or "none"


def _chunks(names, limit=1000, most=2):
    """Comma lists that fit Discord's embed fields, ending in "+N more" if they can't all fit."""
    fields, line, shown = [], "", 0
    for label in names:
        joined = f"{line}, {label}" if line else label
        if len(joined) > limit:
            fields.append(line)
            if len(fields) == most:
                fields[-1] += f" +{len(names) - shown} more"
                return fields
            joined = label
        line, shown = joined, shown + 1
    return fields + [line]


def add_roster(embed, guild, entry):
    """List everyone who claimed a drop, split by whether they got a new piece or a duplicate."""
    roster = entry.get("roster", {})
    several = len(entry.get("pieces") or []) != 1  # Double, Golden, Mystery: say which positions
    new, dupes = [], []
    for uid, (gained, owned) in roster.items():
        label = name(guild, uid)
        if gained:
            detail = f"#{positions(gained)}" if several else ""
            if owned:
                detail += f", duplicate #{positions(owned)}"
            new.append(f"{label} ({detail})" if detail else label)
        else:
            dupes.append(label)
    unknown = [name(guild, uid) for uid in entry.get("claimants", []) if str(uid) not in roster]
    for title, names in (("\N{JIGSAW PUZZLE PIECE} New piece", new),
                         ("\N{BLACK UNIVERSAL RECYCLING SYMBOL}\N{VARIATION SELECTOR-16} Duplicate", dupes),
                         ("Claimed", unknown)):
        if names:
            for n, value in enumerate(_chunks(names)):
                embed.add_field(name=f"{title} ({len(names)})" if not n else f"{title}, continued",
                                value=value, inline=False)
    return embed


def closed_drop(guild, image_id, entry):
    everyone = set(entry.get("roster", {})) | {str(u) for u in entry.get("claimants", [])}
    desc = f"{len(everyone)} claimed" if everyone else "Nobody claimed it"
    pieces = entry.get("pieces", [entry["piece_index"]])
    if pieces:
        desc += " | Positions: " + positions(pieces)
    embed = discord.Embed(title=f"Puzzle #{image_id} | {entry.get('kind', 'Standard')} closed",
                          description=desc, color=discord.Color.dark_grey())
    if pieces:
        embed.set_image(url="attachment://piece.png")
    return add_roster(embed, guild, entry)


def drop(a, item):
    kind = item["kind"]
    count = e.total(a)
    close = f" | Closes <t:{int(item['opened_ts'] + 60*item['window_minutes'])}:R>" if item["shared"] else ""
    near = sum(len(set(inv)) == count-1 for inv in a["inventories"].values())
    rule = {
        "Team": "Fill the board together. Use Trades to vote for the next theme.",
        "Mystery": "Collect one random missing position from the revealed board.",
        "Golden": "Choose a revealed missing position. Gold cannot be your final piece.",
        "Double": "One claim collects both positions.",
        "Community": "Everyone can collect this piece during the extended window.",
        "Standard": "First eligible claim wins." if not item["shared"] else "Everyone can collect this piece.",
    }[kind]
    prompt = "Press Claim to choose." if kind == "Golden" else "Press Claim to collect it."
    progress = (f"Team {len(a.get('team', []))}/{count}" if a.get("coop")
                else f"{len(a['inventories'])} collectors | {near} one away")
    title = f"Puzzle #{a['image_id']} | {kind} drop"
    embed = discord.Embed(title=title, color=discord.Color.gold() if kind == "Golden" else discord.Color.blurple(),
                          description=f"{rule}\n{prompt}{close}\n{progress}")
    if kind not in ("Golden", "Mystery"):
        embed.add_field(name=f"Positions out of {count}", value=positions(item["pieces"]))
        embed.set_image(url="attachment://piece.png")
    embed.set_footer(text=f"{a.get('theme') or 'Mystery image'} | {e.pace(a)[0]}")
    return embed


def name(guild, uid):
    member = guild.get_member(int(uid))
    return discord.utils.escape_markdown(member.display_name) if member else "Former member"


def recap(guild, a, r):
    lines = [f"Puzzle #{a['image_id']} | {r['seconds']//3600}h {r['seconds']%3600//60}m",
             f"{len(r['players'])} players | {r['pieces']} distinct claims | {r['trades']} trades"]
    if a.get("answers"):
        lines.append("Answer: " + discord.utils.escape_markdown(a["answers"][0]))
    if r.get("detective"):
        lines.append("First correct guess: " + name(guild, r["detective"]))
    if a.get("submitted_by"):
        lines.append("Submitted by " + name(guild, a["submitted_by"]))
    if a.get("coop"):
        lines.append("Team puzzle complete! Contributors earned Team Player.")
    else:
        rest = {u:len(set(v)) for u,v in a["inventories"].items() if int(u) not in r["winners"]}
        if rest:
            uid = max(rest, key=rest.get)
            lines.append(f"Closest runner-up: {name(guild, uid)} ({rest[uid]}/{e.total(a)})")
        if a.get("trades"):
            uid = max(a["trades"], key=a["trades"].get)
            lines.append(f"Most trades: {name(guild, uid)} ({a['trades'][uid]})")
    return "\n".join(lines)


def season(guild, month, board):
    lines = [f"**{month} Pacific | Puzzle season**"]
    for field, label in (("points", "Champion"), ("pieces_collected", "Collector"),
                         ("detective", "Detective"), ("team", "Community")):
        if board:
            uid = max(board, key=lambda u: board[u].get(field, 0))
            if board[uid].get(field):
                lines.append(f"{label}: {name(guild, uid)} ({board[uid][field]})")
    for i, uid in enumerate(sorted(board, key=lambda u: -board[u]["points"])[:10], 1):
        lines.append(f"{i}. {name(guild, uid)} | {board[uid]['points']} pts")
    return "\n".join(lines) if board else lines[0] + "\nNo points yet."
