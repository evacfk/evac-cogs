"""Private set review. Only the explicit Post trade button can contact a collector."""
import asyncio
import logging

import discord

from . import embeds, engine
from .constants import FINISHES, GALLERY_VIEW_TIMEOUT_SECONDS
from .finish_set import availability, gap
from .views import _InvokerView, _clip

log = logging.getLogger(__name__)
STALE = "This set or trade has changed. Open **.card → Sets** to check again."


def _name(text):
    return discord.utils.escape_markdown(_clip(text, 90))


def _visible(channel, member):
    return not hasattr(channel, "permissions_for") or channel.permissions_for(member).view_channel


async def _count(cog, guild, **counts):
    try:
        await cog._bump_stats(guild, **counts)
    except Exception:
        log.exception("Could not record set assistance in guild %s", guild.id)


def add_picker(view, cards):
    picker = discord.ui.Select(
        row=2, placeholder="Finish this set…",
        options=[discord.SelectOption(label=_clip(c.display_series or c.series, 100),
                                      description=_clip(f"Missing #{c.card_id} · {c.name}", 100),
                                      value=str(c.card_id)) for c in cards],
    )

    async def choose(interaction):
        wanted = int(picker.values[0])
        await interaction.response.defer(ephemeral=True, thinking=True)
        await open_gap(view.cog, view.target, wanted, interaction)

    picker.callback = choose
    view.add_item(picker)


async def open_gap(cog, member, wanted, interaction):
    guild = member.guild
    state = await cog._member_state(member)
    cards = await cog._pool_cards(guild)
    target = gap(cards, state, wanted)
    if not target:
        await interaction.edit_original_response(content=STALE, embed=None, view=None, attachments=[])
        return
    card, size = target
    matches = [m for m in await cog.trade_matches(member, wanted=wanted, pool=cards)
               if _visible(interaction.channel, m[0])]
    view = GapView(cog, member, card, matches, wanted in state.wishlist)
    embed = discord.Embed(title=f"{_name(card.display_series)} · {size - 1}/{size}",
                          color=embeds.EMBED_COLOR,
                          description=f"**#{wanted} · {_name(card.name)}** · {card.rarity.title()}\n{availability(card)}")
    if card.series in state.sets_claimed:
        reward = "You already earned this set’s bonus."
    else:
        reward = f"First completion · {engine.set_bonus(size):,} wondercoin"
    embed.add_field(name="One card to go", value=reward, inline=False)
    if matches:
        text = "Choose a collector to review a swap privately. Nothing posts until you confirm."
        if len(matches) > 25:
            text += f" Showing 25 of {len(matches)} matches."
    else:
        text = "No matching spare swaps here yet. A collector needs a spare of this card and must want one of yours."
    embed.add_field(name="Spare swaps", value=text, inline=False)
    embed.set_footer(text="Only you can see this · Wishlist pings " + ("off" if state.wish_pings_off else "on"))
    files = []
    art = await asyncio.to_thread(cog._read_card_image, guild, wanted)
    if art:
        try:
            files.append(await cog.render_card_file(guild, card, art, name="missing"))
            embed.set_thumbnail(url="attachment://missing.png")
        except (OSError, ValueError):
            log.warning("Could not render card %s", wanted, exc_info=True)
    cog._collection_views.add(view)
    view.message = await interaction.edit_original_response(content=None, embed=embed, view=view, attachments=files)
    await _count(cog, guild, finish_opens=1, finish_no_match=int(not matches),
                 finish_seasonal=int(bool(card.limited_until)))


