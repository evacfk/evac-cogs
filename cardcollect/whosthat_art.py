"""Pictures for minigamehub's "Who's that?" drop: a card's raw art, pixelated in stages.

Works on the raw stored art (storage.read_card_image), never the rendered card, which prints the name.
Pure Pillow, no discord imports. Checked against real AniList art in Dec 2026: every image is opaque with a
busy background, so a silhouette isn't possible; pixelation works on any art.
"""
import io
from typing import List, Sequence

from PIL import Image

OUT_WIDTH = 360          # what members see; big enough that each block reads as a block
DEFAULT_STAGES = (8, 14, 24)  # blocks across: colour only -> shapes -> most fans get it


def _load(image_bytes: bytes) -> Image.Image:
    art = Image.open(io.BytesIO(image_bytes))
    art.seek(0)  # first frame of a GIF
    return art.convert("RGB")


def _out_size(art: Image.Image) -> tuple:
    w, h = art.size
    return OUT_WIDTH, max(1, round(OUT_WIDTH * h / w))


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def pixelate(image_bytes: bytes, blocks_across: int) -> bytes:
    """The art as `blocks_across` big square-ish blocks wide, scaled back up with hard edges."""
    art = _load(image_bytes)
    out_w, out_h = _out_size(art)
    small_w = max(1, int(blocks_across))
    small_h = max(1, round(small_w * out_h / out_w))
    small = art.resize((small_w, small_h), Image.BOX)
    return _png(small.resize((out_w, out_h), Image.NEAREST))


def stages(image_bytes: bytes, widths: Sequence[int] = DEFAULT_STAGES) -> List[bytes]:
    return [pixelate(image_bytes, w) for w in widths]


def reveal(image_bytes: bytes) -> bytes:
    """The clear art at the same size as the stages, for the answer."""
    art = _load(image_bytes)
    return _png(art.resize(_out_size(art), Image.LANCZOS))
