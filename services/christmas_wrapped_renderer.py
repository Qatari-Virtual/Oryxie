"""Pure-Python universal PDF & PNG renderer for Christmas Operations 2026 Wrapped.

Uses ONLY Pillow + fpdf2 (both already in requirements.txt).
Works on any Linux VPS, Windows PC, macOS, or Docker container with ZERO Chrome/Chromium/Playwright.
"""

from __future__ import annotations

import io
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fpdf import FPDF
from PIL import Image, ImageDraw, ImageFont

# A4 portrait at ~200 DPI (exact 210:297 ratio -> sharp on Discord, fast & compact on any VPS).
PAGE_W = 1654
PAGE_H = 2339

# Palette: Qatari Virtual Burgundy, Champagne Gold & Warm Ivory
BG_IVORY = (250, 246, 240)
BURGUNDY_DARK = (45, 6, 25)
BURGUNDY = (92, 6, 50)
CRIMSON = (138, 21, 56)
NIGHT = (18, 6, 13)
GOLD = (212, 175, 55)
GOLD_BRIGHT = (253, 230, 138)
GOLD_DARK = (154, 107, 6)
WHITE = (255, 255, 255)
TEXT_DARK = (31, 24, 28)
TEXT_MUTED = (118, 95, 108)
BORDER_SOFT = (232, 221, 227)
ROW_ALT = (251, 248, 244)
GREEN_TEXT = (22, 101, 52)
GREEN_BG = (220, 252, 231)
GREEN_SOFT_BG = (240, 253, 244)
GREEN_BORDER = (30, 126, 52)
AMBER_BG = (255, 251, 235)
AMBER_BORDER = (233, 196, 106)
AMBER_TEXT = (133, 77, 14)
BLUE_BG = (227, 238, 253)
BLUE_TEXT = (26, 86, 176)
FIRST_BG = (254, 243, 199)
FIRST_TEXT = (146, 96, 10)
BIZ_BG = (252, 231, 243)
BIZ_TEXT = (138, 21, 56)
FERRY_BG = (236, 230, 234)
FERRY_TEXT = (110, 90, 101)
EMERALD = (30, 126, 52)

EMOJI_STRIP_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0000FE0F\U0000200D]+"
)

# Font candidate lookup across Linux VPS, Windows, and macOS.
_FONT_REGULAR_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\calibri.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
]
_FONT_BOLD_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\calibrib.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]

_FONT_CACHE: Dict[Tuple[int, bool], ImageFont.FreeTypeFont] = {}
_RESOLVED_REGULAR: Optional[str] = None
_RESOLVED_BOLD: Optional[str] = None


def _resolve_font_paths() -> Tuple[Optional[str], Optional[str]]:
    global _RESOLVED_REGULAR, _RESOLVED_BOLD
    if _RESOLVED_REGULAR is None:
        _RESOLVED_REGULAR = next((p for p in _FONT_REGULAR_CANDIDATES if os.path.isfile(p)), "")
    if _RESOLVED_BOLD is None:
        _RESOLVED_BOLD = next((p for p in _FONT_BOLD_CANDIDATES if os.path.isfile(p)), "")
    return (_RESOLVED_REGULAR or None), (_RESOLVED_BOLD or None)


def _font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    key = (int(size), bool(bold))
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    reg_path, bold_path = _resolve_font_paths()
    path = bold_path if bold else reg_path
    if not path:
        path = reg_path or bold_path
    try:
        loaded = ImageFont.truetype(path, size=int(size)) if path else ImageFont.load_default(size=int(size))
    except Exception:
        try:
            loaded = ImageFont.load_default(size=int(size))
        except Exception:
            loaded = ImageFont.load_default()
    _FONT_CACHE[key] = loaded
    return loaded


