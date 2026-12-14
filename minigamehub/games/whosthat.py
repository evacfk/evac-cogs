"""whosthat -- "Who's that?": guess the card character from a pixelated picture (2026-12).

cardcollect picks the card (epic and legendary by default, no repeat for 40 rounds) and makes the pictures from
the raw art; this module runs the round in #cuddle:

- The picture sharpens in steps (8, 14, 24 blocks across, a minute each); the last step can name the series.
- Only replies to the drop count as guesses, so ordinary chat never costs anyone a guess.
- A wrong guess gets an X. Each member has 3; a 4th attempt gets one short notice that deletes itself.
- The first right answer wins (no per-person cap) and gets one card pull through cardcollect.reward_card,
  rolled with the daily pull odds. No coin is paid.
"""
import asyncio
import io
import logging
import time

import discord

from .. import guessmatch, stats
from .base import register

log = logging.getLogger("red.minigamehub.whosthat")

WRONG = "❌"  # ❌
FILE = "whosthat.png"
NOTICE_SECONDS = 6
RARITY_COLOURS = {"legendary": 0xF1C40F, "epic": 0x9B59B6}


def _fmt(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}m {seconds % 60:02d}s"


def round_embed(rnd: dict, step: int, conf: dict, test: bool) -> discord.Embed:
    total = len(rnd["stages"])
    lines = ["Reply to this message with the character's name.",
             f"{conf['max_guesses']} guesses each · the picture sharpens every {_fmt(conf['stage_seconds'])}."]
    if conf.get("series_hint") and step == total - 1 and rnd.get("series"):
        lines.append(f"**Hint:** from *{rnd['series']}*")
    embed = discord.Embed(title=("\U0001F9EA [TEST] " if test else "") + "❓ Who's that?",
                          description="\n".join(lines), colour=RARITY_COLOURS.get(rnd["rarity"], 0x5865F2))
    embed.set_image(url=f"attachment://{FILE}")
    embed.set_footer(text=f"{rnd['rarity'].title()} card · picture {step + 1} of {total} · the winner pulls a card")
    return embed


def reveal_embed(rnd: dict, result: str, test: bool) -> discord.Embed:
    series = f" from *{rnd['series']}*" if rnd.get("series") else ""
    embed = discord.Embed(title=("\U0001F9EA [TEST] " if test else "") + f"It was {rnd['name']}!",
                          description=f"{rnd['rarity'].title()} card{series}.\n{result}",
                          colour=RARITY_COLOURS.get(rnd["rarity"], 0x5865F2))
    embed.set_image(url=f"attachment://{FILE}")
    return embed


def _file(data: bytes) -> discord.File:
    return discord.File(io.BytesIO(data), filename=FILE)


async def _prize_text(cog, cards, member, test: bool) -> str:
    if test:
        return "(test -- no card actually given)"
    try:
        got = await cards.reward_card(member.guild, member, "legendary")
    except Exception:
        log.exception("whosthat: the card pull failed")
        got = None
    if not got:
        return "The card pull didn't go through -- a mod can check the logs."
    card = got["card"]
    extra = " (a duplicate, so it became a token)" if got.get("outcome") == "sell_token" else ""
    return f"Their card pull: **{card.name}** ({card.rarity}){extra}."


@register("whosthat")
async def spawn(cog, channel: discord.TextChannel, game_conf: dict, dry_run: bool = False) -> None:
    guild = channel.guild
    cog.active_game[guild.id] = "whosthat"
    try:
        cards = cog.bot.get_cog("CardCollect")
        if cards is None or not hasattr(cards, "whosthat_round"):
            log.warning("whosthat: the cardcollect cog isn't loaded, skipping")
            return
        rnd = await cards.whosthat_round(guild, rarities=tuple(game_conf["rarities"]), widths=tuple(game_conf["stages"]),
                                         no_repeat=game_conf["no_repeat"], record=not dry_run)
        if rnd is None:
            log.info("whosthat: no eligible card with art, skipping")
            return
        await play(cog, cards, channel, game_conf, rnd, dry_run)
    finally:
        cog.active_game.pop(guild.id, None)


async def play(cog, cards, channel, game_conf: dict, rnd: dict, dry_run: bool = False) -> None:
    guild = channel.guild
    accepted = guessmatch.answers(rnd["name"])
    if not dry_run:
        await stats.bump_game(cog.config, guild, "whosthat", series=rnd["series"], series_round=True)

    step_s = max(5, int(game_conf["stage_seconds"]))
    total = len(rnd["stages"])
    message = await channel.send(embed=round_embed(rnd, 0, game_conf, dry_run), file=_file(rnd["stages"][0]))
    started = time.monotonic()
    end = started + step_s * total
    step, tries, warned, winner = 0, {}, set(), None

    def is_guess(m: discord.Message) -> bool:
        ref = m.reference
        return (m.channel.id == channel.id and not m.author.bot and ref is not None
                and getattr(ref, "message_id", None) == message.id)

    while True:
        now = time.monotonic()
        if now >= end:
            break
        due = min(int((now - started) // step_s), total - 1)
        if due > step:
            step = due
            try:
                await message.edit(embed=round_embed(rnd, step, game_conf, dry_run), attachments=[_file(rnd["stages"][step])])
            except discord.HTTPException:
                log.warning("whosthat: couldn't update the picture", exc_info=True)
        wait = min(end, started + step_s * (step + 1)) - now
        try:
            guess = await cog.bot.wait_for("message", check=is_guess, timeout=max(wait, 0.5))
        except asyncio.TimeoutError:
            continue
        uid = guess.author.id
        if tries.get(uid, 0) >= game_conf["max_guesses"]:
            if uid not in warned:
                warned.add(uid)
                try:
                    await guess.reply("You're out of guesses for this one.", delete_after=NOTICE_SECONDS,
                                      mention_author=False)
                except discord.HTTPException:
                    pass
            continue
        if guessmatch.is_match(guess.content, accepted):
            winner = guild.get_member(uid) or guess.author
            break
        tries[uid] = tries.get(uid, 0) + 1
        try:
            await guess.add_reaction(WRONG)
        except discord.HTTPException:
            pass

    if winner is not None:
        took = time.monotonic() - started
        prize = await _prize_text(cog, cards, winner, dry_run)
        result = f"{winner.mention} got it in {_fmt(took)}. {prize}"
        if not dry_run:
            await stats.record_result(cog.config, winner, "whosthat", good=True)
            await stats.bump_game(cog.config, guild, "whosthat", series=rnd["series"], solve_seconds=took, series_solved=True)
    else:
        result = "Nobody got it this time."
        if not dry_run:
            await stats.bump_game(cog.config, guild, "whosthat", timed_out=True)
    try:
        await message.edit(embed=reveal_embed(rnd, result, dry_run), attachments=[_file(rnd["reveal"])])
    except discord.HTTPException:
        await channel.send(embed=reveal_embed(rnd, result, dry_run), file=_file(rnd["reveal"]))
