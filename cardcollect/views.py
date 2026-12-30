"""Discord UI for cardcollect: the pick buttons under every drop, the `.card`
collection tabs, `.card find`, `.card sell`, the card-request review buttons,
and the admin series-import views. All game logic lives in the cog (and
engine.py); this module is only the interaction plumbing.

The pick buttons and the request-review buttons are *persistent* (fixed
custom_ids, a shared instance registered in `CardCollect.cog_load`), so a press
that arrives after a restart still reaches the cog and is answered, instead of
Discord's generic "This interaction failed".
"""

import asyncio
import io
import logging
from collections import Counter

import discord

from . import embeds, engine, import_characters, imagegen, winter
from .constants import (
    ACTIVITY_TIMEZONE,
    ART_UPLOAD_WAIT_SECONDS,
    CARD_DETAIL_MAX_LENGTH,
    FIND_GRID_PAGE_SIZE,
    GALLERY_PAGE_SIZE,
    GALLERY_VIEW_TIMEOUT_SECONDS,
    MAX_DROP_SIZE,
    PACK_SIZE,
    PICK_BUTTON_PREFIX,
    PING_TOGGLE_ID,
    REQUEST_ADD_ID,
    REQUEST_APPROVE_ID,
    REQUEST_DECLINE_ID,
    REQUEST_MAX_LENGTH,
    SERIES_IMPORT_DEFAULT,
    SERIES_VIEW_TIMEOUT_SECONDS,
    TIERS,
    TRADE_MAX_CARDS,
    TRADE_TIMEOUT_SECONDS,
    UPLOAD_CANCELLED,
)
from .settings_panel import PanelError

log = logging.getLogger("red.evac-cogs.cardcollect")

FIND_PAGE_SIZE = 20  # results per page in `.card find`'s list view (a dropdown holds 25 at most)
DRAW_OVER_TEXT = "This drop is over — its draw has already closed."


# ---------------------------------------------------------------------------
# admin views: `.card importseries` and the rarity dropdown on `.card info`
# ---------------------------------------------------------------------------


def _clip(text: str, length: int) -> str:
    text = str(text)
    return text if len(text) <= length else text[: length - 1] + "…"


class _InvokerView(discord.ui.View):
    """A view only the person who opened it may use."""

    reject_text = "Only the admin who ran this can use it."

    def __init__(self, invoker_id: int, timeout: float):
        super().__init__(timeout=timeout)
        self.invoker_id = invoker_id
        self.message = None  # set by whoever sends the message carrying this view

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.invoker_id:
            await interaction.response.send_message(self.reject_text, ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                log.warning("cardcollect: couldn't disable a timed-out admin view", exc_info=True)


class SeriesPickView(_InvokerView):
    """Step 1 of `.card importseries`: choose which AniList match is meant."""

    def __init__(self, cog, invoker_id: int, results):
        super().__init__(invoker_id, SERIES_VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.results = {str(m["id"]): m for m in results}
        options = []
        for m in results:
            detail = " · ".join(
                x for x in (str(m.get("format") or "").replace("_", " ").title(), str(m.get("year") or "")) if x
            )
            options.append(
                discord.SelectOption(label=_clip(m["title"], 100), value=str(m["id"]), description=_clip(detail, 100) or None)
            )
        self.select = discord.ui.Select(placeholder="Pick a series…", options=options)
        self.select.callback = self._picked
        self.add_item(self.select)

    async def _picked(self, interaction: discord.Interaction):
        media = self.results[self.select.values[0]]
        await interaction.response.defer()  # fetching its characters can take a few seconds
        preview = await self.cog.build_series_preview(interaction.guild, media)
        if isinstance(preview, str):  # a friendly failure message
            await interaction.edit_original_response(content=preview, embed=None, view=None)
            self.stop()
            return
        view = SeriesPreviewView(self.cog, self.invoker_id, preview)
        view.message = await interaction.edit_original_response(content=None, view=view, **view.payload())
        self.stop()


class AdjustModal(discord.ui.Modal):
    changes = discord.ui.TextInput(
        label="Delete a line to leave it out",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=4000,
    )

    def __init__(self, preview_view: "SeriesPreviewView"):
        super().__init__(title="Adjust the import", timeout=600)
        self.preview_view = preview_view
        selected = import_characters.select_top(
            preview_view.preview.built, preview_view.limit, preview_view.preview.overrides, preview_view.preview.skips
        )
        self.changes.default = "\n".join(f"{e['name']}: {e['rarity']}" for e in selected["entries"])[:4000]
        self.changes.placeholder = "Name: epic   |   skip 3, 7-9   |   unskip 3"

    async def on_submit(self, interaction: discord.Interaction):
        view = self.preview_view
        preview = view.preview
        entries = preview.built["entries"]  # every new character checked, not just the top slice
        base = {e["rank"]: e["rarity"] for e in entries}
        text = str(self.changes.value or "")
        parsed = import_characters.parse_adjustments(text, entries)
        notes = list(parsed["problems"])
        if text.strip():
            for rank, tier in parsed["overrides"].items():
                if tier == base[rank]:
                    preview.overrides.pop(rank, None)  # back to what its favourites say
                else:
                    preview.overrides[rank] = tier
            mentioned = set(parsed["overrides"])  # characters that still have a line: they are imported
            preview.skips -= mentioned
            # a character shown in the box whose line was deleted is left out -- but only when
            # the box still has character lines (not skip-only edits) and every line was readable
            if mentioned and not parsed["problems"]:
                shown = {e["rank"] for e in entries if e["rank"] < view.limit}
                preview.skips |= shown - mentioned
            elif mentioned:
                notes.append("Because of that, deleted lines were NOT treated as skips. Fix it and open Adjust again.")
            preview.skips |= parsed["skip"]
            preview.skips -= parsed["unskip"]
        view.refresh_buttons()
        await interaction.response.edit_message(view=view, **view.payload())
        if notes:
            await interaction.followup.send("Couldn't apply:\n" + "\n".join(f"• {x}" for x in notes[:10]), ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        log.error("cardcollect: adjust modal error", exc_info=error)


RarityModal = AdjustModal  # the pop-up's old name


class SeriesPreviewView(_InvokerView):
    """Step 2 of `.card importseries`: the dry-run preview. Nothing is written
    until one of the Import buttons is pressed."""

    def __init__(self, cog, invoker_id: int, preview):
        super().__init__(invoker_id, SERIES_VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.preview = preview
        self.total = len(preview.info["characters"])
        self.limit = min(SERIES_IMPORT_DEFAULT, self.total) or SERIES_IMPORT_DEFAULT
        self._busy = False
        self._listening = False

        self.import_top = discord.ui.Button(label=f"Import top {self.limit}", style=discord.ButtonStyle.success)
        self.import_top.callback = self._import_top
        self.add_item(self.import_top)
        self.import_all = None
        if self.total > self.limit:
            self.import_all = discord.ui.Button(label=f"Import all {self.total}", style=discord.ButtonStyle.primary)
            self.import_all.callback = self._import_all
            self.add_item(self.import_all)
        self.replace_art = discord.ui.Button(label="Replace art", style=discord.ButtonStyle.secondary)
        self.replace_art.callback = self._replace_art
        self.add_item(self.replace_art)
        self.adjust = discord.ui.Button(label="Adjust", style=discord.ButtonStyle.secondary)
        self.adjust.callback = self._adjust
        self.add_item(self.adjust)
        self.cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.danger)
        self.cancel.callback = self._cancel
        self.add_item(self.cancel)

        self.refresh_buttons()

    def refresh_buttons(self):
        """Grey out Import when nothing would be added, and the edit buttons
        when there is nothing new to edit."""
        preview = self.preview
        top = import_characters.select_top(preview.built, self.limit, skip=preview.skips)
        self.import_top.disabled = not top["entries"] and not top["links"]
        nothing_new = not preview.built["entries"]
        self.adjust.disabled = nothing_new
        self.replace_art.disabled = nothing_new
        if self.import_all is not None:
            everything = import_characters.select_top(preview.built, self.total, skip=preview.skips)
            self.import_all.disabled = not everything["entries"] and not everything["links"]

    def payload(self, send: bool = False) -> dict:
        """What the preview message shows right now: the embed with its
        numbered art grid. `send=True` is for a brand-new message (which takes
        `files=`); an edit replaces its attachments instead."""
        embed = embeds.series_preview_embed(self.preview, self.limit)
        files = []
        if any(e["rank"] < self.limit for e in self.preview.built["entries"]):
            embed.set_image(url="attachment://contact_sheet.png")
            files = [self.cog.contact_sheet_file(self.preview, self.limit)]
        return {"embed": embed, "files" if send else "attachments": files}

    async def _run_import(self, interaction: discord.Interaction, limit: int):
        if self._busy:
            await interaction.response.send_message("Already importing, give it a moment.", ephemeral=True)
            return
        self._busy = True
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content="Importing, downloading the art…", view=self)
        try:
            embed = await self.cog.commit_series(interaction.guild, self.preview, limit)
        except Exception:
            log.exception("cardcollect: series import crashed")
            await interaction.edit_original_response(
                content="Something went wrong during the import. Some characters may have been added; "
                "check `.card diagnostics` (it lists the whole pool) before running it again.",
                embed=None,
                view=None,
            )
            self.stop()
            return
        await interaction.edit_original_response(content=None, embed=embed, attachments=[], view=None)
        self.stop()

    async def _import_top(self, interaction: discord.Interaction):
        await self._run_import(interaction, self.limit)

    async def _import_all(self, interaction: discord.Interaction):
        await self._run_import(interaction, self.total)

    async def _adjust(self, interaction: discord.Interaction):
        await interaction.response.send_modal(AdjustModal(self))

    async def _replace_art(self, interaction: discord.Interaction):
        if self._listening:
            await interaction.response.send_message("Already waiting for an image from you.", ephemeral=True)
            return
        self._listening = True
        await interaction.response.send_message(
            "Send the new picture in this channel as an image upload, with the card **number** (or name) as the "
            f"message text, like `4`. I'll wait {ART_UPLOAD_WAIT_SECONDS}s for each one, so you can send several in "
            "a row. Type `done` when you're finished.",
            ephemeral=True,
        )
        try:
            while not self.is_finished():
                message = await self.cog.wait_for_upload(interaction.channel.id, interaction.user.id, ART_UPLOAD_WAIT_SECONDS)
                if message is None or (message.content or "").strip().lower() in ("done", "stop", "cancel"):
                    break
                if self.is_finished() or self._busy:
                    break  # the import started or was cancelled while we waited; leave the result message alone
                entry, problem = import_characters.resolve_entry(message.content, self.preview.built["entries"])
                if entry is None:
                    await interaction.followup.send(f"{problem} Send the image again with its number.", ephemeral=True)
                    continue
                data, problem = await self.cog.read_uploaded_art(message)
                if data is None:
                    await interaction.followup.send(problem, ephemeral=True)
                    continue
                self.preview.art[entry["rank"]] = data
                self.preview.skips.discard(entry["rank"])
                number = import_characters.entry_numbers(self.preview.built)[entry["rank"]]
                if self.message is not None and entry["rank"] < self.limit:
                    await self.message.edit(view=self, **self.payload())
                await interaction.followup.send(
                    f"Art for **{entry['name']}** (#{number}) replaced. Send another, or type `done`.", ephemeral=True
                )
        finally:
            self._listening = False

    async def _cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            content="Import cancelled. Nothing was added.", embed=None, attachments=[], view=None
        )
        self.stop()


# ---------------------------------------------------------------------------
# the draw: one button per card under every drop
# ---------------------------------------------------------------------------


class DrawView(discord.ui.View):
    """The buttons under a drop: one per card. Pressing one enters (or moves)
    the member's pick for that card; the draw itself happens when the window
    closes (CardCollect._resolve_drop).

    Two flavours share this class. A drop's own view (`cards` given) labels each
    button with its card and times out shortly after the draw. The *persistent*
    view (`cards=None`, registered once in cog_load) has generic labels and
    never times out: it exists so a press on a drop that predates a restart
    still lands in the cog and is answered ("this drop is over") instead of
    Discord's "This interaction failed"."""

    def __init__(self, cog, cards=None, window: float = 90, ping_button: bool = True):
        super().__init__(timeout=None if cards is None else window + 120)
        self.cog = cog
        count = MAX_DROP_SIZE if cards is None else len(cards)
        for position in range(count):
            card = cards[position] if cards is not None else None
            label = _clip(f"{position + 1}  {card.name}", 80) if card is not None else f"Card {position + 1}"
            button = discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.secondary,
                custom_id=f"{PICK_BUTTON_PREFIX}{position}",
                emoji=embeds.RARITY_EMOJI.get(card.rarity) if card is not None else None,
            )
            button.callback = self._callback_for(position)
            self.add_item(button)
        if ping_button:  # own row: a full drop already fills row 0
            toggle = discord.ui.Button(
                label="Card pings: opt in / out", style=discord.ButtonStyle.primary, custom_id=PING_TOGGLE_ID,
                emoji="\U0001f514", row=1,
            )
            toggle.callback = self._toggle_ping
            self.add_item(toggle)

    async def _toggle_ping(self, interaction: discord.Interaction):
        try:
            await interaction.response.defer(ephemeral=True)
        except discord.HTTPException:
            log.warning("cardcollect: couldn't acknowledge a ping toggle", exc_info=True)
        try:
            text = await self.cog.toggle_drop_ping(interaction.user)
        except Exception:
            log.exception("cardcollect: toggling the card ping role failed")
            text = "Something went wrong with that -- try again."
        try:
            await interaction.followup.send(text, ephemeral=True)
        except discord.HTTPException:
            log.warning("cardcollect: couldn't send a ping toggle reply", exc_info=True)

    def _callback_for(self, position: int):
        async def pressed(interaction: discord.Interaction):
            await self._pressed(interaction, position)

        return pressed

    async def _pressed(self, interaction: discord.Interaction, position: int):
        # Record the pick BEFORE acknowledging the interaction: the acknowledgement
        # is a network round trip whose speed varies per member, and a press made
        # before the draw closes must count however slow it is.
        drop, previous = self.cog.register_pick(interaction.user, interaction.message.id, position)
        try:
            await interaction.response.defer(ephemeral=True)
        except discord.HTTPException:
            log.warning("cardcollect: couldn't acknowledge a pick", exc_info=True)
        if drop is None:
            text = DRAW_OVER_TEXT
        else:
            try:
                text = await self.cog.pick_reply(interaction.user, drop, position, previous)
            except Exception:
                log.exception("cardcollect: building a pick reply failed")
                text = "Your pick was recorded, but I couldn't build the confirmation."
        try:
            await interaction.followup.send(text, ephemeral=True)
        except discord.HTTPException:
            log.warning("cardcollect: couldn't send a pick reply", exc_info=True)