def _clean(text: Any) -> str:
    """Strip color emoji glyphs that standard TTF fonts render as missing boxes."""
    s = str(text if text is not None else "")
    s = EMOJI_STRIP_RE.sub("", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def _text_w(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> int:
    bbox = draw.textbbox((0, 0), text, font=font)
    return int(bbox[2] - bbox[0])


def _truncate(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_w: int) -> str:
    s = _clean(text)
    if _text_w(draw, s, font) <= max_w:
        return s
    while len(s) > 1 and _text_w(draw, s + "...", font) > max_w:
        s = s[:-1]
    return s.rstrip() + "..."


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_w: int) -> List[str]:
    words = _clean(text).split()
    lines: List[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip()
        if not cur or _text_w(draw, cand, font) <= max_w:
            cur = cand
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _draw_linear_gradient(
    size: Tuple[int, int],
    c1: Tuple[int, int, int, int],
    c2: Tuple[int, int, int, int],
    horizontal: bool = False,
) -> Image.Image:
    w, h = size
    base = Image.new("RGBA", (w, h))
    draw = ImageDraw.Draw(base)
    steps = w if horizontal else h
    denom = max(1, steps - 1)
    for i in range(steps):
        t = i / denom
        col = tuple(int(c1[k] + (c2[k] - c1[k]) * t) for k in range(4))
        if horizontal:
            draw.line([(i, 0), (i, h)], fill=col)
        else:
            draw.line([(0, i), (w, i)], fill=col)
    return base


def _cover_crop(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    src_w, src_h = img.size
    if src_w == 0 or src_h == 0:
        return Image.new("RGBA", (target_w, target_h), (*BURGUNDY, 255))
    scale = max(target_w / src_w, target_h / src_h)
    nw, nh = max(1, int(src_w * scale)), max(1, int(src_h * scale))
    resized = img.resize((nw, nh), Image.Resampling.LANCZOS)
    left = (nw - target_w) // 2
    top = (nh - target_h) // 2
    return resized.crop((left, top, left + target_w, top + target_h))


def _paste_banner(
    canvas: Image.Image,
    box: Tuple[int, int, int, int],
    banner_path: Optional[Path],
    overlay_top: Tuple[int, int, int, int],
    overlay_bot: Tuple[int, int, int, int],
    bg_opacity: float = 0.28,
) -> None:
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    panel = _draw_linear_gradient((w, h), (*BURGUNDY_DARK, 255), (*CRIMSON, 255), horizontal=True)
    if banner_path and banner_path.is_file():
        try:
            raw = Image.open(banner_path).convert("RGBA")
            cropped = _cover_crop(raw, w, h)
            alpha = cropped.split()[3].point(lambda a: int(a * bg_opacity))
            cropped.putalpha(alpha)
            panel = Image.alpha_composite(panel, cropped)
        except Exception:
            pass
    overlay = _draw_linear_gradient((w, h), overlay_top, overlay_bot, horizontal=False)
    panel = Image.alpha_composite(panel, overlay)
    canvas.paste(panel, (x0, y0))


def _paste_gold_bar(canvas: Image.Image, y: int, h: int = 10) -> None:
    grad = _draw_linear_gradient((PAGE_W, h), (*CRIMSON, 255), (*GOLD_BRIGHT, 255), horizontal=True)
    # Mirror right half for symmetric sheen
    left_half = grad.crop((0, 0, PAGE_W // 2, h))
    right_half = left_half.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    bar = Image.new("RGBA", (PAGE_W, h))
    bar.paste(left_half, (0, 0))
    bar.paste(right_half, (PAGE_W - right_half.width, 0))
    canvas.paste(bar, (0, y))


def _draw_shadow_rounded(
    canvas: Image.Image,
    box: Tuple[int, int, int, int],
    radius: int,
    fill: Tuple[int, int, int],
    outline: Optional[Tuple[int, int, int]] = None,
    width: int = 2,
    shadow_alpha: int = 18,
) -> None:
    x0, y0, x1, y1 = box
    sh = Image.new("RGBA", (PAGE_W, PAGE_H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    sd.rounded_rectangle([x0, y0 + 5, x1, y1 + 8], radius=radius, fill=(92, 6, 50, shadow_alpha))
    canvas.alpha_composite(sh)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=(*fill, 255), outline=(*outline, 255) if outline else None, width=width)


def _draw_dashed_rounded_rect(
    draw: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    radius: int,
    color: Tuple[int, int, int],
    width: int = 3,
    dash: int = 14,
    gap: int = 9,
) -> None:
    x0, y0, x1, y1 = box
    # Top & bottom edges
    x = x0 + radius
    while x < x1 - radius:
        x_end = min(x + dash, x1 - radius)
        draw.line([(x, y0), (x_end, y0)], fill=color, width=width)
        draw.line([(x, y1), (x_end, y1)], fill=color, width=width)
        x += dash + gap
    # Left & right edges
    y = y0 + radius
    while y < y1 - radius:
        y_end = min(y + dash, y1 - radius)
        draw.line([(x0, y), (x0, y_end)], fill=color, width=width)
        draw.line([(x1, y), (x1, y_end)], fill=color, width=width)
        y += dash + gap
    # Corners
    d = radius * 2
    draw.arc([x0, y0, x0 + d, y0 + d], 180, 270, fill=color, width=width)
    draw.arc([x1 - d, y0, x1, y0 + d], 270, 360, fill=color, width=width)
    draw.arc([x0, y1 - d, x0 + d, y1], 90, 180, fill=color, width=width)
    draw.arc([x1 - d, y1 - d, x1, y1], 0, 90, fill=color, width=width)


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    label: str,
    bg: Tuple[int, int, int],
    fg: Tuple[int, int, int],
    font_obj: ImageFont.ImageFont,
    pad_x: int = 12,
    pad_y: int = 5,
    outline: Optional[Tuple[int, int, int]] = None,
) -> int:
    tw = _text_w(draw, label, font_obj)
    bbox = draw.textbbox((0, 0), "Ag", font=font_obj)
    th = bbox[3] - bbox[1]
    w = tw + pad_x * 2
    h = th + pad_y * 2
    draw.rounded_rectangle([x, y, x + w, y + h], radius=h // 2, fill=bg, outline=outline, width=2 if outline else 0)
    draw.text((x + pad_x, y + pad_y - bbox[1]), label, font=font_obj, fill=fg)
    return w


def _paste_circular_avatar(
    canvas: Image.Image,
    cx: int,
    cy: int,
    diameter: int,
    avatar_bytes: Optional[bytes],
    name: str,
    ring_width: int = 7,
) -> None:
    # Supersample 2x for velvety smooth circle edges.
    s = 2
    sd = diameter * s
    rw = ring_width * s
    layer = Image.new("RGBA", (sd, sd), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    # Gold gradient ring
    ring_grad = _draw_linear_gradient((sd, sd), (*GOLD_BRIGHT, 255), (*GOLD, 255), horizontal=False)
    mask_outer = Image.new("L", (sd, sd), 0)
    ImageDraw.Draw(mask_outer).ellipse([0, 0, sd - 1, sd - 1], fill=255)
    layer.paste(ring_grad, (0, 0), mask_outer)

    inner_d = sd - rw * 2
    inner_img: Optional[Image.Image] = None
    if avatar_bytes:
        try:
            raw = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA")
            inner_img = _cover_crop(raw, inner_d, inner_d)
        except Exception:
            inner_img = None

    if inner_img is None:
        inner_img = Image.new("RGBA", (inner_d, inner_d), (*BURGUNDY, 255))
        initials = "".join(part[0].upper() for part in _clean(name).split()[:2]) or "QR"
        ifont = _font(int(inner_d * 0.36), bold=True)
        idraw = ImageDraw.Draw(inner_img)
        bb = idraw.textbbox((0, 0), initials, font=ifont)
        idraw.text(
            ((inner_d - (bb[2] - bb[0])) // 2 - bb[0], (inner_d - (bb[3] - bb[1])) // 2 - bb[1]),
            initials,
            font=ifont,
            fill=GOLD_BRIGHT,
        )

    mask_inner = Image.new("L", (inner_d, inner_d), 0)
    ImageDraw.Draw(mask_inner).ellipse([0, 0, inner_d - 1, inner_d - 1], fill=255)
    layer.paste(inner_img, (rw, rw), mask_inner)

    final = layer.resize((diameter, diameter), Image.Resampling.LANCZOS)
    canvas.alpha_composite(final, (cx - diameter // 2, cy - diameter // 2))


def _render_world_map_pil(
    routes: List[Tuple[str, str, int]],
    airport_coords: Dict[str, Tuple[float, float, str]],
    continents: List[List[Tuple[float, float]]],
    gc_fn: Any,
    hub_icao: str,
    hub_coords: Tuple[float, float],
    width: int,
    height: int,
) -> Image.Image:
    """Render an antialiased 2x-supersampled dark burgundy & gold great-circle map."""
    s = 2
    mw, mh = width * s, height * s
    lat_min, lat_max = -52.0, 76.0
    lon_min, lon_max = -132.0, 166.0

    def proj(lon: float, lat: float) -> Tuple[float, float]:
        return (
            (lon - lon_min) / (lon_max - lon_min) * mw,
            (lat_max - lat) / (lat_max - lat_min) * mh,
        )

    # Background night-burgundy gradient
    base = _draw_linear_gradient((mw, mh), (30, 11, 22, 255), (15, 5, 11, 255), horizontal=False)
    overlay = Image.new("RGBA", (mw, mh), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)

    # Subtle graticule
    for lat in range(-30, 75, 30):
        _, y = proj(0, lat)
        od.line([(0, y), (mw, y)], fill=(255, 255, 255, 16), width=1)
    for lon in range(-120, 180, 30):
        x, _ = proj(lon, 0)
        od.line([(x, 0), (x, mh)], fill=(255, 255, 255, 16), width=1)

    # Continent polygons
    for poly in continents:
        pts = [proj(lon, lat) for lon, lat in poly]
        od.polygon(pts, fill=(46, 20, 34, 255), outline=(212, 175, 55, 62))

    # Great-circle arcs (glow layer + bright gold core)
    max_cnt = max((cnt for _, _, cnt in routes), default=1)
    dest_set: Dict[str, int] = {}
    glow_layer = Image.new("RGBA", (mw, mh), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow_layer)
    arc_layer = Image.new("RGBA", (mw, mh), (0, 0, 0, 0))
    ad = ImageDraw.Draw(arc_layer)

    for dep, arr, cnt in routes:
        c1 = airport_coords.get(dep)
        c2 = airport_coords.get(arr)
        if not c1 or not c2 or dep == arr:
            continue
        dest = arr if dep == hub_icao else dep
        dest_set[dest] = dest_set.get(dest, 0) + cnt
        gc_pts = gc_fn(c1[0], c1[1], c2[0], c2[1], steps=32)

        segs: List[List[Tuple[float, float]]] = [[]]
        prev_lon = None
        for lon, lat in gc_pts:
            if prev_lon is not None and abs(lon - prev_lon) > 170:
                segs.append([])
            segs[-1].append(proj(lon, lat))
            prev_lon = lon

        sw = int((2.2 + (cnt / max_cnt) * 2.4) * s * 0.6)
        for seg in segs:
            if len(seg) >= 2:
                gd.line(seg, fill=(212, 175, 55, 58), width=sw + 7, joint="curve")
                ad.line(seg, fill=(246, 206, 86, 232), width=max(2, sw), joint="curve")

    base = Image.alpha_composite(base, overlay)
    base = Image.alpha_composite(base, glow_layer)
    base = Image.alpha_composite(base, arc_layer)

    # Airport dots & smart offset labels
    dd = ImageDraw.Draw(base)
    placed: List[Tuple[float, float]] = []
    lfont = _font(15 * s * 0.68, bold=True)
    hfont = _font(17 * s * 0.72, bold=True)

    def can_place(lx: float, ly: float) -> bool:
        if lx < 36 * s or lx > mw - 42 * s or ly < 18 * s or ly > mh - 18 * s:
            return False
        return all(abs(lx - ox) > 48 * s or abs(ly - oy) > 19 * s for ox, oy in placed)

    for icao, cnt in sorted(dest_set.items(), key=lambda kv: -kv[1]):
        c = airport_coords.get(icao)
        if not c:
            continue
        x, y = proj(c[1], c[0])
        r = (5.0 + min(4.0, cnt * 0.7)) * s * 0.75
        dd.ellipse([x - r - 4, y - r - 4, x + r + 4, y + r + 4], fill=(200, 30, 75, 85))
        dd.ellipse([x - r, y - r, x + r, y + r], fill=GOLD_BRIGHT, outline=(122, 16, 38), width=2)

        if len(placed) < 16:
            for dx, dy in ((0, -18), (0, 20), (34, 0), (-34, 0), (30, -16), (-30, -16)):
                lx, ly = x + dx * s * 0.75, y + dy * s * 0.75
                if can_place(lx, ly):
                    placed.append((lx, ly))
                    tw = _text_w(dd, icao, lfont)
                    dd.text(
                        (lx - tw // 2, ly - 10),
                        icao,
                        font=lfont,
                        fill=(255, 245, 220),
                        stroke_width=3,
                        stroke_fill=NIGHT,
                    )
                    break

    # Hub beacon (OTHH)
    hx, hy = proj(hub_coords[1], hub_coords[0])
    dd.ellipse([hx - 18, hy - 18, hx + 18, hy + 18], fill=(212, 175, 55, 55))
    dd.ellipse([hx - 11, hy - 11, hx + 11, hy + 11], fill=(212, 175, 55, 115))
    dd.ellipse([hx - 7, hy - 7, hx + 7, hy + 7], fill=WHITE, outline=CRIMSON, width=3)
    hw = _text_w(dd, hub_icao, hfont)
    dd.text((hx - hw // 2, hy + 16), hub_icao, font=hfont, fill=GOLD_BRIGHT, stroke_width=4, stroke_fill=NIGHT)

    return base.resize((width, height), Image.Resampling.LANCZOS)


# ----------------------------------------------------------------------
# Page Composers
# ----------------------------------------------------------------------


def render_pilot_hero_page(
    pilot: Dict[str, Any],
    va_summary: Dict[str, Any],
    airport_coords: Dict[str, Tuple[float, float, str]],
    continents: List[List[Tuple[float, float]]],
    gc_fn: Any,
    hub_icao: str,
    hub_coords: Tuple[float, float],
    banner_path: Optional[Path],
    logo_path: Optional[Path],
    avatar_bytes: Optional[bytes] = None,
) -> Image.Image:
    """Render Page 1 (also exported as the crisp Discord Wrapped PNG card)."""
    canvas = Image.new("RGBA", (PAGE_W, PAGE_H), (*BG_IVORY, 255))
    draw = ImageDraw.Draw(canvas)

    hero_h = 595
    _paste_banner(
        canvas,
        (0, 0, PAGE_W, hero_h),
        banner_path,
        overlay_top=(18, 6, 13, 155),
        overlay_bot=(18, 6, 13, 232),
        bg_opacity=0.30,
    )
    _paste_gold_bar(canvas, hero_h, h=11)

    # Top bar: logo + date pill
    if logo_path and logo_path.is_file():
        try:
            logo = Image.open(logo_path).convert("RGBA")
            lh = 84
            lw = max(1, int(logo.width * (lh / max(1, logo.height))))
            logo = logo.resize((lw, lh), Image.Resampling.LANCZOS)
            canvas.alpha_composite(logo, (88, 68))
        except Exception:
            draw.text((88, 86), "QATARI VIRTUAL", font=_font(36, True), fill=WHITE)
    else:
        draw.text((88, 86), "QATARI VIRTUAL", font=_font(36, True), fill=WHITE)

    badge_txt = _clean(va_summary.get("event_window", "15 Dec - 29 Dec 2026")).upper()
    bf = _font(22, True)
    btw = _text_w(draw, badge_txt, bf)
    bx1 = PAGE_W - 88
    bx0 = bx1 - btw - 58
    draw.rounded_rectangle([bx0, 74, bx1, 128], radius=27, fill=(18, 6, 13, 150), outline=GOLD, width=2)
    draw.text((bx0 + 29, 86), badge_txt, font=bf, fill=GOLD_BRIGHT)

    # Eyebrow + Circular Avatar + Name + Callsign
    draw.text((88, 250), "CHRISTMAS OPERATIONS 2026  •  OFFICIAL EVENT RECAP", font=_font(23, True), fill=GOLD_BRIGHT)
    _paste_circular_avatar(canvas, 184, 412, 186, avatar_bytes, pilot.get("name", "Pilot"), ring_width=8)

    name_x = 312
    name_str = _truncate(draw, pilot.get("name", "Pilot"), _font(72, True), PAGE_W - name_x - 88)
    draw.text((name_x, 344), name_str, font=_font(72, True), fill=WHITE)
    sub_str = f"{_clean(pilot['callsign'])}   •   {pilot['dest_count']} Destinations   •   {pilot['total_nm']:,} NM Flown"
    draw.text((name_x, 444), sub_str, font=_font(30, True), fill=(243, 232, 238))

    # Content area
    pad_x = 84
    content_w = PAGE_W - pad_x * 2
    y = hero_h + 52

    # 1. Global Event Facts Strip (5 columns)
    gs_h = 128
    _draw_shadow_rounded(canvas, (pad_x, y, pad_x + content_w, y + gs_h), radius=20, fill=BURGUNDY_DARK, outline=GOLD, width=2)
    gs_items = [
        ("EVENT RUN", "15 Days", "15-29 Dec 2026"),
        ("COMMUNITY FLIGHTS", f"{va_summary['total_arrived_legs']:,} Legs", f"{va_summary['total_pilots']} Pilots • {va_summary['total_dispatches']} Dispatches"),
        ("DESTINATIONS", f"{va_summary['total_destinations']} Airports", "Hub: Doha (OTHH)"),
        ("PAX MILESTONE", "28,000+ PAX", "5K -> 7K -> 20K -> 28K!"),
        ("AIRLINE DISTANCE", f"{va_summary['total_nm'] / 1000:,.0f}k NM", f"~{va_summary['earth_laps']}x Around Earth"),
    ]
    col_w = content_w // 5
    for i, (k, v, s) in enumerate(gs_items):
        cx = pad_x + i * col_w + col_w // 2
        if i > 0:
            dx = pad_x + i * col_w
            draw.line([(dx, y + 24), (dx, y + gs_h - 24)], fill=(212, 175, 55, 72), width=2)
        kf, vf, sf = _font(15, True), _font(27, True), _font(16, False)
        draw.text((cx - _text_w(draw, k, kf) // 2, y + 20), k, font=kf, fill=GOLD_BRIGHT)
        draw.text((cx - _text_w(draw, v, vf) // 2, y + 48), v, font=vf, fill=WHITE)
        draw.text((cx - _text_w(draw, s, sf) // 2, y + 89), s, font=sf, fill=(227, 207, 217))

    y += gs_h + 36

    # 2. 4 KPI Cards
    gap = 26
    card_w = (content_w - gap * 3) // 4
    card_h = 186
    te = pilot["tickets_earned"]
    if pilot["bonus_hours"] > 0 and pilot["filed_pirep_ids"]:
        hrs_sub = "PIREP #" + ", #".join(str(x) for x in pilot["filed_pirep_ids"])
    elif pilot["bonus_hours"] > 0:
        hrs_sub = "Pending filing"
    elif pilot.get("has_excluded_hour_test"):
        hrs_sub = "Test hrs excluded"
    else:
        hrs_sub = f"{pilot['cookies_balance']:,} Cookies left"

    kpis = [
        ("FLIGHTS ARRIVED", f"{pilot['total_legs']}", f"{pilot['pic_legs']} PIC • {pilot['cp_legs']} Co-pilot", False),
        ("TICKETS EARNED", f"{pilot['tickets_total']:,}", f"F:{te['FIRST']:,} • B:{te['BUSINESS']:,} • E:{te['ECONOMY']:,}", False),
        ("COOKIES EARNED", f"{pilot['cookies_total_earned']:,}", f"{pilot['cookies_from_exchanges']:,} exch • {pilot['cookies_from_drops']:,} drops", False),
        ("BONUS HOURS", f"+{pilot['bonus_hours']}h" if pilot["bonus_hours"] > 0 else "0h", hrs_sub, True),
    ]
    for i, (kl, kv, ks, is_gold) in enumerate(kpis):
        cx0 = pad_x + i * (card_w + gap)
        cx1 = cx0 + card_w
        if is_gold:
            _draw_shadow_rounded(canvas, (cx0, y, cx1, y + card_h), radius=18, fill=BURGUNDY_DARK, outline=GOLD, width=3)
            draw.rounded_rectangle([cx0 + 2, y + 2, cx1 - 2, y + 10], radius=4, fill=GOLD_BRIGHT)
            draw.text((cx0 + 28, y + 28), kl, font=_font(18, True), fill=GOLD_BRIGHT)
            draw.text((cx0 + 28, y + 66), kv, font=_font(54, True), fill=GOLD_BRIGHT)
            draw.text((cx0 + 28, y + 136), _truncate(draw, ks, _font(19, False), card_w - 50), font=_font(19, False), fill=(243, 232, 238))
        else:
            _draw_shadow_rounded(canvas, (cx0, y, cx1, y + card_h), radius=18, fill=WHITE, outline=BORDER_SOFT, width=2)
            draw.rounded_rectangle([cx0 + 2, y + 2, cx1 - 2, y + 10], radius=4, fill=CRIMSON)
            draw.text((cx0 + 28, y + 28), kl, font=_font(18, True), fill=TEXT_MUTED)
            draw.text((cx0 + 28, y + 66), kv, font=_font(54, True), fill=BURGUNDY)
            draw.text((cx0 + 28, y + 136), _truncate(draw, ks, _font(19, False), card_w - 50), font=_font(19, False), fill=TEXT_MUTED)

    y += card_h + 38

    # 3. Dark Great-Circle World Route Map Card
    map_card_h = 620
    _draw_shadow_rounded(canvas, (pad_x, y, pad_x + content_w, y + map_card_h), radius=22, fill=NIGHT, outline=GOLD, width=3, shadow_alpha=36)
    draw.text((pad_x + 32, y + 24), "YOUR CHRISTMAS ROUTE NETWORK", font=_font(22, True), fill=GOLD_BRIGHT)
    meta_txt = f"{len(pilot['routes'])} Unique Sectors  •  Hub: Doha (OTHH)"
    draw.text((pad_x + content_w - 32 - _text_w(draw, meta_txt, _font(20, True)), y + 26), meta_txt, font=_font(20, True), fill=(216, 200, 209))

    map_img = _render_world_map_pil(
        pilot["routes"], airport_coords, continents, gc_fn, hub_icao, hub_coords, content_w - 48, map_card_h - 86
    )
    mask_map = Image.new("L", map_img.size, 0)
    ImageDraw.Draw(mask_map).rounded_rectangle([0, 0, map_img.width - 1, map_img.height - 1], radius=16, fill=255)
    canvas.paste(map_img, (pad_x + 24, y + 66), mask_map)

    y += map_card_h + 36

    # 4. Highlights Strip
    hl_h = 148
    _draw_shadow_rounded(canvas, (pad_x, y, pad_x + content_w, y + hl_h), radius=18, fill=WHITE, outline=BORDER_SOFT, width=2)
    longest = pilot.get("longest_leg")
    l_val = f"{longest['dep']} -> {longest['arr']}" if longest else "-"
    l_sub = f"{longest['distance_nm']:,} NM • {longest['arr_city']}" if longest else "-"
    hls = [
        ("PASSENGERS CARRIED", f"{pilot['total_pax']:,} PAX", "Festive Return Legs"),
        ("LONGEST SECTOR", l_val, l_sub),
        ("FAVORITE CLASS", pilot["fav_class"], "By Tickets Earned"),
        ("SIGNATURE JET", pilot["most_flown_reg"], f"{pilot['most_flown_reg_count']} sector(s)"),
    ]
    hcw = content_w // 4
    for i, (hk, hv, hs) in enumerate(hls):
        hx = pad_x + i * hcw + 32
        draw.text((hx, y + 26), hk, font=_font(17, True), fill=(138, 113, 126))
        draw.text((hx, y + 58), _truncate(draw, hv, _font(30, True), hcw - 44), font=_font(30, True), fill=BURGUNDY_DARK)
        draw.text((hx, y + 102), _truncate(draw, hs, _font(19, False), hcw - 44), font=_font(19, False), fill=TEXT_MUTED)

    y += hl_h + 36

    # 5. Ticket Class Breakdown Stacked Bar Card
    ec_h = 196
    _draw_shadow_rounded(canvas, (pad_x, y, pad_x + content_w, y + ec_h), radius=18, fill=WHITE, outline=BORDER_SOFT, width=2)
    draw.text((pad_x + 34, y + 28), "TICKET CLASS BREAKDOWN", font=_font(22, True), fill=BURGUNDY)
    right_ec = f"{pilot['shop_items_count']} shop item(s) • {pilot['cookies_spent']:,} Cookies spent • {pilot['cookies_balance']:,} left"
    draw.text((pad_x + content_w - 34 - _text_w(draw, right_ec, _font(20, True)), y + 30), right_ec, font=_font(20, True), fill=TEXT_MUTED)

    bar_x0, bar_y0, bar_x1, bar_y1 = pad_x + 34, y + 74, pad_x + content_w - 34, y + 124
    bar_w = bar_x1 - bar_x0
    bar_h = bar_y1 - bar_y0
    bar_img = Image.new("RGBA", (bar_w, bar_h), (239, 231, 235, 255))
    bd = ImageDraw.Draw(bar_img)
    total_t = max(1, pilot["tickets_total"])
    fw = int(bar_w * (te["FIRST"] / total_t))
    bw = int(bar_w * (te["BUSINESS"] / total_t))
    if fw > 0:
        bd.rectangle([0, 0, fw, bar_h], fill=(218, 179, 54, 255))
    if bw > 0:
        bd.rectangle([fw, 0, fw + bw, bar_h], fill=(154, 24, 62, 255))
    if te["ECONOMY"] > 0:
        bd.rectangle([fw + bw, 0, bar_w, bar_h], fill=(34, 139, 58, 255))
    bmask = Image.new("L", (bar_w, bar_h), 0)
    ImageDraw.Draw(bmask).rounded_rectangle([0, 0, bar_w - 1, bar_h - 1], radius=bar_h // 2, fill=255)
    canvas.paste(bar_img, (bar_x0, bar_y0), bmask)

    lx = pad_x + 34
    ly = y + 146
    for dot_col, label in (
        (GOLD, f"First Class (3x): {te['FIRST']:,}"),
        (CRIMSON, f"Business Class (2x): {te['BUSINESS']:,}"),
        (EMERALD, f"Economy Class (1x): {te['ECONOMY']:,}"),
    ):
        draw.ellipse([lx, ly + 4, lx + 20, ly + 24], fill=dot_col)
        draw.text((lx + 30, ly), label, font=_font(21, True), fill=TEXT_DARK)
        lx += _text_w(draw, label, _font(21, True)) + 78

    # Subtle decorative inner frame above footer
    draw.rounded_rectangle([38, 38, PAGE_W - 38, PAGE_H - 94], radius=24, outline=(212, 175, 55, 88), width=2)

    # Dark footer bar
    fy = PAGE_H - 86
    draw.rectangle([0, fy, PAGE_W, PAGE_H], fill=(27, 9, 19))
    draw.line([(0, fy), (PAGE_W, fy)], fill=GOLD, width=2)
    draw.text((88, fy + 28), "QATARI VIRTUAL  •  Christmas Operations 2026", font=_font(21, True), fill=GOLD_BRIGHT)
    fr = f"Generated {va_summary['generated_at']}  •  Thank you for flying festive!"
    draw.text((PAGE_W - 88 - _text_w(draw, fr, _font(20, False)), fy + 28), fr, font=_font(20, False), fill=(217, 201, 210))

    return canvas


def _draw_inner_header(
    canvas: Image.Image,
    kicker: str,
    title: str,
    pilot: Dict[str, Any],
    avatar_bytes: Optional[bytes],
) -> int:
    draw = ImageDraw.Draw(canvas)
    pad_x = 92
    draw.text((pad_x, 82), kicker.upper(), font=_font(18, True), fill=(176, 141, 59))
    draw.text((pad_x, 110), title, font=_font(44, True), fill=BURGUNDY)

    # Right mini avatar + callsign + name
    _paste_circular_avatar(canvas, PAGE_W - pad_x - 36, 126, 72, avatar_bytes, pilot.get("name", "Pilot"), ring_width=4)
    cs_w = _text_w(draw, pilot["callsign"], _font(25, True))
    nm = _truncate(draw, pilot["name"], _font(21, False), 340)
    nm_w = _text_w(draw, nm, _font(21, False))
    draw.text((PAGE_W - pad_x - 90 - cs_w, 96), pilot["callsign"], font=_font(25, True), fill=BURGUNDY_DARK)
    draw.text((PAGE_W - pad_x - 90 - nm_w, 128), nm, font=_font(21, False), fill=TEXT_MUTED)

    draw.line([(pad_x, 184), (PAGE_W - pad_x, 184)], fill=CRIMSON, width=4)
    return 214


def _draw_page_footer(canvas: Image.Image, left: str, right: str) -> None:
    draw = ImageDraw.Draw(canvas)
    pad_x = 92
    fy = PAGE_H - 96
    draw.line([(pad_x, fy), (PAGE_W - pad_x, fy)], fill=BORDER_SOFT, width=2)
    draw.text((pad_x, fy + 22), left, font=_font(18, False), fill=TEXT_MUTED)
    draw.text((PAGE_W - pad_x - _text_w(draw, right, _font(18, False)), fy + 22), right, font=_font(18, False), fill=TEXT_MUTED)


def _draw_receipt_and_signoff(
    canvas: Image.Image,
    start_y: int,
    pilot: Dict[str, Any],
    event_window: str,
    shop_banner_path: Optional[Path],
    emblem_path: Optional[Path],
) -> None:
    draw = ImageDraw.Draw(canvas)
    pad_x = 92
    content_w = PAGE_W - pad_x * 2
    y = start_y

    # Measure receipt body height dynamically
    item_rows = pilot["shop_items"]
    row_h = 56
    rows_h = max(1, len(item_rows)) * row_h + (36 if not item_rows else 0)
    extra_banners_h = 0
    if pilot["bonus_hours"] > 0:
        extra_banners_h += 76
    if pilot.get("has_excluded_hour_test") or pilot.get("test_rows_excluded", 0) > 0:
        extra_banners_h += 72

    head_h = 132
    receipt_h = head_h + 40 + 130 + 34 + 48 + rows_h + 28 + 126 + extra_banners_h + 38
    _draw_shadow_rounded(canvas, (pad_x, y, pad_x + content_w, y + receipt_h), radius=24, fill=WHITE, outline=None, width=0)

    # Receipt header with blended shop banner
    head_box = (pad_x, y, pad_x + content_w, y + head_h)
    head_panel = Image.new("RGBA", (content_w, head_h), (0, 0, 0, 0))
    _paste_banner(
        head_panel,
        (0, 0, content_w, head_h),
        shop_banner_path,
        overlay_top=(45, 6, 25, 224),
        overlay_bot=(92, 6, 50, 212),
        bg_opacity=0.34,
    )
    hmask = Image.new("L", (content_w, head_h), 0)
    ImageDraw.Draw(hmask).rounded_rectangle([0, 0, content_w - 1, head_h + 24], radius=24, fill=255)
    canvas.paste(head_panel, (pad_x, y), hmask)
    draw = ImageDraw.Draw(canvas)
    draw.text((pad_x + 42, y + 32), "Official Holiday Economy & Shop Receipt", font=_font(31, True), fill=WHITE)
    draw.text((pad_x + 42, y + 76), f"CHRISTMAS OPERATIONS 2026  •  {_clean(event_window).upper()}  •  {pilot['callsign']}", font=_font(18, True), fill=GOLD_BRIGHT)

    # Dashed gold outer border around receipt
    _draw_dashed_rounded_rect(draw, (pad_x, y, pad_x + content_w, y + receipt_h), radius=24, color=GOLD, width=4, dash=18, gap=10)

    ry = y + head_h + 34
    rx0 = pad_x + 42
    rw = content_w - 84

    # 3 Economy Summary Cards
    egap = 22
    ecw = (rw - egap * 2) // 3
    tc = pilot["tickets_converted"]
    ecards = [
        ("TICKETS CONVERTED", f"{pilot['tickets_converted_total']:,}", f"F:{tc['FIRST']:,} • B:{tc['BUSINESS']:,} • E:{tc['ECONOMY']:,}"),
        ("COOKIES FROM EXCHANGES", f"{pilot['cookies_from_exchanges']:,}", "First 3x • Biz 2x • Econ 1x"),
        ("COOKIE DROPS CLAIMED", f"{pilot['cookies_from_drops']:,}", f"{pilot['drop_count']} festive drop(s)"),
    ]
    for i, (ek, ev, es) in enumerate(ecards):
        ex0 = rx0 + i * (ecw + egap)
        draw.rounded_rectangle([ex0, ry, ex0 + ecw, ry + 124], radius=16, fill=BG_IVORY, outline=BORDER_SOFT, width=2)
        draw.text((ex0 + 24, ry + 20), ek, font=_font(15, True), fill=TEXT_MUTED)
        draw.text((ex0 + 24, ry + 48), ev, font=_font(36, True), fill=BURGUNDY_DARK)
        draw.text((ex0 + 24, ry + 92), es, font=_font(17, False), fill=TEXT_MUTED)

    ry += 156

    # Receipt Table Header
    col_x = [rx0 + 8, rx0 + int(rw * 0.54), rx0 + int(rw * 0.66), rx0 + int(rw * 0.80), rx0 + rw - 8]
    draw.text((col_x[0], ry), "SHOP ITEM", font=_font(16, True), fill=TEXT_MUTED)
    draw.text((col_x[1] - _text_w(draw, "QTY", _font(16, True)), ry), "QTY", font=_font(16, True), fill=TEXT_MUTED)
    draw.text((col_x[2] - _text_w(draw, "UNIT", _font(16, True)), ry), "UNIT", font=_font(16, True), fill=TEXT_MUTED)
    draw.text((col_x[3] - _text_w(draw, "TOTAL COOKIES", _font(16, True)), ry), "TOTAL COOKIES", font=_font(16, True), fill=TEXT_MUTED)
    draw.text((col_x[4] - _text_w(draw, "BONUS HRS", _font(16, True)), ry), "BONUS HRS", font=_font(16, True), fill=TEXT_MUTED)
    ry += 32
    draw.line([(rx0, ry), (rx0 + rw, ry)], fill=BORDER_SOFT, width=3)
    ry += 14

    if item_rows:
        for it in item_rows:
            iname = _truncate(draw, it["name"], _font(22, True), int(rw * 0.48))
            draw.text((col_x[0], ry + 10), iname, font=_font(22, True), fill=TEXT_DARK)
            qty_s = str(it["qty"])
            unit_s = f"{it['unit_cost']:,}"
            tot_s = f"{it['total_cost']:,}"
            if pilot.get("is_excluded_test_pilot") and it["unit_hours"] > 0:
                hrs_s, hcol = "Excluded (test)", GOLD_DARK
            elif it["total_hours"] > 0:
                hrs_s, hcol = f"+{it['total_hours']} hrs", GREEN_TEXT
            else:
                hrs_s, hcol = "-", TEXT_MUTED
            draw.text((col_x[1] - _text_w(draw, qty_s, _font(21, False)), ry + 10), qty_s, font=_font(21, False), fill=TEXT_DARK)
            draw.text((col_x[2] - _text_w(draw, unit_s, _font(21, False)), ry + 10), unit_s, font=_font(21, False), fill=TEXT_DARK)
            draw.text((col_x[3] - _text_w(draw, tot_s, _font(22, True)), ry + 10), tot_s, font=_font(22, True), fill=BURGUNDY_DARK)
            draw.text((col_x[4] - _text_w(draw, hrs_s, _font(20, True)), ry + 11), hrs_s, font=_font(20, True), fill=hcol)
            ry += row_h
            draw.line([(rx0, ry - 4), (rx0 + rw, ry - 4)], fill=(238, 229, 234), width=2)
    else:
        msg = "No shop purchases recorded yet — your Cookies remain safely in your balance!"
        mw = _text_w(draw, msg, _font(21, False))
        draw.text((rx0 + (rw - mw) // 2, ry + 24), msg, font=_font(21, False), fill=TEXT_MUTED)
        ry += 92

    ry += 22

    # Totals bar
    draw.rounded_rectangle([rx0, ry, rx0 + rw, ry + 122], radius=16, fill=BG_IVORY, outline=BORDER_SOFT, width=2)
    titems = [
        ("TOTAL SPENT", f"{pilot['cookies_spent']:,} Cookies", BURGUNDY),
        ("COOKIES LEFT", f"{pilot['cookies_balance']:,} Cookies", GOLD_DARK),
        ("HOURS AWARDED", f"+{pilot['bonus_hours']} hrs", GREEN_TEXT),
    ]
    tw3 = rw // 3
    for i, (tk, tv, tc_col) in enumerate(titems):
        tx = rx0 + i * tw3 + 32
        draw.text((tx, ry + 22), tk, font=_font(16, True), fill=TEXT_MUTED)
        draw.text((tx, ry + 54), tv, font=_font(36, True), fill=tc_col)

    ry += 144

    # PIREP Stamp
    if pilot["bonus_hours"] > 0 and pilot["filed_pirep_ids"]:
        ids = ", ".join(f"#{pid}" for pid in pilot["filed_pirep_ids"])
        draw.rounded_rectangle([rx0, ry, rx0 + rw, ry + 60], radius=12, fill=GREEN_SOFT_BG, outline=GREEN_BORDER, width=2)
        draw.text((rx0 + 24, ry + 18), "BONUS HOURS PIREP FILED  •  OTHH -> OTHH  (ROTW • ID 11 • No Multiplier)", font=_font(18, True), fill=GREEN_TEXT)
        rs = f"+{pilot['bonus_hours']} hrs  |  PIREP {ids}"
        draw.text((rx0 + rw - 24 - _text_w(draw, rs, _font(19, True)), ry + 17), rs, font=_font(19, True), fill=GREEN_TEXT)
        ry += 76
    elif pilot["bonus_hours"] > 0:
        draw.rounded_rectangle([rx0, ry, rx0 + rw, ry + 60], radius=12, fill=AMBER_BG, outline=AMBER_BORDER, width=2)
        draw.text((rx0 + 24, ry + 18), f"Bonus Hours Pending Filing: +{pilot['bonus_hours']} hrs (OTHH -> OTHH • ROTW • No Multiplier)", font=_font(18, True), fill=AMBER_TEXT)
        ry += 76

    if pilot.get("has_excluded_hour_test") or pilot.get("test_rows_excluded", 0) > 0:
        draw.rounded_rectangle([rx0, ry, rx0 + rw, ry + 58], radius=12, fill=AMBER_BG, outline=AMBER_BORDER, width=2)
        draw.text((rx0 + 24, ry + 17), "Staff testing transactions/hours on this account were excluded from the official payout.", font=_font(17, True), fill=AMBER_TEXT)

    # Closing Heartfelt Thank-You Card (with original 4th emblem pasted directly — NO circle!)
    sy = y + receipt_h + 44
    text_max_w = content_w - 335
    p1 = (
        "When we kicked off Christmas Operations on December 15, we honestly thought 5,000 passengers "
        "would be a great run. Instead, you kept showing up, pushing us to raise the goal three times, "
        "from 5K to 7K, past 20K, and all the way to 28,000. Every late-night departure, long-haul turn, "
        "and landing back in Doha turned a festive event into a season we’ll genuinely remember."
    )
    p2 = (
        "Truly, thank you. Giving us your time during the holidays means far more than any number on "
        "this card. Behind every milestone is a pilot who chose to be here, and we don’t take a single "
        "flight or a single minute of it for granted. From all of us at Qatari Virtual, thank you for "
        "turning this into a Christmas we’ll always be proud of."
    )
    pfont = _font(20, False)
    lines1 = _wrap_text(draw, p1, pfont, text_max_w)
    lines2 = _wrap_text(draw, p2, pfont, text_max_w)
    line_h = 30
    sign_h = max(310, 88 + (len(lines1) + len(lines2)) * line_h + 22 + 78 + 42)
    # Clamp bottom inside footer space
    sign_h = min(sign_h, PAGE_H - 126 - sy)

    s_panel = _draw_linear_gradient((content_w, sign_h), (*BURGUNDY_DARK, 255), (*BURGUNDY, 255), horizontal=True)
    smask = Image.new("L", (content_w, sign_h), 0)
    ImageDraw.Draw(smask).rounded_rectangle([0, 0, content_w - 1, sign_h - 1], radius=22, fill=255)
    canvas.paste(s_panel, (pad_x, sy), smask)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([pad_x, sy, pad_x + content_w, sy + sign_h], radius=22, outline=GOLD, width=3)

    tx = pad_x + 48
    ty = sy + 36
    draw.text((tx, ty), "Thank You for Christmas Operations 2026", font=_font(31, True), fill=GOLD_BRIGHT)
    ty += 52
    for ln in lines1:
        draw.text((tx, ty), ln, font=pfont, fill=(243, 232, 238))
        ty += line_h
    ty += 16
    for ln in lines2:
        draw.text((tx, ty), ln, font=pfont, fill=(243, 232, 238))
        ty += line_h

    # Milestone pills
    ty += 22
    px = tx
    pf = _font(17, True)
    for idx, (label, is_final) in enumerate([("5K Goal", False), ("7K Raised", False), ("20K Smashed", False), ("28,000!", True)]):
        if idx > 0:
            draw.text((px, ty + 4), "->", font=_font(18, True), fill=GOLD)
            px += 34
        pw = _draw_pill(
            draw,
            px,
            ty,
            label,
            bg=GOLD_BRIGHT if is_final else (72, 20, 44),
            fg=BURGUNDY_DARK if is_final else GOLD_BRIGHT,
            font_obj=pf,
            pad_x=18,
            pad_y=7,
            outline=GOLD if not is_final else GOLD_BRIGHT,
        )
        px += pw + 12

    # Paste original 4th emblem DIRECTLY (NO circle, NO tint, NO border, NO edits!)
    if emblem_path and emblem_path.is_file():
        try:
            emb = Image.open(emblem_path).convert("RGBA")
            max_side = 215
            emb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            ex = pad_x + content_w - 44 - emb.width
            ey = sy + (sign_h - emb.height) // 2
            canvas.alpha_composite(emb, (ex, ey))
        except Exception:
            pass


def render_pilot_pages(
    pilot: Dict[str, Any],
    va_summary: Dict[str, Any],
    airport_coords: Dict[str, Tuple[float, float, str]],
    continents: List[List[Tuple[float, float]]],
    gc_fn: Any,
    hub_icao: str,
    hub_coords: Tuple[float, float],
    banner_path: Optional[Path],
    logo_path: Optional[Path],
    shop_banner_path: Optional[Path],
    emblem_path: Optional[Path],
    avatar_bytes: Optional[bytes] = None,
) -> List[Image.Image]:
    """Render all pages for one pilot (2 pages if <=6 legs, else 3 clean pages)."""
    hero = render_pilot_hero_page(
        pilot, va_summary, airport_coords, continents, gc_fn, hub_icao, hub_coords, banner_path, logo_path, avatar_bytes
    )
    pages = [hero]

    legs = pilot["legs"]
    pad_x = 92
    content_w = PAGE_W - pad_x * 2
    event_window = va_summary.get("event_window", "15 Dec - 29 Dec 2026")
    combine = len(legs) <= 6

    p2 = Image.new("RGBA", (PAGE_W, PAGE_H), (*BG_IVORY, 255))
    title = "Completed Dispatches & Holiday Rewards" if combine else f"All Arrived Dispatch Sectors ({pilot['total_legs']})"
    kicker = "Christmas Operations 2026 • Flight Log & Receipt" if combine else "Christmas Operations 2026 • Complete Logbook"
    y = _draw_inner_header(p2, kicker, title, pilot, avatar_bytes)

    draw = ImageDraw.Draw(p2)
    # Column definitions inside content_w = 1470 px
    cols = [
        ("#", 0, "l"),
        ("DISPATCH", 54, "l"),
        ("SECTOR", 242, "l"),
        ("REG", 648, "l"),
        ("ROLE", 784, "l"),
        ("CLASS", 886, "l"),
        ("NM", 1094, "r"),
        ("PAX", 1200, "r"),
        ("TICKETS", 1326, "r"),
        ("PIREP", 1452, "r"),
    ]
    compact = len(legs) > 18
    row_h = 46 if len(legs) > 28 else (52 if compact else 60)
    hdr_h = 54
    table_h = hdr_h + len(legs) * row_h + 6

    _draw_shadow_rounded(p2, (pad_x, y, pad_x + content_w, y + table_h), radius=14, fill=WHITE, outline=BORDER_SOFT, width=2)
    draw.rounded_rectangle([pad_x, y, pad_x + content_w, y + hdr_h], radius=14, fill=BURGUNDY)
    draw.rectangle([pad_x, y + hdr_h - 14, pad_x + content_w, y + hdr_h], fill=BURGUNDY)
    draw.line([(pad_x, y + hdr_h), (pad_x + content_w, y + hdr_h)], fill=GOLD, width=3)

    hf = _font(16, True)
    for label, dx, align in cols:
        lx = pad_x + dx + (14 if align == "l" else 0)
        if align == "r":
            lx -= _text_w(draw, label, hf)
        draw.text((lx, y + 18), label, font=hf, fill=GOLD_BRIGHT)

    ry = y + hdr_h + 2
    rf = _font(17 if compact else 19, False)
    rbf = _font(17 if compact else 19, True)
    pf = _font(13 if compact else 14, True)

    for idx, l in enumerate(legs, start=1):
        if idx % 2 == 0:
            draw.rectangle([pad_x + 2, ry, pad_x + content_w - 2, ry + row_h], fill=ROW_ALT)
        cy = ry + (row_h - 20) // 2
        draw.text((pad_x + 14, cy), str(idx), font=rf, fill=TEXT_MUTED)
        draw.text((pad_x + 68, cy), f"{l['dispatch_code']} L{l['leg_number']}", font=rbf, fill=TEXT_DARK)

        city = _clean(l["arr_city"] if l["dep"] == hub_icao else l["dep_city"])
        sec = _truncate(draw, f"{l['dep']} -> {l['arr']}  •  {city}", rf, 386)
        draw.text((pad_x + 256, cy), sec, font=rbf, fill=TEXT_DARK)
        draw.text((pad_x + 662, cy), _clean(l["registration"]), font=rf, fill=TEXT_DARK)

        role_bg, role_fg = ((243, 228, 236), BURGUNDY) if l["role"] == "PIC" else (BLUE_BG, BLUE_TEXT)
        _draw_pill(draw, pad_x + 798, ry + (row_h - 26) // 2, l["role"], role_bg, role_fg, pf, pad_x=11, pad_y=4)

        clow = l["class_label"].lower()
        if "first" in clow:
            c_lbl, c_bg, c_fg = "FIRST", FIRST_BG, FIRST_TEXT
        elif "business" in clow:
            c_lbl, c_bg, c_fg = "BUSINESS", BIZ_BG, BIZ_TEXT
        elif "economy" in clow:
            c_lbl, c_bg, c_fg = "ECONOMY", GREEN_BG, GREEN_TEXT
        else:
            c_lbl, c_bg, c_fg = "FERRY", FERRY_BG, FERRY_TEXT
        _draw_pill(draw, pad_x + 900, ry + (row_h - 26) // 2, c_lbl, c_bg, c_fg, pf, pad_x=11, pad_y=4)

        nm_s = f"{l['distance_nm']:,}"
        pax_s = f"{l['pax']:,}"
        tkt_s = f"{l['tickets']:,}"
        prp_s = f"#{l['pirep_id']}" if l["pirep_id"] else "-"
        draw.text((pad_x + 1094 - _text_w(draw, nm_s, rf), cy), nm_s, font=rf, fill=TEXT_DARK)
        draw.text((pad_x + 1200 - _text_w(draw, pax_s, rf), cy), pax_s, font=rf, fill=TEXT_DARK)
        draw.text((pad_x + 1326 - _text_w(draw, tkt_s, rbf), cy), tkt_s, font=rbf, fill=BURGUNDY_DARK)
        draw.text((pad_x + 1452 - _text_w(draw, prp_s, rf), cy), prp_s, font=rf, fill=TEXT_MUTED)

        ry += row_h
        if idx < len(legs):
            draw.line([(pad_x + 10, ry), (pad_x + content_w - 10, ry)], fill=(239, 231, 235), width=1)

    if combine:
        _draw_receipt_and_signoff(p2, y + table_h + 44, pilot, event_window, shop_banner_path, emblem_path)
        _draw_page_footer(p2, f"Qatari Virtual • Christmas Operations 2026 ({event_window})", f"{pilot['callsign']} • {pilot['total_legs']} Legs • +{pilot['bonus_hours']} Bonus Hrs")
        pages.append(p2)
    else:
        _draw_page_footer(
            p2,
            f"Qatari Virtual • Christmas Operations 2026 ({event_window})",
            f"Total Distance: {pilot['total_nm']:,} NM • PAX: {pilot['total_pax']:,} • Tickets: {pilot['tickets_total']:,}",
        )
        pages.append(p2)

        p3 = Image.new("RGBA", (PAGE_W, PAGE_H), (*BG_IVORY, 255))
        y3 = _draw_inner_header(p3, "Christmas Operations 2026 • Economy & Shop", "Cookie Conversions & Shop Receipt", pilot, avatar_bytes)
        _draw_receipt_and_signoff(p3, y3, pilot, event_window, shop_banner_path, emblem_path)
        _draw_page_footer(p3, f"Qatari Virtual • Christmas Operations 2026 ({event_window})", f"Generated {va_summary['generated_at']}")
        pages.append(p3)

    return pages


def render_yearbook_cover_page(
    va_summary: Dict[str, Any],
    airport_coords: Dict[str, Tuple[float, float, str]],
    continents: List[List[Tuple[float, float]]],
    gc_fn: Any,
    hub_icao: str,
    hub_coords: Tuple[float, float],
    banner_path: Optional[Path],
    logo_path: Optional[Path],
) -> Image.Image:
    """Render airline-wide Yearbook cover with global map and top-5 leaderboards."""
    canvas = Image.new("RGBA", (PAGE_W, PAGE_H), (*BG_IVORY, 255))
    draw = ImageDraw.Draw(canvas)
    hero_h = 595
    _paste_banner(canvas, (0, 0, PAGE_W, hero_h), banner_path, (18, 6, 13, 155), (18, 6, 13, 232), bg_opacity=0.30)
    _paste_gold_bar(canvas, hero_h, h=11)

    if logo_path and logo_path.is_file():
        try:
            logo = Image.open(logo_path).convert("RGBA")
            lh = 84
            lw = max(1, int(logo.width * (lh / max(1, logo.height))))
            canvas.alpha_composite(logo.resize((lw, lh), Image.Resampling.LANCZOS), (88, 68))
        except Exception:
            draw.text((88, 86), "QATARI VIRTUAL", font=_font(36, True), fill=WHITE)

    badge_txt = f"{_clean(va_summary['event_window']).upper()} • OFFICIAL YEARBOOK"
    bf = _font(20, True)
    bx1 = PAGE_W - 88
    bx0 = bx1 - _text_w(draw, badge_txt, bf) - 52
    draw.rounded_rectangle([bx0, 74, bx1, 128], radius=27, fill=(18, 6, 13, 150), outline=GOLD, width=2)
    draw.text((bx0 + 26, 87), badge_txt, font=bf, fill=GOLD_BRIGHT)

    draw.text((88, 252), "QATARI VIRTUAL AIRLINE  •  COMMUNITY EDITION", font=_font(23, True), fill=GOLD_BRIGHT)
    draw.text((88, 306), "Christmas Operations 2026", font=_font(78, True), fill=WHITE)
    draw.text(
        (88, 418),
        f"{va_summary['total_pilots']} Pilots  •  {va_summary['total_arrived_legs']} Arrived Legs  •  "
        f"{va_summary['total_destinations']} Destinations  •  +{va_summary['total_bonus_hours']} Bonus Hours",
        font=_font(27, True),
        fill=(243, 232, 238),
    )

    pad_x = 84
    content_w = PAGE_W - pad_x * 2
    y = hero_h + 52
    gap = 26
    card_w = (content_w - gap * 3) // 4
    card_h = 186

    kpis = [
        ("ARRIVED LEGS", f"{va_summary['total_arrived_legs']:,}", f"{va_summary['total_nm']:,} Total NM", False),
        ("TICKETS EARNED", f"{va_summary['total_tickets']:,}", "28,000+ PAX Goal Smashed", False),
        ("COOKIES SPENT", f"{va_summary['total_cookies_spent']:,}", f"{va_summary['total_shop_items']} items claimed", False),
        ("BONUS HOURS", f"+{va_summary['total_bonus_hours']}h", f"{va_summary['total_cookies_left']:,} Cookies left", True),
    ]
    for i, (kl, kv, ks, is_gold) in enumerate(kpis):
        cx0 = pad_x + i * (card_w + gap)
        cx1 = cx0 + card_w
        if is_gold:
            _draw_shadow_rounded(canvas, (cx0, y, cx1, y + card_h), radius=18, fill=BURGUNDY_DARK, outline=GOLD, width=3)
            draw.rounded_rectangle([cx0 + 2, y + 2, cx1 - 2, y + 10], radius=4, fill=GOLD_BRIGHT)
            draw.text((cx0 + 28, y + 28), kl, font=_font(18, True), fill=GOLD_BRIGHT)
            draw.text((cx0 + 28, y + 66), kv, font=_font(50, True), fill=GOLD_BRIGHT)
            draw.text((cx0 + 28, y + 136), ks, font=_font(19, False), fill=(243, 232, 238))
        else:
            _draw_shadow_rounded(canvas, (cx0, y, cx1, y + card_h), radius=18, fill=WHITE, outline=BORDER_SOFT, width=2)
            draw.rounded_rectangle([cx0 + 2, y + 2, cx1 - 2, y + 10], radius=4, fill=CRIMSON)
            draw.text((cx0 + 28, y + 28), kl, font=_font(18, True), fill=TEXT_MUTED)
            draw.text((cx0 + 28, y + 66), kv, font=_font(50, True), fill=BURGUNDY)
            draw.text((cx0 + 28, y + 136), ks, font=_font(19, False), fill=TEXT_MUTED)

    y += card_h + 42

    # All-VA Route Map
    map_h = 680
    _draw_shadow_rounded(canvas, (pad_x, y, pad_x + content_w, y + map_h), radius=22, fill=NIGHT, outline=GOLD, width=3, shadow_alpha=36)
    draw.text((pad_x + 32, y + 24), "AIRLINE-WIDE FESTIVE ROUTE NETWORK", font=_font(22, True), fill=GOLD_BRIGHT)
    meta = f"{len(va_summary['top_routes'])} Active Routes from Doha (OTHH)"
    draw.text((pad_x + content_w - 32 - _text_w(draw, meta, _font(20, True)), y + 26), meta, font=_font(20, True), fill=(216, 200, 209))
    map_img = _render_world_map_pil(
        va_summary["top_routes"], airport_coords, continents, gc_fn, hub_icao, hub_coords, content_w - 48, map_h - 86
    )
    mmask = Image.new("L", map_img.size, 0)
    ImageDraw.Draw(mmask).rounded_rectangle([0, 0, map_img.width - 1, map_img.height - 1], radius=16, fill=255)
    canvas.paste(map_img, (pad_x + 24, y + 66), mmask)

    y += map_h + 42

    # 3 Top-5 Leaderboard Cards
    lbgap = 28
    lbw = (content_w - lbgap * 2) // 3
    lbh = 460
    boards = [
        ("MOST DISPATCHES", va_summary["top_pilots_by_legs"], "total_legs", " legs"),
        ("MOST TICKETS", va_summary["top_pilots_by_tickets"], "tickets_total", ""),
        ("SHOP BONUS HOURS", va_summary["top_pilots_by_hours"], "bonus_hours", " hrs"),
    ]
    for i, (btitle, items, key, suf) in enumerate(boards):
        lx0 = pad_x + i * (lbw + lbgap)
        _draw_shadow_rounded(canvas, (lx0, y, lx0 + lbw, y + lbh), radius=18, fill=WHITE, outline=BORDER_SOFT, width=2)
        draw.rounded_rectangle([lx0 + 2, y + 2, lx0 + lbw - 2, y + 10], radius=4, fill=GOLD)
        draw.text((lx0 + 26, y + 28), btitle, font=_font(19, True), fill=BURGUNDY)
        ly = y + 78
        for rank_i, p in enumerate(items[:5], 1):
            label = _truncate(draw, f"#{rank_i} {p['callsign']} ({p['name']})", _font(19, True), lbw - 148)
            val = f"{p[key]:,}{suf}"
            draw.text((lx0 + 26, ly + 12), label, font=_font(19, True), fill=TEXT_DARK)
            draw.text((lx0 + lbw - 26 - _text_w(draw, val, _font(19, True)), ly + 12), val, font=_font(19, True), fill=CRIMSON)
            ly += 70
            if rank_i < 5:
                draw.line([(lx0 + 24, ly), (lx0 + lbw - 24, ly)], fill=(239, 231, 235), width=2)

    draw.rounded_rectangle([38, 38, PAGE_W - 38, PAGE_H - 94], radius=24, outline=(212, 175, 55, 88), width=2)
    fy = PAGE_H - 86
    draw.rectangle([0, fy, PAGE_W, PAGE_H], fill=(27, 9, 19))
    draw.line([(0, fy), (PAGE_W, fy)], fill=GOLD, width=2)
    draw.text((88, fy + 28), "QATARI VIRTUAL  •  Official Christmas 2026 Yearbook", font=_font(21, True), fill=GOLD_BRIGHT)
    fr = f"Generated {va_summary['generated_at']}"
    draw.text((PAGE_W - 88 - _text_w(draw, fr, _font(20, False)), fy + 28), fr, font=_font(20, False), fill=(217, 201, 210))
    return canvas


def save_pages_to_pdf(pages: List[Image.Image], pdf_path: Path, jpeg_quality: int = 90) -> None:
    """Embed Pillow A4 pages cleanly into a crisp fpdf2 PDF (zero external binaries)."""
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=False)
    for img in pages:
        rgb = img.convert("RGB")
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=jpeg_quality, optimize=True, subsampling=0)
        buf.seek(0)
        pdf.add_page()
        pdf.image(buf, x=0, y=0, w=210, h=297)
    pdf.output(str(pdf_path))
