"""Lumi's audio post layout."""

import discord


def voice_embed(title: str, *, description: str | None = None) -> discord.Embed:
    embed = discord.Embed(title=title, description=description, color=0xADA0DA)
    embed.set_author(name="Lumi")
    return embed
