"""Render the descent off the bot loop. All artwork is drawn locally."""

from io import BytesIO
from math import cos, pi, sin
from random import Random

from PIL import Image, ImageDraw, ImageFont

from .drop_engine import remaining


def animate(r, uid):
    picks = r["entries"][uid]
    gap = remaining(r, picks)
    target = r["target"]
    frames = []
    rng = Random(42)
    stars = [(rng.randrange(70, 290), rng.randrange(280), rng.choice([1, 2])) for _ in range(55)]
    font = ImageFont.load_default(size=18)
    small = ImageFont.load_default(size=14)
    white, mint, gold = "#fff3e4", "#6df4ca", "#ffca66"
    accent = gold if gap == 0 else mint if gap > 0 else "#ff8098"
    for f in range(37):
        stage = min(f // 12, 2)
        name, value = r["items"][picks[stage]]
        left = remaining(r, picks[:stage]) - round(value * (1 - cos(pi * (f - stage * 12) / 12)) / 2)
        depth = 1 - left / target
        y = 76 + round(162 * min(depth, 1.18))
        x = 180 + round(32 * sin(f * pi / 12))
        im = Image.new("RGB", (360, 320), "#100e28")
        draw = ImageDraw.Draw(im)
        for width, color in [(148, "#36265e"), (135, "#6443a0"), (129, "#241747"), (109, "#161032")]:
            for j in range(-1, 6):
                t = j * 64 - int(depth * 256) % 64
                draw.ellipse((180 - width, t - 55, 180 + width, t + 55), fill=color)
        for a, b, size in stars:
            b = (b - int(depth * 320)) % 280
            draw.ellipse((a, b, a + size, b + size), fill="#9384cc")
        draw.line((48, 261, 312, 261), fill=mint, width=3)
        for dx in (-10, 10):
            draw.ellipse((x + dx - 6, y - 35, x + dx + 6, y - 7), fill=white)
            draw.ellipse((x + dx - 3, y - 30, x + dx + 3, y - 14), fill="#fa91ac")
        draw.ellipse((x - 16, y - 3, x + 16, y + 21), fill=white)
        draw.ellipse((x - 21, y - 17, x + 21, y + 12), fill=white)
        for dx in (-9, 9):
            draw.ellipse((x + dx - 2, y - 6, x + dx + 2, y - 1), fill="#241747")
            draw.ellipse((x + dx - 5, y + 15, x + dx + 5, y + 22), fill="#f8cbd4")
        draw.polygon([(x - 3, y), (x + 3, y), (x, y + 4)], fill="#e46991")
        draw.polygon([(x - 13, y + 8), (x + 13, y + 17), (x + 13, y + 8), (x - 13, y + 17)], fill=accent)
        if gap == 0 and f >= 32:
            for n in range(18):
                a = 2 * pi * n / 18
                radius = 28 + (f - 32) * 8
                draw.line(
                    (
                        x + radius * cos(a),
                        y + radius * sin(a),
                        x + (radius + 9) * cos(a),
                        y + (radius + 9) * sin(a),
                    ),
                    fill=gold,
                    width=3,
                )
        draw.rectangle((0, 0, 360, 44), fill="#100e28")
        draw.text((180, 22), f"RABBIT DROP    /    {target} {r['unit']}", font=font, fill=white, anchor="mm")
        draw.rectangle((0, 279, 360, 320), fill="#100e28")
        label = f"{name}   -{value}" if f < 36 else "PERFECT!" if not gap else "LANDED" if gap > 0 else "TOO FAR"
        draw.text((14, 299), label, fill=white, font=small, anchor="lm")
        draw.text(
            (345, 299), f"{abs(left)} {'left' if left >= 0 else 'over'}", fill=accent, font=font, anchor="rm"
        )
        frames.append(im.quantize(64, method=Image.Quantize.FASTOCTREE))
    buf = BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=[80] * 36 + [2500], loop=0)
    return buf.getvalue()