# ---------------------------------------------------------------------------
# `.card`: the collection with Collection / Sets / Wishlist tabs
# ---------------------------------------------------------------------------


class CollectionView(_InvokerView):
    """`.card`: tabs over one member's collection. Collection is the image
    gallery (paged); Sets shows series progress; Wishlist (your own only) lists
    the cards you're waiting for, with a ping switch and a remover. Only the
    person who ran the command can use the buttons."""

    reject_text = "Only the person who ran `.card` can use these buttons."

    def __init__(self, cog, invoker_id: int, target, own: bool, *, ctx=None):
        super().__init__(invoker_id, GALLERY_VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.target = target
        self.own = own
        self.ctx = ctx
        self.mode = "collection"
        self.page = 0
        self.pages = []
        self._render_lock = asyncio.Lock()
        self._rebuild()

    # -- items --------------------------------------------------------------

    def _rebuild(self, wish_cards=(), pings_off=False):
        self.clear_items()
        self.prev = self.next = self.pings = self.remover = None
        if len(self.pages) > 1:
            self.prev = discord.ui.Button(label="◀ Prev", style=discord.ButtonStyle.secondary, disabled=self.page == 0)
            self.prev.callback = self._on_prev
            self.next = discord.ui.Button(
                label="Next ▶", style=discord.ButtonStyle.secondary, disabled=self.page >= len(self.pages) - 1
            )
            self.next.callback = self._on_next
            self.add_item(self.prev)
            self.add_item(self.next)
        tabs = [("collection", "Collection"), ("sets", "Sets")] + ([("wishlist", "★ Wishlist")] if self.own else [])
        for mode, label in tabs:
            button = discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.primary if mode == self.mode else discord.ButtonStyle.secondary,
                row=1,
            )
            button.callback = self._tab_callback(mode)
            self.add_item(button)
        if self.own:
            actions = [
                ("Open Pack", "🎁", self._on_packs),
                ("Trades", "🤝", self._on_trades),
            ]
            if self.ctx is not None and callable(getattr(self.cog.bot.get_cog("CharacterBuild"), "open_builder", None)):
                actions.append(("My Character", "🎴", self._on_builder))
            for label, emoji, callback in actions:
                button = discord.ui.Button(
                    label=label, emoji=emoji, row=4,
                    style=discord.ButtonStyle.success if label == "Open Pack" else discord.ButtonStyle.secondary,
                )
                button.callback = callback
                self.add_item(button)
        if self.mode == "wishlist":
            self.pings = discord.ui.Button(
                label="Pings: OFF" if pings_off else "Pings: ON",
                style=discord.ButtonStyle.secondary if pings_off else discord.ButtonStyle.success,
                row=2,
            )
            self.pings.callback = self._on_pings
            self.add_item(self.pings)
            if wish_cards:
                self.remover = discord.ui.Select(
                    placeholder="Remove from wishlist…",
                    min_values=1,
                    max_values=len(wish_cards),
                    options=[
                        discord.SelectOption(label=_clip(c.name, 100), value=str(c.card_id), description=_clip(c.display_series, 100) or None)
                        for c in wish_cards
                    ],
                    row=3,
                )
                self.remover.callback = self._on_remove
                self.add_item(self.remover)

    # -- rendering -----------------------------------------------------------

    async def render(self, mode=None) -> dict:
        """What the message should show for `mode`: {content, embed, file}, and
        the items rebuilt to match."""
        if mode is not None:
            self.mode = mode
            self.page = 0
        guild = self.target.guild
        state = await self.cog._member_state(self.target)
        whose = "Your" if self.own else f"{self.target.display_name}'s"
        payload = {"content": None, "embed": None, "file": None}
        wish_cards, pings_off = (), False
        if self.mode == "sets":
            sets = engine.build_sets(await self.cog._pool_cards(guild))
            rows = engine.set_progress(sets, state.collection)
            self.pages = await self.cog.sets_pages(guild, state, whose, sets=sets, rows=rows)
            self.page = min(self.page, len(self.pages) - 1)
            payload["embed"] = self.pages[self.page]
        elif self.mode == "wishlist":
            self.pages = []
            wish_cards = await self.cog.wishlist_cards(guild, state)
            pings_off = state.wish_pings_off
            payload["embed"] = await self.cog.wishlist_embed(guild, state)
        else:
            entries = await self.cog.collection_entries(guild, state)
            if not entries:
                payload["embed"] = discord.Embed(
                    title=f"{whose} collection",
                    description=(
                        "No cards yet. Watch for drops, or tap **Daily Cards** in <#1530348323330986005>."
                        if self.own
                        else f"{self.target.display_name} hasn't collected any cards yet."
                    ),
                    color=embeds.EMBED_COLOR,
                )
                self.pages = []
            else:
                self.pages = [entries[i : i + GALLERY_PAGE_SIZE] for i in range(0, len(entries), GALLERY_PAGE_SIZE)]
                self.page = min(self.page, len(self.pages) - 1)
                gallery = await asyncio.to_thread(
                    imagegen.render_gallery,
                    self.pages[self.page],
                    showcase_card_ids=state.showcase_card_ids if self.page == 0 else (),
                    quantities=Counter(state.collection),
                    showcase_pool=entries,
                    finishes={cid: state.finish_of(cid) for cid in state.finishes},
                )
                payload["file"] = (gallery, "collection.png")
                label = f"{whose} collection"
                standing = await self.cog.standing(guild, self.target)
                if standing is not None:
                    score, rank, ranked = standing
                    label += f" · score **{score:,}** · #{rank} of {ranked} on the server"
                if len(self.pages) > 1:
                    label += f" (page {self.page + 1}/{len(self.pages)})"
                payload["content"] = label
        self._rebuild(wish_cards, pings_off)
        if self.own and self.mode == "sets":
            from .finish_set import page_gaps
            from .finish_ui import add_picker
            gaps = page_gaps(sets, rows, state, self.page)
            if gaps:
                add_picker(self, gaps)
        return payload

    @staticmethod
    def for_send(payload: dict) -> dict:
        kwargs = {"content": payload["content"], "embed": payload["embed"]}
        if payload["file"] is not None:
            kwargs["file"] = discord.File(payload["file"][0], filename=payload["file"][1])
        return kwargs

    @staticmethod
    def for_edit(payload: dict) -> dict:
        files = [discord.File(payload["file"][0], filename=payload["file"][1])] if payload["file"] is not None else []
        return {"content": payload["content"], "embed": payload["embed"], "attachments": files}

    async def _show(self, interaction: discord.Interaction, mode=None, *, step=0):
        await interaction.response.defer()  # rendering can take longer than Discord's 3 seconds
        async with self._render_lock:  # the final edit always matches the final state
            self.page = max(0, self.page + step)
            payload = await self.render(mode)
            await interaction.edit_original_response(view=self, **self.for_edit(payload))

    # -- callbacks -----------------------------------------------------------

    def _tab_callback(self, mode: str):
        async def callback(interaction: discord.Interaction):
            await self._show(interaction, mode)

        return callback

    async def _on_prev(self, interaction: discord.Interaction):
        await self._show(interaction, step=-1)

    async def _on_next(self, interaction: discord.Interaction):
        await self._show(interaction, step=1)

    async def _on_packs(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        menu = await self.cog.pack_menu(self.target, reveal_channel=interaction.channel)
        if menu is None:
            await interaction.edit_original_response(content="No packs available right now.")
            return
        menu.message = await interaction.edit_original_response(content="Choose a pack to open.", view=menu)

    async def _on_trades(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        matches = await self.cog.trade_matches(self.target)
        if not matches:
            await interaction.edit_original_response(
                content="No mutual wishlist matches right now. Add cards you want from **.card find**. "
                        "You can still start any trade with **.card trade @member**."
            )
            return
        view = TradeMatchesView(self.cog, self.target, matches[:10])
        self.cog._collection_views.add(view)
        view.message = await interaction.edit_original_response(
            content="Pick a match to post a trade with both cards suggested. You’ll both need to accept.",
            view=view,
        )

    async def _on_builder(self, interaction: discord.Interaction):
        builder = self.cog.bot.get_cog("CharacterBuild")
        if not callable(getattr(builder, "open_builder", None)):
            await interaction.response.send_message("Character Builder is unavailable right now.", ephemeral=True)
            return
        await builder.open_builder(self.ctx, interaction)

    async def _on_pings(self, interaction: discord.Interaction):
        state = await self.cog._member_state(self.target)
        await self.cog.set_wish_pings(self.target, not state.wish_pings_off)
        await self._show(interaction)

    async def _on_remove(self, interaction: discord.Interaction):
        await self.cog.remove_wishes(self.target, [int(v) for v in self.remover.values])
        await self._show(interaction)


class TradeMatchesView(_InvokerView):
    """Private matches that can open the existing two-member trade view."""

    reject_text = "These matches belong to another collector."

    def __init__(self, cog, member, matches):
        super().__init__(member.id, GALLERY_VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.member = member
        self.matches = {str(other.id): (give.card_id, get.card_id) for other, give, get in matches}
        self.used = False
        select = discord.ui.Select(
            placeholder="Propose a trade…",
            options=[
                discord.SelectOption(
                    label=_clip(other.display_name, 100), value=str(other.id),
                    description=_clip(f"Give {give.name} → Get {get.name}", 100),
                )
                for other, give, get in matches
            ],
        )
        select.callback = self._propose
        self.add_item(select)
        self.select = select

    async def _propose(self, interaction: discord.Interaction):
        if self.used:
            await interaction.response.send_message("This match picker was already used.", ephemeral=True)
            return
        self.used = True
        other_id = self.select.values[0]
        suggested = self.matches[other_id]
        await interaction.response.defer()
        try:
            matches = await self.cog.trade_matches(self.member)
            other = next((other for other, give, get in matches
                          if str(other.id) == other_id and (give.card_id, get.card_id) == suggested), None)
            if other is None:
                note = "That match changed. Open **Trades** again to refresh your matches."
            else:
                await self.cog.send_trade(interaction.channel.send, self.member, other, suggested=suggested)
                note = "Trade posted in this channel."
            await interaction.edit_original_response(content=note, view=None)
            self.stop()
        except (discord.Forbidden, discord.NotFound):
            await interaction.edit_original_response(content="I couldn’t post that trade here.", view=None)
            self.stop()


# ---------------------------------------------------------------------------
# `.card find`: search the pool, open a card
# ---------------------------------------------------------------------------


class RequestModal(discord.ui.Modal):
    """The "Request this" pop-up: which character, and from what."""

    text = discord.ui.TextInput(
        label="Character and series",
        placeholder="e.g. Frieren, Sousou no Frieren",
        max_length=REQUEST_MAX_LENGTH,
        required=True,
    )

    def __init__(self, cog, prefill: str = ""):
        super().__init__(title="Request a card", timeout=300)
        self.cog = cog
        self.text.default = prefill[:REQUEST_MAX_LENGTH]

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        reply = await self.cog.submit_request(interaction.guild, interaction.user, str(self.text.value))
        await interaction.followup.send(reply, ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        log.error("cardcollect: request modal error", exc_info=error)


class RequestReviewView(discord.ui.View):
    """Approve / Decline under a request in the private review channel.
    Persistent: a request can sit unreviewed across restarts."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success, custom_id=REQUEST_APPROVE_ID)
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.review_request(interaction, True)

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger, custom_id=REQUEST_DECLINE_ID)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.review_request(interaction, False)


class _CancelUploadView(discord.ui.View):
    """A private "Cancel upload" button shown with an image prompt."""

    def __init__(self):
        super().__init__(timeout=ART_UPLOAD_WAIT_SECONDS + 30)
        self.cancelled = asyncio.Event()

    @discord.ui.button(label="Cancel upload", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.cancelled.set()
        await interaction.response.edit_message(content="Cancelled. Nothing changed.", view=None)
        self.stop()


class RequestFollowView(discord.ui.View):
    """The one button left on an approved request: Find & add card. Persistent,
    so an admin can come back to an approved request later (or after the first
    attempt timed out) and carry on."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Find & add card", style=discord.ButtonStyle.primary, custom_id=REQUEST_ADD_ID)
    async def add(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self.cog._is_pool_admin(interaction.user):
            await interaction.response.send_message("Only admins can add cards.", ephemeral=True)
            return
        request_id = await self.cog.request_id_for_message(interaction.guild, interaction.message.id)
        if request_id is None:
            await interaction.response.send_message("I can't find that request any more.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await self.cog.start_request_add(interaction, request_id)


class SearchAgainModal(discord.ui.Modal):
    text = discord.ui.TextInput(label="Search for", placeholder="e.g. Kratos", max_length=100, required=True)

    def __init__(self, view, prefill: str):
        super().__init__(title="Search again", timeout=300)
        self.view = view
        self.text.default = prefill[:100]

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        await self.view.research(interaction, str(self.text.value))

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        log.error("cardcollect: search-again modal error", exc_info=error)


class CandidateView(_InvokerView):
    """After Approve: the closest matches for a requested character (AniList
    for anime and manga, IGDB for video games), with the picture for the chosen
    one. The admin picks the match, the rarity (suggested from AniList
    popularity), keeps the source's picture or uploads their own, and adds it.
    Nothing reaches the pool until Add to pool is pressed."""

    reject_text = "Only the admin who approved this can use it."

    def __init__(self, cog, admin_id: int, request_id: str, text: str, candidates, notes):
        super().__init__(admin_id, 900)
        self.cog = cog
        self.request_id = request_id
        self.text = text
        self.notes = list(notes)
        self.candidates = list(candidates)[:10]
        self.index = 0
        self.rarity = "common"
        self.art = None  # bytes the admin uploaded for the chosen match
        self._busy = False
        self._listening = False
        self._reset_choice()
        self._rebuild()

    @property
    def chosen(self):
        return self.candidates[self.index] if self.candidates else None

    def _reset_choice(self):
        self.art = None
        if self.chosen is not None:
            self.rarity = self.chosen.get("rarity", "common")

    # -- display -----------------------------------------------------------

    def build_embed(self) -> discord.Embed:
        embed = discord.Embed(title=f"Add “{_clip(self.text, 80)}”", color=embeds.EMBED_COLOR)
        if not self.candidates:
            embed.description = (
                "No matches found. Try **Search again** with a different spelling, or add it by hand "
                "with `.card addcard <rarity> <name> | <series>` and attach the picture."
            )
        else:
            lines = []
            for i, c in enumerate(self.candidates):
                src = "AniList" if c["source"] == "anilist" else "IGDB"
                extra = f" · ♥ {c['favourites']:,}" if c.get("favourites") else ""
                pic = "" if c.get("image_url") else " · no picture"
                mark = "▶" if i == self.index else "▫️"
                lines.append(
                    f"{mark} **{discord.utils.escape_markdown(_clip(c['name'], 50))}** — "
                    f"{discord.utils.escape_markdown(_clip(c.get('series') or 'no series', 50))} ({src}{extra}{pic})"
                )
            embed.description = "\n".join(lines)
            chosen = self.chosen
            if self.art is not None:
                embed.add_field(name="Picture", value="Your uploaded picture will be used.", inline=False)
            elif chosen.get("image_url"):
                embed.set_image(url=chosen["image_url"])
            else:
                embed.add_field(name="Picture", value="This match has no picture. Press **Use my own art**.", inline=False)
            embed.set_footer(text=f"Rarity: {self.rarity}. Nothing is added until you press Add to pool.")
        if self.notes:
            embed.add_field(name="Heads up", value="\n".join(self.notes)[:1000], inline=False)
        return embed

    def _rebuild(self):
        self.clear_items()
        if self.candidates:
            self.pick = discord.ui.Select(
                placeholder="Which match?",
                options=[
                    discord.SelectOption(
                        label=_clip(c["name"], 100),
                        value=str(i),
                        description=_clip(f"{c.get('series') or 'no series'} · {'AniList' if c['source'] == 'anilist' else 'IGDB'}", 100),
                        default=(i == self.index),
                    )
                    for i, c in enumerate(self.candidates)
                ],
            )
            self.pick.callback = self._on_pick
            self.add_item(self.pick)
            self.rarity_select = discord.ui.Select(
                placeholder="Rarity",
                options=[
                    discord.SelectOption(label=t.title(), value=t, emoji=embeds.RARITY_EMOJI[t], default=(t == self.rarity))
                    for t in TIERS
                ],
                row=1,
            )
            self.rarity_select.callback = self._on_rarity
            self.add_item(self.rarity_select)
            self.add_button = discord.ui.Button(label="Add to pool", style=discord.ButtonStyle.success, row=2)
            self.add_button.callback = self._on_add
            self.add_item(self.add_button)
            self.own_art = discord.ui.Button(label="Use my own art", style=discord.ButtonStyle.secondary, row=2)
            self.own_art.callback = self._on_own_art
            self.add_item(self.own_art)
        self.again = discord.ui.Button(label="Search again", style=discord.ButtonStyle.secondary, row=2)
        self.again.callback = self._on_again
        self.add_item(self.again)
        self.cancel = discord.ui.Button(label="Close", style=discord.ButtonStyle.secondary, row=2)
        self.cancel.callback = self._on_close
        self.add_item(self.cancel)

    async def _redraw(self, interaction: discord.Interaction):
        self._rebuild()
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=self.build_embed(), view=self)
        else:
            await interaction.response.edit_message(embed=self.build_embed(), view=self)

    # -- callbacks -----------------------------------------------------------

    async def _on_pick(self, interaction: discord.Interaction):
        self.index = int(self.pick.values[0])
        self._reset_choice()
        await self._redraw(interaction)

    async def _on_rarity(self, interaction: discord.Interaction):
        self.rarity = self.rarity_select.values[0]
        await self._redraw(interaction)

    async def _on_again(self, interaction: discord.Interaction):
        await interaction.response.send_modal(SearchAgainModal(self, self.text))

    async def research(self, interaction: discord.Interaction, text: str):
        candidates, notes = await self.cog.search_candidates(interaction.guild, text)
        self.text, self.notes, self.candidates, self.index = text, list(notes), list(candidates)[:10], 0
        self._reset_choice()
        await self._redraw(interaction)

    async def _on_close(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            embed=discord.Embed(description="Closed. Press **Find & add card** on the request to come back.", color=embeds.EMBED_COLOR),
            view=None,
        )
        self.stop()

    async def _on_own_art(self, interaction: discord.Interaction):
        if self._listening:
            await interaction.response.send_message("Already waiting for an image from you.", ephemeral=True)
            return
        self._listening = True
        prompt = _CancelUploadView()
        await interaction.response.send_message(
            f"Send the picture for **{self.chosen['name']}** in this channel as an image upload (I'll wait {ART_UPLOAD_WAIT_SECONDS}s). "
            "Other chat is ignored. Press the button or type `cancel` to back out.",
            view=prompt,
            ephemeral=True,
        )
        try:
            message = await self.cog.wait_for_upload(
                interaction.channel.id, interaction.user.id, ART_UPLOAD_WAIT_SECONDS, images_only=True, cancel=prompt.cancelled
            )
            if message == UPLOAD_CANCELLED:
                await interaction.followup.send("Cancelled. Nothing changed.", ephemeral=True)
                return
            if message is None:
                await interaction.followup.send("No image arrived, so nothing changed.", ephemeral=True)
                return
            data, problem = await self.cog.read_uploaded_art(message)
            if data is None:
                await interaction.followup.send(f"{problem} Nothing changed.", ephemeral=True)
                return
            self.art = data
            self._rebuild()
            if self.message is not None:
                await self.message.edit(embed=self.build_embed(), view=self)
            await interaction.followup.send("Got it. Your picture will be used. Press **Add to pool** when ready.", ephemeral=True)
        finally:
            self._listening = False

    async def _on_add(self, interaction: discord.Interaction):
        if self._busy:
            await interaction.response.send_message("One moment, still adding.", ephemeral=True)
            return
        self._busy = True
        try:
            await interaction.response.defer()
            card, note = await self.cog.add_requested_card(interaction.guild, self.request_id, self.chosen, self.rarity, self.art)
            if card is None:
                await interaction.followup.send(note, ephemeral=True)
                return
            done = discord.Embed(title="Added", description=note, color=embeds.EMBED_COLOR)
            done.add_field(name="Requester", value="Wishlisted, and DM'd that it's ready.", inline=False)
            await interaction.edit_original_response(embed=done, view=None)
            self.stop()
        finally:
            self._busy = False


class EditCardModal(discord.ui.Modal):
    name_input = discord.ui.TextInput(label="Name", max_length=CARD_DETAIL_MAX_LENGTH)
    series_input = discord.ui.TextInput(label="Series", max_length=CARD_DETAIL_MAX_LENGTH, required=False)

    def __init__(self, view, card):
        super().__init__(title=f"Edit Card #{card.card_id}", timeout=300)
        self.view = view
        self.card_id = card.card_id
        for field, value in ((self.name_input, card.name), (self.series_input, card.series)):
            field.default = value
            field.max_length = max(CARD_DETAIL_MAX_LENGTH, len(value))

    async def on_submit(self, interaction: discord.Interaction):
        view = self.view
        if not await view._check_card_editor(interaction):
            return
        name, series = self.name_input.value.strip(), self.series_input.value.strip()
        name = name if name != self.name_input.default.strip() else None
        series = series if series != self.series_input.default.strip() else None
        if name is None and series is None:
            await interaction.response.send_message("No changes to save.", ephemeral=True)
            return
        await interaction.response.defer()
        try:
            await view.cog.update_card_details(view.member.guild, self.card_id, name=name, series=series)
        except KeyError:
            await interaction.followup.send("That card is no longer in the pool.", ephemeral=True)
            return
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        if not view.is_finished() and view.card is not None and view.card.card_id == self.card_id:
            await view._refresh(interaction)
        await interaction.followup.send(f"Saved details for card #{self.card_id}.", ephemeral=True)


class FindView(_InvokerView):
    """`.card find <query>`: a result list and a card page in one message.

    With several matches you get the list (a dropdown opens any of them); with
    exactly one you land on its page. A button switches between searching the
    whole pool and just your own cards. A card's page shows its art, rarity and
    owners, plus what you can do with it: showcase or wishlist it, open the
    staff editor, or retire it as an admin. An empty search offers "Request this".
    """

    reject_text = "Only the person who searched can use this."

    def __init__(self, cog, member, query: str):
        super().__init__(member.id, 600)
        self.cog = cog
        self.member = member
        self.query = query
        self.scope = "pool"
        self.cards = []
        self.card = None  # the card whose page is open, or None for the list
        self.admin = False
        self.staff = False
        self._editing = False
        self.from_list = False
        self._listening = False
        self.requests_open = False
        self.page = 0
        self.mode = "grid"  # "grid": a picture of the page's cards above the list; "list": text only
        self._grid_cache = {}  # (scope, page, owned on the page) -> PNG bytes, so flipping back is instant
        self._owned = set()

    # -- opening ---------------------------------------------------------------

    async def start(self, ctx):
        await self.open(ctx.send)

    async def open(self, send):
        self.admin = await self.cog._is_pool_admin(self.member)
        self.staff = self.admin or await self.cog._is_pool_staff(self.member)
        self.cards = await self.cog.search_pool(self.member.guild, self.member, self.query, self.scope)
        if len(self.cards) == 1:
            self.card = self.cards[0]
        payload = await self.render()
        self.message = await send(view=self, **self._for_send(payload))

    @staticmethod
    def _for_send(payload: dict) -> dict:
        kwargs = {"embed": payload["embed"]}
        if payload["file"] is not None:
            kwargs["file"] = payload["file"]
        return kwargs

    @staticmethod
    def _for_edit(payload: dict) -> dict:
        return {"embed": payload["embed"], "attachments": [payload["file"]] if payload["file"] is not None else []}

    async def render(self) -> dict:
        """The embed (and art file) for the current state; items rebuilt to match."""
        guild = self.member.guild
        self.clear_items()
        self.requests_open = bool(await self.cog.config.guild(guild).request_channel_id())
        if self.card is not None:
            embed, file, quantity, _owners, state = await self.cog.card_detail(guild, self.member, self.card)
            if self._editing:
                self._build_editor()
            else:
                self.plan = await self.cog.upgrade_preview(guild, self.member, self.card.card_id) if quantity else None
                self._build_detail(quantity, state)
            return {"embed": embed, "file": file}
        embed = await self._list_embed()
        file = await self._grid_file() if self.mode == "grid" and self.cards else None
        if file is not None:
            embed.set_image(url="attachment://pool.png")
        self._build_list()
        return {"embed": embed, "file": file}

    async def _grid_file(self):
        """The picture of this page's cards (4x3 at most), cached per page."""
        cards = self._page_cards()
        key = (self.scope, self.page, frozenset(c.card_id for c in cards if c.card_id in self._owned))
        data = self._grid_cache.get(key)
        if data is None:
            data = await self.cog.pool_grid_png(self.member.guild, cards, self._owned)
            self._grid_cache[key] = data
        return discord.File(io.BytesIO(data), filename="pool.png")

    async def _list_embed(self) -> discord.Embed:
        state = await self.cog._member_state(self.member)
        owned = set(state.collection)
        self._owned = owned
        grid = self.mode == "grid"
        shown = discord.utils.escape_mentions(discord.utils.escape_markdown(self.query))[:60]
        scope = "your cards" if self.scope == "mine" else "the pool"
        embed = discord.Embed(color=embeds.EMBED_COLOR)
        if not self.cards:
            embed.title = f"Nothing in {scope} matches “{shown}”"
            if self.scope == "pool":
                embed.description = (
                    "Not in the pool yet? Press **Request this** and an admin will take a look."
                    if self.requests_open
                    else "It isn't in the pool yet."
                )
            else:
                embed.description = "None of your cards match. Switch to the whole pool with the button."
            return embed
        embed.title = f"{len(self.cards)} match{'es' if len(self.cards) != 1 else ''} for “{shown}” in {scope}"
        pages = self._page_count()
        self.page = min(self.page, pages - 1)
        lines = []
        for n, c in enumerate(self._page_cards(), 1):
            mark = "✅" if c.card_id in owned else ("★" if c.card_id in state.wishlist else "⬜")
            tail = " · retired" if c.retired else ""
            number = f"`{n:>2}` " if grid else ""
            lines.append(f"{number}{mark} {embeds.RARITY_EMOJI.get(c.rarity, '')} **{_clip(discord.utils.escape_markdown(c.name), 60)}**"
                         f" — {_clip(discord.utils.escape_markdown(c.display_series or '—'), 50)} `#{c.card_id}`{tail}")
        embed.description = "\n".join(lines)
        page_note = f"Page {self.page + 1}/{pages} · " if pages > 1 else ""
        if grid:
            embed.set_footer(text=f"{page_note}numbers match the picture, dim = not owned · ✅ owned · ★ wishlisted · open one with the dropdown")
        else:
            embed.set_footer(text=f"{page_note}✅ owned · ★ wishlisted · open one with the dropdown")
        return embed

    @property
    def _page_size(self) -> int:
        return FIND_GRID_PAGE_SIZE if self.mode == "grid" else FIND_PAGE_SIZE

    def _page_count(self) -> int:
        return max(1, -(-len(self.cards) // self._page_size))

    def _page_cards(self):
        start = self.page * self._page_size
        return self.cards[start : start + self._page_size]

    def _build_list(self):
        if self.cards:
            self.opener = discord.ui.Select(
                placeholder="Open a card…",
                options=[
                    discord.SelectOption(
                        label=_clip(f"{n}. {c.name}" if self.mode == "grid" else c.name, 100), value=str(c.card_id),
                        description=_clip(c.display_series, 100) or None, emoji=embeds.RARITY_EMOJI.get(c.rarity),
                    )
                    for n, c in enumerate(self._page_cards(), 1)
                ],
            )
            self.opener.callback = self._on_open
            self.add_item(self.opener)
            if self._page_count() > 1:
                self.prev_page = discord.ui.Button(label="◀ Prev", style=discord.ButtonStyle.secondary, row=1, disabled=self.page == 0)
                self.prev_page.callback = self._on_prev_page
                self.add_item(self.prev_page)
                self.next_page = discord.ui.Button(
                    label="Next ▶", style=discord.ButtonStyle.secondary, row=1, disabled=self.page >= self._page_count() - 1
                )
                self.next_page.callback = self._on_next_page
                self.add_item(self.next_page)
        self.scope_button = discord.ui.Button(
            label="Search the whole pool" if self.scope == "mine" else "Only my cards", style=discord.ButtonStyle.secondary, row=1
        )
        self.scope_button.callback = self._on_scope
        self.add_item(self.scope_button)
        if self.cards:
            self.mode_button = discord.ui.Button(
                label="List view" if self.mode == "grid" else "Picture view",
                emoji="📋" if self.mode == "grid" else "🖼️",
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            self.mode_button.callback = self._on_mode
            self.add_item(self.mode_button)
        if self.scope == "pool" and self.requests_open:
            label = "Request this" if not self.cards else "Not here? Request it"
            self.request_button = discord.ui.Button(label=label, style=discord.ButtonStyle.success, row=1)
            self.request_button.callback = self._on_request
            self.add_item(self.request_button)

    def _build_detail(self, quantity: int, state):
        card = self.card
        if self.from_list:
            self.back = discord.ui.Button(label="◀ Results", style=discord.ButtonStyle.secondary, row=1)
            self.back.callback = self._on_back
            self.add_item(self.back)
        if quantity:
            on_showcase = card.card_id in state.showcase_card_ids
            self.personal = discord.ui.Button(
                label="Remove from showcase" if on_showcase else "Add to showcase", style=discord.ButtonStyle.secondary, row=1
            )
            self.personal.callback = self._on_showcase
            self.add_item(self.personal)
            plan = getattr(self, "plan", None)
            if plan is not None and plan["finish"]:
                self.upgrade = discord.ui.Button(
                    label=f"Upgrade to {plan['finish'].title()}",
                    emoji="✨",
                    style=discord.ButtonStyle.success if plan["ok"] else discord.ButtonStyle.secondary,
                    row=1,
                )
                self.upgrade.callback = self._on_upgrade
                self.add_item(self.upgrade)
        else:
            wished = card.card_id in state.wishlist
            self.personal = discord.ui.Button(
                label="★ On your wishlist (remove)" if wished else "☆ Add to wishlist",
                style=discord.ButtonStyle.primary if not wished else discord.ButtonStyle.secondary,
                row=1,
            )
            self.personal.callback = self._on_wish
            self.add_item(self.personal)
        if self.requests_open:
            self.request_button = discord.ui.Button(label="Wrong one? Request another", style=discord.ButtonStyle.secondary, row=1)
            self.request_button.callback = self._on_request
            self.add_item(self.request_button)
        if self.staff:
            self.edit_card = discord.ui.Button(label="Edit Card", style=discord.ButtonStyle.secondary, row=2)
            self.edit_card.callback = self._on_edit_card
            self.add_item(self.edit_card)
        if self.admin and not card.season_ended(engine.today_str(ACTIVITY_TIMEZONE)):
            self.retire = discord.ui.Button(
                label="Restore to drops" if card.retired else "Retire from drops",
                style=discord.ButtonStyle.success if card.retired else discord.ButtonStyle.danger,
                row=2,
            )
            self.retire.callback = self._on_retire
            self.add_item(self.retire)

    def _build_editor(self):
        self.rarity = discord.ui.Select(
            placeholder="Change rarity…",
            options=[
                discord.SelectOption(label=t.title(), value=t, emoji=embeds.RARITY_EMOJI[t], default=(t == self.card.rarity))
                for t in TIERS
            ],
            row=1,
        )
        self.rarity.callback = self._on_rarity
        self.add_item(self.rarity)
        for label, callback in (
            ("Name & Series", self._on_edit_details),
            ("Replace art", self._on_replace_art),
            ("Done", self._on_done_editing),
        ):
            button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, row=2)
            button.callback = callback
            self.add_item(button)

    # -- shared refresh ------------------------------------------------------------

    async def _refresh(self, interaction: discord.Interaction, notice: str = None):
        """Re-render after a change and edit the message (and say what happened, privately)."""
        shown = self.card
        if shown is not None:
            self._grid_cache.clear()
            fresh = await self.cog._card_by_id(self.member.guild, shown.card_id)
            if self.card is shown:
                self.card = fresh
                if fresh is None:
                    self.cards = [card for card in self.cards if card.card_id != shown.card_id]
                    self._editing = False
        payload = await self.render()
        if interaction.response.is_done():
            await interaction.edit_original_response(view=self, **self._for_edit(payload))
        else:
            await interaction.response.edit_message(view=self, **self._for_edit(payload))
        if notice:
            await interaction.followup.send(notice, ephemeral=True)

    # -- callbacks -----------------------------------------------------------------

    async def _on_open(self, interaction: discord.Interaction):
        wanted = int(self.opener.values[0])
        self.card = next((c for c in self.cards if c.card_id == wanted), None)
        self._editing = False
        self.from_list = True
        await self.cog._bump_stats(self.member.guild, find_opens=1)
        await interaction.response.defer()
        await self._refresh(interaction)

    async def _on_prev_page(self, interaction: discord.Interaction):
        self.page = max(0, self.page - 1)
        await interaction.response.defer()
        await self._refresh(interaction)

    async def _on_next_page(self, interaction: discord.Interaction):
        self.page = min(self._page_count() - 1, self.page + 1)
        await interaction.response.defer()
        await self._refresh(interaction)

    async def _on_mode(self, interaction: discord.Interaction):
        """Flip between the picture grid and the plain list, staying on the same cards."""
        first = self.page * self._page_size
        self.mode = "list" if self.mode == "grid" else "grid"
        self.page = first // self._page_size
        if self.mode == "list":
            await self.cog._bump_stats(self.member.guild, find_list_switches=1)
        await interaction.response.defer()
        await self._refresh(interaction)

    async def _on_back(self, interaction: discord.Interaction):
        self.card = None
        self._editing = False
        await interaction.response.defer()
        self.cards = await self.cog.search_pool(self.member.guild, self.member, self.query, self.scope)
        self._grid_cache.clear()
        await self._refresh(interaction)

    async def _on_scope(self, interaction: discord.Interaction):
        self.scope = "mine" if self.scope == "pool" else "pool"
        self.cards = await self.cog.search_pool(self.member.guild, self.member, self.query, self.scope)
        self.card = None
        self._editing = False
        self.page = 0
        await interaction.response.defer()
        await self._refresh(interaction)

    async def _on_request(self, interaction: discord.Interaction):
        await interaction.response.send_modal(RequestModal(self.cog, self.query))

    async def _on_showcase(self, interaction: discord.Interaction):
        text = await self.cog.toggle_showcase(self.member.guild, self.member, self.card.card_id)
        await interaction.response.defer()
        await self._refresh(interaction, text)

    async def _on_upgrade(self, interaction: discord.Interaction):
        plan = await self.cog.upgrade_preview(self.member.guild, self.member, self.card.card_id)
        cost = upgrade_cost_text(plan)
        if not plan["ok"]:
            await interaction.response.send_message(
                f"{plan['reason']}\n{plan['finish'].title()} costs {cost}." if plan["finish"] else plan["reason"],
                ephemeral=True,
            )
            return
        spends = []
        if plan["token_ids"]:
            spends.append(f"{len(plan['token_ids'])} duplicate token{'s' if len(plan['token_ids']) != 1 else ''}")
        if plan["spares"]:
            spends.append("your spare copy")
        await interaction.response.send_message(
            f"Upgrade your **{self.card.name}** to **{plan['finish'].title()}** for {cost}? "
            f"This uses {' and '.join(spends)} of it. The finish stays on your copy, and goes with it if you "
            "ever give or trade your last one.",
            view=UpgradeConfirmView(self),
            ephemeral=True,
        )

    async def finish_upgrade(self, interaction: discord.Interaction):
        """The confirm button: do the upgrade, refresh this card page, and show it off in the channel."""
        result = await self.cog.upgrade_card(self.member.guild, self.member, self.card.card_id)
        if isinstance(result, str):
            await interaction.edit_original_response(content=result, view=None)
            return
        await interaction.edit_original_response(content=f"Done! Your **{self.card.name}** is now **{result['finish'].title()}**.", view=None)
        if self.message is not None:
            try:
                payload = await self.render()
                await self.message.edit(view=self, **self._for_edit(payload))
            except discord.HTTPException:
                log.warning("cardcollect: couldn't refresh a card page after an upgrade", exc_info=True)
        await self.cog.announce_upgrade(interaction.channel, self.member, self.card, result["level"])

    async def _on_wish(self, interaction: discord.Interaction):
        text = await self.cog.toggle_wish(self.member.guild, self.member, self.card.card_id)
        await interaction.response.defer()
        await self._refresh(interaction, text)

    async def _check_card_editor(self, interaction: discord.Interaction) -> bool:
        if not await self.interaction_check(interaction):
            return False
        if self.is_finished() or not await self.cog._is_pool_staff(interaction.user):
            await interaction.response.send_message("This card editor is no longer available to you.", ephemeral=True)
            return False
        return True

    async def _on_edit_card(self, interaction: discord.Interaction):
        if await self._check_card_editor(interaction) and self.card is not None:
            self._editing = True
            await interaction.response.defer()
            await self._refresh(interaction)

    async def _on_done_editing(self, interaction: discord.Interaction):
        self._editing = False
        await interaction.response.defer()
        await self._refresh(interaction)

    async def _on_edit_details(self, interaction: discord.Interaction):
        card = self.card
        if card is not None and await self._check_card_editor(interaction):
            modal = EditCardModal(self, card)
            self.cog._collection_views.add(modal)
            await interaction.response.send_modal(modal)

    async def _on_rarity(self, interaction: discord.Interaction):
        card, tier = self.card, self.rarity.values[0]
        if card is None or not await self._check_card_editor(interaction):
            return
        await interaction.response.defer()
        try:
            await self.cog.apply_card_rarity(interaction.guild, card.card_id, tier)
        except KeyError:
            await interaction.followup.send("That card is no longer in the pool.", ephemeral=True)
            return
        await self._refresh(
            interaction,
            f"Card #{card.card_id} is now **{tier}**. This changes how it drops from now on and how it looks in "
            "everyone's collection; duplicate tokens already issued keep the rarity they were made with.",
        )

    async def _on_retire(self, interaction: discord.Interaction):
        retire = not self.card.retired
        try:
            card = await self.cog.set_card_retired(interaction.guild, self.card.card_id, retire)
        except KeyError:
            await interaction.response.send_message("That card is no longer in the pool.", ephemeral=True)
            return
        except PanelError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        self.card = card
        await interaction.response.defer()
        await self._refresh(
            interaction,
            f"**{card.name}** " + ("won't drop any more. Owners keep their copies." if retire else "is back in the drops."),
        )

    async def _on_replace_art(self, interaction: discord.Interaction):
        card = self.card
        if card is None or not await self._check_card_editor(interaction):
            return
        if self._listening:
            await interaction.response.send_message("Already waiting for an image from you.", ephemeral=True)
            return
        self._listening = True
        prompt = _CancelUploadView()
        await interaction.response.send_message(
            f"Send the new picture for **{card.name}** in this channel as an image upload "
            f"(I'll wait {ART_UPLOAD_WAIT_SECONDS}s). Only the picture changes; owners keep their copies. "
            "Other chat is ignored. Press the button or type `cancel` to back out.",
            view=prompt,
            ephemeral=True,
        )
        try:
            message = await self.cog.wait_for_upload(
                interaction.channel.id, interaction.user.id, ART_UPLOAD_WAIT_SECONDS, images_only=True, cancel=prompt.cancelled
            )
            if message == UPLOAD_CANCELLED:
                await interaction.followup.send("Cancelled. The art was left as it was.", ephemeral=True)
                return
            if message is None:
                await interaction.followup.send("No image arrived, so the art was left as it was.", ephemeral=True)
                return
            data, problem = await self.cog.read_uploaded_art(message)
            if data is None:
                await interaction.followup.send(f"{problem} The art was left as it was.", ephemeral=True)
                return
            if self.is_finished() or not await self.cog._is_pool_staff(interaction.user):
                await interaction.followup.send("This card editor is no longer available to you.", ephemeral=True)
                return
            try:
                await self.cog.replace_card_art(interaction.guild, card.card_id, data)
            except KeyError:
                await interaction.followup.send("That card is no longer in the pool.", ephemeral=True)
                return
            self._grid_cache.clear()
            payload = await self.render()
            if self.message is not None:
                await self.message.edit(view=self, **self._for_edit(payload))
            await interaction.followup.send(f"New art saved for **{card.name}**.", ephemeral=True)
        finally:
            self._listening = False


def upgrade_cost_text(plan: dict) -> str:
    parts = []
    if plan["dupes"]:
        parts.append(f"{plan['dupes']} duplicate{'s' if plan['dupes'] != 1 else ''}")
    if plan["coins"]:
        parts.append(f"{plan['coins']:,} wondercoin")
    return " + ".join(parts) or "nothing"


class UpgradeConfirmView(discord.ui.View):
    """The private "Upgrade it" step on a card page."""

    def __init__(self, find_view: "FindView"):
        super().__init__(timeout=120)
        self.find_view = find_view
        self._busy = False

    @discord.ui.button(label="Upgrade it", emoji="✨", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self._busy:
            await interaction.response.send_message("Upgrading it already.", ephemeral=True)
            return
        self._busy = True
        self.stop()
        await interaction.response.defer()
        await self.find_view.finish_upgrade(interaction)

    @discord.ui.button(label="Not now", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="No upgrade.", view=None)


# ---------------------------------------------------------------------------
# `.card leaderboard`
# ---------------------------------------------------------------------------


class LeaderboardView(_InvokerView):
    """`.card leaderboard`: collection score by default, or most cards."""

    reject_text = "Run `.card leaderboard` yourself to switch the view."

    def __init__(self, cog, invoker_id: int, guild):
        super().__init__(invoker_id, 180)
        self.cog = cog
        self.guild = guild
        self.mode = "score"
        self._rebuild()

    def _rebuild(self):
        self.clear_items()
        for mode, label in (("score", "Collection score"), ("cards", "Most cards")):
            button = discord.ui.Button(
                label=label, style=discord.ButtonStyle.primary if mode == self.mode else discord.ButtonStyle.secondary
            )
            button.callback = self._switch(mode)
            self.add_item(button)

    async def build_embed(self) -> discord.Embed:
        rows = await self.cog.leaderboard_rows(self.guild, self.mode)
        return embeds.ranking_embed(rows, self.mode, self.guild.name)

    def _switch(self, mode: str):
        async def callback(interaction: discord.Interaction):
            self.mode = mode
            self._rebuild()
            await interaction.response.edit_message(embed=await self.build_embed(), view=self)

        return callback


# ---------------------------------------------------------------------------
# `.card trade @member`
# ---------------------------------------------------------------------------


class TradeOfferModal(discord.ui.Modal):
    """One side's offer: which of their cards, and how much wondercoin."""

    cards = discord.ui.TextInput(
        label="Your cards (names or #numbers)",  # Discord caps labels at 45 characters
        placeholder="Comma-separated, e.g. 12, Rem, #40 (leave empty for none)",
        style=discord.TextStyle.paragraph,
        max_length=400,
        required=False,
    )
    coins = discord.ui.TextInput(label="Wondercoin (0 for none)", max_length=9, required=False)

    def __init__(self, trade: "TradeView", member):
        super().__init__(title="Your side of the trade", timeout=300)
        self.trade = trade
        self.member = member
        offer = trade.offers[member.id]
        self.cards.default = ", ".join(str(cid) for cid in offer["cards"])[:400]
        self.coins.default = str(offer["coins"]) if offer["coins"] else ""

    async def on_submit(self, interaction: discord.Interaction):
        await self.trade.set_offer(interaction, self.member, str(self.cards.value or ""), str(self.coins.value or ""))

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        log.error("cardcollect: trade modal error", exc_info=error)


class TradeView(discord.ui.View):
    """A two-person trade. Each side sets an offer; when both have accepted the
    current offers, everything swaps at once (CardCollect.execute_trade). Any
    change to an offer clears both accepts, so nobody can swap something in
    after the other side said yes."""

    def __init__(self, cog, a, b):
        super().__init__(timeout=TRADE_TIMEOUT_SECONDS)
        self.cog = cog
        self.a, self.b = a, b
        self.offers = {a.id: {"cards": [], "coins": 0}, b.id: {"cards": [], "coins": 0}}
        self.accepted = set()
        self.done = False
        self.message = None
        self._busy = False

    def _member(self, user_id):
        return self.a if user_id == self.a.id else self.b

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id not in self.offers:
            await interaction.response.send_message("This trade is between two other members.", ephemeral=True)
            return False
        return True

    async def build_embed(self, note: str = "") -> discord.Embed:
        guild = self.a.guild
        embed = discord.Embed(title="Card trade", color=embeds.EMBED_COLOR)
        for member in (self.a, self.b):
            offer = self.offers[member.id]
            mark = "✅ Accepted" if member.id in self.accepted else "⏳ Not accepted"
            embed.add_field(
                name=f"{member.display_name} gives · {mark}",
                value=await self.cog.describe_offer(guild, member, offer["cards"], offer["coins"]),
                inline=True,
            )
        kind = "set" if self.offers[self.a.id].get("finish_target") else "wishlist"
        embed.description = note or (
            (f"Suggested {kind} trade. Review both offers before accepting. "
             if any(offer.get("spare_only") for offer in self.offers.values()) else "")
            + "Use **Set my offer** to enter cards by name or number and add any wondercoin. "
            "When you both press **Accept**, everything swaps at once. Changing an offer clears both accepts."
        )
        embed.set_footer(text=f"Up to {TRADE_MAX_CARDS} cards each · closes after {TRADE_TIMEOUT_SECONDS // 60} minutes")
        return embed

    async def _redraw(self, interaction: discord.Interaction, note: str = ""):
        embed = await self.build_embed(note)
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=embed, view=self)
        else:
            await interaction.response.edit_message(embed=embed, view=self)

    async def set_offer(self, interaction: discord.Interaction, member, cards_text: str, coins_text: str):
        if self._busy or self.done:
            await interaction.response.send_message("The trade is going through (or over); offers are locked.", ephemeral=True)
            return
        coins_text = coins_text.replace(",", "").strip()
        if coins_text and not coins_text.isdigit():
            await interaction.response.send_message("Wondercoin must be a whole number.", ephemeral=True)
            return
        coins = int(coins_text or 0)
        card_ids, problem = await self.cog.resolve_offer(member.guild, member, cards_text)
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        if self._busy or self.done:
            await interaction.response.send_message("The trade is going through (or over); offers are locked.", ephemeral=True)
            return
        self.offers[member.id] = {"cards": card_ids, "coins": coins}
        self.accepted.clear()
        await self._redraw(interaction, f"{member.display_name} changed their offer, so both accepts were cleared.")

    @discord.ui.button(label="Set my offer", emoji="\U0001f4dd", style=discord.ButtonStyle.primary)
    async def set_mine(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TradeOfferModal(self, self._member(interaction.user.id)))

    @discord.ui.button(label="Accept", emoji="✅", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self._busy or self.done:
            await interaction.response.send_message("One moment.", ephemeral=True)
            return
        if not any(o["cards"] or o["coins"] for o in self.offers.values()):
            await interaction.response.send_message("Nothing's been offered yet.", ephemeral=True)
            return
        self.accepted.add(interaction.user.id)
        if len(self.accepted) < 2:
            await self._redraw(interaction)
            return
        self._busy = True
        try:
            await interaction.response.defer()
            result = await self.cog.execute_trade(
                self.a.guild, self.a, self.offers[self.a.id], self.b, self.offers[self.b.id]
            )
            if isinstance(result, str):
                from .trade_payment import REVIEW
                if result == REVIEW:
                    self.done = True
                    self.stop()
                    await interaction.edit_original_response(content=REVIEW, embed=None, view=None)
                    return
                self.accepted.clear()
                await self._redraw(interaction, f"⚠️ {result} Both accepts were cleared.")
                return
            self.done = True
            self.stop()
            lines = ["✅ **Trade complete!** Everything has swapped."] + result["token_lines"] + result["set_lines"]
            embed = await self._final_embed("\n".join(lines))
            await interaction.edit_original_response(embed=embed, view=None)
        finally:
            self._busy = False

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self._busy or self.done:
            await interaction.response.send_message("Too late to cancel: the trade is already going through.", ephemeral=True)
            return
        self.done = True
        self.stop()
        embed = discord.Embed(
            title="Card trade", description=f"Cancelled by {interaction.user.display_name}.", color=embeds.EMBED_COLOR
        )
        await interaction.response.edit_message(embed=embed, view=None)

    async def _final_embed(self, text: str) -> discord.Embed:
        embed = discord.Embed(title="Card trade", description=text, color=discord.Color.green())
        for member, other in ((self.a, self.b), (self.b, self.a)):
            offer = self.offers[member.id]
            lines = []
            for cid in offer["cards"]:
                card = await self.cog._card_by_id(member.guild, cid)
                lines.append(f"**{card.name if card else f'#{cid}'}** `#{cid}`")
            if offer["coins"]:
                lines.append(f"\U0001fa99 {offer['coins']:,} wondercoin")
            embed.add_field(name=f"{member.display_name} → {other.display_name}", value="\n".join(lines) or "nothing",
                            inline=True)
        return embed

    async def on_timeout(self):
        if self.done:
            return
        self.done = True  # an offer form still open when the trade expires can't revive it
        if self.message is None:
            return
        try:
            await self.message.edit(
                embed=discord.Embed(title="Card trade", description="This trade expired. Nothing was swapped.",
                                    color=embeds.EMBED_COLOR),
                view=None,
            )
        except discord.HTTPException:
            pass


# ---------------------------------------------------------------------------
# the daily pack button on `.card daily`
# ---------------------------------------------------------------------------


class PackView(_InvokerView):
    """Daily Cards pack offers with a private purchase confirmation."""

    reject_text = "That's someone else's pack. Tap **Daily Cards** in <#1530348323330986005> for your own."

    def __init__(self, cog, member, price: int | None, reveal_channel=None, extra: bool = False,
                 winter_price: int | None = None, regular_status: str | None = None,
                 winter_status: str | None = None):
        super().__init__(member.id, 600)
        self.cog = cog
        cog._pack_views.add(self)
        self.member = member
        self.price = price
        self.extra = extra
        self.opened = False
        self.winter_opened = False
        self.winter_price = winter_price
        self.winter_button = None
        # Where the pack reveal is posted. None means "the channel the confirm button was pressed in" (a typed
        # `.card daily`). Set when this view sits on a private message (the hub's Daily Cards entry), so the
        # reveal still goes to the public channel instead of the hub.
        self.reveal_channel = reveal_channel
        self.regular_name = "Extra Regular Pack" if extra else "Regular Pack"
        regular_price = price if price is not None else (winter.EXTRA_PACK_PRICE if extra else winter.REGULAR_PACK_PRICE)
        cost = f"{regular_price:,}" if regular_price else "free"
        self.button = discord.ui.Button(
            label=f"{self.regular_name} · {cost}" + (f" ({regular_status})" if regular_status else ""),
            emoji="\U0001f381",
            style=discord.ButtonStyle.success,
            disabled=price is None,
        )
        self.button.callback = self._on_press
        if price is not None or regular_status:
            self.add_item(self.button)
        self.gift_button = discord.ui.Button(label="Gift Regular Pack", emoji="\U0001f49d",
                                             style=discord.ButtonStyle.secondary)
        self.gift_button.callback = self._on_gift
        if price is not None and not extra:  # only today's first pack can be gifted
            self.add_item(self.gift_button)
        if winter_price is not None or winter_status:
            cost = winter_price if winter_price is not None else winter.PACK_PRICE
            self.winter_button = discord.ui.Button(
                label=f"Winter Pack · {cost:,}" + (f" ({winter_status})" if winter_status else ""),
                emoji="❄️", style=discord.ButtonStyle.primary, disabled=winter_price is None,
            )
            self.winter_button.callback = self._on_winter_press
            self.add_item(self.winter_button)

    async def _on_gift(self, interaction: discord.Interaction):
        if self.opened:
            await interaction.response.send_message("You've already used today's pack.", ephemeral=True)
            return
        await interaction.response.send_message(
            "Who should get today's pack? You pay, they get the 3 cards (and it uses up your pack for today).",
            view=GiftPackView(self),
            ephemeral=True,
        )

    async def _on_press(self, interaction: discord.Interaction):
        if self.opened:
            await interaction.response.send_message("You've already opened today's pack.", ephemeral=True)
            return
        confirm = PackConfirmView(self)
        cost = f"**{self.price:,}** wondercoin" if self.price else "nothing today"
        await interaction.response.send_message(
            f"Open this **{self.regular_name}** for {cost}? You get {PACK_SIZE} cards, one guaranteed rare or better.",
            view=confirm,
            ephemeral=True,
        )

    async def _on_winter_press(self, interaction: discord.Interaction):
        if self.winter_opened:
            await interaction.response.send_message("You've already opened today's Winter Pack.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"Open a Winter Pack for **{self.winter_price:,}** wondercoin? You get {PACK_SIZE} different winter cards.",
            view=PackConfirmView(self, winter=True), ephemeral=True,
        )

    async def mark_opened(self, label: str | None = None, *, winter: bool = False, next_price=None):
        if winter:
            self.winter_opened = True
            self.winter_button.disabled = True
            self.winter_button.label = label or "Winter Pack · used today"
        elif next_price is not None:
            self.extra = True
            self.price = next_price
            self.regular_name = "Extra Regular Pack"
            self.button.label = f"{self.regular_name} · {next_price:,}"
            self.remove_item(self.gift_button)
        else:
            self.opened = True
            self.button.disabled = True
            self.gift_button.disabled = True
            self.button.label = label or f"{self.regular_name} · used today"
        if self.button.disabled and (self.winter_button is None or self.winter_button.disabled):
            self.stop()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                log.warning("cardcollect: couldn't disable a pack button", exc_info=True)


class GiftPackView(discord.ui.View):
    """The private "Gift it" step: pick a member, then confirm."""

    def __init__(self, pack_view: PackView):
        super().__init__(timeout=180)
        pack_view.cog._pack_views.add(self)
        self.pack_view = pack_view
        self.price = pack_view.price
        self.recipient = None
        self._busy = False
        self.picker = discord.ui.UserSelect(placeholder="Pick a member…", min_values=1, max_values=1)
        self.picker.callback = self._on_pick
        self.add_item(self.picker)
        self.send = discord.ui.Button(label="Gift it", emoji="\U0001f381", style=discord.ButtonStyle.success, disabled=True)
        self.send.callback = self._on_send
        self.add_item(self.send)

    async def _on_pick(self, interaction: discord.Interaction):
        who = self.picker.values[0]
        if who.id == self.pack_view.member.id or getattr(who, "bot", False):
            await interaction.response.send_message(
                "Pick another member (not yourself or a bot).", ephemeral=True
            )
            return
        self.recipient = who
        self.send.disabled = False
        price = self.price
        cost = f"**{price:,}** wondercoin" if price else "nothing"
        await interaction.response.edit_message(
            content=f"Gift today's pack to {who.mention} for {cost}? They get the 3 cards.", view=self
        )

    async def _on_send(self, interaction: discord.Interaction):
        if self._busy or self.recipient is None:
            await interaction.response.send_message("One moment.", ephemeral=True)
            return
        self._busy = True
        cog, buyer = self.pack_view.cog, self.pack_view.member
        target = self.pack_view.reveal_channel or interaction.channel
        await interaction.response.defer()
        recipient = buyer.guild.get_member(self.recipient.id) or self.recipient
        result = await cog.gift_pack(buyer.guild, buyer, recipient, expected_price=self.price)
        self.stop()
        if isinstance(result, str):
            await interaction.edit_original_response(content=result, view=None)
            if "already used" in result and not self.pack_view.extra:
                await self.pack_view.mark_opened()
            return
        where = "the channel" if target.id == getattr(interaction.channel, "id", None) else target.mention
        await interaction.edit_original_response(content=f"Sent! {recipient.mention}'s cards are in {where}.", view=None)
        await self.pack_view.mark_opened("Pack gifted", next_price=result.get("next_price"))
        text, file = await cog.pack_result_message(buyer.guild, recipient, result)
        kwargs = {"content": text, "allowed_mentions": discord.AllowedMentions(users=[recipient], roles=False, everyone=False)}
        if file is not None:
            kwargs["file"] = file
        try:
            await PackCardsView.post(cog, recipient, target, result["entries"], kwargs)
        except discord.HTTPException:
            log.exception("cardcollect: couldn't post a gifted pack")
        await cog.announce_pack_hits(buyer.guild, recipient, result, target.id)


class PackCardsView(_InvokerView):
    """Open a newly collected card and its existing showcase controls."""

    reject_text = "Those cards belong to another collector."

    def __init__(self, cog, member, cards):
        super().__init__(member.id, GALLERY_VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.member = member
        select = discord.ui.Select(
            placeholder="View a new card or add it to your showcase…",
            options=[discord.SelectOption(label=_clip(card.name, 100), value=str(card.card_id)) for card in cards],
        )
        select.callback = self._open
        self.add_item(select)
        self.select = select

    @classmethod
    async def post(cls, cog, member, target, entries, kwargs):
        cards = [card for card, outcome, _ in entries if outcome == "new"]
        if not cards:
            await target.send(**kwargs)
            return
        view = cls(cog, member, cards)
        cog._collection_views.add(view)
        view.message = await target.send(view=view, **kwargs)

    async def _open(self, interaction: discord.Interaction):
        card_id = self.select.values[0]
        await interaction.response.defer(ephemeral=True, thinking=True)
        view = FindView(self.cog, self.member, card_id)
        self.cog._collection_views.add(view)

        async def send(*, view, embed, file=None):
            return await interaction.edit_original_response(view=view, embed=embed, attachments=[file] if file else [])

        await view.open(send)


class PackConfirmView(discord.ui.View):
    """The private "Open it" step for a pack."""

    def __init__(self, pack_view: PackView, *, winter: bool = False):
        super().__init__(timeout=120)
        pack_view.cog._pack_views.add(self)
        self.pack_view = pack_view
        self.price = pack_view.price
        self.winter = winter
        self.name = "Winter Pack" if winter else pack_view.regular_name
        self._busy = False

    @discord.ui.button(label="Open it", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self._busy:
            await interaction.response.send_message("Opening it already.", ephemeral=True)
            return
        self._busy = True
        cog, member = self.pack_view.cog, self.pack_view.member
        target = self.pack_view.reveal_channel or interaction.channel
        await interaction.response.defer()
        if self.winter:
            result = await cog.open_winter_pack(member.guild, member)
        else:
            result = await cog.open_pack(member.guild, member, expected_price=self.price)
        self.stop()
        if isinstance(result, str):
            await interaction.edit_original_response(content=result, view=None)
            if "already used" in result or (self.winter and "already opened" in result):
                await self.pack_view.mark_opened(winter=self.winter)
            return
        where = "the channel" if target.id == getattr(interaction.channel, "id", None) else target.mention
        name = self.name
        await interaction.edit_original_response(content=f"{name} opened! The cards are in {where}.", view=None)
        await self.pack_view.mark_opened(f"{name} opened", winter=self.winter, next_price=result.get("next_price"))
        text, file = await cog.pack_result_message(member.guild, member, result)
        kwargs = {"content": text, "allowed_mentions": discord.AllowedMentions.none()}
        if file is not None:
            kwargs["file"] = file
        try:
            await PackCardsView.post(cog, member, target, result["entries"], kwargs)
        except discord.HTTPException:
            log.exception("cardcollect: couldn't post a pack reveal")
            await interaction.followup.send(text, ephemeral=True)
        await cog.announce_pack_hits(member.guild, member, result, target.id)

    @discord.ui.button(label="Not now", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="No pack opened.", view=None)


# ---------------------------------------------------------------------------
# `.card sell`
# ---------------------------------------------------------------------------


class SellView(_InvokerView):
    """`.card sell`: your duplicate tokens. One button per rarity sells all of
    that rarity's tokens except ones kept for an upgrade you've started
    (engine.kept_for_upgrades), one dropdown per rarity sells exactly the tokens
    you pick, and "Trade up" opens tradeup_ui.TradeUpView.

    Every dropdown holds at most 25 tokens (Discord's limit), listed A-Z."""

    reject_text = "Only the person who ran `.card sell` can use this."

    def __init__(self, cog, member):
        super().__init__(member.id, 300)
        self.cog = cog
        self.member = member
        self._busy = False
        self.sell_buttons = {}
        self.sell_lists = {}
        self.trade_up_button = None

    async def start(self, ctx):
        embed = await self._build()
        if embed is None:
            await ctx.send("No duplicate tokens or cards yet.")
            return
        self.message = await ctx.send(embed=embed, view=self)

    async def _build(self):
        """The token summary embed (items rebuilt to match), or None if there are none."""
        guild = self.member.guild
        state = await self.cog._member_state(self.member)
        tokens = state.sell_tokens
        self.clear_items()
        self.sell_buttons, self.sell_lists = {}, {}
        if not tokens and not state.collection:
            return None
        prices = await self.cog.config.guild(guild).sell_prices()
        pool = {c.card_id: c for c in await self.cog._pool_cards(guild)}
        names = {t.token_id: (pool[t.card_id].name if t.card_id in pool else f"card #{t.card_id}") for t in tokens}
        kept = engine.kept_for_upgrades(tokens, state.finishes, state.collection)
        by_rarity = {r: sorted((t for t in tokens if t.rarity == r), key=lambda t: (names[t.token_id].casefold(), t.token_id))
                     for r in TIERS}
        by_rarity = {r: ts for r, ts in by_rarity.items() if ts}

        embed = discord.Embed(title="Your duplicate tokens", color=embeds.EMBED_COLOR)
        lines = []
        for rarity in reversed(TIERS):
            ts = by_rarity.get(rarity)
            if not ts:
                continue
            price = prices.get(rarity, 0)
            keep = sum(1 for t in ts if t.token_id in kept)
            tail = f" ({keep} kept for upgrades)" if keep else ""
            lines.append(f"{embeds.RARITY_EMOJI[rarity]} {rarity.title()} × {len(ts)} — {len(ts) * price:,}{tail}")
        embed.description = "\n".join(lines) or "No duplicate tokens. You can still trade cards up."
        for rarity in reversed(TIERS):
            ts = by_rarity.get(rarity)
            if not ts:
                continue
            sellable = [t for t in ts if t.token_id not in kept]
            total = len(sellable) * prices.get(rarity, 0)
            button = discord.ui.Button(
                label=f"Sell {embeds.plural(rarity)} ({len(sellable)} · {total:,})",
                style=discord.ButtonStyle.success, disabled=not sellable, row=0,
            )
            button.callback = self._sell_rarity_callback(rarity)
            self.sell_buttons[rarity] = button
            self.add_item(button)
        self.trade_up_button = discord.ui.Button(label="Trade up ▸", style=discord.ButtonStyle.primary, row=0)
        self.trade_up_button.callback = self._open_trade_up
        self.add_item(self.trade_up_button)
        for row, rarity in enumerate((r for r in reversed(TIERS) if r in by_rarity), start=1):
            ts = by_rarity[rarity][:25]
            select = discord.ui.Select(
                placeholder=f"Sell {rarity} tokens one by one…",
                min_values=1, max_values=len(ts),
                options=self._token_options(
                    ts, names, kept, lambda t: f"{prices.get(t.rarity, 0):,} wondercoin"
                ),
                row=row,
            )
            select.callback = self._sell_list_callback(select)
            self.sell_lists[rarity] = select
            self.add_item(select)
        if kept:
            embed.add_field(
                name="Kept for upgrades",
                value=("The rarity buttons skip duplicates of cards you've started upgrading (Holo → Prismatic). "
                       "Pick them from a list to sell them anyway."),
                inline=False,
            )
        more = [r for r, ts in by_rarity.items() if len(ts) > 25]
        footer = f"{len(tokens)} token{'s' if len(tokens) != 1 else ''} · tokens also pay for card upgrades"
        if more:
            footer += f" · lists show the first 25 {'/'.join(more)} (A-Z)"
        embed.set_footer(text=footer)
        return embed

    @staticmethod
    def _token_options(tokens, names, kept, describe):
        seen, options = Counter(), []
        for t in tokens:
            seen[t.card_id] += 1
            copies = sum(1 for x in tokens if x.card_id == t.card_id)
            tail = f" ({seen[t.card_id]})" if copies > 1 else ""  # tell apart two tokens of the same card
            desc = describe(t)
            if t.token_id in kept:
                desc = (desc + " · " if desc else "") + "kept for your upgrade"
            options.append(discord.SelectOption(
                label=_clip(f"{names[t.token_id]}{tail}", 100), value=t.token_id,
                description=_clip(desc, 100) if desc else None, emoji=embeds.RARITY_EMOJI[t.rarity],
            ))
        return options

    async def _open_trade_up(self, interaction: discord.Interaction):
        from .tradeup_ui import TradeUpView

        await interaction.response.defer()
        view = TradeUpView(self.cog, self.member)
        view.message = self.message
        embed, file = await view.build()
        self.stop()
        await interaction.edit_original_response(embed=embed, view=view, attachments=[file])

    def _sell_rarity_callback(self, rarity: str):
        async def callback(interaction: discord.Interaction):
            await self._sell(interaction, None, rarity=rarity)

        return callback

    def _sell_list_callback(self, select):
        async def callback(interaction: discord.Interaction):
            await self._sell(interaction, list(select.values))

        return callback

    async def _sell(self, interaction: discord.Interaction, token_ids, rarity: str = None):
        if self._busy:
            await interaction.response.send_message("One moment, still selling.", ephemeral=True)
            return
        self._busy = True
        try:
            await interaction.response.defer()
            try:
                if rarity is not None:
                    count, total = await self.cog.sell_tokens(interaction.guild, self.member, rarity=rarity, keep_upgrades=True)
                else:
                    count, total = await self.cog.sell_tokens(interaction.guild, self.member, token_ids)
            except Exception:
                await interaction.followup.send("Couldn't pay you for those just now. Your tokens are still here; try again.", ephemeral=True)
                return
            embed = await self._build()
            note = f"Sold {count} token{'s' if count != 1 else ''} for **{total:,}** wondercoin." if count else "Those tokens were already gone."
            if embed is None:
                done = discord.Embed(title="Sold", description=note, color=embeds.EMBED_COLOR)
                await interaction.edit_original_response(embed=done, view=None)
                self.stop()
            else:
                await interaction.edit_original_response(embed=embed, view=self)
                await interaction.followup.send(note, ephemeral=True)
        finally:
            self._busy = False
