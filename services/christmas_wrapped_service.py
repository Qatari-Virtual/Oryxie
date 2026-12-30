"""Domain logic and luxury HTML/CSS -> PDF/PNG renderer for Christmas Ops 2026 Wrapped.

Zero Discord imports — safe to run from cogs, CLI scripts, or tests.
Uses local headless Chrome or Edge to render magazine-grade PDFs and Page 1 PNG cards
with zero extra Python package dependencies.
"""

from __future__ import annotations

import asyncio
import csv
import html
import json
import logging
import math
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time as _time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import aiohttp

from services.christmas_wrapped_renderer import (
    _resolve_font_paths,
    render_pilot_pages,
    render_yearbook_cover_page,
    save_pages_to_pdf,
)

logger = logging.getLogger(__name__)

# Constants matching Christmas Operations 2026 config & user specs.
DEFAULT_EVENT_NAME = "christmas_2026_live"
HUB_ICAO = "OTHH"
HUB_COORDS = (25.2731, 51.6081)
SHOP_HOURS_FLIGHT_NUM = "christmas 2026 shop purchases hour"
SHOP_HOURS_AIRCRAFT_ID = 11
SHOP_HOURS_DEP_ARR = "OTHH"

# Accounts whose Dec 19-26 shop purchases were funded by admin testing credits.
# Kept configurable so staff can override if needed.
DEFAULT_EXCLUDED_TEST_CALLSIGNS: Set[str] = {"QRV002", "QRV004"}

HOUR_ITEM_RE = re.compile(r"\b(\d+)\s*hours?\b", re.IGNORECASE)
PIREP_TAG_RE = re.compile(r"PIREP\s*#(\d+)", re.IGNORECASE)
CLASS_TAG_RE = re.compile(r"\[(First|Business|Economy)\s*Class\]", re.IGNORECASE)
EXCHANGE_REASON_RE = re.compile(r"Ticket Exchange\s*<-\s*([\d,]+)\s*(\S+)", re.IGNORECASE)

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "assets" / "christmas_2026_config.json"
AIRPORTS_CSV_PATH = REPO_ROOT / "assets" / "airport_database_processed.csv"
BANNER_PATH = REPO_ROOT / "assets" / "christmas_operation_2026_banner.webp"
SHOP_BANNER_PATH = REPO_ROOT / "assets" / "christmas_shop.webp"
LOGO_WHITE_PATH = REPO_ROOT / "assets" / "Qatar_virtual_logo_white.PNG"
LOGO_COLOR_PATH = REPO_ROOT / "assets" / "Qatar_Virtual_logo.PNG"
EMBLEM_ORIGINAL_PATH = REPO_ROOT / "assets" / "qrv_emblem_original.webp"
DEFAULT_CACHE_DIR = REPO_ROOT / "cache" / "christmas_wrapped"

EVENT_DATE_WINDOW = "15 Dec – 29 Dec 2026"
EVENT_HEADLINE_PAX = 28000


def ifc_avatar_url(ifc: Optional[str], size: int = 240) -> Optional[str]:
    """Return the pilot's Infinite Flight Community avatar URL (mirrors OryxOps)."""
    value = str(ifc or "").strip()
    if "infiniteflight.com/u/" in value:
        value = value.split("infiniteflight.com/u/")[-1].split("/")[0]
    if not re.fullmatch(r"\w[\w.-]*", value):
        return None
    return (
        f"https://community.infiniteflight.com/user_avatar/"
        f"community.infiniteflight.com/{value.lower()}/{int(size)}/1.png"
    )


def get_pilot_avatar_urls(ifc: Optional[str], name: Optional[str]) -> Tuple[str, str]:
    """Return (primary_url, fallback_url) for a pilot's avatar."""
    seed = re.sub(r"[^a-zA-Z0-9]", "", str(name or "pilot")).lower() or "pilot"
    fallback = f"https://api.dicebear.com/7.x/bottts/svg?seed={seed}"
    primary = ifc_avatar_url(ifc, size=240) or fallback
    return primary, fallback

# Simplified world continent polygons (lon, lat) for crisp minimalist inline SVG map.
WORLD_CONTINENTS: List[List[Tuple[float, float]]] = [
    # North America
    [
        (-168, 66), (-162, 71), (-138, 70), (-125, 71), (-110, 68), (-95, 69),
        (-82, 63), (-64, 60), (-55, 52), (-60, 46), (-68, 44), (-70, 42),
        (-76, 35), (-81, 25), (-83, 29), (-90, 29), (-97, 26), (-95, 19),
        (-88, 21), (-84, 15), (-82, 9), (-78, 8), (-83, 8), (-87, 13),
        (-92, 15), (-104, 19), (-109, 24), (-114, 31), (-118, 34), (-123, 38),
        (-125, 48), (-130, 54), (-138, 59), (-148, 61), (-155, 57), (-165, 55),
        (-162, 60), (-166, 63),
    ],
    # Greenland
    [
        (-52, 60), (-42, 60), (-32, 68), (-18, 74), (-18, 81), (-38, 83),
        (-56, 81), (-68, 77), (-58, 72), (-52, 65),
    ],
    # South America
    [
        (-78, 9), (-74, 11), (-66, 10), (-60, 8), (-51, 2), (-40, -3),
        (-35, -7), (-38, -14), (-41, -22), (-48, -26), (-53, -34), (-58, -38),
        (-65, -43), (-66, -50), (-68, -55), (-73, -53), (-74, -44), (-71, -35),
        (-71, -25), (-71, -18), (-78, -12), (-81, -5), (-79, 2),
    ],
    # Europe (mainland)
    [
        (-9, 37), (-9, 43), (-2, 43), (-4, 48), (2, 51), (8, 54), (9, 57),
        (12, 56), (11, 59), (5, 61), (10, 65), (18, 70), (28, 71), (32, 69),
        (40, 67), (44, 68), (52, 68), (60, 68), (60, 50), (48, 46), (40, 44),
        (32, 46), (28, 42), (26, 40), (23, 37), (20, 40), (16, 45), (14, 41),
        (18, 40), (14, 38), (11, 44), (6, 43), (3, 42), (0, 39), (-5, 36),
    ],
    # UK & Ireland
    [(-6, 50), (-5, 53), (-6, 56), (-3, 58), (0, 57), (1, 53), (1, 51)],
    [(-10, 52), (-9, 55), (-6, 54), (-7, 52)],
    # Iceland
    [(-24, 64), (-14, 64), (-14, 66), (-23, 66)],
    # Africa
    [
        (-17, 15), (-15, 22), (-10, 30), (-6, 35), (2, 36), (10, 37), (12, 33),
        (20, 32), (25, 31), (32, 31), (34, 27), (38, 20), (43, 12), (51, 12),
        (48, 5), (41, -2), (40, -10), (35, -18), (35, -25), (30, -31), (25, -34),
        (18, -34), (15, -25), (12, -16), (13, -7), (9, -1), (9, 4), (4, 5),
        (-2, 5), (-8, 5), (-14, 10),
    ],
    # Madagascar
    [(44, -25), (47, -25), (50, -15), (49, -12), (44, -18)],
    # Asia & Middle East
    [
        (27, 41), (35, 42), (41, 41), (48, 46), (55, 47), (60, 55), (60, 68),
        (72, 72), (88, 73), (108, 75), (128, 73), (148, 72), (168, 67), (178, 66),
        (170, 60), (162, 59), (156, 51), (142, 54), (136, 46), (130, 41), (127, 35),
        (124, 39), (121, 39), (118, 35), (122, 31), (120, 24), (114, 22), (109, 21),
        (109, 13), (105, 9), (101, 13), (104, 2), (100, 4), (98, 12), (96, 17),
        (91, 22), (88, 22), (82, 16), (78, 8), (74, 15), (72, 22), (66, 25),
        (59, 26), (55, 25), (51, 25), (48, 29), (51, 23), (59, 22), (55, 17),
        (44, 13), (42, 17), (38, 24), (35, 30), (36, 36), (30, 36), (26, 39),
    ],
    # Sri Lanka
    [(80, 6), (82, 7), (81, 9.5), (79.8, 8)],
    # Japan
    [
        (130, 31), (133, 33), (136, 34), (140, 36), (141, 41), (144, 44),
        (140, 43), (139, 39), (135, 36), (130, 34),
    ],
    # Philippines
    [(120, 14), (122, 18), (124, 14), (126, 8), (123, 7), (120, 10)],
    # Maritime SE Asia (Sumatra / Java / Borneo / Sulawesi / New Guinea)
    [(95, 5), (99, 3), (104, -5), (101, -4), (96, 2)],
    [(106, -6), (114, -7), (114, -8.5), (106, -7.5)],
    [(109, 1), (116, 6), (118, 2), (116, -3), (111, -3)],
    [(132, -2), (141, -3), (149, -9), (146, -9.5), (138, -7), (131, -3)],
    # Australia
    [
        (114, -22), (122, -17), (130, -12), (136, -12), (142, -11), (146, -18),
        (153, -27), (150, -37), (142, -38), (134, -33), (124, -34), (115, -34),
        (114, -28),
    ],
    # Tasmania & New Zealand
    [(145, -41), (148, -41), (147, -43.5), (145, -43)],
    [(167, -46), (171, -43), (174, -41), (173, -44), (168, -47)],
    [(173, -35), (178, -37), (176, -41), (173.5, -39)],
]


