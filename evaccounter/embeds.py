import discord

from . import engine


def panel_embed(title, presses, now):
    year, count, earlier = engine.summary(presses, now)
    last = f"Last: <t:{presses[-1]}:R>" if presses else "Last: never"
    embed = discord.Embed(
        title=f"{title} {year}".strip(),
        description=f"# {count}\n{last}",
        color=discord.Color.dark_red(),
    )
    if earlier:
        embed.add_field(name="Earlier years", value="\n".join(f"{y}: **{n}**" for y, n in earlier[:10]))
    return embed


def log_line(count, ts):
    """Discord shows the time in the reader's own time zone."""
    return f"**#{count}** · <t:{ts}:F>"
