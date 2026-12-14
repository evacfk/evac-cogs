"""Pictures for trade-ups: the contract board and the reveal reel."""

import io

from PIL import Image, ImageDraw

from . import imagegen
from .constants import GALLERY_TILE_SIZE

BG = (20, 20, 24)
GAP = 14
WARN = (220, 60, 60)
REEL_TILE = (120, 168)
REEL_FRAMES = 30
REEL_STOP = 22  # where in the strip the winner sits


def _png(image) -> io.BytesIO:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    buf.seek(0)
    return buf


def render_board(slots, need: int, target: str) -> io.BytesIO:
    """`slots` is [(card, image_bytes, is_last_copy)]; empty slots are drawn up
    to `need`, with the target rarity's mystery card underneath."""
    tw, th = GALLERY_TILE_SIZE
    cols = 5 if need <= 5 else 4
    rows = (need + cols - 1) // cols
    width = cols * tw + (cols + 1) * GAP
    height = rows * (th + GAP) + 56 + th + GAP * 2
    board = Image.new("RGBA", (width, height), BG + (255,))
    draw = ImageDraw.Draw(board)
    for i in range(need):
        x, y = GAP + (i % cols) * (tw + GAP), GAP + (i // cols) * (th + GAP)
        card, art, last = slots[i] if i < len(slots) else (None, None, False)
        if card is not None and art is not None:
            board.alpha_composite(imagegen.render_card(card, art, size=GALLERY_TILE_SIZE), (x, y))
        else:
            draw.rounded_rectangle([x, y, x + tw, y + th], radius=12, outline=(80, 80, 90), width=3)
            label = card.name[:14] if card is not None else str(i + 1)
            draw.text((x + tw / 2, y + th / 2), label, font=imagegen._font(20, bold=True),
                      fill=(130, 130, 140), anchor="mm")
        if last:
            draw.rounded_rectangle([x + 8, y + 8, x + tw - 8, y + 34], radius=8, fill=WARN)
            draw.text((x + tw / 2, y + 21), "LAST COPY", font=imagegen._font(15, bold=True),
                      fill=(255, 255, 255), anchor="mm")
    color = imagegen.RARITY_COLORS[target]
    top = rows * (th + GAP) + GAP
    mid = width // 2
    draw.polygon([(mid - 26, top + 8), (mid + 26, top + 8), (mid, top + 40)], fill=color)
    x, y = mid - tw // 2, top + 56
    draw.rounded_rectangle([x, y, x + tw, y + th], radius=12, outline=color, width=6)
    draw.text((mid, y + th / 2 - 14), "?", font=imagegen._font(72, bold=True), fill=color, anchor="mm")
    draw.text((mid, y + th - 30), target.upper(), font=imagegen._font(18, bold=True), fill=color, anchor="mm")
    return _png(board)


def render_reel(strip) -> io.BytesIO:
    """`strip` is [(card, image_bytes)] with the winner at REEL_STOP. The GIF
    scrolls, slows and stops on it, and plays once."""
    tw, th = REEL_TILE
    step = tw + 10
    width, height = step * 5, th + 40
    cache = {}
    band = Image.new("RGBA", (step * len(strip), th), BG + (255,))
    for i, (card, art) in enumerate(strip):
        if card.card_id not in cache:
            cache[card.card_id] = imagegen.render_card(card, art, size=REEL_TILE)
        band.alpha_composite(cache[card.card_id], (i * step, 0))
    end = REEL_STOP * step - (width - tw) // 2
    frames = []
    for n in range(REEL_FRAMES):
        ease = 1 - (1 - n / (REEL_FRAMES - 1)) ** 3
        left = int(end * ease)
        frame = Image.new("RGB", (width, height), BG)
        frame.paste(band.crop((left, 0, left + width, th)).convert("RGB"), (0, 20))
        draw = ImageDraw.Draw(frame)
        mid = width // 2
        draw.polygon([(mid - 12, 0), (mid + 12, 0), (mid, 18)], fill=(255, 210, 60))
        draw.polygon([(mid - 12, height), (mid + 12, height), (mid, height - 18)], fill=(255, 210, 60))
        frames.append(frame)
    palette = frames[-1].quantize(colors=255, method=Image.MEDIANCUT)
    paletted = [f.quantize(palette=palette, dither=Image.NONE) for f in frames]
    buf = io.BytesIO()
    paletted[0].save(buf, format="GIF", save_all=True, append_images=paletted[1:],
                     duration=[60] * (REEL_FRAMES - 1) + [3000])
    buf.seek(0)
    return buf