class GapView(_InvokerView):
    reject_text = "Open your own Sets tab to find a card."

    def __init__(self, cog, member, card, matches, wished):
        super().__init__(member.id, GALLERY_VIEW_TIMEOUT_SECONDS)
        self.cog, self.member, self.card = cog, member, card
        self.lock = asyncio.Lock()
        self.pairs = {str(other.id): give.card_id for other, give, _ in matches[:25]}
        self.matches = None
        if matches:
            self.matches = discord.ui.Select(placeholder="Review a swap…", row=0, options=[
                discord.SelectOption(label=_clip(other.display_name, 100), value=str(other.id),
                                     description=_clip(f"Give spare #{give.card_id} · {give.name}", 100))
                for other, give, _ in matches[:25]])
            self.matches.callback = self.review
            self.add_item(self.matches)
        self.wish = discord.ui.Button(label="On wishlist" if wished else "Add to wishlist",
                                      disabled=wished, style=discord.ButtonStyle.secondary, row=1)
        self.wish.callback = self.add_wish
        self.add_item(self.wish)

    async def add_wish(self, interaction):
        await interaction.response.defer()
        async with self.lock:
            if self.is_finished():
                return
            note, added = await self.cog.wish_for_gap(self.member, self.card.card_id)
            if added:
                self.wish.disabled = True
                self.wish.label = "On wishlist"
            await interaction.edit_original_response(content=note, view=self)

    async def review(self, interaction):
        other_id = self.matches.values[0]
        await interaction.response.defer()
        async with self.lock:
            if self.is_finished():
                return
            proposal = Proposal(self.cog, self.member, self.card.card_id, int(other_id), self.pairs[other_id])
            current = await proposal.current(interaction.channel)
            if not current:
                await interaction.edit_original_response(content=STALE, embed=None, view=None, attachments=[])
            else:
                other, give, get, mine, theirs = current
                embed = discord.Embed(title="Review swap", color=embeds.EMBED_COLOR,
                                      description=f"With **{_name(other.display_name)}** · no coins")
                for label, card, finish in (("You give", give, mine), ("You receive", get, theirs)):
                    detail = f"**#{card.card_id} · {_name(card.name)}**\n{_name(card.display_series)} · {card.rarity.title()}"
                    if finish:
                        detail += f"\n{FINISHES[finish].title()} stays with its owner."
                    embed.add_field(name=label + " · plain spare", value=detail, inline=False)
                embed.set_footer(text="Post trade mentions the other collector here. Both of you must accept.")
                self.cog._collection_views.add(proposal)
                proposal.message = await interaction.edit_original_response(
                    content=None, embed=embed, view=proposal, attachments=[])
            self.stop()


class Proposal(_InvokerView):
    reject_text = GapView.reject_text

    def __init__(self, cog, member, wanted, other_id, give):
        super().__init__(member.id, GALLERY_VIEW_TIMEOUT_SECONDS)
        self.cog, self.member, self.wanted = cog, member, wanted
        self.other_id, self.give = other_id, give
        self.used = False

    async def current(self, channel):
        guild = self.member.guild
        other = guild.get_member(self.other_id)
        if other is None or other.bot or other.id == self.member.id or not _visible(channel, other):
            return None
        mine = await self.cog._member_state(self.member)
        theirs = await self.cog._member_state(other)
        cards = {c.card_id: c for c in await self.cog._pool_cards(guild)}
        if not gap(cards.values(), mine, self.wanted):
            return None
        mine.wishlist = [self.wanted]  # detached MemberState, never saved
        if engine.wishlist_trade_match(mine, theirs, set(cards)) != (self.give, self.wanted):
            return None
        return other, cards[self.give], cards[self.wanted], mine.finish_of(self.give), theirs.finish_of(self.wanted)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary)
    async def back(self, interaction, button):
        if self.used:
            return await interaction.response.defer()
        self.used = True
        await interaction.response.defer()
        await open_gap(self.cog, self.member, self.wanted, interaction)
        self.stop()

    @discord.ui.button(label="Post trade", style=discord.ButtonStyle.success)
    async def post(self, interaction, button):
        if self.used:
            return await interaction.response.send_message("This review is closed.", ephemeral=True)
        self.used = True
        await interaction.response.defer()
        current = await self.current(interaction.channel)
        note = STALE
        if current:
            try:
                await self.cog.send_trade(interaction.channel.send, self.member, current[0],
                                          suggested=(self.give, self.wanted), finish_target=self.wanted)
            except discord.HTTPException:
                note = "I couldn’t confirm the post. Check this channel before trying again."
            else:
                note = "Trade posted here. Both collectors still need to accept."
                await _count(self.cog, self.member.guild, finish_posts=1)
        await interaction.edit_original_response(content=note, embed=None, view=None)
        self.stop()
