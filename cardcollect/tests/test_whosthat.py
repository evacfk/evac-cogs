"""2.24.0: pictures and card picks for minigamehub's "Who's that?" drop."""
import io
import random

import pytest
from PIL import Image

from cardcollect import whosthat_art
from test_cardcollect_smoke import (
    FakeAttachment,
    FakeChannel,
    FakeCtx,
    FakeGuild,
    FakeMember,
    _admin,
    cog,  # noqa: F401  (fixture)
    fake_art_bytes,
)


def striped_art():
    """A 230x345 picture (AniList's size) with a different colour every few pixels, like busy real art."""
    img = Image.new("RGB", (230, 345))
    px = img.load()
    for x in range(230):
        for y in range(345):
            px[x, y] = ((x * 7) % 256, (y * 5) % 256, ((x + y) * 3) % 256)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def distinct_columns(png: bytes) -> int:
    img = Image.open(io.BytesIO(png)).convert("RGB")
    row = [img.getpixel((x, img.height // 2)) for x in range(img.width)]
    return 1 + sum(1 for a, b in zip(row, row[1:]) if a != b)


def test_stages_are_blocky_at_the_right_width_and_keep_the_shape():
    art = striped_art()
    frames = whosthat_art.stages(art, (8, 14, 24))
    sizes = {Image.open(io.BytesIO(f)).size for f in frames}
    assert sizes == {(360, 540)}  # 2:3 kept, every stage the same size so the message doesn't jump
    assert [distinct_columns(f) for f in frames] == [8, 14, 24]
    clear = whosthat_art.reveal(art)
    assert Image.open(io.BytesIO(clear)).size == (360, 540) and distinct_columns(clear) > 100


async def setup(cog, gid, rarities):
    guild = FakeGuild(gid)
    admin = _admin(gid * 10, guild)
    guild.members = {admin.id: admin}
    channel = FakeChannel(gid * 100, guild)
    cog.bot.register_channel(channel)
    for i, rarity in enumerate(rarities):
        ctx = FakeCtx(admin, guild, channel, attachments=[FakeAttachment(fake_art_bytes((i * 20 % 256, 40, 40)))])
        await cog.card.commands["addcard"].callback(cog, ctx, rarity, name_and_series=f"Char{i} | Show{i}")
    cog._rng = random.Random(gid)
    pool = await cog.config.guild(guild).pool()
    return guild, {int(k): v for k, v in pool.items()}


@pytest.mark.asyncio
async def test_only_epic_and_legendary_and_never_a_repeat_within_the_window(cog):
    guild, pool = await setup(cog, 2001, ["common", "rare", "epic", "epic", "legendary", "legendary", "epic"])
    high = {cid for cid, c in pool.items() if c["rarity"] in ("epic", "legendary")}
    seen = []
    for _ in range(len(high)):
        rnd = await cog.whosthat_round(guild)
        assert rnd["card_id"] in high and rnd["rarity"] in ("epic", "legendary")
        assert len(rnd["stages"]) == 3 and rnd["reveal"] and rnd["name"].startswith("Char")
        seen.append(rnd["card_id"])
    assert len(set(seen)) == len(high)  # 5 eligible cards, window shrinks to 4: no card twice in 5 rounds
    assert await cog.config.guild(guild).whosthat_recent() == seen


@pytest.mark.asyncio
async def test_a_test_round_leaves_the_no_repeat_list_alone_and_empty_pool_gives_none(cog):
    guild, _ = await setup(cog, 2002, ["epic", "legendary"])
    await cog.whosthat_round(guild, record=False)
    assert await cog.config.guild(guild).whosthat_recent() == []
    empty, _ = await setup(cog, 2003, ["common", "rare"])
    assert await cog.whosthat_round(empty) is None


@pytest.mark.asyncio
async def test_retired_cards_are_never_picked(cog):
    guild, pool = await setup(cog, 2004, ["epic", "epic"])
    first = min(pool)
    async with cog.config.guild(guild).pool() as p:
        p[str(first)]["retired"] = True
    for _ in range(5):
        assert (await cog.whosthat_round(guild))["card_id"] != first
