import discord

from . import engine as e


def positions(values):
    return ", ".join(str(n+1) for n in sorted(values)) or "none"


def drop(a, item, emoji):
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
    prompt = "Use Claim to choose." if kind == "Golden" else f"Press Claim or react with {emoji}."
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
