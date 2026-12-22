"""Render a completed Character Builder preview using the draft's card art."""

from io import BytesIO

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .constants import DRAFT_COLLECTIONS, TRAITS


def _font(size, *, bold=False):
    try:
        return ImageFont.truetype("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", size)
    except OSError:
        return ImageFont.load_default(size=size)


def _fit_text(draw, text, font, width):
    text = " ".join(text.split())
    if draw.textlength(text, font=font) <= width:
        return text
    while draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text.rstrip() + "…"


def _portrait(card_id, read_art, size):
    try:
        data = read_art(card_id)
        if data:
            with Image.open(BytesIO(data)) as source:
                return ImageOps.fit(source.convert("RGB"), size, Image.Resampling.LANCZOS, centering=(.5, .3))
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    return None


def render_sheet(draft, player_name, read_art):
    """Return a PNG of the ranked draft, including one tile per trait."""
    width, height = 1080, 1160
    image = Image.new("RGB", (width, height), "#120f20")
    draw = ImageDraw.Draw(image)
    for y in range(height):
        amount = 1 - y / height
        draw.line((0, y, width, y), fill=(18 + int(15 * amount), 15 + int(10 * amount), 32 + int(23 * amount)))

    white, muted, gold, lavender = "#fff7e9", "#c4b9d9", "#f7ce83", "#d7baf5"
    small = _font(20)
    label = _font(21, bold=True)
    name = _font(24, bold=True)
    heading = _font(53, bold=True)
    score = _font(38, bold=True)

    draw.rectangle((40, 40, 127, 45), fill=gold)
    draw.text((40, 65), "WONDERLAND  /  CHARACTER BUILDER", font=label, fill=lavender)
    draw.text((40, 104), _fit_text(draw, player_name, heading, 710), font=heading, fill=white)
    draw.text((40, 177), " + ".join(DRAFT_COLLECTIONS), font=small, fill=muted)
    draw.rounded_rectangle((785, 56, 1040, 204), radius=20, fill="#2e2242", outline="#745d80", width=2)
    draw.text((912, 92), draft.rank, font=label, fill=gold, anchor="mm")
    draw.text((912, 148), f"{draft.score:.1f}/100", font=score, fill=white, anchor="mm")

    for index, trait in enumerate(TRAITS):
        row, column = divmod(index, 2)
        x, y = 40 + column * 511, 234 + row * 169
        card = draft.picks[trait]
        accent = {"legendary": gold, "epic": lavender, "rare": "#8bd4fb"}.get(card.rarity, "#b7aec7")
        draw.rounded_rectangle((x, y, x + 489, y + 151), radius=18, fill="#211a32", outline="#4d405d", width=2)
        art_position = (x + 10, y + 10)
        portrait = _portrait(card.card_id, read_art, (117, 131))
        if portrait is None:
            draw.rounded_rectangle((x + 10, y + 10, x + 127, y + 141), radius=10, fill="#312744")
            draw.text((x + 68, y + 75), f"#{card.card_id}", font=small, fill=muted, anchor="mm")
        else:
            mask = Image.new("L", portrait.size)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, 116, 130), radius=10, fill=255)
            image.paste(portrait, art_position, mask)

        tx = x + 146
        draw.text((tx, y + 20), trait.upper(), font=label, fill=accent)
        draw.text((tx, y + 60), _fit_text(draw, card.name, name, 325), font=name, fill=white)
        value = card.draft_score(trait)
        draw.text((tx, y + 105), _fit_text(draw, card.series, small, 229), font=small, fill=muted)
        draw.text((x + 471, y + 100), str(value), font=name, fill=accent, anchor="ra")

    draw.line((40, 1080, 1040, 1080), fill="#574469", width=2)
    draw.text((40, 1100), "TEST PREVIEW", font=label, fill=gold)
    draw.text((237, 1100), "Builds and new trait discoveries aren’t saved.", font=small, fill=muted)
    output = BytesIO()
    image.save(output, format="PNG")
    output.seek(0)
    return output
