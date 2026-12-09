"""Render Architect's logo into every icon file the apps need.

The mark (see docs/dev/WEB_UI.md, "Brand"): a thin, perfectly round ring in the accent green with
one short vertical "falling glyph" stroke that enters through the top of the ring, right of centre,
and fades out about a third of the way in. Keeping the stroke short and off the centre line is what
stops the mark from reading as a power button. App icons put the mark on a dark tile with a very
subtle top-to-bottom gradient.

Everything is drawn at 4x and downsampled (LANCZOS) for clean anti-aliasing. Small sizes use a
simplified mark (relatively thicker ring and stroke, shorter fade). In the 16 and 24 px frames of the
.ico the glyph stroke is too thin to survive downsampling (it smears over two columns), so there it
is set on the pixel grid afterwards: a whole column of solid accent (see PIXEL_GLYPHS).

Run from anywhere:

    python packaging/make_icons.py

Writes:
    architect/web/icons/icon-192.png, icon-512.png, icon-maskable-512.png, apple-touch-icon.png,
    favicon-32.png, favicon.svg, tray.png (for dark taskbars), tray-light.png (for light taskbars)
    packaging/architect.ico (16, 24, 32, 48, 64, 128, 256)
    ios/Architect/Assets.xcassets/AppIcon.appiconset/AppIcon-1024.png
"""

from __future__ import annotations

import io
import math
import struct
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
WEB_ICONS = ROOT / "architect" / "web" / "icons"
ICO_PATH = ROOT / "packaging" / "architect.ico"
IOS_ICON = ROOT / "ios" / "Architect" / "Assets.xcassets" / "AppIcon.appiconset" / "AppIcon-1024.png"

ACCENT = (61, 214, 140)  # --accent  #3dd68c
TILE_TOP = (13, 15, 14)  # --bg      #0d0f0e
TILE_BOTTOM = (19, 24, 21)  # #131815
TRAY_LIGHT = (26, 143, 90)  # #1a8f5a: the accent darkened for light taskbars (4.0:1 on #f3f3f3)

SS = 4  # supersampling factor


@dataclass(frozen=True)
class MarkStyle:
    """Geometry of the mark, relative to the ring's outer diameter D."""

    ring: float = 0.095  # ring stroke width / D (about 9% of the mark)
    glyph: float = 0.7  # glyph stroke width / ring stroke width
    offset: float = 0.142  # glyph x right of the ring centre, / D (about 0.32 x the radius)
    overshoot: float = 0.064  # how far the glyph starts above the ring's top centreline, / D
    reach: float = -0.13  # where the fade ends, below the ring centre, / D (negative: above it)


# Same geometry as icons/favicon.svg (64-unit grid: ring r 18.8, stroke 4.6, glyph x 38, y 12 -> 28).
FULL = MarkStyle()
SMALL = MarkStyle(ring=0.12, glyph=0.7, overshoot=0.07, reach=-0.1)  # 24-32 px
TINY = MarkStyle(ring=0.14, glyph=0.8, overshoot=0.07, reach=-0.06)  # 16 px: a relatively bolder ring


@dataclass(frozen=True)
class PixelGlyph:
    """The glyph stroke of a very small icon, in whole pixels of the finished image: one column,
    solid accent for ``solid`` rows from ``top`` down, then a single half-strength pixel in place of
    the fade. It starts above the ring and ends a little inside it, like the drawn stroke."""

    x: int
    top: int
    solid: int


# Icon size -> hand-set stroke. One pixel wide: two would be heavier than the ring itself.
PIXEL_GLYPHS = {
    16: PixelGlyph(x=10, top=1, solid=5),
    24: PixelGlyph(x=14, top=2, solid=7),
}


