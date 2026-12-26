"""Render the descent off the bot loop. All artwork is drawn locally."""

from io import BytesIO
from math import cos, pi, sin
from random import Random

from PIL import Image, ImageColor, ImageDraw, ImageFont

from .constants import DROP_LEVELS
from .drop_engine import remaining

DEFAULT = ("Wonderland", "#ff85bd")


def theme_for(roles):
    best, theme = 0, DEFAULT
    for name, color in roles:
        prefix, _, title = name.partition("|")
        for level, (label, fallback) in DROP_LEVELS.items():
            if level > best and prefix.strip() == f"Level {level}" and title.strip().endswith(label):
                best = level
                theme = label, f"#{color:06x}" if color else fallback
    return theme


INK, CREAM, GOLD, PINK = "#281739", "#fff8f3", "#ffdb72", "#ff89bc"


def star(draw, x, y, s, c):
    draw.polygon(
        [
            (x + s * cos(i * pi / 4) * (0.32 if i % 2 else 1), y + s * sin(i * pi / 4) * (0.32 if i % 2 else 1))
            for i in range(8)
        ],
        c,
    )


def rabbit(color, blink, wave):
    # Oversample the sprite for smooth outlines at Discord's thumbnail size.
    im = Image.new("RGBA", (300, 300))
    pen = ImageDraw.Draw(im)

    def oval(x, y, w, h, fill=CREAM, edge=INK):
        pen.ellipse((2 * (x - w), 2 * (y - h), 2 * (x + w), 2 * (y + h)), fill, edge, 5)

    for side in (-1, 1):
        x = 75 + side * (22 + wave)
        oval(x, 43, 12, 34)
        oval(x, 43, 6, 25, "#ffb0c7", None)
    oval(75, 105, 30, 27, "#ffe4ea")
    for side in (-1, 1):
        oval(75 + side * 32, 98 + wave, 11, 10)
        oval(75 + side * 22, 119, 12, 14)
        oval(75 + side * 22, 121, 6, 7, "#ffbad3", None)
    oval(75, 75, 45, 33, "#ffdfeb")
    oval(75, 73, 43, 30, CREAM, None)
    for side in (-1, 1):
        x = 75 + side * 18
        oval(x + side * 7, 85, 8, 4, "#ffacc4", None)
        if blink:
            pen.arc((2 * x - 10, 151, 2 * x + 10, 161), 180, 360, INK, 4)
        else:
            oval(x, 76, 5, 7, INK, None)
            oval(x - 1, 74, 2, 2, "white", None)
        pen.arc((145 + side * 5, 159, 155 + side * 5, 170), 0, 180, INK, 3)
        pen.polygon([(150, 220), (150 + 34 * side, 201), (150 + 34 * side, 239), (150, 227)], color, INK, 4)
    oval(75, 110, 6, 6, color)
    oval(75, 80, 3, 2, "#cf6687", None)
    star(pen, 206, 112, 16, GOLD)
    star(pen, 206, 112, 7, CREAM)
    return im.resize((150, 150), Image.Resampling.LANCZOS)


def backdrop():
    im = Image.new("RGB", (480, 464), INK)
    pen = ImageDraw.Draw(im)
    for y in range(76, 390):
        t = (y - 76) / 314
        pen.line((0, y, 480, y), fill=(int(34 + 92 * t * t), int(24 + 40 * t), int(81 + 105 * t)))
    # Crescent and layers of cotton candy clouds.
    moon = Image.new("L", (60, 60))
    mask = ImageDraw.Draw(moon)
    mask.ellipse((0, 0, 59, 59), 255)
    mask.ellipse((16, -9, 69, 46), 0)
    im.paste(GOLD, (46, 105, 106, 165), moon)
    for i, c in enumerate(("#7753bc", "#ac7fe5", "#f1b2dc")):
        for side in (0, 480):
            for j in range(6):
                x = abs(side - j * 37)
                y = 269 + 22 * i + j * 21 + 15 * sin(j * 2 + i)
                pen.ellipse((x - 43, y - 43, x + 43, y + 43), c)
                pen.rectangle((x - 42, y, x + 42, 464), c)
    return im


def fit_name(display_name, font):
    # The full name remains available in Discord even if the host lacks a glyph.
    missing = bytes(font.getmask("\u0378"))
    visible = "".join(c for c in display_name if c.isspace() or bytes(font.getmask(c)) != missing)
    name = " ".join(visible.split()) or "Player"
    if font.getlength(name) > 250:
        while name and font.getlength(name + "...") > 250:
            name = name[:-1]
        name += "..."
    return name


