"""The Wondercasino hub as a Components V2 card: a rotating banner, the flagship buttons, a "more" menu with a
line of description per game, and Active Tables, all in one box.

Same custom_ids as the classic HubView (and the Daily Quests button), so a click routes the same way whichever
look the hub message has, including after a restart. Needs discord.py 2.6+ (`discord.ui.LayoutView`); on an
older discord.py `V2` is False and the cog keeps the classic embed hub.

Banners: mods attach images to `.gamblehub banners`. They are cropped to 2:1, saved as JPEGs in the cog's data
folder and rotate daily at midnight Pacific. With none saved, the bundled `casino_banner.jpg` is used.
"""
from __future__ import annotations

import io
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional
from zoneinfo import ZoneInfo

import discord

V2 = hasattr(discord.ui, "LayoutView")

PACIFIC = ZoneInfo("America/Los_Angeles")
BANNER_NAME = "casino.jpg"           # attachment name on the hub message, constant so edits can keep it
PLACEHOLDER = Path(__file__).with_name("casino_banner.jpg")
BANNER_SIZE = (1200, 600)
MAX_BANNERS = 50
ACCENT = 0x8E3044

TITLE = "## ˚₊‧ Wondercasino ‧₊˚"
SUBTITLE = "-# ୨ pick a game and get your own table · this channel stays quiet ୧"
FOOTER = "-# † the house always smiles"
DUEL_CUSTOM_ID = "gamblehub:duel"
MORE_PLACEHOLDER = "꒰ more… ꒱"

# Order of the "more" menu. Keys not listed keep their registry order after these.
MORE_ORDER = ("wonderjack", "coinflip", "canvas", "plant", "balance", "banktransfer", "puzzlepieces", "puzzlestatus")

# One line under each menu option. A registry entry's own "description" wins.
DESCRIPTIONS = {
    "wonderjack": "Blackjack with whoever's at the table",
    "coinflip": "Call it and double it",
    "canvas": "Buy a pixel, leave a mark",
    "plant": "Make it rain in #cuddle",
    "balance": "Count your wondercoin",
    "banktransfer": "Send coins to someone",
    "puzzlepieces": "The pieces you've found",
    "puzzlestatus": "How the puzzle is going",
}

# Flagship buttons on the second row, in order. "gamble" (Open a Table) gets a row to itself above them.
FLAGSHIP_ROW = ("profile", "dailycards", "payday")


def ordered_more(games: dict, flagship_keys: Iterable[str]) -> List[str]:
    """Registry keys for the "more" menu: everything that isn't a flagship button, in MORE_ORDER first."""
    flagship = set(flagship_keys)
    keys = [k for k in games if k not in flagship]
    rank = {k: i for i, k in enumerate(MORE_ORDER)}
    return sorted(keys, key=lambda k: (rank.get(k, len(MORE_ORDER)), keys.index(k)))


def more_options(games: dict, flagship_keys: Iterable[str], described: bool) -> List[discord.SelectOption]:
    options = []
    for key in ordered_more(games, flagship_keys)[:25]:
        data = games[key]
        desc = (data.get("description") or DESCRIPTIONS.get(key) or None) if described else None
        options.append(discord.SelectOption(label=str(data["label"])[:100], value=key,
                                            emoji=data.get("emoji") or None,
                                            description=desc[:100] if desc else None))
    return options or [discord.SelectOption(label="No other games yet", value="__none__")]


# --------------------------------------------------------------------- banners


def banner_dir(data_path: Path) -> Path:
    path = Path(data_path) / "banners"
    path.mkdir(parents=True, exist_ok=True)
    return path


def list_banners(data_path: Path) -> List[Path]:
    return sorted(p for p in banner_dir(data_path).iterdir() if p.suffix.lower() == ".jpg")


def today_pacific(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(PACIFIC)).astimezone(PACIFIC).date().isoformat()


def pick_banner(data_path: Path, day: Optional[str] = None) -> Path:
    """Today's banner: one per day in turn, the same all day. The bundled placeholder when none are saved."""
    banners = list_banners(data_path)
    if not banners:
        return PLACEHOLDER
    ordinal = datetime.fromisoformat(day or today_pacific()).date().toordinal()
    return banners[ordinal % len(banners)]