def _mark_alpha(canvas: int, diameter: float, cx: float, cy: float, style: MarkStyle,
                glyph: bool = True) -> Image.Image:
    """Alpha mask (mode L, size canvas x canvas) of the mark: ring + glyph stroke
    (``glyph=False``: the ring alone)."""
    w = style.ring * diameter
    r = (diameter - w) / 2  # centreline radius
    ring = Image.new("L", (canvas, canvas), 0)
    d = ImageDraw.Draw(ring)
    d.ellipse([cx - r - w / 2, cy - r - w / 2, cx + r + w / 2, cy + r + w / 2], outline=255, width=max(1, round(w)))
    if not glyph:
        return ring

    g = w * style.glyph
    gx = cx + style.offset * diameter
    y0 = cy - r - style.overshoot * diameter
    stroke = Image.new("L", (canvas, canvas), 0)
    sd = ImageDraw.Draw(stroke)
    y1 = cy + style.reach * diameter
    # Fully solid until it crosses the ring's centreline at this x, then fades out to nothing.
    fade_from = cy - math.sqrt(max(0.0, r * r - (gx - cx) ** 2))
    for y in range(math.floor(y0), math.ceil(y1)):
        if y < fade_from:
            a = 1.0
        else:
            a = max(0.0, 1.0 - (y - fade_from) / (y1 - fade_from)) ** 1.2
        sd.rectangle([gx - g / 2, y, gx + g / 2, y + 1], fill=round(255 * a))
    sd.ellipse([gx - g / 2, y0 - g / 2, gx + g / 2, y0 + g / 2], fill=255)  # rounded head
    return ImageChops.lighter(ring, stroke)


def _gradient(size: int) -> Image.Image:
    img = Image.new("RGB", (size, size))
    px = img.load()
    for y in range(size):
        t = y / max(1, size - 1)
        c = tuple(round(TILE_TOP[i] + (TILE_BOTTOM[i] - TILE_TOP[i]) * t) for i in range(3))
        for x in range(size):
            px[x, y] = c
    return img


def _rounded_mask(size: int, radius: float) -> Image.Image:
    m = Image.new("L", (size, size), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, size - 1, size - 1], radius=radius, fill=255)
    return m


def _set_pixel_glyph(img: Image.Image, glyph: PixelGlyph) -> None:
    """Draw the stroke straight onto the finished (already downsampled) icon."""
    px = img.load()
    for y in range(glyph.top, glyph.top + glyph.solid):
        px[glyph.x, y] = ACCENT + (px[glyph.x, y][3],)
    y = glyph.top + glyph.solid
    r, g, b, a = px[glyph.x, y]
    px[glyph.x, y] = (round((r + ACCENT[0]) / 2), round((g + ACCENT[1]) / 2), round((b + ACCENT[2]) / 2), a)


def render_icon(size: int, *, ring_frac: float, corner: float | None, style: MarkStyle = FULL,
                opaque: bool = False, pixel_glyph: PixelGlyph | None = None) -> Image.Image:
    """The mark on the dark tile.

    ring_frac: ring outer diameter / tile size. corner: corner radius / size (None = square tile).
    opaque: RGB output without alpha (iOS app icon, apple-touch-icon).
    pixel_glyph: draw the glyph stroke on the pixel grid instead (the smallest .ico frames).
    """
    S = size * SS
    tile = _gradient(S).convert("RGBA")
    diameter = ring_frac * S
    # Optical centring: the glyph adds weight on top, so the ring sits slightly low.
    cx, cy = S / 2, S / 2 + diameter * 0.035
    alpha = _mark_alpha(S, diameter, cx, cy, style, glyph=pixel_glyph is None)
    color = Image.new("RGBA", (S, S), ACCENT + (255,))
    tile.paste(color, (0, 0), alpha)
    if corner is not None:
        mask = _rounded_mask(S, corner * S)
        out = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        out.paste(tile, (0, 0), mask)
        tile = out
    img = tile.resize((size, size), Image.LANCZOS)
    if pixel_glyph is not None:
        _set_pixel_glyph(img, pixel_glyph)
    if opaque:
        img = img.convert("RGB")
    return img


def render_tray(size: int = 64, color: tuple[int, int, int] = ACCENT) -> Image.Image:
    """Mark only (no tile) on a transparent background, in one flat colour.

    Straight alpha: every pixel carries the mark colour and only the alpha channel is resampled, so
    the edges never pick up a dark fringe on a light taskbar. tray.png uses the accent (dark
    taskbars); tray-light.png uses a darker green that keeps 4:1 contrast on a light taskbar.
    """
    S = size * SS
    diameter = 0.84 * S
    cx, cy = S / 2, S / 2 + diameter * 0.04
    style = MarkStyle(ring=0.13, glyph=0.75, overshoot=0.07, reach=-0.08)
    alpha = _mark_alpha(S, diameter, cx, cy, style).resize((size, size), Image.LANCZOS)
    out = Image.new("RGBA", (size, size), color + (0,))
    out.putalpha(alpha)
    return out


