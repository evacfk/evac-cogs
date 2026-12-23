"""Staff browser for reviewing and deleting cards from the pool."""

import asyncio
import io
import logging
from collections import Counter, defaultdict

import discord

from . import deletion, embeds
from .settings_panel import PanelError
from .views import _InvokerView, _clip

log = logging.getLogger("red.evac-cogs.cardcollect")
PAGE_SIZE = 12
USAGE_LABELS = ("Wishlist", "Showcase", "Holo", "Prismatic")


def _label(card):
    name = _clip(discord.utils.escape_mentions(discord.utils.escape_markdown(card.name)), 65)
    series = _clip(discord.utils.escape_mentions(discord.utils.escape_markdown(card.display_series)), 60)
    return f"**{name}**{f' · {series}' if series else ''} · {card.rarity.title()} · `#{card.card_id}`"


class PoolCleanupView(_InvokerView):
    reject_text = "Only the person who opened this browser can use it."

    def __init__(self, cog, member):
        super().__init__(member.id, 600)
        self.cog = cog
        self.guild = member.guild
        self.cards = []
        self.selected = set()
        self.page = 0
        self.select = None
        self._grid = None
        self.lock = asyncio.Lock()

    async def start(self, send):
        await self.reload_pool()
        self.message = await send(view=self, **await self.render())

    async def reload_pool(self):
        self.cards = sorted(await self.cog._pool_cards(self.guild), key=lambda card: card.card_id)
        self.selected.intersection_update(card.card_id for card in self.cards)
        self.page = min(self.page, self.page_count - 1)
        self._grid = None

    @property
    def page_count(self):
        return max(1, (len(self.cards) + PAGE_SIZE - 1) // PAGE_SIZE)

    async def render(self, *, edit=False):
        start = self.page * PAGE_SIZE
        cards = self.cards[start : start + PAGE_SIZE]
        embed = discord.Embed(title="Card pool · oldest first", color=embeds.EMBED_COLOR)
        if self.select is not None:
            self.remove_item(self.select)
            self.select = None
        self.prev_page.disabled = self.page == 0
        self.next_page.disabled = self.page + 1 == self.page_count
        self.review.disabled = not self.selected
        embed.set_footer(text=f"Page {self.page + 1}/{self.page_count} · {len(self.selected)}/{deletion.BATCH_LIMIT} selected")
        file = None
        if cards:
            lines = [
                f"`{position:>2}` {'☑' if card.card_id in self.selected else '☐'} {_label(card)}"
                for position, card in enumerate(cards, 1)
            ]
            embed.description = "\n".join(lines)
            shown = {card.card_id for card in cards}
            options = [
                discord.SelectOption(
                    label=_clip(f"{position}. {card.name} (#{card.card_id})", 100),
                    value=str(card.card_id),
                    description=_clip(card.display_series or card.rarity.title(), 100),
                    default=card.card_id in self.selected,
                )
                for position, card in enumerate(cards, 1)
            ]
            select = discord.ui.Select(
                placeholder="Select cards on this page", options=options, min_values=0, max_values=len(options), row=0,
            )

            async def select_cards(interaction):
                await interaction.response.defer()
                async with self.lock:
                    selected = (self.selected - shown) | {int(cid) for cid in select.values}
                    if len(selected) > deletion.BATCH_LIMIT:
                        await interaction.followup.send(
                            f"Select up to {deletion.BATCH_LIMIT} cards per batch.", ephemeral=True,
                        )
                        return
                    self.selected = selected
                    await interaction.edit_original_response(view=self, **await self.render(edit=True))

            select.callback = select_cards
            self.select = select
            self.add_item(select)
            if self._grid is None or self._grid[0] != self.page:
                data = await self.cog.pool_grid_png(self.guild, cards, shown)
                self._grid = (self.page, data)
            file = discord.File(io.BytesIO(self._grid[1]), filename="pool.png")
            embed.set_image(url="attachment://pool.png")
        else:
            embed.description = "The card pool is empty."
        if edit:
            return {"embed": embed, "attachments": [file] if file else []}
        return {"embed": embed, **({"file": file} if file else {})}

    async def _turn(self, interaction, step):
        await interaction.response.defer()
        async with self.lock:
            self.page = max(0, min(self.page_count - 1, self.page + step))
            await interaction.edit_original_response(view=self, **await self.render(edit=True))

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary, row=1)
    async def prev_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._turn(interaction, -1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary, row=1)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._turn(interaction, 1)

    @discord.ui.button(label="Review deletion", style=discord.ButtonStyle.danger, row=1)
    async def review(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        try:
            preview = await deletion.preview(self.cog, self.guild, interaction.user, set(self.selected))
        except PanelError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            await self.refresh()
            return
        prompt = DeleteConfirmView(self, preview)
        self.cog._collection_views.add(prompt)
        prompt.message = await interaction.followup.send(
            prompt.summary(), embed=prompt.card_list(), view=prompt, ephemeral=True, wait=True,
        )

    async def refresh(self):
        if self.message is not None and not self.is_finished():
            try:
                async with self.lock:
                    await self.reload_pool()
                    await self.message.edit(view=self, **await self.render(edit=True))
            except discord.HTTPException:
                log.warning("cardcollect: couldn't refresh the pool browser", exc_info=True)


class DeleteConfirmView(_InvokerView):
    reject_text = "Only the person who opened this preview can confirm it."

    def __init__(self, browser, preview):
        super().__init__(browser.invoker_id, 120)
        self.browser = browser
        self.preview = preview
        self.usage = defaultdict(Counter)
        for impact in preview.impacts:
            counts = self.usage[impact.card_id]
            counts["Owned"] += impact.copies
            counts["Wishlist"] += impact.wishlisted
            counts["Showcase"] += impact.showcased
            counts["Holo"] += impact.finish == 1
            counts["Prismatic"] += impact.finish == 2
        self.flagged = {
            cid for cid, counts in self.usage.items() if any(counts[label] for label in USAGE_LABELS)
        }
        if self.flagged:
            self.confirm.label = "Delete including flagged cards"
        else:
            self.remove_item(self.keep_flagged)

    def summary(self):
        copies = sum(impact.copies for impact in self.preview.impacts)
        owners = sum(any(impact.copies for impact in entries) for entries in self.preview.members.values())
        copy_text = "1 copy" if copies == 1 else f"{copies} copies"
        owner_text = "1 member" if owners == 1 else f"{owners} members"
        text = (
            f"**Permanently delete these cards?** This removes {copy_text} from {owner_text}, "
            "along with the cards’ artwork, upgrades, wishlist entries and showcase slots. "
            "Series checklists may change. Earned duplicate tokens and set rewards stay. "
            "This cannot be undone."
        )
        if self.flagged:
            count = len(self.flagged)
            text += (f"\n\n⚠️ Flagged cards ({count}) are wishlisted, showcased, or upgraded. "
                     "Choose **Keep flagged cards** to take them out of this batch.")
        return text

    def card_list(self):
        lines = []
        for card in self.preview.cards:
            counts = self.usage[card.card_id]
            flags = " · ".join(f"{label} {counts[label]}" for label in USAGE_LABELS if counts[label])
            name = _clip(discord.utils.escape_markdown(card.name), 40)
            series = _clip(discord.utils.escape_markdown(card.display_series), 22) or card.rarity.title()
            line = f"`#{card.card_id}` **{name}** · {series} · {counts['Owned']} owned"
            lines.append(f"{line} · ⚠️ {flags}" if flags else line)
        return discord.Embed(
            title=f"{len(lines)} card{'s' if len(lines) != 1 else ''} selected",
            description="\n".join(lines), color=embeds.EMBED_COLOR,
        )

    @discord.ui.button(label="Confirm deletion", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.is_finished():
            await interaction.response.send_message("This review is closed.", ephemeral=True)
            return
        self.stop()
        await interaction.response.defer()
        browser = self.browser
        try:
            done = await deletion.confirm(browser.cog, browser.guild, interaction.user, self.preview)
        except PanelError as exc:
            await interaction.edit_original_response(content=str(exc), view=None)
        except Exception:
            log.exception("cardcollect: couldn't commit card deletion in guild %s", browser.guild.id)
            await interaction.edit_original_response(content="Could not complete the deletion. Refresh the pool before trying again.", view=None)
        else:
            count = len(self.preview.cards)
            content = f"Deleted {count} card{'s' if count != 1 else ''} from the pool."
            if not done:
                content += " Some cleanup is pending and will retry automatically."
            await interaction.edit_original_response(content=content, view=None)
        await browser.refresh()

    @discord.ui.button(label="Keep flagged cards", style=discord.ButtonStyle.primary)
    async def keep_flagged(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.is_finished():
            await interaction.response.send_message("This review is closed.", ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(
            content="Flagged cards were taken out of your selection. Review the remaining cards before deleting.", view=None,
        )
        async with self.browser.lock:
            self.browser.selected.difference_update(self.flagged)
        await self.browser.refresh()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.is_finished():
            await interaction.response.send_message("This review is closed.", ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(content="Deletion cancelled.", view=None)
