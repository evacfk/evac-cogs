"""Staff browser for reviewing and deleting cards from the pool."""

import asyncio
import io
import logging
from collections import Counter, defaultdict

import discord

from . import curation, deletion, embeds
from .constants import TIERS
from .settings_panel import PanelError
from .views import _InvokerView, _clip

log = logging.getLogger("red.evac-cogs.cardcollect")
PAGE_SIZE = 20
SORT_LABELS = {
    "oldest": "Oldest first",
    "owned": "Least owned first",
    "common": "Rarity · Common first",
    "legendary": "Rarity · Legendary first",
}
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
        self.pages = []
        self.only_duplicates = False
        self.owned_copies = Counter()
        self.hide_flagged = False
        self.hidden_count = 0
        self.order = "oldest"
        self.selected = set()
        self.page = 0
        self.select = None
        self._grid = None
        self.lock = asyncio.Lock()

    async def start(self, send):
        await self.reload_pool()
        self.message = await send(view=self, **await self.render())

    async def reload_pool(self):
        cards = await self.cog._pool_cards(self.guild)
        self.owned_copies, flagged = await deletion.pool_usage(self.cog, self.guild)
        groups = curation.duplicate_groups(cards) if self.only_duplicates else [cards]
        visible_groups = [
            sorted((card for card in group if not self.hide_flagged or card.card_id not in flagged), key=self._sort_key)
            for group in groups
        ]
        visible_groups = sorted((group for group in visible_groups if group), key=lambda group: self._sort_key(group[0]))
        self.pages = [
            group[start : start + PAGE_SIZE]
            for group in visible_groups
            for start in range(0, len(group), PAGE_SIZE)
        ]
        self.hidden_count = sum(map(len, groups)) - sum(map(len, visible_groups))
        self.selected.intersection_update(card.card_id for group in visible_groups for card in group)
        self.page = min(self.page, self.page_count - 1)
        self._grid = None

    def _sort_key(self, card):
        if self.order == "owned":
            return self.owned_copies[card.card_id], card.card_id
        if self.order in ("common", "legendary"):
            rarity = TIERS.index(card.rarity)
            return (rarity if self.order == "common" else -rarity), card.card_id
        return 0, card.card_id

    @property
    def page_count(self):
        return max(1, len(self.pages))

    async def render(self, *, edit=False):
        cards = self.pages[self.page] if self.pages else []
        title = "Duplicate cards" if self.only_duplicates else "Card pool"
        embed = discord.Embed(title=f"{title} · {SORT_LABELS[self.order]}", color=embeds.EMBED_COLOR)
        self.sort_menu.options = [
            discord.SelectOption(label=label, value=order, default=order == self.order)
            for order, label in SORT_LABELS.items()
        ]
        self.toggle_flagged.label = "Show flagged cards" if self.hide_flagged else "Hide flagged cards"
        self.toggle_duplicates.label = "Show all cards" if self.only_duplicates else "Duplicates only"
        if self.select is not None:
            self.remove_item(self.select)
            self.select = None
        self.prev_page.disabled = self.page == 0
        self.next_page.disabled = self.page + 1 == self.page_count
        self.review.disabled = not self.selected
        footer = f"Page {self.page + 1}/{self.page_count} · {len(self.selected)}/{deletion.BATCH_LIMIT} selected"
        if self.hide_flagged:
            footer += f" · {self.hidden_count} hidden (wishlisted, showcased, or upgraded)"
        embed.set_footer(text=footer)
        file = None
        if cards:
            lines = [
                f"`{position:>2}` {'☑' if card.card_id in self.selected else '☐'} {_label(card)}"
                f" · {self.owned_copies[card.card_id]} owned"
                for position, card in enumerate(cards, 1)
            ]
            embed.description = "\n".join(lines)
            shown = {card.card_id for card in cards}
            options = [
                discord.SelectOption(
                    label=_clip(f"{position}. {card.name} (#{card.card_id})", 100),
                    value=str(card.card_id),
                    description=f"{self.owned_copies[card.card_id]} owned · "
                    f"{_clip(card.display_series or card.rarity.title(), 70)}",
                    default=card.card_id in self.selected,
                )
                for position, card in enumerate(cards, 1)
            ]
            placeholder = "Select versions to delete" if self.only_duplicates else "Select cards on this page"
            select = discord.ui.Select(
                placeholder=placeholder, options=options, min_values=0, max_values=len(options), row=0,
            )

            async def select_cards(interaction):
                checked = {int(cid) for cid in select.values}
                await interaction.response.defer()
                async with self.lock:
                    if select is not self.select:
                        await interaction.followup.send("The page changed. Select cards on the current page.", ephemeral=True)
                        return
                    selected = (self.selected - shown) | checked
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
        elif self.hidden_count:
            embed.description = "All matching cards are hidden. Choose **Show flagged cards** to see them."
        elif self.only_duplicates:
            embed.description = "No duplicate cards found."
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

    @discord.ui.button(label="Hide flagged cards", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_flagged(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        async with self.lock:
            self.hide_flagged = not self.hide_flagged
            self.page = 0
            await self.reload_pool()
            await interaction.edit_original_response(view=self, **await self.render(edit=True))

    @discord.ui.button(label="Duplicates only", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_duplicates(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        async with self.lock:
            self.only_duplicates = not self.only_duplicates
            self.page = 0
            await self.reload_pool()
            await interaction.edit_original_response(view=self, **await self.render(edit=True))

    @discord.ui.select(placeholder="Sort cards…", row=2)
    async def sort_menu(self, interaction: discord.Interaction, select: discord.ui.Select):
        order = select.values[0]
        await interaction.response.defer()
        async with self.lock:
            self.order = order
            self.page = 0
            await self.reload_pool()
            await interaction.edit_original_response(view=self, **await self.render(edit=True))

    @discord.ui.button(label="Review deletion", style=discord.ButtonStyle.danger, row=3)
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