class WrappedRendererError(RuntimeError):
    """Raised when local headless browser PDF/PNG rendering fails or is unavailable."""


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two lat/lon coordinates in nautical miles."""
    r_nm = 3440.065
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lam / 2.0) ** 2
    )
    return 2.0 * r_nm * math.asin(min(1.0, math.sqrt(a)))


def great_circle_points(
    lat1: float, lon1: float, lat2: float, lon2: float, steps: int = 32
) -> List[Tuple[float, float]]:
    """Interpolate (lon, lat) points along the shortest great-circle arc."""
    p1, l1 = math.radians(lat1), math.radians(lon1)
    p2, l2 = math.radians(lat2), math.radians(lon2)
    v1 = (math.cos(p1) * math.cos(l1), math.cos(p1) * math.sin(l1), math.sin(p1))
    v2 = (math.cos(p2) * math.cos(l2), math.cos(p2) * math.sin(l2), math.sin(p2))
    dot = max(-1.0, min(1.0, sum(a * b for a, b in zip(v1, v2))))
    omega = math.acos(dot)
    if omega < 1e-6:
        return [(lon1, lat1), (lon2, lat2)]
    sin_o = math.sin(omega)
    pts: List[Tuple[float, float]] = []
    for i in range(steps + 1):
        t = i / steps
        k1 = math.sin((1.0 - t) * omega) / sin_o
        k2 = math.sin(t * omega) / sin_o
        x = k1 * v1[0] + k2 * v2[0]
        y = k1 * v1[1] + k2 * v2[1]
        z = k1 * v1[2] + k2 * v2[2]
        lat = math.degrees(math.atan2(z, math.sqrt(x * x + y * y)))
        lon = math.degrees(math.atan2(y, x))
        pts.append((lon, lat))
    return pts


def extract_bonus_hours(item_name: str) -> int:
    """Extract numeric bonus hours from a shop item name (e.g. '25 Hour Bonus' -> 25)."""
    text = str(item_name or "")
    if "hour" not in text.lower():
        return 0
    m = HOUR_ITEM_RE.search(text)
    return int(m.group(1)) if m else 0


def parse_shop_reason(reason: str) -> Tuple[str, str]:
    """Return ('purchase'|'refund'|'other', item_name)."""
    text = str(reason or "").strip()
    if text.startswith("Shop Purchase:"):
        return "purchase", text.split(":", 1)[1].strip()
    if text.startswith("Shop Refund:"):
        name = text.split(":", 1)[1].strip()
        name = re.sub(r"\s*\(sold out\)\s*$", "", name, flags=re.IGNORECASE).strip()
        return "refund", name
    return "other", text


def _is_test_admin_reason(reason: str) -> bool:
    """Return True for obvious staff testing adjustments (excludes recovery credits)."""
    text = str(reason or "").strip().lower()
    if not text:
        return False
    if "recovered stopped" in text or "diverted" in text:
        return False
    if any(tok in text for tok in ("testing", "testy", "was testing")):
        return True
    if text.startswith("admin ("):
        msg = text.split(":", 1)[1].strip() if ":" in text else ""
        if msg in {".", "67", "100", ""}:
            return True
    return False


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


def _fmt_date(value: Any, fmt: str = "%d %b %Y") -> str:
    if isinstance(value, datetime):
        return value.strftime(fmt)
    text = str(value or "").strip()
    if not text:
        return "-"
    try:
        return datetime.fromisoformat(text.replace("Z", "")).strftime(fmt)
    except ValueError:
        return text[:10]


def _slug_filename(callsign: str, prefix: str = "QRV_XMAS2026_Wrapped") -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", str(callsign or "pilot")).strip("_")
    return f"{prefix}_{safe}"


def _find_headless_browser() -> Optional[str]:
    """Locate Chrome, Chromium, or Edge executable for headless PDF/PNG rendering."""
    candidates = [
        shutil.which("google-chrome"),
        shutil.which("google-chrome-stable"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        shutil.which("msedge"),
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path

    # Also check Playwright's cached Chromium if installed on a VPS.
    pw_root = Path.home() / ".cache" / "ms-playwright"
    if pw_root.is_dir():
        for exe in sorted(pw_root.glob("chromium-*/chrome-linux/chrome"), reverse=True):
            if exe.is_file():
                return str(exe)
    return None


def _probe_browser_version(browser_path: str) -> str:
    """Return short browser version string for startup/runtime debug logs."""
    try:
        res = subprocess.run(
            [browser_path, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        out = (res.stdout or res.stderr or "").strip()
        return out.splitlines()[0] if out else f"exit={res.returncode}"
    except Exception as exc:
        return f"version-check-error: {exc}"


def _file_uri(path: Path) -> str:
    return path.resolve().as_uri()


def _load_config() -> Dict[str, Any]:
    if CONFIG_PATH.is_file():
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def _load_airport_coords() -> Dict[str, Tuple[float, float, str]]:
    """Return {ICAO: (lat, lon, city_or_name)} loaded from processed CSV + config."""
    coords: Dict[str, Tuple[float, float, str]] = {HUB_ICAO: (HUB_COORDS[0], HUB_COORDS[1], "Doha")}
    cfg = _load_config()
    city_map: Dict[str, str] = {}
    city_map.update({k.upper(): v for k, v in (cfg.get("east_airports") or {}).items()})
    city_map.update({k.upper(): v for k, v in (cfg.get("west_airports") or {}).items()})

    if AIRPORTS_CSV_PATH.is_file():
        with open(AIRPORTS_CSV_PATH, "r", encoding="utf-8", errors="replace") as f:
            reader = csv.DictReader(f)
            for row in reader:
                icao = str(row.get("ident") or "").strip().upper()
                if not icao:
                    continue
                try:
                    lat = float(row["latitude_deg"])
                    lon = float(row["longitude_deg"])
                except (KeyError, TypeError, ValueError):
                    continue
                city = city_map.get(icao) or str(row.get("municipality") or row.get("name") or icao).strip()
                coords[icao] = (lat, lon, city)
    return coords


def _render_svg_world_map(
    routes: List[Tuple[str, str, int]],
    airport_coords: Dict[str, Tuple[float, float, str]],
    width: int = 800,
    height: int = 278,
    accent_color: str = "#D4AF37",
    show_labels: bool = True,
) -> str:
    """Render an inline SVG great-circle world route map radiating from OTHH."""
    lat_min, lat_max = -52.0, 76.0
    lon_min, lon_max = -132.0, 166.0

    def proj(lon: float, lat: float) -> Tuple[float, float]:
        x = (lon - lon_min) / (lon_max - lon_min) * width
        y = (lat_max - lat) / (lat_max - lat_min) * height
        return x, y

    # Subtle graticule lines
    grid_parts: List[str] = []
    for lat in range(-30, 75, 30):
        _, y = proj(0, lat)
        grid_parts.append(
            f'<line x1="0" y1="{y:.1f}" x2="{width}" y2="{y:.1f}" stroke="rgba(255,255,255,0.06)" stroke-width="0.7" />'
        )
    for lon in range(-120, 180, 30):
        x, _ = proj(lon, 0)
        grid_parts.append(
            f'<line x1="{x:.1f}" y1="0" x2="{x:.1f}" y2="{height}" stroke="rgba(255,255,255,0.06)" stroke-width="0.7" />'
        )

    # Continent polygons
    land_parts: List[str] = []
    for poly in WORLD_CONTINENTS:
        pts_str = " ".join(f"{proj(lon, lat)[0]:.1f},{proj(lon, lat)[1]:.1f}" for lon, lat in poly)
        land_parts.append(
            f'<polygon points="{pts_str}" fill="#2B1421" stroke="rgba(212,175,55,0.22)" stroke-width="0.75" />'
        )

    # Great-circle route arcs
    glow_parts: List[str] = []
    arc_parts: List[str] = []
    max_cnt = max((cnt for _, _, cnt in routes), default=1)
    dest_set: Dict[str, int] = {}

    for dep, arr, cnt in routes:
        c1 = airport_coords.get(dep)
        c2 = airport_coords.get(arr)
        if not c1 or not c2 or dep == arr:
            continue
        dest = arr if dep == HUB_ICAO else dep
        dest_set[dest] = dest_set.get(dest, 0) + cnt
        gc_pts = great_circle_points(c1[0], c1[1], c2[0], c2[1], steps=30)

        # Split segments on antimeridian jump (>180 lon diff)
        segments: List[List[Tuple[float, float]]] = [[]]
        prev_lon = None
        for lon, lat in gc_pts:
            if prev_lon is not None and abs(lon - prev_lon) > 170:
                segments.append([])
            segments[-1].append(proj(lon, lat))
            prev_lon = lon

        sw = 1.15 + (cnt / max_cnt) * 1.45
        for seg in segments:
            if len(seg) < 2:
                continue
            d = "M " + " L ".join(f"{px:.1f},{py:.1f}" for px, py in seg)
            glow_parts.append(
                f'<path d="{d}" fill="none" stroke="{accent_color}" stroke-opacity="0.22" stroke-width="{sw + 2.6:.2f}" stroke-linecap="round" />'
            )
            arc_parts.append(
                f'<path d="{d}" fill="none" stroke="{accent_color}" stroke-opacity="0.90" stroke-width="{sw:.2f}" stroke-linecap="round" />'
            )

    # Airport dots & smart offset labels
    dot_parts: List[str] = []
    label_parts: List[str] = []
    placed_labels: List[Tuple[float, float]] = []

    def can_place(lx: float, ly: float) -> bool:
        if lx < 16 or lx > width - 22 or ly < 10 or ly > height - 6:
            return False
        return all(abs(lx - ox) > 27 or abs(ly - oy) > 10 for ox, oy in placed_labels)

    for icao, cnt in sorted(dest_set.items(), key=lambda kv: -kv[1]):
        c = airport_coords.get(icao)
        if not c:
            continue
        x, y = proj(c[1], c[0])
        r = 2.6 + min(2.4, cnt * 0.45)
        dot_parts.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r + 2.0:.1f}" fill="#C81E4B" fill-opacity="0.28" />'
        )
        dot_parts.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" fill="#FDE68A" stroke="#7A1026" stroke-width="1.0" />'
        )
        if show_labels and len(placed_labels) < 16:
            for dx, dy in ((0, -7), (0, 11), (18, 3), (-18, 3), (18, -7), (-18, -7)):
                lx, ly = x + dx, y + dy
                if can_place(lx, ly):
                    placed_labels.append((lx, ly))
                    label_parts.append(
                        f'<text x="{lx:.1f}" y="{ly:.1f}" text-anchor="middle" '
                        f'font-family="Segoe UI, Arial, sans-serif" font-size="7.5" font-weight="700" '
                        f'fill="#FFF5DC" stroke="#12060D" stroke-width="2.2" paint-order="stroke">{_esc(icao)}</text>'
                    )
                    break

    # Hub beacon (OTHH)
    hx, hy = proj(HUB_COORDS[1], HUB_COORDS[0])
    dot_parts.append(f'<circle cx="{hx:.1f}" cy="{hy:.1f}" r="9.5" fill="#D4AF37" fill-opacity="0.18" />')
    dot_parts.append(f'<circle cx="{hx:.1f}" cy="{hy:.1f}" r="5.5" fill="#D4AF37" fill-opacity="0.38" />')
    dot_parts.append(f'<circle cx="{hx:.1f}" cy="{hy:.1f}" r="3.4" fill="#FFFFFF" stroke="#8A1538" stroke-width="1.6" />')
    label_parts.append(
        f'<text x="{hx:.1f}" y="{hy + 15.5:.1f}" text-anchor="middle" '
        f'font-family="Segoe UI, Arial, sans-serif" font-size="8.5" font-weight="800" letter-spacing="0.8" '
        f'fill="#FDE68A" stroke="#12060D" stroke-width="2.6" paint-order="stroke">OTHH</text>'
    )

    return (
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="100%" xmlns="http://www.w3.org/2000/svg" '
        f'style="display:block;border-radius:10px;background:radial-gradient(circle at 58% 42%, #24101C 0%, #12060D 75%);">'
        + "".join(grid_parts)
        + "".join(land_parts)
        + "".join(glow_parts)
        + "".join(arc_parts)
        + "".join(dot_parts)
        + "".join(label_parts)
        + "</svg>"
    )


class ChristmasWrappedService:
    """Aggregates Christmas Ops 2026 data and renders Wrapped PDFs + PNG cards."""

    def __init__(
        self,
        bot: Any = None,
        event_name: str = DEFAULT_EVENT_NAME,
        excluded_test_callsigns: Optional[Iterable[str]] = None,
    ):
        self.bot = bot
        self.event_name = event_name
        self.excluded_test_callsigns: Set[str] = {
            c.strip().upper()
            for c in (
                DEFAULT_EXCLUDED_TEST_CALLSIGNS
                if excluded_test_callsigns is None
                else excluded_test_callsigns
            )
        }
        self._config = _load_config()
        self._airport_coords = _load_airport_coords()

    def _city(self, icao: str) -> str:
        code = str(icao or "").strip().upper()
        info = self._airport_coords.get(code)
        return info[2] if info else code

    def _distance_nm(self, dep: str, arr: str) -> float:
        c1 = self._airport_coords.get(str(dep or "").strip().upper())
        c2 = self._airport_coords.get(str(arr or "").strip().upper())
        if not c1 or not c2:
            return 0.0
        return haversine_nm(c1[0], c1[1], c2[0], c2[1])

    async def build_wrapped_bundle(
        self,
        flight_num_for_shop_hours: str = SHOP_HOURS_FLIGHT_NUM,
        exclude_test_hours: bool = True,
    ) -> Dict[str, Any]:
        """Fetch all DB records and compute per-pilot + VA-wide wrapped summaries."""
        arrived_legs = await self.bot.christmas_model.get_wrapped_arrived_legs(self.event_name)
        tx_rows = await self.bot.event_transaction_model.get_event_all_records_with_pilots(self.event_name)
        shop_pireps: List[Dict[str, Any]] = []
        if getattr(self.bot, "pireps_model", None) is not None and hasattr(
            self.bot.pireps_model, "get_pireps_by_flightnum"
        ):
            shop_pireps = await self.bot.pireps_model.get_pireps_by_flightnum(flight_num_for_shop_hours)

        return self.aggregate_bundle(
            arrived_legs=arrived_legs,
            tx_rows=tx_rows,
            shop_pireps=shop_pireps,
            exclude_test_hours=exclude_test_hours,
        )

    def aggregate_bundle(
        self,
        arrived_legs: List[Dict[str, Any]],
        tx_rows: List[Dict[str, Any]],
        shop_pireps: Optional[List[Dict[str, Any]]] = None,
        exclude_test_hours: bool = True,
    ) -> Dict[str, Any]:
        """Pure aggregation function (easy to unit-test without Discord or DB)."""
        shop_pirep_map: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for pr in shop_pireps or []:
            if pr.get("pilotid") is not None:
                shop_pirep_map[int(pr["pilotid"])].append(pr)

        # Index per-pilot tickets by PIREP # so each flight row shows exact earned tickets/class.
        flight_tx_by_pilot_pirep: Dict[Tuple[int, int], Dict[str, Any]] = {}
        tx_by_pilot: Dict[int, List[Dict[str, Any]]] = defaultdict(list)

        for r in tx_rows:
            if r.get("pilot_id") is None:
                continue
            pid = int(r["pilot_id"])
            tx_by_pilot[pid].append(r)
            reason = str(r.get("reason") or "")
            if reason.startswith("Christmas Ops"):
                pm = PIREP_TAG_RE.search(reason)
                cm = CLASS_TAG_RE.search(reason)
                if pm:
                    pirep_id = int(pm.group(1))
                    cls_label = f"{cm.group(1).title()} Class" if cm else "Flight"
                    key = (pid, pirep_id)
                    existing = flight_tx_by_pilot_pirep.get(key)
                    if existing:
                        existing["tickets"] += int(r.get("amount") or 0)
                    else:
                        flight_tx_by_pilot_pirep[key] = {
                            "class_label": cls_label,
                            "currency": str(r.get("currency_name") or ""),
                            "tickets": int(r.get("amount") or 0),
                        }

        # Group arrived legs by every unique pilot & co-pilot.
        pilot_legs: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        pilot_meta: Dict[int, Dict[str, Any]] = {}
        # Count real unique airline PAX once per arrived leg (avoiding co-pilot double count).
        va_unique_pax = sum(int(leg.get("allocated_pax") or 0) for leg in arrived_legs)

        for leg in arrived_legs:
            dep = str(leg.get("origin_icao") or "").strip().upper()
            arr = str(leg.get("destination_icao") or "").strip().upper()
            dist_nm = self._distance_nm(dep, arr)
            pirep_id = int(leg["pirep_id"]) if leg.get("pirep_id") is not None else None

            for role_key, id_col, cs_col, name_col, dc_col, ifc_col in (
                ("PIC", "pilot_id", "pilot_callsign", "pilot_name", "pilot_discordid", "pilot_ifc"),
                ("CP", "copilot_id", "copilot_callsign", "copilot_name", "copilot_discordid", "copilot_ifc"),
            ):
                if leg.get(id_col) is None:
                    continue
                pid = int(leg[id_col])
                if pid not in pilot_meta:
                    pilot_name = str(leg.get(name_col) or "Pilot").strip()
                    ifc_val = str(leg.get(ifc_col) or "").strip()
                    avatar_url, avatar_fallback = get_pilot_avatar_urls(ifc_val, pilot_name)
                    pilot_meta[pid] = {
                        "pilot_id": pid,
                        "callsign": str(leg.get(cs_col) or f"ID#{pid}").strip(),
                        "name": pilot_name,
                        "discordid": str(leg.get(dc_col) or "").strip(),
                        "ifc": ifc_val,
                        "avatar_url": avatar_url,
                        "avatar_fallback": avatar_fallback,
                    }
                tx_info = flight_tx_by_pilot_pirep.get((pid, pirep_id)) if pirep_id else None
                pilot_legs[pid].append(
                    {
                        "dispatch_code": str(leg.get("dispatch_code") or "-"),
                        "leg_number": int(leg.get("leg_number") or 1),
                        "registration": str(leg.get("registration") or "-"),
                        "dep": dep,
                        "arr": arr,
                        "dep_city": self._city(dep),
                        "arr_city": self._city(arr),
                        "distance_nm": round(dist_nm),
                        "role": role_key,
                        "pax": int(leg.get("allocated_pax") or 0),
                        "pirep_id": pirep_id,
                        "class_label": tx_info["class_label"] if tx_info else "-",
                        "tickets": int(tx_info["tickets"]) if tx_info else 0,
                        "date": leg.get("created_at"),
                    }
                )

        # Build rich per-pilot wrapped dictionaries.
        pilots_out: List[Dict[str, Any]] = []
        va_route_counter: Counter = Counter()
        va_total_distance = 0
        va_total_pax = 0
        va_total_tickets = 0
        va_total_cookies_converted = 0
        va_total_cookies_spent = 0
        va_total_cookies_left = 0
        va_total_bonus_hours = 0
        va_total_items = 0
        va_class_tickets: Counter = Counter()
        va_shop_items: Counter = Counter()

        for pid, meta in pilot_meta.items():
            legs = pilot_legs[pid]
            cs_upper = meta["callsign"].upper()
            is_excluded_test = exclude_test_hours and cs_upper in self.excluded_test_callsigns

            pic_legs = sum(1 for l in legs if l["role"] == "PIC")
            cp_legs = sum(1 for l in legs if l["role"] == "CP")
            total_nm = sum(l["distance_nm"] for l in legs)
            total_pax = sum(l["pax"] for l in legs)
            dests = sorted({l["arr"] if l["dep"] == HUB_ICAO else l["dep"] for l in legs if l["dep"] != l["arr"]})
            reg_counter = Counter(l["registration"] for l in legs if l["registration"] and l["registration"] != "-")
            route_counter = Counter((l["dep"], l["arr"]) for l in legs)
            longest_leg = max(legs, key=lambda l: l["distance_nm"], default=None)

            for (d, a), cnt in route_counter.items():
                va_route_counter[(d, a)] += cnt

            # Analyze event_transactions for this pilot
            tickets_earned = {"FIRST": 0, "BUSINESS": 0, "ECONOMY": 0}
            tickets_converted = {"FIRST": 0, "BUSINESS": 0, "ECONOMY": 0}
            cookies_from_exchanges = 0
            cookies_from_drops = 0
            cookies_from_admin = 0
            cookie_balance = 0
            drop_count = 0
            test_rows_excluded = 0
            shop_purchases: Dict[Tuple[str, int], Dict[str, Any]] = {}
            shop_refunds = 0
            net_shop_spent = 0
            raw_bonus_hours = 0
            effective_bonus_hours = 0
            has_excluded_hour_test = False

            for r in tx_by_pilot.get(pid, []):
                curr = str(r.get("currency_name") or "")
                amt = int(r.get("amount") or 0)
                reason = str(r.get("reason") or "")

                if curr.startswith("ChristmasTickets_"):
                    cls_key = curr.split("_", 1)[1].upper()
                    if cls_key not in tickets_earned:
                        cls_key = "ECONOMY"
                    if reason.startswith("Christmas Ops"):
                        tickets_earned[cls_key] += amt
                    elif reason.startswith("Ticket Exchange ->"):
                        tickets_converted[cls_key] += abs(amt)
                    elif _is_test_admin_reason(reason):
                        test_rows_excluded += 1
                    elif amt > 0:
                        # Legitimate flight recovery / diversion credits
                        tickets_earned[cls_key] += amt
                elif curr == "Cookies":
                    cookie_balance += amt
                    if reason.startswith("Ticket Exchange <-"):
                        cookies_from_exchanges += amt
                    elif reason.startswith("Cookie Drop Claim"):
                        cookies_from_drops += amt
                        if amt > 0:
                            drop_count += 1
                    elif reason.startswith("Shop Purchase:") or reason.startswith("Shop Refund:"):
                        kind, item_name = parse_shop_reason(reason)
                        if kind == "purchase":
                            unit_cost = abs(amt)
                            unit_hrs = extract_bonus_hours(item_name)
                            key = (item_name, unit_cost)
                            if key not in shop_purchases:
                                shop_purchases[key] = {
                                    "name": item_name,
                                    "unit_cost": unit_cost,
                                    "unit_hours": unit_hrs,
                                    "qty": 0,
                                    "total_cost": 0,
                                    "total_hours": 0,
                                }
                            shop_purchases[key]["qty"] += 1
                            shop_purchases[key]["total_cost"] += unit_cost
                            shop_purchases[key]["total_hours"] += unit_hrs
                            net_shop_spent += unit_cost
                            raw_bonus_hours += unit_hrs
                            if is_excluded_test and unit_hrs > 0:
                                has_excluded_hour_test = True
                            else:
                                effective_bonus_hours += unit_hrs
                        elif kind == "refund":
                            shop_refunds += 1
                            net_shop_spent -= abs(amt)
                            unit_hrs = extract_bonus_hours(item_name)
                            raw_bonus_hours -= unit_hrs
                            if not (is_excluded_test and unit_hrs > 0):
                                effective_bonus_hours -= unit_hrs
                    elif _is_test_admin_reason(reason):
                        test_rows_excluded += 1
                    else:
                        cookies_from_admin += amt

            # Favorite class by tickets earned
            fav_class_key = max(tickets_earned.items(), key=lambda kv: kv[1])[0] if sum(tickets_earned.values()) > 0 else None
            fav_class_label = {
                "FIRST": "First Class",
                "BUSINESS": "Business Class",
                "ECONOMY": "Economy Class",
            }.get(fav_class_key, "N/A")

            # Shop items sorted cleanly (hour bonuses first, then special items)
            items_list = sorted(
                (it for it in shop_purchases.values() if it["qty"] > 0),
                key=lambda x: (-x["unit_hours"], -x["total_cost"], x["name"]),
            )
            filed_pireps = shop_pirep_map.get(pid, [])
            filed_pirep_ids = [int(p["pirep_id"]) for p in filed_pireps if p.get("pirep_id")]

            total_tickets = sum(tickets_earned.values())
            total_items = sum(it["qty"] for it in items_list)

            va_total_distance += total_nm
            va_total_pax += total_pax
            va_total_tickets += total_tickets
            va_total_cookies_converted += cookies_from_exchanges
            va_total_cookies_spent += net_shop_spent
            va_total_cookies_left += max(0, cookie_balance)
            va_total_bonus_hours += max(0, effective_bonus_hours)
            va_total_items += total_items
            for ck, val in tickets_earned.items():
                va_class_tickets[ck] += val
            for it in items_list:
                va_shop_items[it["name"]] += it["qty"]

            pilots_out.append(
                {
                    **meta,
                    "legs": legs,
                    "total_legs": len(legs),
                    "pic_legs": pic_legs,
                    "cp_legs": cp_legs,
                    "total_nm": total_nm,
                    "total_pax": total_pax,
                    "destinations": dests,
                    "dest_count": len(dests),
                    "most_flown_reg": reg_counter.most_common(1)[0][0] if reg_counter else "-",
                    "most_flown_reg_count": reg_counter.most_common(1)[0][1] if reg_counter else 0,
                    "longest_leg": longest_leg,
                    "routes": [(d, a, c) for (d, a), c in route_counter.items()],
                    "tickets_earned": tickets_earned,
                    "tickets_total": total_tickets,
                    "tickets_converted": tickets_converted,
                    "tickets_converted_total": sum(tickets_converted.values()),
                    "fav_class": fav_class_label,
                    "cookies_from_exchanges": cookies_from_exchanges,
                    "cookies_from_drops": cookies_from_drops,
                    "drop_count": drop_count,
                    "cookies_from_admin": cookies_from_admin,
                    "cookies_total_earned": cookies_from_exchanges + cookies_from_drops + max(0, cookies_from_admin),
                    "cookies_spent": net_shop_spent,
                    "cookies_balance": cookie_balance,
                    "shop_items": items_list,
                    "shop_items_count": total_items,
                    "shop_refunds": shop_refunds,
                    "raw_bonus_hours": raw_bonus_hours,
                    "bonus_hours": max(0, effective_bonus_hours),
                    "is_excluded_test_pilot": is_excluded_test,
                    "has_excluded_hour_test": has_excluded_hour_test,
                    "test_rows_excluded": test_rows_excluded,
                    "filed_pirep_ids": filed_pirep_ids,
                }
            )

        # Sort by total legs descending, then tickets earned, then callsign; assign ranks.
        pilots_out.sort(key=lambda p: (-p["total_legs"], -p["tickets_total"], p["callsign"]))
        for idx, p in enumerate(pilots_out, start=1):
            p["rank"] = idx

        va_summary = {
            "event_name": self.event_name,
            "event_window": EVENT_DATE_WINDOW,
            "total_pilots": len(pilots_out),
            "total_arrived_legs": len(arrived_legs),
            "total_pilot_legs": sum(p["total_legs"] for p in pilots_out),
            "total_dispatches": len({str(l.get("dispatch_code") or "") for l in arrived_legs if l.get("dispatch_code")}),
            "total_destinations": len(
                {d for p in pilots_out for d in p["destinations"]}
            ),
            "total_nm": va_total_distance,
            "earth_laps": round(va_total_distance / 21600.0, 1),
            "total_pax": EVENT_HEADLINE_PAX,
            "total_pax_raw": va_unique_pax,
            "total_tickets": va_total_tickets,
            "class_tickets": dict(va_class_tickets),
            "total_cookies_converted": va_total_cookies_converted,
            "total_cookies_spent": va_total_cookies_spent,
            "total_cookies_left": va_total_cookies_left,
            "total_bonus_hours": va_total_bonus_hours,
            "total_shop_items": va_total_items,
            "top_pilots_by_legs": pilots_out[:5],
            "top_pilots_by_tickets": sorted(pilots_out, key=lambda p: -p["tickets_total"])[:5],
            "top_pilots_by_hours": sorted(pilots_out, key=lambda p: (-p["bonus_hours"], -p["total_legs"]))[:5],
            "top_routes": [(d, a, c) for (d, a), c in va_route_counter.items()],
            "shop_item_totals": va_shop_items.most_common(),
            "generated_at": datetime.now().strftime("%d %B %Y"),
        }

        return {"va_summary": va_summary, "pilots": pilots_out}

    # ------------------------------------------------------------------
    # HTML / CSS Builders (Luxury QRV Burgundy & Gold Holiday Magazine)
    # ------------------------------------------------------------------

    def _shared_css(self) -> str:
        return """
        @page {
            size: A4 portrait;
            margin: 0;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        html, body {
            font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Arial, sans-serif;
            background: #FAF6F0;
            color: #1F181C;
            -webkit-print-color-adjust: exact !important;
            print-color-adjust: exact !important;
            -webkit-font-smoothing: antialiased;
            text-rendering: geometricPrecision;
        }
        .page {
            width: 210mm;
            height: 297mm;
            position: relative;
            overflow: hidden;
            background: #FAF6F0;
            page-break-after: always;
            display: flex;
            flex-direction: column;
        }
        .page:last-child { page-break-after: auto; }
        .page-flow {
            width: 210mm;
            min-height: 297mm;
            position: relative;
            background: #FAF6F0;
            padding: 13mm 14mm 16mm 14mm;
            page-break-after: always;
        }
        .page-flow:last-child { page-break-after: auto; }

        /* Decorative Gold Border Frame on Hero Page */
        .hero-frame {
            position: absolute;
            inset: 5.5mm 5.5mm 12.5mm 5.5mm;
            border: 1px solid rgba(212, 175, 55, 0.35);
            border-radius: 12px;
            pointer-events: none;
            z-index: 5;
        }

        /* Hero Banner Top */
        .hero-header {
            position: relative;
            height: 76mm;
            background: linear-gradient(145deg, #2D0619 0%, #5C0632 52%, #8A1538 100%);
            overflow: hidden;
            color: #FFFFFF;
            padding: 10.5mm 14mm 9mm 14mm;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
        }
        .hero-profile-row {
            display: flex;
            align-items: center;
            gap: 5.5mm;
        }
        .avatar-ring {
            width: 24mm;
            height: 24mm;
            border-radius: 999px;
            padding: 1.1mm;
            background: linear-gradient(135deg, #FDE68A 0%, #D4AF37 55%, #8A1538 100%);
            box-shadow: 0 6px 18px rgba(0, 0, 0, 0.45);
            flex-shrink: 0;
        }
        .avatar-ring img {
            width: 100%;
            height: 100%;
            border-radius: 999px;
            object-fit: cover;
            display: block;
            background: #2D0619;
        }
        .mini-avatar {
            width: 9.5mm;
            height: 9.5mm;
            border-radius: 999px;
            border: 1.4px solid #D4AF37;
            object-fit: cover;
            background: #2D0619;
            flex-shrink: 0;
        }
        .inner-pilot-badge {
            display: flex;
            align-items: center;
            gap: 2.6mm;
            text-align: right;
        }
        /* Global Event Facts Strip */
        .global-strip {
            background: linear-gradient(110deg, #1E0713 0%, #4A0829 50%, #1E0713 100%);
            border: 1px solid rgba(212, 175, 55, 0.55);
            border-radius: 10px;
            padding: 3.1mm 4.6mm;
            display: grid;
            grid-template-columns: repeat(5, 1fr);
            gap: 2.4mm;
            align-items: center;
            color: #FFFFFF;
        }
        .gs-item {
            border-right: 1px solid rgba(212, 175, 55, 0.25);
            padding-right: 2mm;
            text-align: center;
        }
        .gs-item:last-child { border-right: none; padding-right: 0; }
        .gs-k {
            font-size: 5.7pt;
            font-weight: 700;
            letter-spacing: 0.9px;
            text-transform: uppercase;
            color: #FDE68A;
        }
        .gs-v {
            font-size: 9.6pt;
            font-weight: 900;
            color: #FFFFFF;
            margin-top: 0.5mm;
        }
        .gs-s {
            font-size: 5.9pt;
            color: #E3CFD9;
            margin-top: 0.2mm;
        }
        .hero-bg-img {
            position: absolute;
            inset: 0;
            width: 100%;
            height: 100%;
            object-fit: cover;
            opacity: 0.24;
            filter: saturate(1.1);
        }
        .hero-overlay {
            position: absolute;
            inset: 0;
            background: linear-gradient(180deg, rgba(18,6,13,0.62) 0%, rgba(92,6,50,0.72) 55%, rgba(18,6,13,0.92) 100%);
        }
        .hero-top-row {
            position: relative;
            z-index: 2;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }
        .hero-logo { height: 11mm; width: auto; }
        .edition-badge {
            border: 1px solid rgba(212, 175, 55, 0.78);
            background: rgba(18, 6, 13, 0.55);
            color: #FDE68A;
            font-size: 7.8pt;
            font-weight: 700;
            letter-spacing: 1.8px;
            padding: 2mm 4.2mm;
            border-radius: 999px;
            text-transform: uppercase;
        }
        .hero-title-block {
            position: relative;
            z-index: 2;
        }
        .eyebrow {
            color: #FDE68A;
            font-size: 8.5pt;
            font-weight: 700;
            letter-spacing: 2.6px;
            text-transform: uppercase;
            margin-bottom: 2.2mm;
        }
        .hero-name-row {
            display: flex;
            align-items: flex-end;
            justify-content: space-between;
            gap: 6mm;
        }
        .pilot-name {
            font-size: 27pt;
            font-weight: 800;
            letter-spacing: -0.3px;
            line-height: 1.05;
            color: #FFFFFF;
            text-shadow: 0 2px 12px rgba(0,0,0,0.4);
        }
        .pilot-callsign {
            margin-top: 1.8mm;
            font-size: 11.5pt;
            font-weight: 600;
            color: #F3E8EE;
            letter-spacing: 1.2px;
        }
        .rank-stamp {
            flex-shrink: 0;
            border: 2px solid #D4AF37;
            background: rgba(212, 175, 55, 0.14);
            border-radius: 12px;
            padding: 2.6mm 4.8mm;
            text-align: center;
            min-width: 28mm;
        }
        .rank-stamp .lbl {
            font-size: 6.5pt;
            letter-spacing: 1.6px;
            text-transform: uppercase;
            color: #FDE68A;
            font-weight: 700;
        }
        .rank-stamp .val {
            font-size: 19pt;
            font-weight: 900;
            color: #FFFFFF;
            line-height: 1.1;
        }
        .gold-divider {
            height: 1.4mm;
            background: linear-gradient(90deg, #8A1538 0%, #D4AF37 35%, #FDE68A 50%, #D4AF37 65%, #8A1538 100%);
        }

        /* Hero Body Content */
        .hero-body {
            padding: 6.2mm 13mm 5.5mm 13mm;
            flex: 1;
            display: flex;
            flex-direction: column;
            gap: 4.3mm;
        }

        /* 4 KPI Cards */
        .kpi-grid {
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 3.6mm;
        }
        .kpi-card {
            background: #FFFFFF;
            border: 1px solid #E8DDE3;
            border-top: 3px solid #8A1538;
            border-radius: 10px;
            padding: 4mm 4mm 3.6mm 4mm;
            box-shadow: 0 3px 10px rgba(92, 6, 50, 0.05);
        }
        .kpi-card.gold {
            background: linear-gradient(155deg, #2D0619 0%, #5C0632 100%);
            border: 1px solid #D4AF37;
            border-top: 3px solid #FDE68A;
            color: #FFFFFF;
        }
        .kpi-label {
            font-size: 6.7pt;
            font-weight: 700;
            letter-spacing: 1.1px;
            text-transform: uppercase;
            color: #7A6370;
            margin-bottom: 1.6mm;
        }
        .kpi-card.gold .kpi-label { color: #FDE68A; }
        .kpi-value {
            font-size: 20pt;
            font-weight: 900;
            line-height: 1.05;
            color: #5C0632;
        }
        .kpi-card.gold .kpi-value { color: #FDE68A; }
        .kpi-sub {
            margin-top: 1.4mm;
            font-size: 7.4pt;
            color: #6B5862;
            font-weight: 500;
        }
        .kpi-card.gold .kpi-sub { color: #F3E8EE; }

        /* Map Card */
        .map-card {
            background: #12060D;
            border: 1.5px solid #D4AF37;
            border-radius: 12px;
            padding: 3.4mm;
            box-shadow: 0 6px 18px rgba(18, 6, 13, 0.14);
        }
        .map-header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            margin-bottom: 2.2mm;
            padding: 0 1mm;
        }
        .map-title {
            color: #FDE68A;
            font-size: 8.2pt;
            font-weight: 800;
            letter-spacing: 1.5px;
            text-transform: uppercase;
        }
        .map-meta {
            color: #D8C8D1;
            font-size: 7.6pt;
            font-weight: 600;
        }
        .map-box {
            height: 62mm;
            width: 100%;
            overflow: hidden;
            border-radius: 8px;
        }

        /* Highlights Strip */
        .highlights-grid {
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 3.2mm;
            background: #FFFFFF;
            border: 1px solid #E8DDE3;
            border-radius: 10px;
            padding: 3.8mm 4.5mm;
        }
        .hl-item .hl-k {
            font-size: 6.4pt;
            font-weight: 700;
            letter-spacing: 1px;
            text-transform: uppercase;
            color: #8A717E;
            margin-bottom: 1mm;
        }
        .hl-item .hl-v {
            font-size: 10.5pt;
            font-weight: 800;
            color: #2D0619;
        }
        .hl-item .hl-s {
            font-size: 7.1pt;
            color: #6B5862;
            margin-top: 0.6mm;
        }

        /* Economy Bar Card */
        .econ-card {
            background: #FFFFFF;
            border: 1px solid #E8DDE3;
            border-radius: 10px;
            padding: 4.2mm 5mm;
        }
        .section-label {
            font-size: 8pt;
            font-weight: 800;
            letter-spacing: 1.5px;
            text-transform: uppercase;
            color: #5C0632;
            margin-bottom: 2.8mm;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }
        .section-label span.right {
            font-size: 7.5pt;
            letter-spacing: 0.4px;
            text-transform: none;
            color: #7A6370;
            font-weight: 600;
        }
        .stack-bar {
            height: 7.5mm;
            width: 100%;
            border-radius: 999px;
            overflow: hidden;
            display: flex;
            background: #EFE7EB;
        }
        .seg-first { background: linear-gradient(90deg, #D4AF37, #F1C94C); }
        .seg-biz { background: linear-gradient(90deg, #8A1538, #B8254D); }
        .seg-econ { background: linear-gradient(90deg, #1E7E34, #2FA049); }
        .legend-row {
            display: flex;
            gap: 6mm;
            margin-top: 2.6mm;
            flex-wrap: wrap;
        }
        .legend-pill {
            display: flex;
            align-items: center;
            gap: 1.8mm;
            font-size: 7.8pt;
            font-weight: 600;
            color: #362A31;
        }
        .dot {
            width: 2.8mm;
            height: 2.8mm;
            border-radius: 999px;
            display: inline-block;
        }

        /* Hero Footer */
        .hero-footer {
            position: relative;
            z-index: 6;
            background: #1B0913;
            color: #D9C9D2;
            padding: 3.8mm 13mm;
            font-size: 7.3pt;
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-top: 1px solid rgba(212,175,55,0.45);
        }
        .hero-footer strong { color: #FDE68A; letter-spacing: 0.7px; }

        /* Inner Page Header */
        .inner-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-bottom: 2px solid #8A1538;
            padding-bottom: 3mm;
            margin-bottom: 5.5mm;
        }
        .inner-header .left .kicker {
            font-size: 6.8pt;
            font-weight: 700;
            letter-spacing: 1.8px;
            text-transform: uppercase;
            color: #B08D3B;
        }
        .inner-header .left .title {
            font-size: 16pt;
            font-weight: 800;
            color: #5C0632;
        }
        .inner-header .right {
            text-align: right;
            font-size: 8.2pt;
            color: #6B5862;
            font-weight: 600;
        }
        .inner-header .right strong { color: #2D0619; font-size: 9.5pt; }

        /* Logbook Table */
        table.logbook {
            width: 100%;
            border-collapse: collapse;
            font-size: 7.6pt;
            background: #FFFFFF;
            border-radius: 8px;
            overflow: hidden;
            box-shadow: 0 2px 8px rgba(92, 6, 50, 0.05);
        }
        table.logbook thead { display: table-header-group; }
        table.logbook tr { page-break-inside: avoid; break-inside: avoid; }
        table.logbook th {
            background: #5C0632;
            color: #FDE68A;
            font-weight: 700;
            letter-spacing: 0.5px;
            text-transform: uppercase;
            font-size: 6.5pt;
            padding: 2.5mm 2.2mm;
            text-align: left;
            border-bottom: 1.5px solid #D4AF37;
        }
        table.logbook td {
            padding: 2.0mm 2.2mm;
            border-bottom: 1px solid #EFE7EB;
            color: #2A2025;
            vertical-align: middle;
        }
        table.logbook.compact {
            font-size: 6.9pt;
        }
        table.logbook.compact th {
            padding: 2.0mm 1.8mm;
            font-size: 6.1pt;
        }
        table.logbook.compact td {
            padding: 1.25mm 1.8mm;
            line-height: 1.2;
        }
        table.logbook.compact .badge {
            padding: 0.35mm 1.5mm;
            font-size: 5.9pt;
        }
        table.logbook tbody tr:nth-child(even) td { background: #FBF8F4; }
        table.logbook td.num, table.logbook th.num { text-align: right; }
        .badge {
            display: inline-block;
            padding: 0.6mm 2mm;
            border-radius: 999px;
            font-size: 6.4pt;
            font-weight: 800;
            letter-spacing: 0.3px;
            text-transform: uppercase;
        }
        .b-pic { background: #F3E4EC; color: #5C0632; }
        .b-cp { background: #E3EEFD; color: #1A56B0; }
        .b-first { background: #FEF3C7; color: #92600A; }
        .b-biz { background: #FCE7F3; color: #8A1538; }
        .b-econ { background: #DCFCE7; color: #166534; }
        .b-ferry { background: #ECE6EA; color: #6E5A65; }

        /* Shop Receipt Boarding-Pass Stub */
        .receipt-wrap {
            margin-top: 6mm;
            background: #FFFFFF;
            border: 1.8px dashed #C9A24B;
            border-radius: 14px;
            overflow: hidden;
            box-shadow: 0 5px 16px rgba(92, 6, 50, 0.07);
            page-break-inside: avoid;
            break-inside: avoid;
        }
        .receipt-head {
            position: relative;
            overflow: hidden;
            background: linear-gradient(120deg, #5C0632 0%, #8A1538 100%);
            color: #FFFFFF;
            padding: 5.2mm 6mm;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }
        .receipt-head-bg {
            position: absolute;
            inset: 0;
            width: 100%;
            height: 100%;
            object-fit: cover;
            opacity: 0.28;
        }
        .receipt-head-overlay {
            position: absolute;
            inset: 0;
            background: linear-gradient(100deg, rgba(45,6,25,0.88) 0%, rgba(92,6,50,0.78) 55%, rgba(18,6,13,0.92) 100%);
        }
        .receipt-head > *:not(.receipt-head-bg):not(.receipt-head-overlay) {
            position: relative;
            z-index: 2;
        }
        .receipt-head .r-title {
            font-size: 11.5pt;
            font-weight: 800;
            letter-spacing: 0.5px;
        }
        .receipt-head .r-sub {
            font-size: 7.4pt;
            color: #FDE68A;
            margin-top: 0.6mm;
            letter-spacing: 1px;
            text-transform: uppercase;
            font-weight: 700;
        }
        .receipt-body { padding: 5mm 6mm; }
        table.receipt-table {
            width: 100%;
            border-collapse: collapse;
            font-size: 8.3pt;
            margin-bottom: 4mm;
        }
        table.receipt-table th {
            text-align: left;
            font-size: 6.7pt;
            letter-spacing: 0.9px;
            text-transform: uppercase;
            color: #7A6370;
            padding: 1.8mm 1.5mm;
            border-bottom: 1.5px solid #E8DDE3;
        }
        table.receipt-table td {
            padding: 2.2mm 1.5mm;
            border-bottom: 1px dashed #E8DDE3;
            color: #24191F;
        }
        table.receipt-table th.num, table.receipt-table td.num { text-align: right; }
        .receipt-totals {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 3mm;
            background: #FAF6F0;
            border: 1px solid #E8DDE3;
            border-radius: 10px;
            padding: 3.6mm 4mm;
        }
        .rt-box .rt-k {
            font-size: 6.4pt;
            text-transform: uppercase;
            letter-spacing: 1px;
            color: #7A6370;
            font-weight: 700;
        }
        .rt-box .rt-v {
            font-size: 13pt;
            font-weight: 900;
            color: #5C0632;
            margin-top: 0.8mm;
        }
        .rt-box .rt-v.green { color: #166534; }
        .rt-box .rt-v.gold { color: #9A6B06; }

        .pirep-stamp {
            margin-top: 3.8mm;
            border: 1.2px solid #1E7E34;
            background: #F0FDF4;
            color: #166534;
            border-radius: 8px;
            padding: 2.6mm 4mm;
            font-size: 7.9pt;
            font-weight: 700;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }
        .note-box {
            margin-top: 3.4mm;
            border: 1px solid #E9C46A;
            background: #FFFBEB;
            color: #854D0E;
            border-radius: 8px;
            padding: 2.4mm 3.8mm;
            font-size: 7.4pt;
            font-weight: 600;
        }

        /* Economy Grid */
        .cookie-grid {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 3.2mm;
            margin-bottom: 4.5mm;
        }
        .ck-card {
            background: #FAF6F0;
            border: 1px solid #E8DDE3;
            border-radius: 9px;
            padding: 3.2mm 3.8mm;
        }
        .ck-card .ck-k { font-size: 6.5pt; text-transform: uppercase; letter-spacing: 0.9px; color: #7A6370; font-weight: 700; }
        .ck-card .ck-v { font-size: 13.5pt; font-weight: 800; color: #2D0619; margin-top: 0.8mm; }
        .ck-card .ck-s { font-size: 7pt; color: #7A6370; margin-top: 0.5mm; }

        /* Closing Signoff */
        .signoff {
            margin-top: 7mm;
            background: linear-gradient(135deg, #2D0619 0%, #5C0632 100%);
            border-radius: 12px;
            padding: 5.5mm 7mm;
            color: #FFFFFF;
            display: flex;
            justify-content: space-between;
            align-items: center;
            border: 1px solid #D4AF37;
            page-break-inside: avoid;
            break-inside: avoid;
        }
        .signoff h3 { font-size: 12pt; color: #FDE68A; margin-bottom: 1.2mm; }
        .signoff p { font-size: 8pt; color: #F3E8EE; line-height: 1.45; max-width: 125mm; }
        .signoff-emblem {
            width: 28mm;
            height: auto;
            max-height: 28mm;
            object-fit: contain;
            display: block;
            flex-shrink: 0;
        }
        .signoff p + p {
            margin-top: 2mm;
        }
        .signoff-milestones {
            display: flex;
            align-items: center;
            gap: 2mm;
            margin-top: 2.6mm;
            flex-wrap: wrap;
        }
        .ms-pill {
            background: rgba(212, 175, 55, 0.16);
            border: 1px solid rgba(253, 230, 138, 0.55);
            color: #FDE68A;
            font-size: 6.9pt;
            font-weight: 800;
            letter-spacing: 0.4px;
            padding: 0.8mm 2.5mm;
            border-radius: 999px;
        }
        .ms-pill.final {
            background: linear-gradient(90deg, #D4AF37 0%, #FDE68A 100%);
            color: #2D0619;
            border-color: #FDE68A;
            box-shadow: 0 0 10px rgba(253, 230, 138, 0.35);
        }
        .ms-arrow {
            color: #D4AF37;
            font-size: 8pt;
            font-weight: 900;
        }
        .signoff .seal img {
            width: 100%;
            height: 100%;
            object-fit: contain;
            display: block;
        }
        .page-footer-bar {
            margin-top: 5mm;
            border-top: 1px solid #E5D9DF;
            padding-top: 2.4mm;
            display: flex;
            justify-content: space-between;
            font-size: 7pt;
            color: #8A717E;
        }

        /* Yearbook Cover & Leaderboards */
        .lb-grid {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 4mm;
            margin-top: 4mm;
        }
        .lb-card {
            background: #FFFFFF;
            border: 1px solid #E8DDE3;
            border-top: 3px solid #D4AF37;
            border-radius: 10px;
            padding: 4mm;
        }
        .lb-card h4 {
            font-size: 7.5pt;
            text-transform: uppercase;
            letter-spacing: 1.2px;
            color: #5C0632;
            margin-bottom: 2.6mm;
        }
        .lb-row {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 1.5mm 0;
            border-bottom: 1px dashed #EFE7EB;
            font-size: 7.8pt;
        }
        .lb-row:last-child { border-bottom: none; }
        .lb-row .lb-val { font-weight: 800; color: #8A1538; }
        """

    def _build_pilot_hero_page_html(self, pilot: Dict[str, Any], va_summary: Dict[str, Any]) -> str:
        banner_uri = _file_uri(BANNER_PATH) if BANNER_PATH.is_file() else ""
        logo_uri = _file_uri(LOGO_WHITE_PATH) if LOGO_WHITE_PATH.is_file() else ""
        banner_img = f'<img class="hero-bg-img" src="{banner_uri}" alt="" />' if banner_uri else ""
        logo_img = f'<img class="hero-logo" src="{logo_uri}" alt="QRV" />' if logo_uri else "<strong>QATARI VIRTUAL</strong>"

        te = pilot["tickets_earned"]
        te_total = max(1, pilot["tickets_total"])
        f_pct = te["FIRST"] / te_total * 100
        b_pct = te["BUSINESS"] / te_total * 100
        e_pct = te["ECONOMY"] / te_total * 100

        svg_map = _render_svg_world_map(pilot["routes"], self._airport_coords, width=800, height=270)
        longest = pilot.get("longest_leg")
        longest_str = f"{longest['dep']} → {longest['arr']}" if longest else "-"
        longest_sub = f"{longest['distance_nm']:,} NM • {longest['arr_city']}" if longest else "—"

        hours_val = f"+{pilot['bonus_hours']}h" if pilot["bonus_hours"] > 0 else "0h"
        if pilot["filed_pirep_ids"]:
            hours_sub = "PIREP #" + ", #".join(str(x) for x in pilot["filed_pirep_ids"])
        elif pilot["bonus_hours"] > 0:
            hours_sub = "Pending filing"
        elif pilot.get("has_excluded_hour_test"):
            hours_sub = "Test hrs excluded"
        else:
            hours_sub = f"{pilot['cookies_balance']:,} Cookies left"

        avatar_url = _esc(pilot.get("avatar_url") or "")
        avatar_fallback = _esc(pilot.get("avatar_fallback") or "")
        avatar_html = (
            f'<div class="avatar-ring">'
            f'<img src="{avatar_url}" alt="" onerror="this.onerror=null;this.src=\'{avatar_fallback}\';" />'
            f'</div>'
        ) if avatar_url else ""

        return f"""
        <div class="page">
            <div class="hero-frame"></div>
            <div class="hero-header">
                {banner_img}
                <div class="hero-overlay"></div>
                <div class="hero-top-row">
                    {logo_img}
                    <div class="edition-badge">🎄 { _esc(va_summary['event_window']) }</div>
                </div>
                <div class="hero-title-block">
                    <div class="eyebrow">Christmas Operations 2026 • Official Event Recap</div>
                    <div class="hero-profile-row">
                        {avatar_html}
                        <div>
                            <div class="pilot-name">{_esc(pilot['name'])}</div>
                            <div class="pilot-callsign">{_esc(pilot['callsign'])} &nbsp;•&nbsp; {pilot['dest_count']} Destinations &nbsp;•&nbsp; {pilot['total_nm']:,} NM Flown</div>
                        </div>
                    </div>
                </div>
            </div>
            <div class="gold-divider"></div>

            <div class="hero-body">
                <div class="global-strip">
                    <div class="gs-item">
                        <div class="gs-k">Event Run</div>
                        <div class="gs-v">15 Days</div>
                        <div class="gs-s">15–29 Dec 2026</div>
                    </div>
                    <div class="gs-item">
                        <div class="gs-k">Community Flights</div>
                        <div class="gs-v">{va_summary['total_arrived_legs']:,} Legs</div>
                        <div class="gs-s">{va_summary['total_pilots']} Pilots • {va_summary['total_dispatches']} Dispatches</div>
                    </div>
                    <div class="gs-item">
                        <div class="gs-k">Destinations</div>
                        <div class="gs-v">{va_summary['total_destinations']} Airports</div>
                        <div class="gs-s">From Hub Doha (OTHH)</div>
                    </div>
                    <div class="gs-item">
                        <div class="gs-k">PAX Milestone</div>
                        <div class="gs-v">28,000+ PAX</div>
                        <div class="gs-s">5K → 7K → 20K → 28K!</div>
                    </div>
                    <div class="gs-item">
                        <div class="gs-k">Airline Distance</div>
                        <div class="gs-v">{va_summary['total_nm'] / 1000:,.0f}k NM</div>
                        <div class="gs-s">~{va_summary['earth_laps']}× Around Earth</div>
                    </div>
                </div>

                <div class="kpi-grid">
                    <div class="kpi-card">
                        <div class="kpi-label">Flights Arrived</div>
                        <div class="kpi-value">{pilot['total_legs']}</div>
                        <div class="kpi-sub">{pilot['pic_legs']} PIC • {pilot['cp_legs']} Co-pilot</div>
                    </div>
                    <div class="kpi-card">
                        <div class="kpi-label">Tickets Earned</div>
                        <div class="kpi-value">{pilot['tickets_total']:,}</div>
                        <div class="kpi-sub">F:{te['FIRST']:,} • B:{te['BUSINESS']:,} • E:{te['ECONOMY']:,}</div>
                    </div>
                    <div class="kpi-card">
                        <div class="kpi-label">Cookies Earned</div>
                        <div class="kpi-value">{pilot['cookies_total_earned']:,}</div>
                        <div class="kpi-sub">{pilot['cookies_from_exchanges']:,} exch • {pilot['cookies_from_drops']:,} drops</div>
                    </div>
                    <div class="kpi-card gold">
                        <div class="kpi-label">Bonus Hours</div>
                        <div class="kpi-value">{hours_val}</div>
                        <div class="kpi-sub">{_esc(hours_sub)}</div>
                    </div>
                </div>

                <div class="map-card">
                    <div class="map-header">
                        <div class="map-title">✦ Your Christmas Route Network</div>
                        <div class="map-meta">{len(pilot['routes'])} Unique Sectors • Hub: Doha (OTHH)</div>
                    </div>
                    <div class="map-box">{svg_map}</div>
                </div>

                <div class="highlights-grid">
                    <div class="hl-item">
                        <div class="hl-k">Passengers Carried</div>
                        <div class="hl-v">{pilot['total_pax']:,} PAX</div>
                        <div class="hl-s">Festive Return Legs</div>
                    </div>
                    <div class="hl-item">
                        <div class="hl-k">Longest Sector</div>
                        <div class="hl-v">{_esc(longest_str)}</div>
                        <div class="hl-s">{_esc(longest_sub)}</div>
                    </div>
                    <div class="hl-item">
                        <div class="hl-k">Favorite Class</div>
                        <div class="hl-v">{_esc(pilot['fav_class'])}</div>
                        <div class="hl-s">By Tickets Earned</div>
                    </div>
                    <div class="hl-item">
                        <div class="hl-k">Signature Jet</div>
                        <div class="hl-v">{_esc(pilot['most_flown_reg'])}</div>
                        <div class="hl-s">{pilot['most_flown_reg_count']} sector(s)</div>
                    </div>
                </div>

                <div class="econ-card">
                    <div class="section-label">
                        <span>Ticket Class Breakdown</span>
                        <span class="right">{pilot['shop_items_count']} shop item(s) • {pilot['cookies_spent']:,} Cookies spent • {pilot['cookies_balance']:,} left</span>
                    </div>
                    <div class="stack-bar">
                        <div class="seg-first" style="width:{f_pct:.2f}%"></div>
                        <div class="seg-biz" style="width:{b_pct:.2f}%"></div>
                        <div class="seg-econ" style="width:{e_pct:.2f}%"></div>
                    </div>
                    <div class="legend-row">
                        <div class="legend-pill"><span class="dot" style="background:#D4AF37;"></span>First Class (3×): <strong>{te['FIRST']:,}</strong></div>
                        <div class="legend-pill"><span class="dot" style="background:#8A1538;"></span>Business Class (2×): <strong>{te['BUSINESS']:,}</strong></div>
                        <div class="legend-pill"><span class="dot" style="background:#1E7E34;"></span>Economy Class (1×): <strong>{te['ECONOMY']:,}</strong></div>
                    </div>
                </div>
            </div>

            <div class="hero-footer">
                <div><strong>QATARI VIRTUAL</strong> • Christmas Operations 2026</div>
                <div>Generated {_esc(va_summary['generated_at'])} • Thank you for flying festive!</div>
            </div>
        </div>
        """

    def _build_receipt_block(self, pilot: Dict[str, Any]) -> str:
        tc = pilot["tickets_converted"]
        if pilot["shop_items"]:
            rows_html = ""
            for it in pilot["shop_items"]:
                hrs_txt = f"+{it['total_hours']} hrs" if it["total_hours"] > 0 else "—"
                if pilot.get("is_excluded_test_pilot") and it["unit_hours"] > 0:
                    hrs_txt = f"<span style='color:#9A6B06;'>Excluded (test)</span>"
                rows_html += (
                    f"<tr>"
                    f"<td><strong>{_esc(it['name'])}</strong></td>"
                    f"<td class='num'>{it['qty']}</td>"
                    f"<td class='num'>{it['unit_cost']:,}</td>"
                    f"<td class='num'><strong>{it['total_cost']:,}</strong></td>"
                    f"<td class='num'>{hrs_txt}</td>"
                    f"</tr>"
                )
        else:
            rows_html = (
                "<tr><td colspan='5' style='text-align:center;color:#7A6370;padding:4mm;'>"
                "No shop purchases recorded yet — your Cookies remain safely in your balance!"
                "</td></tr>"
            )

        pirep_banner = ""
        if pilot["bonus_hours"] > 0 and pilot["filed_pirep_ids"]:
            ids = ", ".join(f"#{pid}" for pid in pilot["filed_pirep_ids"])
            pirep_banner = (
                f"<div class='pirep-stamp'>"
                f"<span>✅ Bonus Hours PIREP Filed — OTHH → OTHH (Aircraft ROTW • ID 11 • No Multiplier)</span>"
                f"<span>+{pilot['bonus_hours']} hrs &nbsp;|&nbsp; PIREP {ids}</span>"
                f"</div>"
            )
        elif pilot["bonus_hours"] > 0:
            pirep_banner = (
                f"<div class='note-box'>"
                f"⏳ Bonus Hours Pending Filing: <strong>+{pilot['bonus_hours']} hrs</strong> (OTHH → OTHH • ROTW • No Multiplier)"
                f"</div>"
            )

        test_note = ""
        if pilot.get("has_excluded_hour_test") or pilot.get("test_rows_excluded", 0) > 0:
            test_note = (
                "<div class='note-box'>"
                "ℹ️ Staff testing transactions/hours detected on this account have been excluded from the official bonus-hour payout."
                "</div>"
            )

        shop_bg_uri = _file_uri(SHOP_BANNER_PATH) if SHOP_BANNER_PATH.is_file() else ""
        shop_bg_img = f'<img class="receipt-head-bg" src="{shop_bg_uri}" alt="" />' if shop_bg_uri else ""
        emblem_uri = _file_uri(EMBLEM_ORIGINAL_PATH) if EMBLEM_ORIGINAL_PATH.is_file() else ""
        emblem_html = f'<img class="signoff-emblem" src="{emblem_uri}" alt="QRV" />' if emblem_uri else ""

        return f"""
        <div class="receipt-wrap">
            <div class="receipt-head">
                {shop_bg_img}
                <div class="receipt-head-overlay"></div>
                <div>
                    <div class="r-title">Official Holiday Economy &amp; Shop Receipt</div>
                    <div class="r-sub">Christmas Operations 2026 &nbsp;•&nbsp; {EVENT_DATE_WINDOW} &nbsp;•&nbsp; {_esc(pilot['callsign'])}</div>
                </div>
                <div style="font-size:18pt;">🎁🍪</div>
            </div>
            <div class="receipt-body">
                <div class="cookie-grid">
                    <div class="ck-card">
                        <div class="ck-k">Tickets Converted</div>
                        <div class="ck-v">{pilot['tickets_converted_total']:,}</div>
                        <div class="ck-s">F:{tc['FIRST']:,} • B:{tc['BUSINESS']:,} • E:{tc['ECONOMY']:,}</div>
                    </div>
                    <div class="ck-card">
                        <div class="ck-k">Cookies from Exchanges</div>
                        <div class="ck-v">{pilot['cookies_from_exchanges']:,}</div>
                        <div class="ck-s">First 3× • Biz 2× • Econ 1×</div>
                    </div>
                    <div class="ck-card">
                        <div class="ck-k">Cookie Drops Claimed</div>
                        <div class="ck-v">{pilot['cookies_from_drops']:,}</div>
                        <div class="ck-s">{pilot['drop_count']} festive drop(s)</div>
                    </div>
                </div>

                <table class="receipt-table">
                    <thead>
                        <tr>
                            <th>Shop Item</th>
                            <th class="num">Qty</th>
                            <th class="num">Unit</th>
                            <th class="num">Total 🍪</th>
                            <th class="num">Bonus Hrs</th>
                        </tr>
                    </thead>
                    <tbody>{rows_html}</tbody>
                </table>

                <div class="receipt-totals">
                    <div class="rt-box">
                        <div class="rt-k">Total Spent</div>
                        <div class="rt-v">{pilot['cookies_spent']:,} 🍪</div>
                    </div>
                    <div class="rt-box">
                        <div class="rt-k">Cookies Left</div>
                        <div class="rt-v gold">{pilot['cookies_balance']:,} 🍪</div>
                    </div>
                    <div class="rt-box">
                        <div class="rt-k">Hours Awarded</div>
                        <div class="rt-v green">+{pilot['bonus_hours']} hrs</div>
                    </div>
                </div>

                {pirep_banner}
                {test_note}
            </div>
        </div>

        <div class="signoff">
            <div>
                <h3>Thank You for Christmas Operations 2026</h3>
                <p>
                    When we kicked off Christmas Operations on December 15, we honestly thought 5,000 passengers
                    would be a great run. Instead, you kept showing up, pushing us to raise the goal three times,
                    from 5K to 7K, past 20K, and all the way to 28,000. Every late-night departure, long-haul turn,
                    and landing back in Doha turned a festive event into a season we’ll genuinely remember.
                </p>
                <p>
                    Truly, thank you. Giving us your time during the holidays means far more than any number on
                    this card. Behind every milestone is a pilot who chose to be here, and we don’t take a single
                    flight or a single minute of it for granted. From all of us at Qatari Virtual, thank you for
                    turning this into a Christmas we’ll always be proud of.
                </p>
                <div class="signoff-milestones">
                    <span class="ms-pill">5K Goal</span>
                    <span class="ms-arrow">→</span>
                    <span class="ms-pill">7K Raised</span>
                    <span class="ms-arrow">→</span>
                    <span class="ms-pill">20K Smashed</span>
                    <span class="ms-arrow">→</span>
                    <span class="ms-pill final">28,000!</span>
                </div>
            </div>
            {emblem_html}
        </div>
        """

    def _build_pilot_inner_pages_html(self, pilot: Dict[str, Any], va_summary: Dict[str, Any]) -> str:
        # Build flight logbook rows
        compact = len(pilot["legs"]) > 18
        leg_rows = ""
        for idx, l in enumerate(pilot["legs"], start=1):
            role_cls = "b-pic" if l["role"] == "PIC" else "b-cp"
            cls_low = l["class_label"].lower()
            if "first" in cls_low:
                t_cls = "b-first"
            elif "business" in cls_low:
                t_cls = "b-biz"
            else:
                t_cls = "b-econ"
            class_badge = (
                f"<span class='badge {t_cls}'>{_esc(l['class_label'].replace(' Class',''))}</span>"
                if l["class_label"] != "-"
                else "<span class='badge b-ferry'>FERRY</span>"
            )
            pirep_txt = f"#{l['pirep_id']}" if l["pirep_id"] else "-"
            city_hint = _esc(l["arr_city"] if l["dep"] == HUB_ICAO else l["dep_city"])
            sector_html = (
                f"<strong>{_esc(l['dep'])} → {_esc(l['arr'])}</strong> "
                f"<span style='font-size:6.2pt;color:#7A6370;'>· {city_hint}</span>"
                if compact
                else f"<strong>{_esc(l['dep'])} → {_esc(l['arr'])}</strong><br/><span style='font-size:6.4pt;color:#7A6370;'>{city_hint}</span>"
            )
            leg_rows += (
                f"<tr>"
                f"<td>{idx}</td>"
                f"<td><strong>{_esc(l['dispatch_code'])}</strong> L{l['leg_number']}</td>"
                f"<td>{sector_html}</td>"
                f"<td>{_esc(l['registration'])}</td>"
                f"<td><span class='badge {role_cls}'>{_esc(l['role'])}</span></td>"
                f"<td>{class_badge}</td>"
                f"<td class='num'>{l['distance_nm']:,}</td>"
                f"<td class='num'>{l['pax']:,}</td>"
                f"<td class='num'><strong>{l['tickets']:,}</strong></td>"
                f"<td class='num'>{pirep_txt}</td>"
                f"</tr>"
            )

        receipt_block = self._build_receipt_block(pilot)
        combine_on_one_page = len(pilot["legs"]) <= 6
        tbl_cls = "logbook compact" if compact else "logbook"

        logbook_table = f"""
        <table class="{tbl_cls}">
            <thead>
                <tr>
                    <th>#</th>
                    <th>Dispatch</th>
                    <th>Sector</th>
                    <th>Reg</th>
                    <th>Role</th>
                    <th>Class</th>
                    <th class="num">NM</th>
                    <th class="num">PAX</th>
                    <th class="num">Tickets</th>
                    <th class="num">PIREP</th>
                </tr>
            </thead>
            <tbody>{leg_rows}</tbody>
        </table>
        """

        mini_av_url = _esc(pilot.get("avatar_url") or "")
        mini_av_fb = _esc(pilot.get("avatar_fallback") or "")
        right_badge = (
            f"<div class='inner-pilot-badge'>"
            f"<div><strong>{_esc(pilot['callsign'])}</strong><br/>{_esc(pilot['name'])}</div>"
            f"<img class='mini-avatar' src='{mini_av_url}' alt='' onerror=\"this.onerror=null;this.src='{mini_av_fb}';\" />"
            f"</div>"
            if mini_av_url
            else f"<div class='right'><strong>{_esc(pilot['callsign'])}</strong><br/>{_esc(pilot['name'])}</div>"
        )

        if combine_on_one_page:
            return f"""
            <div class="page-flow">
                <div class="inner-header">
                    <div class="left">
                        <div class="kicker">Christmas Operations 2026 • Flight Log &amp; Receipt</div>
                        <div class="title">Completed Dispatches &amp; Holiday Rewards</div>
                    </div>
                    {right_badge}
                </div>
                {logbook_table}
                {receipt_block}
                <div class="page-footer-bar">
                    <span>Qatari Virtual • Christmas Operations 2026 ({EVENT_DATE_WINDOW})</span>
                    <span>{_esc(pilot['callsign'])} • {pilot['total_legs']} Legs • +{pilot['bonus_hours']} Bonus Hrs</span>
                </div>
            </div>
            """

        return f"""
        <div class="page-flow">
            <div class="inner-header">
                <div class="left">
                    <div class="kicker">Christmas Operations 2026 • Complete Logbook</div>
                    <div class="title">All Arrived Dispatch Sectors ({pilot['total_legs']})</div>
                </div>
                {right_badge}
            </div>
            {logbook_table}
            <div class="page-footer-bar">
                <span>Qatari Virtual • Christmas Operations 2026 ({EVENT_DATE_WINDOW})</span>
                <span>Total Distance: {pilot['total_nm']:,} NM • PAX: {pilot['total_pax']:,} • Tickets: {pilot['tickets_total']:,}</span>
            </div>
        </div>
        <div class="page-flow">
            <div class="inner-header">
                <div class="left">
                    <div class="kicker">Christmas Operations 2026 • Economy &amp; Shop</div>
                    <div class="title">Cookie Conversions &amp; Shop Receipt</div>
                </div>
                {right_badge}
            </div>
            {receipt_block}
            <div class="page-footer-bar">
                <span>Qatari Virtual • Christmas Operations 2026 ({EVENT_DATE_WINDOW})</span>
                <span>Generated {_esc(va_summary['generated_at'])}</span>
            </div>
        </div>
        """

    def build_pilot_html(self, pilot: Dict[str, Any], va_summary: Dict[str, Any]) -> str:
        """Return full standalone HTML document for one pilot's Wrapped PDF."""
        body = self._build_pilot_hero_page_html(pilot, va_summary) + self._build_pilot_inner_pages_html(pilot, va_summary)
        return (
            "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8' />"
            f"<title>QRV Christmas 2026 Wrapped — {_esc(pilot['callsign'])}</title>"
            f"<style>{self._shared_css()}</style></head><body>{body}</body></html>"
        )

    def build_pilot_card_html(self, pilot: Dict[str, Any], va_summary: Dict[str, Any]) -> str:
        """Return single-page A4 HTML document specifically for crisp Page 1 PNG screenshot."""
        body = self._build_pilot_hero_page_html(pilot, va_summary)
        return (
            "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8' />"
            f"<title>QRV Card — {_esc(pilot['callsign'])}</title>"
            f"<style>{self._shared_css()}</style></head><body>{body}</body></html>"
        )

    def _build_yearbook_cover_html(self, va_summary: Dict[str, Any]) -> str:
        banner_uri = _file_uri(BANNER_PATH) if BANNER_PATH.is_file() else ""
        logo_uri = _file_uri(LOGO_WHITE_PATH) if LOGO_WHITE_PATH.is_file() else ""
        banner_img = f'<img class="hero-bg-img" src="{banner_uri}" alt="" />' if banner_uri else ""
        logo_img = f'<img class="hero-logo" src="{logo_uri}" alt="QRV" />' if logo_uri else "<strong>QATARI VIRTUAL</strong>"
        svg_map = _render_svg_world_map(va_summary["top_routes"], self._airport_coords, width=800, height=255)

        def lb_rows(items: List[Dict[str, Any]], key: str, suffix: str) -> str:
            return "".join(
                f"<div class='lb-row'><span>#{i} <strong>{_esc(p['callsign'])}</strong> ({_esc(p['name'])})</span>"
                f"<span class='lb-val'>{p[key]:,}{suffix}</span></div>"
                for i, p in enumerate(items, 1)
            )

        return f"""
        <div class="page">
            <div class="hero-frame"></div>
            <div class="hero-header" style="height:80mm;">
                {banner_img}
                <div class="hero-overlay"></div>
                <div class="hero-top-row">
                    {logo_img}
                    <div class="edition-badge">🎄 { _esc(va_summary['event_window']) } • Official Yearbook</div>
                </div>
                <div class="hero-title-block">
                    <div class="eyebrow">Qatari Virtual Airline • Community Edition</div>
                    <div class="pilot-name" style="font-size:31pt;">Christmas Operations 2026</div>
                    <div class="pilot-callsign">{va_summary['total_pilots']} Pilots &nbsp;•&nbsp; {va_summary['total_arrived_legs']} Arrived Legs &nbsp;•&nbsp; {va_summary['total_destinations']} Destinations &nbsp;•&nbsp; +{va_summary['total_bonus_hours']} Bonus Hours</div>
                </div>
            </div>
            <div class="gold-divider"></div>
            <div class="hero-body">
                <div class="kpi-grid">
                    <div class="kpi-card">
                        <div class="kpi-label">Arrived Legs</div>
                        <div class="kpi-value">{va_summary['total_arrived_legs']:,}</div>
                        <div class="kpi-sub">{va_summary['total_nm']:,} Total NM</div>
                    </div>
                    <div class="kpi-card">
                        <div class="kpi-label">Tickets Earned</div>
                        <div class="kpi-value">{va_summary['total_tickets']:,}</div>
                        <div class="kpi-sub">{va_summary['total_pax']:,} PAX carried</div>
                    </div>
                    <div class="kpi-card">
                        <div class="kpi-label">Cookies Spent</div>
                        <div class="kpi-value">{va_summary['total_cookies_spent']:,}</div>
                        <div class="kpi-sub">{va_summary['total_shop_items']} items claimed</div>
                    </div>
                    <div class="kpi-card gold">
                        <div class="kpi-label">Bonus Hours</div>
                        <div class="kpi-value">+{va_summary['total_bonus_hours']}h</div>
                        <div class="kpi-sub">{va_summary['total_cookies_left']:,} Cookies left</div>
                    </div>
                </div>

                <div class="map-card">
                    <div class="map-header">
                        <div class="map-title">✦ Airline-Wide Festive Route Network</div>
                        <div class="map-meta">{len(va_summary['top_routes'])} Active Routes from Doha (OTHH)</div>
                    </div>
                    <div class="map-box" style="height:64mm;">{svg_map}</div>
                </div>

                <div class="lb-grid">
                    <div class="lb-card">
                        <h4>✈ Most Dispatches</h4>
                        {lb_rows(va_summary['top_pilots_by_legs'], 'total_legs', ' legs')}
                    </div>
                    <div class="lb-card">
                        <h4>🎟 Most Tickets</h4>
                        {lb_rows(va_summary['top_pilots_by_tickets'], 'tickets_total', '')}
                    </div>
                    <div class="lb-card">
                        <h4>⏱ Shop Bonus Hours</h4>
                        {lb_rows(va_summary['top_pilots_by_hours'], 'bonus_hours', ' hrs')}
                    </div>
                </div>
            </div>
            <div class="hero-footer">
                <div><strong>QATARI VIRTUAL</strong> • Official Christmas 2026 Yearbook</div>
                <div>Generated {_esc(va_summary['generated_at'])}</div>
            </div>
        </div>
        """

    def build_yearbook_html(self, bundle: Dict[str, Any]) -> str:
        """Build complete VA Yearbook HTML containing cover + all pilots' Wrapped pages."""
        va = bundle["va_summary"]
        parts = [self._build_yearbook_cover_html(va)]
        for p in bundle["pilots"]:
            parts.append(self._build_pilot_hero_page_html(p, va))
            parts.append(self._build_pilot_inner_pages_html(p, va))
        return (
            "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8' />"
            "<title>QRV Christmas Operations 2026 — Official Yearbook</title>"
            f"<style>{self._shared_css()}</style></head><body>"
            + "".join(parts)
            + "</body></html>"
        )

    # ------------------------------------------------------------------
    # Headless Browser Execution (Sync helpers meant for asyncio.to_thread)
    # ------------------------------------------------------------------

    def _common_browser_flags(self) -> List[str]:
        return [
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-sync",
            "--no-first-run",
            "--mute-audio",
            "--enable-font-antialiasing",
            "--font-render-hinting=none",
        ]

    async def prefetch_avatars(self, pilots: List[Dict[str, Any]], timeout_secs: float = 4.0) -> int:
        """Asynchronously download IFC pilot avatars (with DiceBear fallback) into memory."""
        fetched = 0
        sem = asyncio.Semaphore(8)
        timeout = aiohttp.ClientTimeout(total=timeout_secs)
        headers = {"User-Agent": "Oryxie-ChristmasWrapped/1.0"}

        async def _fetch_one(session: aiohttp.ClientSession, pilot: Dict[str, Any]) -> None:
            nonlocal fetched
            if pilot.get("avatar_bytes"):
                fetched += 1
                return
            urls = [u for u in (pilot.get("avatar_url"), pilot.get("avatar_fallback")) if u]
            async with sem:
                for url in urls:
                    try:
                        async with session.get(url, headers=headers) as resp:
                            if resp.status == 200:
                                ctype = (resp.headers.get("Content-Type") or "").lower()
                                if "svg" in ctype:
                                    # Pillow cannot decode raw SVG; skip to monogram fallback.
                                    continue
                                data = await resp.read()
                                if data:
                                    pilot["avatar_bytes"] = data
                                    fetched += 1
                                    return
                    except Exception:
                        continue

        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                await asyncio.gather(*(_fetch_one(session, p) for p in pilots))
        except Exception as exc:
            logger.warning("[XMAS-WRAPPED] Avatar prefetch error (using monograms): %s", exc)
        logger.info("[XMAS-WRAPPED] Prefetched %s/%s pilot avatar(s).", fetched, len(pilots))
        return fetched

    def diagnose_environment(self, cache_dir: Optional[Path] = None) -> Dict[str, Any]:
        """Collect host/renderer/font/asset/cache diagnostics for PM2 startup & run logs."""
        reg_font, bold_font = _resolve_font_paths()
        target_cache = cache_dir or DEFAULT_CACHE_DIR
        cache_writable = False
        cache_err = None
        try:
            target_cache.mkdir(parents=True, exist_ok=True)
            probe = target_cache / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            cache_writable = True
        except Exception as exc:
            cache_err = str(exc)

        assets = {
            "christmas_operation_2026_banner.webp": BANNER_PATH.is_file(),
            "christmas_shop.webp": SHOP_BANNER_PATH.is_file(),
            "Qatar_virtual_logo_white.PNG": LOGO_WHITE_PATH.is_file(),
            "qrv_emblem_original.webp": EMBLEM_ORIGINAL_PATH.is_file(),
            "airport_database_processed.csv": AIRPORTS_CSV_PATH.is_file(),
            "christmas_2026_config.json": CONFIG_PATH.is_file(),
        }
        return {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "renderer": "pure-python (Pillow + fpdf2)",
            "browser_path": "not-required",
            "browser_version": "pure-python",
            "font_regular": reg_font,
            "font_bold": bold_font,
            "cache_dir": str(target_cache),
            "cache_writable": cache_writable,
            "cache_error": cache_err,
            "assets": assets,
            "missing_assets": [name for name, ok in assets.items() if not ok],
        }

    def _run_browser_print_pdf(self, html_path: Path, pdf_path: Path, browser: str) -> None:
        cmd = [
            browser,
            *self._common_browser_flags(),
            "--no-pdf-header-footer",
            "--print-to-pdf-no-header",
            f"--print-to-pdf={pdf_path}",
            html_path.resolve().as_uri(),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if res.returncode != 0 or not pdf_path.is_file() or pdf_path.stat().st_size == 0:
            logger.error(
                "[XMAS-WRAPPED] PDF render FAILED rc=%s browser=%s file=%s stdout=%r stderr=%r",
                res.returncode,
                browser,
                pdf_path.name,
                (res.stdout or "")[-400:],
                (res.stderr or "")[-600:],
            )
            raise WrappedRendererError(
                f"Headless PDF render failed (code {res.returncode}): {(res.stderr or res.stdout)[-400:]}"
            )

    def _run_browser_screenshot_png(self, html_path: Path, png_path: Path, browser: str) -> None:
        # A4 portrait 794x1123 CSS px with DPR 3 => ultra-crisp 2382x3369 (~300 DPI) PNG!
        cmd = [
            browser,
            *self._common_browser_flags(),
            "--hide-scrollbars",
            "--force-device-scale-factor=3",
            "--window-size=794,1123",
            f"--screenshot={png_path}",
            html_path.resolve().as_uri(),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if res.returncode != 0 or not png_path.is_file() or png_path.stat().st_size == 0:
            logger.error(
                "[XMAS-WRAPPED] PNG render FAILED rc=%s browser=%s file=%s stdout=%r stderr=%r",
                res.returncode,
                browser,
                png_path.name,
                (res.stdout or "")[-400:],
                (res.stderr or "")[-600:],
            )
            raise WrappedRendererError(
                f"Headless PNG render failed (code {res.returncode}): {(res.stderr or res.stdout)[-400:]}"
            )

    def get_pilot_cache_paths(self, callsign: str, cache_dir: Optional[Path] = None) -> Tuple[Path, Path]:
        base = cache_dir or DEFAULT_CACHE_DIR
        slug = _slug_filename(callsign)
        return base / f"{slug}.pdf", base / f"{slug}_card.png"

    def get_yearbook_cache_path(self, cache_dir: Optional[Path] = None) -> Path:
        base = cache_dir or DEFAULT_CACHE_DIR
        return base / "QRV_Christmas_2026_Yearbook.pdf"

    def render_pilot_assets_sync(
        self,
        pilot: Dict[str, Any],
        va_summary: Dict[str, Any],
        output_dir: Path,
        force: bool = True,
    ) -> Tuple[Path, Path]:
        """Synchronously render (pdf_path, png_path) via pure-Python Pillow + fpdf2."""
        output_dir.mkdir(parents=True, exist_ok=True)
        pdf_path, png_path = self.get_pilot_cache_paths(pilot["callsign"], output_dir)
        if not force and pdf_path.is_file() and pdf_path.stat().st_size > 0 and png_path.is_file() and png_path.stat().st_size > 0:
            return pdf_path, png_path

        t0 = _time.monotonic()
        logger.info("[XMAS-WRAPPED] Render START %s (%s legs) [pure-python]", pilot["callsign"], pilot["total_legs"])
        pages = render_pilot_pages(
            pilot=pilot,
            va_summary=va_summary,
            airport_coords=self._airport_coords,
            continents=WORLD_CONTINENTS,
            gc_fn=great_circle_points,
            hub_icao=HUB_ICAO,
            hub_coords=HUB_COORDS,
            banner_path=BANNER_PATH,
            logo_path=LOGO_WHITE_PATH,
            shop_banner_path=SHOP_BANNER_PATH,
            emblem_path=EMBLEM_ORIGINAL_PATH,
            avatar_bytes=pilot.get("avatar_bytes"),
        )
        # Save Page 1 PNG card + full multi-page PDF.
        pages[0].convert("RGB").save(str(png_path), format="PNG", optimize=True)
        save_pages_to_pdf(pages, pdf_path, jpeg_quality=90)

        logger.info(
            "[XMAS-WRAPPED] Render DONE %s in %.2fs | pages=%s pdf=%.2fMB png=%.2fMB",
            pilot["callsign"],
            _time.monotonic() - t0,
            len(pages),
            pdf_path.stat().st_size / (1024 * 1024),
            png_path.stat().st_size / (1024 * 1024),
        )
        return pdf_path, png_path

    def render_batch_sync(
        self,
        pilots: List[Dict[str, Any]],
        va_summary: Dict[str, Any],
        cache_dir: Optional[Path] = None,
        force: bool = False,
        max_workers: int = 3,
        on_progress: Optional[Any] = None,
    ) -> Tuple[Dict[str, Tuple[Path, Path]], List[str]]:
        """Render missing (or all when force=True) pilot PDFs/PNGs in parallel into cache."""
        out_dir = cache_dir or DEFAULT_CACHE_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        results: Dict[str, Tuple[Path, Path]] = {}
        errors: List[str] = []
        total = len(pilots)
        done = 0

        to_render: List[Dict[str, Any]] = []
        for p in pilots:
            pdf_p, png_p = self.get_pilot_cache_paths(p["callsign"], out_dir)
            if not force and pdf_p.is_file() and pdf_p.stat().st_size > 0 and png_p.is_file() and png_p.stat().st_size > 0:
                results[p["callsign"]] = (pdf_p, png_p)
                done += 1
                if on_progress:
                    on_progress(done, total, p["callsign"], True)
            else:
                to_render.append(p)

        if to_render:
            workers = max(1, min(4, int(max_workers)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(self.render_pilot_assets_sync, p, va_summary, out_dir, True): p["callsign"]
                    for p in to_render
                }
                for fut in as_completed(future_map):
                    cs = future_map[fut]
                    try:
                        results[cs] = fut.result()
                    except Exception as exc:
                        logger.exception("Batch render failed for %s", cs)
                        errors.append(f"{cs}: {exc}")
                    finally:
                        done += 1
                        if on_progress:
                            on_progress(done, total, cs, False)

        return results, errors

    def render_yearbook_pdf_sync(
        self,
        bundle: Dict[str, Any],
        output_dir: Path,
        force: bool = True,
    ) -> Path:
        """Synchronously render the full VA Yearbook PDF via pure-Python Pillow + fpdf2."""
        output_dir.mkdir(parents=True, exist_ok=True)
        pdf_path = self.get_yearbook_cache_path(output_dir)
        if not force and pdf_path.is_file() and pdf_path.stat().st_size > 0:
            return pdf_path

        t0 = _time.monotonic()
        va = bundle["va_summary"]
        logger.info("[XMAS-WRAPPED] Yearbook render START (%s pilots) [pure-python]", len(bundle["pilots"]))
        all_pages = [
            render_yearbook_cover_page(
                va_summary=va,
                airport_coords=self._airport_coords,
                continents=WORLD_CONTINENTS,
                gc_fn=great_circle_points,
                hub_icao=HUB_ICAO,
                hub_coords=HUB_COORDS,
                banner_path=BANNER_PATH,
                logo_path=LOGO_WHITE_PATH,
            )
        ]
        for p in bundle["pilots"]:
            all_pages.extend(
                render_pilot_pages(
                    pilot=p,
                    va_summary=va,
                    airport_coords=self._airport_coords,
                    continents=WORLD_CONTINENTS,
                    gc_fn=great_circle_points,
                    hub_icao=HUB_ICAO,
                    hub_coords=HUB_COORDS,
                    banner_path=BANNER_PATH,
                    logo_path=LOGO_WHITE_PATH,
                    shop_banner_path=SHOP_BANNER_PATH,
                    emblem_path=EMBLEM_ORIGINAL_PATH,
                    avatar_bytes=p.get("avatar_bytes"),
                )
            )
        save_pages_to_pdf(all_pages, pdf_path, jpeg_quality=72)
        logger.info(
            "[XMAS-WRAPPED] Yearbook render DONE in %.2fs | pages=%s size=%.2fMB",
            _time.monotonic() - t0,
            len(all_pages),
            pdf_path.stat().st_size / (1024 * 1024),
        )
        return pdf_path

    async def render_pilot_assets(
        self,
        pilot: Dict[str, Any],
        va_summary: Dict[str, Any],
        output_dir: Path,
        force: bool = True,
    ) -> Tuple[Path, Path]:
        """Async wrapper keeping the Discord event loop responsive."""
        return await asyncio.to_thread(self.render_pilot_assets_sync, pilot, va_summary, output_dir, force)

    async def render_batch(
        self,
        pilots: List[Dict[str, Any]],
        va_summary: Dict[str, Any],
        cache_dir: Optional[Path] = None,
        force: bool = False,
        max_workers: int = 3,
        on_progress: Optional[Any] = None,
    ) -> Tuple[Dict[str, Tuple[Path, Path]], List[str]]:
        """Async wrapper for parallel batch rendering into persistent cache."""
        return await asyncio.to_thread(
            self.render_batch_sync, pilots, va_summary, cache_dir, force, max_workers, on_progress
        )

    async def render_yearbook_pdf(
        self,
        bundle: Dict[str, Any],
        output_dir: Path,
        force: bool = True,
    ) -> Path:
        """Async wrapper keeping the Discord event loop responsive."""
        return await asyncio.to_thread(self.render_yearbook_pdf_sync, bundle, output_dir, force)