def ending(gap, target):
    if gap == 0:
        return "Perfect drop!"
    if gap > 0:
        return "So close!" if 10 * gap <= target else "Caught by a cloud!"
    return "Bounced over!" if -10 * gap <= target else "Through the portal!"


def landing(draw, sprite, gap, target, progress, color):
    """Return sprite and centre after the last pick. Progress runs from 0 to 1."""
    t = progress
    x = 240
    y = 148 + 148 * min(1 - gap / target, 1.18)
    if gap == 0:
        y -= 68 * 4 * t * (1 - t)
        for i in range(28):
            angle = i * pi / 14
            radius = 75 + 125 * t
            star(
                draw,
                x + radius * cos(angle),
                y + radius * sin(angle) + 35 * t * t,
                8,
                [GOLD, PINK, CREAM, color][i % 4],
            )
        if t > 0.5:
            draw.polygon(
                [
                    (216, y - 91),
                    (228, y - 81),
                    (240, y - 99),
                    (252, y - 81),
                    (264, y - 91),
                    (259, y - 68),
                    (221, y - 68),
                ],
                GOLD,
                INK,
            )
    elif gap > 0 and gap * 10 <= target:
        # Swing just above the ring as the last few minutes tick away.
        x += 72 * sin(2 * pi * t) * (1 - t / 2)
        y -= 34 * abs(sin(2 * pi * t)) * (1 - t)
        sprite = sprite.rotate((240 - x) * 0.65, Image.Resampling.BICUBIC)
        for offset in (-1, 1):
            star(draw, x + offset * 64, y, 12, GOLD)
    elif gap > 0:
        x -= 100 * t
        y -= 24 * sin(pi * t)
        for dx, dy, radius in [(-39, 8, 18), (36, 7, 21), (0, 5, 29)]:
            draw.ellipse((x + dx - radius, y + 67 + dy - radius, x + dx + radius, y + 67 + dy + radius), CREAM)
        sprite = sprite.rotate(16 * sin(pi * t), Image.Resampling.BICUBIC)
    elif -gap * 10 <= target:
        x += 104 * t
        y -= 103 * 4 * t * (1 - t) + 32 * t
        sprite = sprite.rotate(-360 * t, Image.Resampling.BICUBIC)
        draw.arc((138 - 40 * t, 332, 342 + 40 * t, 376), 0, 180, PINK, 4)
    else:
        size = max(1, round(150 * (1 - t) ** 1.5))
        sprite = sprite.rotate(-540 * t, Image.Resampling.BICUBIC).resize((size, size), Image.Resampling.LANCZOS)
        y += (354 - y) * t
        for i in range(12):
            a = i * pi / 6 + 5 * t
            star(draw, 240 + (130 - 55 * t) * cos(a), 354 + (76 - 52 * t) * sin(a), 7, color)
    return sprite, round(x), round(y)


