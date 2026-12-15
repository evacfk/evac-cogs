"""2.26.0: the `.card daily` reply is short. Three lines at most, a small thumbnail, the duplicate-token
explanation only for a member's first few duplicates, and (when the Wondercasino hub runs it) everything but the
pull itself goes to the clicker privately. Also counts hub pulls against typed pulls for `.card diagnostics`."""

import io
from types import SimpleNamespace

import discord
import pytest
from PIL import Image

from cardcollect import embeds, engine, views
from cardcollect.models import MemberState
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
from test_packs import PrivateReplies
from test_selling_and_nudges import set_state, setup


RARE_ONLY = {"common": 0, "rare": 1, "epic": 0, "legendary": 0}


def lines_of(text):
    return [line for line in (text or "").split("\n") if line.strip()]


@pytest.mark.asyncio
async def test_a_typed_pull_is_three_lines_at_most_with_a_streak_and_the_pack_button(cog):
    guild, _ad, a, channel, _ids = await setup(cog, 1101)
    ctx = FakeCtx(a, guild, channel)
    await cog.card.commands["daily"].callback(cog, ctx)
    msg = ctx.sent[-1]
    assert len(lines_of(msg.content)) <= 3
    assert "pulled" in msg.content and "-day streak" in msg.content
    assert "one guaranteed rare" not in msg.content and "Want more" not in msg.content
    assert isinstance(msg.view, views.PackView)  # the button still carries the price and the offer


@pytest.mark.asyncio
async def test_the_pull_image_is_a_small_thumbnail(cog):
    guild, _ad, a, channel, _ids = await setup(cog, 1102)
    ctx = FakeCtx(a, guild, channel)
    await cog.card.commands["daily"].callback(cog, ctx)
    (attachment,) = ctx.sent[-1].files
    attachment.fp.seek(0)
    with Image.open(io.BytesIO(attachment.fp.read())) as img:
        assert img.width <= 260 and img.height <= 364


@pytest.mark.asyncio
async def test_a_first_duplicate_token_gets_the_full_explanation(cog):
    guild, _ad, a, channel, ids = await setup(cog, 1103)
    await cog.config.guild(guild).daily_weights.set(RARE_ONLY)
    await set_state(cog, a, collection=[ids["Holo One"], ids["Holo One"], ids["Plain One"], ids["Plain One"]])
    ctx = FakeCtx(a, guild, channel)
    await cog.card.commands["daily"].callback(cog, ctx)
    text = ctx.sent[-1].content
    assert "keep it to upgrade" in text and "`.card sell`" in text
    assert (await cog._member_state(a)).dup_tips == 1


@pytest.mark.asyncio
async def test_after_three_tips_a_duplicate_token_is_a_short_line(cog):
    guild, _ad, a, channel, ids = await setup(cog, 1104)
    await cog.config.guild(guild).daily_weights.set(RARE_ONLY)
    await set_state(cog, a, collection=[ids["Holo One"], ids["Holo One"], ids["Plain One"], ids["Plain One"]],
                    dup_tips=3)
    ctx = FakeCtx(a, guild, channel)
    await cog.card.commands["daily"].callback(cog, ctx)
    text = ctx.sent[-1].content
    assert "Duplicate token" in text and "sells for" in text
    assert "keep it to upgrade" not in text and "enough duplicates" not in text
    assert "can upgrade to Holo" in text and "50,000" in text and "`.card find" in text
    assert len(lines_of(text)) <= 4  # headline, duplicate/upgrade, streak (+ at most one more)
    assert (await cog._member_state(a)).dup_tips == 3  # no tip shown, so nothing counted


@pytest.mark.asyncio
async def test_the_full_explanation_is_shown_for_three_duplicates_then_stops(cog, monkeypatch):
    guild, _ad, a, channel, ids = await setup(cog, 1105)
    await cog.config.guild(guild).daily_weights.set(RARE_ONLY)
    await set_state(cog, a, collection=[ids["Holo One"], ids["Holo One"], ids["Plain One"], ids["Plain One"]])
    shown = []
    for day in range(1, 5):
        monkeypatch.setattr(engine, "today_str", lambda tz, now=None, d=day: f"2026-12-0{d}")
        ctx = FakeCtx(a, guild, channel)
        await cog.card.commands["daily"].callback(cog, ctx)
        shown.append("keep it to upgrade" in ctx.sent[-1].content)
    assert shown == [True, True, True, False]