def prepare_banner(raw: bytes) -> bytes:
    """Centre-crop to 2:1 and shrink to at most 1200x600, as a JPEG. Raises ValueError if it isn't an image."""
    from PIL import Image, UnidentifiedImageError

    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except (UnidentifiedImageError, OSError) as e:
        raise ValueError("not an image") from e
    img = img.convert("RGB")
    w, h = img.size
    if w / h > 2:
        new_w = h * 2
        img = img.crop(((w - new_w) // 2, 0, (w - new_w) // 2 + new_w, h))
    else:
        new_h = w // 2
        img = img.crop((0, (h - new_h) // 2, w, (h - new_h) // 2 + new_h))
    if img.width > BANNER_SIZE[0]:
        img = img.resize(BANNER_SIZE, Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return out.getvalue()


def save_banner(data_path: Path, jpeg: bytes) -> Path:
    path = banner_dir(data_path) / f"{int(time.time() * 1000)}.jpg"
    path.write_bytes(jpeg)
    return path


def banner_file(path: Path) -> discord.File:
    return discord.File(str(path), filename=BANNER_NAME)


# --------------------------------------------------------------------- the card

if V2:

    class _HubButton(discord.ui.Button):
        def __init__(self, cog, key: str, custom_id: str, label: str, emoji, style):
            super().__init__(label=label[:80], emoji=emoji or None, style=style, custom_id=custom_id)
            self.cog, self.key = cog, key

        async def callback(self, interaction: discord.Interaction):
            if self.key == "active":
                await self.cog.show_active_sessions(interaction)
            elif self.key == "quests":
                await self.cog.handle_quests_click(interaction)
            elif self.key == "duel":
                await self.cog.handle_duel_click(interaction)
            else:
                await self.cog.handle_hub_click(interaction, self.key)

    class _MoreSelect(discord.ui.Select):
        def __init__(self, cog, options: List[discord.SelectOption]):
            super().__init__(placeholder=MORE_PLACEHOLDER, custom_id="gamblehub:select",
                             min_values=1, max_values=1, options=options)
            self.cog = cog

        async def callback(self, interaction: discord.Interaction):
            value = self.values[0]
            if value == "__none__":
                await interaction.response.send_message("No additional games are configured right now.",
                                                        ephemeral=True)
                return
            await self.cog.handle_hub_click(interaction, value, from_select=True)

    class CasinoCard(discord.ui.LayoutView):
        """The hub card. Built fresh on every render; one routing copy is registered at load."""

        def __init__(self, cog, games: dict, quests: bool, flagship_keys: Iterable[str],
                     quests_custom_id: str, banner: bool = True, duel: Optional[int] = None):
            super().__init__(timeout=None)
            grey, blurple = discord.ButtonStyle.secondary, discord.ButtonStyle.primary

            def flag(key, style):
                data = games.get(key)
                button = _HubButton(cog, key, f"gamblehub:flagship:{key}",
                                    (data or {}).get("label", key.title()), (data or {}).get("emoji"), style)
                button.disabled = data is None
                return button

            children: list = []
            if banner:
                children.append(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{BANNER_NAME}")))
            children.append(discord.ui.TextDisplay(f"{TITLE}\n{SUBTITLE}"))
            children.append(discord.ui.ActionRow(flag("gamble", blurple)))
            row = [flag(k, grey) for k in FLAGSHIP_ROW]
            if quests:
                row.append(_HubButton(cog, "quests", quests_custom_id, "Daily Quests", "\U0001F4DC", grey))
            children.append(discord.ui.ActionRow(*row))
            children.append(discord.ui.ActionRow(_MoreSelect(cog, more_options(games, flagship_keys, True))))
            bottom = [_HubButton(cog, "active", "gamblehub:active", "Active Tables", "\U0001F4CB", grey)]
            if duel is not None:                      # None: matchmaking is off, no button. A number: how many are waiting
                label = "Find a duel" + (f" \u00b7 {duel} waiting" if duel else "")
                bottom.append(_HubButton(cog, "duel", DUEL_CUSTOM_ID, label, "\u2694\ufe0f", grey))
            children.append(discord.ui.ActionRow(*bottom))
            children.append(discord.ui.Separator())
            children.append(discord.ui.TextDisplay(FOOTER))
            self.add_item(discord.ui.Container(*children, accent_colour=discord.Colour(ACCENT)))