def animate(r, uid, theme=DEFAULT, display_name="Player", *, public=False):
    try:
        name_font = ImageFont.truetype("DejaVuSans-Bold.ttf", 18)
    except OSError:
        name_font = ImageFont.load_default(size=19)
    player = fit_name(display_name, name_font)
    title, color = theme
    picks = r["entries"][uid]
    gap = remaining(r, picks)
    target = r["target"]
    frames = []
    rng = Random(42)
    stars = [
        (
            rng.randrange(480),
            rng.randrange(305),
            rng.choice([2, 3, 5, 7]),
            rng.choice([CREAM, GOLD, PINK, "#7edfff"]),
        )
        for _ in range(54)
    ]
    small, medium, large = [ImageFont.load_default(size=n) for n in (15, 19, 26)]
    sky = backdrop()
    # Keep the gradient and role colour stable throughout the animation.
    palette = Image.new("RGB", (16, 16))
    colors = [sky.getpixel((240, y)) for y in range(76, 376, 3)]
    colors.extend(
        ImageColor.getrgb(c)
        for c in [
            INK,
            CREAM,
            GOLD,
            PINK,
            color,
            "#191432",
            "#34244d",
            "#cdbefa",
            "#ffc2e3",
            "#7edfff",
            "#504466",
            "#392565",
            "#7753bc",
            "#ac7fe5",
            "#f1b2dc",
            "#ffb0c7",
            "#ffe4ea",
            "#ffbad3",
            "#ffdfeb",
            "#ffacc4",
            "#cf6687",
            "#ffffff",
        ]
    )
    palette.putdata(colors)
    palette = palette.quantize(128)
    landing_frame = 12 * len(picks)
    for f in range(landing_frame + 17):
        stage = min(f // 12, len(picks) - 1)
        if public:
            # Every detail of the public trajectory depends only on the total.
            value = target - gap
            t = min(f, landing_frame) / landing_frame
            left = target - round(value * (1 - cos(pi * t)) / 2)
            label = r["title"]
        else:
            name, value = r["items"][picks[stage]]
            t = min(f - stage * 12, 12) / 12
            left = remaining(r, picks[:stage]) - round(value * (1 - cos(pi * t)) / 2)
            while name and medium.getlength(f"{name}   -{value}") > 305:
                name = name[:-1]
            label = f"{name}   -{value}"
        depth = 1 - left / target
        x = 240 + round((20 + 85 * min(value / target, 1.25)) * sin(f * pi / 12)) if f < landing_frame else 240
        y = 148 + round(148 * min(depth, 1.18))

        im = sky.copy()
        draw = ImageDraw.Draw(im)
        for a, b, size, c in stars:
            star(draw, a, 76 + (b - int(depth * size * 16)) % 305, size, c)
        # A spiral lollipop and a floating arcade heart.
        cy = 160 + round(6 * sin(f / 5))
        draw.line((400, cy, 381, cy + 48), CREAM, 5)
        draw.ellipse((378, cy - 22, 422, cy + 22), PINK, CREAM, 3)
        draw.line([(400 + 0.16 * i * cos(i / 8), cy + 0.16 * i * sin(i / 8)) for i in range(112)], CREAM, 4)
        for row, bits in enumerate(("0110110", "1111111", "1111111", "0111110", "0011100", "0001000")):
            for col, bit in enumerate(bits):
                if bit == "1":
                    h = 202 + row * 4 + round(5 * cos(f / 5))
                    draw.rectangle((111 + col * 4, h, 114 + col * 4, h + 3), color)
        draw.ellipse((149, 344, 331, 364), "#392565", color, 4)
        draw.ellipse((168, 350, 312, 358), color)
        for i in range(6):
            star(draw, x + (-1) ** i * (35 + i * 6), y - 26 - i * 7, 4 + (i + f) % 5, color)
        sprite = rabbit(color, f in (11, 30), round(3 * sin(f * pi / 6)))
        sprite = sprite.rotate(9 * cos(f * pi / 12) if f < landing_frame else 0, Image.Resampling.BICUBIC)
        if f >= landing_frame:
            sprite, x, y = landing(draw, sprite, gap, target, (f - landing_frame) / 16, color)
        im.paste(sprite, (x - sprite.width // 2, y - sprite.height // 2), sprite)
        draw.rectangle((0, 0, 480, 75), "#191432")
        draw.text((22, 21), "W O N D E R L A N D", font=small, fill="#ffc2e3", anchor="lm")
        draw.text((21, 49), "Rabbit Drop", font=large, fill=CREAM, anchor="lm", stroke_width=1)
        draw.text((459, 20), player, font=name_font, fill=CREAM, anchor="rm")
        w = small.getlength(title) + 53
        draw.rounded_rectangle((459 - w, 36, 459, 66), 15, "#34244d", color, 2)
        star(draw, 479 - w, 51, 9, color)
        draw.text((442, 51), title, font=small, fill=CREAM, anchor="rm")
        draw.rectangle((0, 383, 480, 464), "#191432")
        draw.text((20, 405), f"TARGET   {target:,} {r['unit']}", font=small, fill="#cdbefa", anchor="lm")
        for j in range(len(picks)):
            mark_x = 465 - (len(picks) - j) * 32
            draw.rounded_rectangle((mark_x, 401, mark_x + 25, 408), 4, color if j <= stage else "#504466")
        if f >= landing_frame:
            label = ending(gap, target)
        draw.text((20, 437), label, font=medium, fill=CREAM, anchor="lm")
        draw.text(
            (460, 437),
            f"{abs(left):,} {'left' if left >= 0 else 'over'}",
            font=medium,
            fill=GOLD if left >= 0 else PINK,
            anchor="rm",
        )
        frames.append(im.quantize(palette=palette, dither=Image.Dither.NONE))
    buf = BytesIO()
    durations = [80] * (len(frames) - 1) + [2500]
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=durations, loop=0)
    return buf.getvalue()