def favicon_svg() -> str:
    """Hand-written SVG of the same mark on the dark rounded tile (64-unit grid)."""
    return """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <defs>
    <linearGradient id="tile" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#0d0f0e"/>
      <stop offset="1" stop-color="#131815"/>
    </linearGradient>
    <linearGradient id="fall" gradientUnits="userSpaceOnUse" x1="0" y1="12" x2="0" y2="28">
      <stop offset="0" stop-color="#3dd68c"/>
      <stop offset="0.3" stop-color="#3dd68c"/>
      <stop offset="1" stop-color="#3dd68c" stop-opacity="0"/>
    </linearGradient>
  </defs>
  <rect width="64" height="64" rx="14" fill="url(#tile)"/>
  <circle cx="32" cy="33.5" r="18.8" fill="none" stroke="#3dd68c" stroke-width="4.6"/>
  <path d="M38 12V28" stroke="url(#fall)" stroke-width="3" stroke-linecap="round"/>
</svg>
"""


def write_ico(path: Path, images: list[Image.Image]) -> None:
    """Write a multi-size .ico with PNG-compressed entries (Vista+ format)."""
    blobs = []
    for im in images:
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        blobs.append((im.size[0], buf.getvalue()))
    header = struct.pack("<HHH", 0, 1, len(blobs))
    offset = 6 + 16 * len(blobs)
    entries = b""
    data = b""
    for size, blob in blobs:
        dim = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(blob), offset)
        offset += len(blob)
        data += blob
    path.write_bytes(header + entries + data)


def main() -> None:
    WEB_ICONS.mkdir(parents=True, exist_ok=True)
    IOS_ICON.parent.mkdir(parents=True, exist_ok=True)

    app_corner = 0.225
    render_icon(192, ring_frac=0.52, corner=app_corner).save(WEB_ICONS / "icon-192.png", optimize=True)
    render_icon(512, ring_frac=0.52, corner=app_corner).save(WEB_ICONS / "icon-512.png", optimize=True)
    # Maskable: full-bleed tile, mark inside the 80% safe-zone circle.
    render_icon(512, ring_frac=0.40, corner=None, opaque=True).save(WEB_ICONS / "icon-maskable-512.png", optimize=True)
    render_icon(180, ring_frac=0.52, corner=None, opaque=True).save(WEB_ICONS / "apple-touch-icon.png", optimize=True)
    render_icon(32, ring_frac=0.66, corner=0.22, style=SMALL).save(WEB_ICONS / "favicon-32.png", optimize=True)
    (WEB_ICONS / "favicon.svg").write_text(favicon_svg(), encoding="utf-8")
    render_tray(64).save(WEB_ICONS / "tray.png", optimize=True)
    render_tray(64, TRAY_LIGHT).save(WEB_ICONS / "tray-light.png", optimize=True)
    render_icon(1024, ring_frac=0.52, corner=None, opaque=True).save(IOS_ICON, optimize=True)

    ico = []
    for s in (16, 24, 32, 48, 64, 128, 256):
        if s <= 16:
            ico.append(render_icon(s, ring_frac=0.76, corner=0.2, style=TINY, pixel_glyph=PIXEL_GLYPHS[s]))
        elif s <= 32:
            ico.append(render_icon(s, ring_frac=0.68, corner=0.22, style=SMALL, pixel_glyph=PIXEL_GLYPHS.get(s)))
        elif s <= 48:
            ico.append(render_icon(s, ring_frac=0.6, corner=0.22, style=SMALL))
        else:
            ico.append(render_icon(s, ring_frac=0.54, corner=app_corner))
    write_ico(ICO_PATH, ico)

    for p in sorted(WEB_ICONS.iterdir()):
        print(p.relative_to(ROOT))
    print(ICO_PATH.relative_to(ROOT))
    print(IOS_ICON.relative_to(ROOT))


if __name__ == "__main__":
    main()