@pytest.mark.asyncio
async def test_a_streak_bonus_day_says_so_in_the_footer_line(cog, monkeypatch):
    guild, _ad, a, channel, _ids = await setup(cog, 1106)
    monkeypatch.setattr(engine, "today_str", lambda tz, now=None: "2026-11-07")
    await set_state(cog, a, daily_pull_date="2026-11-06", daily_streak=6)
    ctx = FakeCtx(a, guild, channel)
    await cog.card.commands["daily"].callback(cog, ctx)
    footer = lines_of(ctx.sent[-1].content)[-1]
    assert "bonus day" in footer and "half price" in footer and "7-day streak" in footer


# --- the hub path ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_hub_pull_posts_only_the_pull_publicly_and_the_rest_privately(cog):
    guild, _ad, a, channel, ids = await setup(cog, 1108)
    await cog.config.guild(guild).daily_weights.set(RARE_ONLY)
    await set_state(cog, a, collection=[ids["Holo One"], ids["Holo One"], ids["Plain One"], ids["Plain One"]])
    ctx = FakeCtx(a, guild, channel)
    ctx.reply_privately = private = PrivateReplies()
    await cog.card.commands["daily"].callback(cog, ctx)

    public = ctx.sent[-1]
    assert "pulled" in public.content and public.files and public.view is None
    assert "streak" not in public.content and "token" not in public.content.lower()
    assert len(lines_of(public.content)) == 1

    (text, kwargs, private_msg), = private.replies
    assert "-day streak" in text and "oken" in text and "`.card find" in text
    pack_view = kwargs["view"]
    assert isinstance(pack_view, views.PackView) and pack_view.reveal_channel is channel
    assert pack_view.message is private_msg


@pytest.mark.asyncio
async def test_a_hub_pull_falls_back_to_a_public_reply_if_the_private_one_fails(cog):
    guild, _ad, a, channel, _ids = await setup(cog, 1109)

    async def broken(*args, **kwargs):
        raise discord.HTTPException(SimpleNamespace(status=500, reason="boom"), "boom")

    ctx = FakeCtx(a, guild, channel)
    ctx.reply_privately = broken
    await cog.card.commands["daily"].callback(cog, ctx)
    texts = [m.content for m in ctx.sent]
    assert any("pulled" in t for t in texts)
    assert any("-day streak" in t for t in texts)  # the streak line wasn't lost
    assert any(isinstance(m.view, views.PackView) for m in ctx.sent)  # nor the pack button


# --- counting hub pulls against typed pulls --------------------------------------


@pytest.mark.asyncio
async def test_pulls_are_counted_by_how_they_were_started(cog, monkeypatch):
    guild, _ad, a, channel, _ids = await setup(cog, 1110)
    b = FakeMember(11109, guild)
    guild.members[b.id] = b
    await cog.card.commands["daily"].callback(cog, FakeCtx(a, guild, channel))
    hub_ctx = FakeCtx(b, guild, channel)
    hub_ctx.reply_privately = PrivateReplies()
    await cog.card.commands["daily"].callback(cog, hub_ctx)
    stats = await cog.config.guild(guild).stats()
    assert stats["pull_via_typed"] == 1 and stats["pull_via_hub"] == 1 and stats["pull_via_since"]
    # "already pulled" is not a pull, so it doesn't count
    await cog.card.commands["daily"].callback(cog, FakeCtx(a, guild, channel))
    assert (await cog.config.guild(guild).stats())["pull_via_typed"] == 1


def test_diagnostics_shows_the_hub_and_typed_split():
    stats = {"since": 1, "daily_pulls": {"2026-12-15": 4}, "pull_via_hub": 3, "pull_via_typed": 1,
             "pull_via_since": 1765800000}
    embed = embeds.diagnostics_embed({}, 0.01, 300, 1765800000, "Wonderland", stats=stats)
    text = " ".join(f.value for f in embed.fields)
    assert "Hub **3**" in text and "typed **1**" in text and "75%" in text


def test_the_duplicate_tip_counter_survives_a_save_and_load():
    state = MemberState(dup_tips=2)
    assert MemberState.from_dict(state.to_dict()).dup_tips == 2
    assert MemberState.from_dict({}).dup_tips == 0
