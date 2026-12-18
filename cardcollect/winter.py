"""Staff-managed roster and settings for Winter 2026."""

import asyncio
import logging
from pathlib import Path

from . import engine, imagegen, storage
from .constants import ACTIVITY_TIMEZONE, ART_MAX_UPLOAD_BYTES
from .models import Card
from .settings_panel import PanelError

SERIES = "Winter 2026"
RETIRE_ON = "2027-01-15"
BOOST = 3.0
DROP_BOOST = 5.0
CUTOFF_LABEL = "midnight Pacific at the start of January 15, 2027"
MIN_CARDS = 8
MAX_CARDS = 12
PACK_PRICE = 100_000
REGULAR_PACK_PRICE = 10_000
EXTRA_PACK_PRICE = 50_000
WONDERLAND_GUILD_ID = 93284396739604480

ART_DIR = Path(__file__).parent / "assets" / "winter2026"
ROSTER = (
    ("hinata", "Shoyo Hinata (Winter)", "common"),
    ("anya", "Anya Forger (Winter)", "common"),
    ("tanjiro", "Tanjiro Kamado (Winter)", "common"),
    ("nanami", "Kento Nanami (Winter)", "common"),
    ("reigen", "Reigen Arataka (Winter)", "common"),
    ("eren", "Eren Yeager (Winter)", "rare"),
    ("yor", "Yor Forger (Winter)", "rare"),
    ("frieren", "Frieren (Winter)", "epic"),
)


def read_art():
    return [(name, rarity, (ART_DIR / f"{slug}.png").read_bytes()) for slug, name, rarity in ROSTER]


log = logging.getLogger("red.evac-cogs.cardcollect")


class SalesClosed(Exception):
    """A purchase crossed the cutoff after its debit."""


def ended():
    return engine.today_str(ACTIVITY_TIMEZONE) >= RETIRE_ON


def is_winter(card: Card) -> bool:
    return card.series == SERIES and card.limited_until == RETIRE_ON


class WinterActions:
    """Staff stage their cards outside the live pool until they confirm launch."""

    @staticmethod
    def _winter_is_published(data):
        return any(card.get("series") == SERIES and card.get("limited_until") == RETIRE_ON
                   for card in data["pool"].values())

    async def _stage_winter_card(self, guild, member, name, rarity, attachment):
        if ended():
            raise PanelError("The Winter 2026 season has ended.")
        if not name or len(name) > 60:
            raise PanelError("Give the winter card a name of 1–60 characters.")
        if getattr(attachment, "size", 0) > ART_MAX_UPLOAD_BYTES:
            raise PanelError("That image is over 8 MB.")
        art = await attachment.read()
        if len(art) > ART_MAX_UPLOAD_BYTES:
            raise PanelError("That image is over 8 MB.")
        if not await asyncio.to_thread(imagegen.valid_art, art):
            raise PanelError("Attach a readable PNG, JPG, WebP or GIF.")

        async with self.config.guild(guild).all() as data:
            if ended() or self._winter_is_published(data):
                raise PanelError("The winter roster can only be edited before launch and before January 15.")
            draft = data["winter_draft"]
            previous = next((cid for cid, entry in draft.items()
                             if engine.fold_text(entry["name"]) == engine.fold_text(name)), None)
            if previous is None and len(draft) >= MAX_CARDS:
                raise PanelError("The winter draft already has 12 cards. Remove one from the draft first.")
            card_id = data["next_id"]
            path = storage.save_card_image(self.data_path, guild.id, card_id, art)
            draft[str(card_id)] = Card(
                card_id, name, SERIES, rarity, str(path), added_by=member.id, limited_until=RETIRE_ON,
            ).to_dict()
            if previous is not None:
                del draft[previous]
            data["next_id"] = card_id + 1
            size = len(draft)
        if previous is not None:
            self._delete_winter_draft_art(guild.id, int(previous))
        return size

    def _delete_winter_draft_art(self, guild_id, card_id):
        try:
            storage.delete_card_image(self.data_path, guild_id, card_id)
        except OSError:
            log.exception("cardcollect: could not remove draft winter art for card %s", card_id)

    async def _remove_winter_draft(self, guild, _member, item_id):
        async with self.config.guild(guild).all() as data:
            entry = data["winter_draft"].pop(item_id, None)
            if entry is None:
                raise PanelError("That card is no longer in the winter draft.")
        self._delete_winter_draft_art(guild.id, int(item_id))
        return "Winter draft card removed."

    async def _apply_winter_original(self, guild, member, _value):
        if ended():
            raise PanelError("The Winter 2026 season has ended.")
        try:
            roster = await asyncio.to_thread(read_art)
        except OSError as exc:
            raise PanelError("Original artwork missing. Check the Card Collect installation.") from exc
        async with self.config.guild(guild).all() as data:
            if ended():
                raise PanelError("The Winter 2026 season has ended.")
            if self._winter_is_published(data):
                raise PanelError("Winter 2026 is already live.")
            if data["winter_draft"]:
                raise PanelError("The winter draft already has cards. No changes made.")
            draft = {}
            first = data["next_id"]
            for cid, (name, rarity, art) in enumerate(roster, first):
                path = await asyncio.to_thread(storage.save_card_image, self.data_path, guild.id, cid, art)
                draft[str(cid)] = Card(
                    cid, name, SERIES, rarity, str(path), added_by=member.id, limited_until=RETIRE_ON,
                ).to_dict()
            data["winter_draft"] = draft
            data["next_id"] = first + len(draft)
        return "8 original cards staged. Review the draft, then choose Winter 2026 → Launch set."

    async def _apply_winter_launch(self, guild, _member, _value):
        async with self.config.guild(guild).all() as data:
            if ended():
                raise PanelError("The Winter 2026 season ended on January 15, 2027.")
            if self._winter_is_published(data):
                data["winter_published"] = True
                return "Winter 2026 is already live."
            draft = data["winter_draft"]
            if not draft:
                raise PanelError("Empty draft. Choose Load original cards or upload 8–12 cards with `.card addcard`.")
            if not MIN_CARDS <= len(draft) <= MAX_CARDS:
                raise PanelError("Stage 8–12 winter cards before launching.")
            if sum(entry["rarity"] in ("common", "rare") for entry in draft.values()) <= len(draft) // 2:
                raise PanelError("Make more than half the winter roster common or rare.")
            if any(entry.get("series") == SERIES for entry in data["pool"].values()):
                raise PanelError("This server already has cards using the Winter 2026 series name.")
            if not all(storage.card_image_exists(self.data_path, guild.id, int(cid)) for cid in draft):
                raise PanelError("One or more draft cards are missing art. Re-upload those cards before launch.")
            count = len(draft)
            data["pool"].update(draft)
            draft.clear()
            data["winter_published"] = True
        return f"Winter 2026 launched with {count} cards. They retire at {CUTOFF_LABEL}."
