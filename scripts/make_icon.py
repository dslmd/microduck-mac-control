"""Draw the app icon: assets/icon-1024.png, plus the two sizes the panel and the Dock use.

    uv run python scripts/make_icon.py

Apple's grid: a 1024 canvas, an 824 px rounded tile in the middle, its shadow in the clear margin.
"""
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

S = 2          # draw at twice the size, then shrink: smooth edges
N = 1024 * S
ROOT = Path(__file__).resolve().parent.parent


def squircle(size: int, n: float = 5.0) -> Image.Image:
    """A superellipse mask: the continuous corner macOS icons have, not a rounded rectangle."""
    mask = Image.new("L", (size, size), 0)
    px = mask.load()
    half = size / 2
    for y in range(size):
        v = abs((y + 0.5 - half) / half) ** n
        if v >= 1:
            continue
        reach = (1 - v) ** (1 / n) * half
        x0, x1 = int(round(half - reach)), int(round(half + reach))
        for x in range(x0, x1):
            px[x, y] = 255
    return mask


def vertical(size: int, top: tuple, bottom: tuple) -> Image.Image:
    strip = Image.new("RGB", (1, size))
    for y in range(size):
        t = y / (size - 1)
        strip.putpixel((0, y), tuple(round(a + (b - a) * t) for a, b in zip(top, bottom)))
    return strip.resize((size, size))


def radial(size: int, inner: tuple, outer: tuple, cx: float, cy: float) -> Image.Image:
    small = 256
    img = Image.new("RGB", (small, small))
    px = img.load()
    for y in range(small):
        for x in range(small):
            d = min(1.0, (((x / small - cx) ** 2 + (y / small - cy) ** 2) ** 0.5) / 0.75)
            px[x, y] = tuple(round(a + (b - a) * d) for a, b in zip(inner, outer))
    return img.resize((size, size), Image.BICUBIC)


def main() -> None:
    canvas = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    tile, off = 824 * S, 100 * S
    mask = squircle(tile)

    shadow = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    shadow.paste((0, 0, 0, 110), (off, off + 12 * S), mask)
    canvas.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(14 * S)))

    face = vertical(tile, (104, 204, 255), (10, 110, 235)).convert("RGBA")
    # a soft light from above, as on every system icon
    glow = Image.new("L", (tile, tile), 0)
    ImageDraw.Draw(glow).ellipse((-tile * 0.2, -tile * 0.75, tile * 1.2, tile * 0.45), fill=70)
    face = Image.composite(Image.new("RGBA", (tile, tile), (255, 255, 255, 255)), face, glow.filter(ImageFilter.GaussianBlur(40 * S)))
    canvas.paste(face, (off, off), mask)

    def part(draw_fn, blur=0, alpha=255):
        layer = Image.new("RGBA", (N, N), (0, 0, 0, 0))
        draw_fn(ImageDraw.Draw(layer))
        if blur:
            layer = layer.filter(ImageFilter.GaussianBlur(blur * S))
        if alpha != 255:
            layer.putalpha(ImageChops.multiply(layer.getchannel("A"), Image.new("L", (N, N), alpha)))
        canvas.alpha_composite(layer)

    def box(cx, cy, rx, ry):
        return tuple(v * S for v in (cx - rx, cy - ry, cx + rx, cy + ry))

    hx, hy, hr = 462, 520, 262
    # the head's shadow on the tile
    part(lambda d: d.ellipse(box(hx + 6, hy + 26, hr, hr), fill=(0, 40, 110, 150)), blur=22)
    # lower bill, tucked under the upper one
    part(lambda d: d.rounded_rectangle(box(742, 598, 128, 42), radius=42 * S, fill=(214, 96, 0, 255)))
    # head
    head = radial(2 * hr * S, (255, 232, 96), (255, 190, 0), 0.38, 0.32).convert("RGBA")
    head_mask = Image.new("L", (2 * hr * S, 2 * hr * S), 0)
    ImageDraw.Draw(head_mask).ellipse((0, 0, 2 * hr * S - 1, 2 * hr * S - 1), fill=255)
    canvas.paste(head, ((hx - hr) * S, (hy - hr) * S), head_mask)
    # upper bill, overlapping the head
    part(lambda d: d.rounded_rectangle(box(736, 540, 156, 54), radius=54 * S, fill=(255, 138, 10, 255)))
    part(lambda d: d.rounded_rectangle(box(736, 520, 138, 22), radius=22 * S, fill=(255, 170, 60, 255)), blur=8, alpha=120)
    # eye
    part(lambda d: d.ellipse(box(548, 440, 44, 44), fill=(22, 22, 26, 255)))
    part(lambda d: d.ellipse(box(562, 424, 14, 14), fill=(255, 255, 255, 255)))
    # cheek light
    part(lambda d: d.ellipse(box(380, 400, 90, 70), fill=(255, 255, 255, 255)), blur=40, alpha=70)

    icon = canvas.resize((1024, 1024), Image.LANCZOS)
    (ROOT / "assets").mkdir(exist_ok=True)
    icon.save(ROOT / "assets" / "icon-1024.png")
    panel = ROOT / "src" / "duck_bridge" / "panel"
    icon.resize((512, 512), Image.LANCZOS).save(panel / "icon-512.png")
    # The page shows the tile without its margin, so it sits flush beside the name.
    icon.crop((100, 100, 924, 924)).resize((128, 128), Image.LANCZOS).save(panel / "icon.png")
    print("wrote assets/icon-1024.png, panel/icon-512.png, panel/icon.png")


if __name__ == "__main__":
    main()
