"""Static Best-30 image generator, ported from the pjskb30 web canvas renderer.

Import-light (PIL + numpy + stdlib) so it can run in the process pool. Pass picklable
inputs (dataclasses of plain fields, jacket bytes) and get back a PNG BytesIO.
"""

from __future__ import annotations

import io
import math
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFont

_LANCZOS = Image.Resampling.LANCZOS
_BILINEAR = Image.Resampling.BILINEAR

ASSETS = "data/assets/image_gen"
FONT_EB = f"{ASSETS}/rodinntlg_eb.otf"
FONT_DB = f"{ASSETS}/rodinntlg_db.otf"
FONT_M = f"{ASSETS}/rodinntlg_m.otf"

Clear = str  # "fc" | "ap"
Difficulty = str  # "easy"|"normal"|"hard"|"expert"|"master"|"append"


@dataclass
class Chart:
    id: str
    title: str
    title_original: str
    difficulty: Difficulty
    level: int
    is_plus: bool
    constant: float
    jacket: bytes | None = None


@dataclass
class Entry:
    chart: Chart
    clear: Clear
    rating: float
    rank: int
    custom: bool = False


@dataclass
class B30:
    size: int
    entries: list[Entry]
    rating: float
    custom: bool = False


@dataclass
class Options:
    card_style: str = "detailed"  # detailed | compact
    theme: str = "dark"  # dark | light
    orientation: str = "vertical"  # vertical | horizontal
    columns: int | None = None  # override; else grid default
    title_language: str = "translated"  # translated | original
    difficulty_text: str = "short"  # short | full
    badge_style: str = "icon"  # icon | tag
    badge_text: str = "show"  # show | hide
    game_title: str = "project-sekai"
    date_text: str = ""  # footer date; already formatted by the caller
    medal_ranks: bool = True
    show_rank: bool = True
    show_clear_badge: bool = True
    show_difficulty: bool = True
    show_base_constant: bool = True
    background: str = "theme"
    bg_color: str = "#1f1a2e"
    bg_from: str = "#0c2f36"
    bg_to: str = "#3a1340"
    bg_angle: float = 135.0
    scale: int = 2
    oversample: int = 2


SCALE = 2
PAD = 40
GAP = 18
MIN_WIDTH = 760
RATING_BLOCK = 300
FOOTER = 70
CARD_W = {"detailed": 440, "compact": 200}
CARD_H = {"detailed": 128, "compact": 200}
ICON_SIZES = {"detailed": 34, "compact": 40}
DETAILED_JACKET = CARD_H["detailed"] - 24

GRIDS: dict[int, dict[str, dict[str, list[int]]]] = {
    10: {
        "detailed": {"vertical": [2], "horizontal": []},
        "compact": {"vertical": [2], "horizontal": [5]},
    },
    30: {
        "detailed": {"vertical": [3], "horizontal": [5]},
        "compact": {"vertical": [3], "horizontal": [6, 5]},
    },
    50: {
        "detailed": {"vertical": [5], "horizontal": []},
        "compact": {"vertical": [5], "horizontal": [10]},
    },
}

GAME_TITLES = {
    "project-sekai": "PROJECT SEKAI",
    "colorful-stage": "HATSUNE MIKU: COLORFUL STAGE!",
    "colorfulstage": "ColorfulStage",
    "puroseka": "プロセカ",
    "japanese": "プロジェクトセカイ カラフルステージ！ feat. 初音ミク",
    "sekai-keikaku": "世界計畫",
    "traditional-chinese": "世界計畫繽紛舞台！ feat.初音未來",
    "simplified-chinese": "初音未来：缤纷舞台",
    "puroseka-korean": "프로세카",
    "korean": "프로젝트 세카이 컬러풀 스테이지! feat. 하츠네 미쿠",
}

DIFFICULTY_SHORT = {"hard": "HRD", "expert": "EX", "master": "MAS", "append": "APD"}
DIFFICULTY_LABEL = {
    "hard": "Hard",
    "expert": "Expert",
    "master": "Master",
    "append": "Append",
}
DIFFICULTY_COLORS: dict[str, tuple[str, str]] = {
    "hard": ("#ffaa00", "#ffaa00"),
    "expert": ("#ee4566", "#ee4566"),
    "master": ("#bb33ee", "#bb33ee"),
    "append": ("#ad8cff", "#ff8fd1"),
}
AP_COLORS = ("#ff8eff", "#00e3c7")
FC_COLOR = "#fe83fe"

PALETTES = {
    "dark": {
        "background": ("#16131f", "#221d33"),
        "card": "rgba(255,255,255,0.07)",
        "placeholder": "rgba(255,255,255,0.08)",
        "text": "#f4f1fb",
        "muted": "rgba(244,241,251,0.55)",
        "border": "rgba(255,255,255,0.16)",
        "panelBorder": "rgba(255,255,255,0.42)",
        "halo": "rgba(12,10,20,0.9)",
    },
    "light": {
        "background": ("#f6f3ff", "#e9f6f8"),
        "card": "rgba(255,255,255,0.85)",
        "placeholder": "rgba(30,20,60,0.07)",
        "text": "#1d1830",
        "muted": "rgba(29,24,48,0.55)",
        "border": "rgba(29,24,48,0.18)",
        "panelBorder": "rgba(29,24,48,0.38)",
        "halo": "rgba(255,255,255,0.95)",
    },
}

TAG_HEIGHT = 26
OUTLINE = "rgba(0,0,0,0.85)"
TEXT_OUTLINE = "rgba(0,0,0,0.6)"
ICON_GAP = 6
CUSTOM_LABEL = "CUSTOM"

ICON_OUTLINE = "#44445e"
ICON_HIGHLIGHT = "rgba(255,255,255,0.92)"
ICON_FILLS: dict[str, list[tuple[float, str]]] = {
    "fc": [
        (0, "#ffe2fb"),
        (0.15, "#ffd4f9"),
        (0.4, "#ffbcf9"),
        (0.55, "#ffabfb"),
        (0.75, "#ff99fd"),
        (1, "#ff84fb"),
    ],
    "ap": [
        (0, "#ffc4f8"),
        (0.15, "#fa9bf4"),
        (0.36, "#f49cf9"),
        (0.42, "#e69bfd"),
        (0.5, "#c3abfe"),
        (0.58, "#9bbfff"),
        (0.66, "#6fdbfc"),
        (0.75, "#30f1dc"),
        (0.85, "#00fcbb"),
        (1, "#00e2b9"),
    ],
}
ICON_SHADES = {"fc": ("#ff74ec", "#ff4fe2"), "ap": ("#1cc2ff", "#00d9b5")}

MEDALS_ON_DARK = [
    ("#ffe27a", "#d99a1c"),
    ("#ffffff", "#a9b3c4"),
    ("#f6b27e", "#b0602b"),
]
MEDALS_ON_LIGHT = [
    ("#e0a100", "#9a6a00"),
    ("#9aa3b1", "#59616f"),
    ("#cf8040", "#8a4a1c"),
]

SITE_NAME = "pjskb30.app"


_NAMED = {"white": (255, 255, 255, 255), "black": (0, 0, 0, 255)}


def _rgba(color: str) -> tuple[int, int, int, int]:
    if color in _NAMED:
        return _NAMED[color]
    color = color.strip()
    if color.startswith("#"):
        h = color[1:]
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
        a = int(h[6:8], 16) if len(h) >= 8 else 255
        return (r, g, b, a)
    m = re.match(r"rgba?\(([^)]+)\)", color)
    if m:
        parts = [p.strip() for p in m.group(1).split(",")]
        r, g, b = (int(float(p)) for p in parts[:3])
        a = int(float(parts[3]) * 255) if len(parts) > 3 else 255
        return (r, g, b, a)
    raise ValueError(f"bad color {color!r}")


def level_label(chart: Chart, short: bool) -> str:
    name = (DIFFICULTY_SHORT if short else DIFFICULTY_LABEL).get(
        chart.difficulty, chart.difficulty.upper()
    )
    plus = "+" if chart.is_plus else ""
    return f"{name} {chart.level}{plus}"


def chart_title(chart: Chart, language: str) -> str:
    return chart.title_original if language == "original" else chart.title


def resolve_columns(opts: Options, count: int) -> int:
    grids = GRIDS.get(count, GRIDS[30])
    orient = (
        opts.orientation if grids[opts.card_style][opts.orientation] else "vertical"
    )
    choices = grids[opts.card_style][orient]
    if opts.columns and opts.columns in choices:
        return opts.columns
    return choices[0]


class R:
    """Oversampled render surface; all draw calls take LOGICAL coordinates."""

    def __init__(self, logical_w: float, logical_h: float, s: float):
        self.s = s
        self.w = round(logical_w * s)
        self.h = round(logical_h * s)
        self.img = Image.new("RGBA", (self.w, self.h), (0, 0, 0, 255))
        self.d = ImageDraw.Draw(self.img)
        self._fonts: dict[tuple[int, int], ImageFont.FreeTypeFont] = {}
        self.tiles: dict[str, Image.Image] = {}

    def px(self, v: float) -> float:
        return v * self.s

    def font(self, weight: int, size: float) -> ImageFont.FreeTypeFont:
        key = (weight, round(size * self.s))
        f = self._fonts.get(key)
        if f is None:
            path = FONT_EB if weight >= 700 else FONT_DB if weight >= 600 else FONT_M
            f = ImageFont.truetype(path, round(size * self.s))
            self._fonts[key] = f
        return f

    def text_width(
        self, text: str, weight: int, size: float, spacing: float = 0
    ) -> float:
        f = self.font(weight, size)
        w = f.getlength(text)
        if spacing:
            w += spacing * self.s * max(len(text) - 1, 0)
        return w / self.s

    def round_rect(
        self,
        box: tuple[float, float, float, float],
        radius: float,
        *,
        fill: str | None = None,
        outline: str | None = None,
        width: float = 0,
    ) -> None:
        x, y, w, h = box
        s = self.s
        pad = math.ceil((width if outline else 0) * s) + 2
        layer, d, ox, oy = self._layer(x, y, w, h, pad)
        d.rounded_rectangle(
            [x * s - ox, y * s - oy, (x + w) * s - ox, (y + h) * s - oy],
            radius=radius * s,
            fill=_rgba(fill) if fill else None,
            outline=_rgba(outline) if outline else None,
            width=max(1, round(width * s)) if outline else 0,
        )
        self._composite(layer, ox, oy)

    def fill_rect(self, box: tuple[float, float, float, float], fill: str) -> None:
        x, y, w, h = box
        s = self.s
        layer, d, ox, oy = self._layer(x, y, w, h, 0)
        d.rectangle(
            [x * s - ox, y * s - oy, (x + w) * s - ox, (y + h) * s - oy],
            fill=_rgba(fill),
        )
        self._composite(layer, ox, oy)

    def _composite(self, layer: Image.Image, ox: float, oy: float) -> None:
        self.img.alpha_composite(layer, (round(ox), round(oy)))

    def _layer(self, x, y, w, h, pad=2):
        s = self.s
        ox = math.floor(x * s) - pad
        oy = math.floor(y * s) - pad
        rw = max(1, math.ceil((x + w) * s) + pad - ox)
        rh = max(1, math.ceil((y + h) * s) + pad - oy)
        layer = Image.new("RGBA", (rw, rh), (0, 0, 0, 0))
        return layer, ImageDraw.Draw(layer), ox, oy

    def _axis(self, p0, p1):
        return (p0[0] * self.s, p0[1] * self.s), (p1[0] * self.s, p1[1] * self.s)

    def _grad_region(
        self, w: int, h: int, ox: float, oy: float, p0, p1, stops
    ) -> Image.Image:
        x0, y0 = p0
        x1, y1 = p1
        dx, dy = x1 - x0, y1 - y0
        l2 = dx * dx + dy * dy or 1.0
        xs = np.arange(w, dtype=np.float32) + np.float32(ox)
        ys = (np.arange(h, dtype=np.float32) + np.float32(oy))[:, None]
        t = ((xs - x0) * dx + (ys - y0) * dy) / l2
        np.clip(t, 0.0, 1.0, out=t)
        offs = np.array([o for o, _ in stops], dtype=np.float32)
        cols = np.array([_rgba(c) for _, c in stops], dtype=np.float32)
        grid = np.linspace(0.0, 1.0, 256, dtype=np.float32)
        lut = np.empty((256, 4), dtype=np.uint8)
        for c in range(4):
            lut[:, c] = np.interp(grid, offs, cols[:, c]).astype(np.uint8)
        out = lut[(t * 255.0).astype(np.intp)]
        return Image.fromarray(out, "RGBA")

    def grad_round_rect(self, box, radius, p0, p1, two_or_stops) -> None:
        x, y, w, h = box
        s = self.s
        rw, rh = max(1, round(w * s)), max(1, round(h * s))
        ox, oy = x * s, y * s
        stops = _stops(two_or_stops)
        grad = self._grad_region(rw, rh, ox, oy, *self._axis(p0, p1), stops)
        mask = Image.new("L", (rw, rh), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            [0, 0, rw - 1, rh - 1], radius=radius * s, fill=255
        )
        grad.putalpha(ImageChops.multiply(grad.getchannel("A"), mask))
        self.img.alpha_composite(grad, (round(ox), round(oy)))

    def paste_jacket(self, chart, box, radius, placeholder, muted) -> None:
        x, y, w, h = box
        s = self.s
        rw, rh = max(1, round(w * s)), max(1, round(h * s))
        ox, oy = round(x * s), round(y * s)
        mask = Image.new("L", (rw, rh), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            [0, 0, rw - 1, rh - 1], radius=radius * s, fill=255
        )
        tile = self.tiles.get(chart.id)
        if tile is not None:
            if tile.size != (rw, rh):
                tile = tile.resize((rw, rh), _BILINEAR)
            content = tile.copy()
        else:
            content = Image.new("RGBA", (rw, rh), _rgba(placeholder))
        content.putalpha(ImageChops.multiply(content.getchannel("A"), mask))
        self.img.alpha_composite(content, (ox, oy))
        if tile is None:
            self.text("♪", x + w / 2, y + h / 2, 700, h * 0.4, muted, "mm")

    def text(
        self,
        s_text: str,
        x: float,
        y: float,
        weight: int,
        size: float,
        fill,
        anchor: str = "ls",
        *,
        spacing: float = 0,
        stroke: float = 0,
        stroke_fill: str | None = None,
    ) -> None:
        f = self.font(weight, size)
        sc = self.s
        sw = round(stroke * sc)
        if spacing:
            self._spaced(
                s_text, x, y, weight, size, fill, anchor, spacing, stroke, stroke_fill
            )
            return
        px, py = x * sc, y * sc
        is_grad = isinstance(fill, tuple) and fill and fill[0] == "grad"
        bbox = self.d.textbbox((px, py), s_text, font=f, anchor=anchor, stroke_width=sw)
        pad = 2
        ox = math.floor(bbox[0]) - pad
        oy = math.floor(bbox[1]) - pad
        rw = max(1, math.ceil(bbox[2]) - ox + pad)
        rh = max(1, math.ceil(bbox[3]) - oy + pad)
        layer = Image.new("RGBA", (rw, rh), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        if is_grad:
            if sw and stroke_fill:
                d.text(
                    (px - ox, py - oy),
                    s_text,
                    font=f,
                    fill=_rgba(stroke_fill),
                    anchor=anchor,
                    stroke_width=sw,
                    stroke_fill=_rgba(stroke_fill),
                )
            gmask = Image.new("L", (rw, rh), 0)
            ImageDraw.Draw(gmask).text(
                (px - ox, py - oy), s_text, font=f, fill=255, anchor=anchor
            )
            p0, p1, stops = fill[1], fill[2], _stops(fill[3])
            grad = self._grad_region(
                rw,
                rh,
                ox,
                oy,
                (p0[0] * sc, p0[1] * sc),
                (p1[0] * sc, p1[1] * sc),
                stops,
            )
            grad.putalpha(ImageChops.multiply(grad.getchannel("A"), gmask))
            layer.alpha_composite(grad)
        else:
            d.text(
                (px - ox, py - oy),
                s_text,
                font=f,
                fill=_rgba(fill),
                anchor=anchor,
                stroke_width=sw,
                stroke_fill=_rgba(stroke_fill) if stroke_fill else None,
            )
        self._composite(layer, ox, oy)

    def _spaced(
        self, text, x, y, weight, size, fill, anchor, spacing, stroke, stroke_fill
    ) -> None:
        f = self.font(weight, size)
        widths = [f.getlength(ch) / self.s for ch in text]
        total = sum(widths) + spacing * max(len(text) - 1, 0)
        cx = x
        if anchor[0] == "m":
            cx -= total / 2
        elif anchor[0] == "r":
            cx -= total
        va = anchor[1]
        for ch, wch in zip(text, widths):
            self.text(
                ch,
                cx,
                y,
                weight,
                size,
                fill,
                "l" + va,
                stroke=stroke,
                stroke_fill=stroke_fill,
            )
            cx += wch + spacing

    def polygon(self, pts, fill=None, outline=None, width=0) -> None:
        s = self.s
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        pad = math.ceil((width if outline else 0) * s) + 2
        ox = math.floor(min(xs) * s) - pad
        oy = math.floor(min(ys) * s) - pad
        rw = max(1, math.ceil(max(xs) * s) - ox + pad)
        rh = max(1, math.ceil(max(ys) * s) - oy + pad)
        layer = Image.new("RGBA", (rw, rh), (0, 0, 0, 0))
        ImageDraw.Draw(layer).polygon(
            [(p[0] * s - ox, p[1] * s - oy) for p in pts],
            fill=_rgba(fill) if fill else None,
            outline=_rgba(outline) if outline else None,
            width=max(1, round(width * s)) if outline else 1,
        )
        self._composite(layer, ox, oy)

    def line(self, pts, fill, width, joint=None) -> None:
        s = self.s
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        pad = math.ceil(width * s) + 2
        ox = math.floor(min(xs) * s) - pad
        oy = math.floor(min(ys) * s) - pad
        rw = max(1, math.ceil(max(xs) * s) - ox + pad)
        rh = max(1, math.ceil(max(ys) * s) - oy + pad)
        layer = Image.new("RGBA", (rw, rh), (0, 0, 0, 0))
        ImageDraw.Draw(layer).line(
            [(p[0] * s - ox, p[1] * s - oy) for p in pts],
            fill=_rgba(fill),
            width=max(1, round(width * s)),
            joint=joint,
        )
        self._composite(layer, ox, oy)

    def fill_gradient_full(self, p0, p1, stops) -> None:
        s = self.s
        k = 8
        fw = max(1, -(-self.w // k))
        fh = max(1, -(-self.h // k))
        ax0 = (p0[0] * s / k, p0[1] * s / k)
        ax1 = (p1[0] * s / k, p1[1] * s / k)
        small = self._grad_region(fw, fh, 0.0, 0.0, ax0, ax1, _stops(stops))
        self.img.alpha_composite(small.resize((self.w, self.h), _BILINEAR), (0, 0))

    def result(self, out_scale: float) -> Image.Image:
        factor = self.s / out_scale
        rounded = round(factor)
        if rounded >= 1 and abs(factor - rounded) < 1e-6:
            img = self.img.reduce(rounded) if rounded > 1 else self.img
        else:
            target = (
                round(self.w / self.s * out_scale),
                round(self.h / self.s * out_scale),
            )
            img = self.img.resize(target, _LANCZOS)
        return img.convert("RGB")


def _stops(v):
    if (
        isinstance(v, (list, tuple))
        and v
        and isinstance(v[0], (list, tuple))
        and len(v[0]) == 2
        and not isinstance(v[0][0], str)
    ):
        return list(v)
    return [(0.0, v[0]), (1.0, v[1])]


def _cover(im: Image.Image, w: int, h: int) -> Image.Image:
    sw, sh = im.size
    scale = max(w / sw, h / sh)
    nw, nh = max(1, round(sw * scale)), max(1, round(sh * scale))
    im = im.resize((nw, nh), _BILINEAR)
    left, top = (nw - w) // 2, (nh - h) // 2
    return im.crop((left, top, left + w, top + h))


def _decode_jackets(entries: list[Entry], size: int) -> dict[str, Image.Image]:
    items = [(e.chart.id, e.chart.jacket) for e in entries if e.chart.jacket]
    if not items:
        return {}

    def decode(item: tuple[str, bytes]) -> tuple[str, Image.Image | None]:
        cid, data = item
        try:
            return cid, _cover(Image.open(io.BytesIO(data)).convert("RGBA"), size, size)
        except Exception:
            return cid, None

    tiles: dict[str, Image.Image] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(items))) as ex:
        for cid, img in ex.map(decode, items):
            if img is not None:
                tiles[cid] = img
    return tiles


def _fill_round(r: R, box, radius, fill) -> None:
    """fill is a colour string or a gradient tuple (p0, p1, stops)."""
    if isinstance(fill, str):
        r.round_rect(box, radius, fill=fill)
    else:
        p0, p1, stops = fill
        r.grad_round_rect(box, radius, p0, p1, stops)


def _text_fill(fill):
    """Adapt a colour/gradient fill to the r.text protocol."""
    return fill if isinstance(fill, str) else ("grad", fill[0], fill[1], fill[2])


def _pill(r: R, text, x, y, fill, align) -> float:
    w = r.text_width(text, 700, 15) + 18
    left = x if align == "left" else x - w
    _fill_round(r, (left, y, w, 26), 13, fill)
    r.text(text, left + w / 2, y + 13.5, 700, 15, "#ffffff", "mm")
    return w


def _custom_tag(r: R, x, middle, align, height, fill, color) -> None:
    w = r.text_width(CUSTOM_LABEL, 800, round(height * 0.62), spacing=1) + height * 0.7
    left = x if align == "left" else x - w
    r.round_rect((left, middle - height / 2, w, height), height / 2, fill=fill)
    r.text(
        CUSTOM_LABEL,
        left + w / 2 + 0.5,
        middle + 1,
        800,
        round(height * 0.62),
        color,
        "mm",
        spacing=1,
    )


def _clear_label(entry: Entry) -> str:
    return "AP" if entry.clear == "ap" else "FC"


def _clear_fill(entry: Entry, x, y, w):
    if entry.clear == "ap":
        return ((x, y), (x + w, y + TAG_HEIGHT), [(0, AP_COLORS[0]), (1, AP_COLORS[1])])
    return FC_COLOR


def _clear_badge_width(r: R, opts: Options, entry: Entry) -> float:
    show = opts.badge_text == "show"
    if opts.badge_style == "tag":
        if not show:
            return TAG_HEIGHT
        return r.text_width(_clear_label(entry), 700, 15) + 18
    icon = ICON_SIZES[opts.card_style]
    if show:
        return icon + ICON_GAP + r.text_width(_clear_label(entry), 800, 17)
    return icon


def _draw_clear_badge(
    r: R, opts: Options, entry: Entry, right: float, y: float
) -> None:
    show = opts.badge_text == "show"
    compact = opts.card_style == "compact"
    width = _clear_badge_width(r, opts, entry)
    bx = right - width
    if opts.badge_style == "tag":
        r.round_rect(
            (bx, y, width, TAG_HEIGHT), TAG_HEIGHT / 2, outline=OUTLINE, width=4
        )
        if show:
            _pill(
                r,
                _clear_label(entry),
                right,
                y,
                _clear_fill(entry, right - 44, y, 44),
                "right",
            )
        else:
            _fill_round(
                r,
                (bx, y, TAG_HEIGHT, TAG_HEIGHT),
                TAG_HEIGHT / 2,
                _clear_fill(entry, right - TAG_HEIGHT, y, TAG_HEIGHT),
            )
        return

    size = ICON_SIZES[opts.card_style]
    icon = "star" if entry.chart.difficulty == "append" else "diamond"
    icon_y = y + TAG_HEIGHT / 2 - size / 2
    _draw_clear_icon(r, entry.clear, icon, right - size, icon_y, size)
    if not show:
        return
    text_right = right - size - ICON_GAP
    tw = r.text_width(_clear_label(entry), 800, 17)
    text_y = y + TAG_HEIGHT / 2 + 1
    r.text(
        _clear_label(entry),
        text_right,
        text_y,
        800,
        17,
        _text_fill(_clear_fill(entry, text_right - tw, y, tw)),
        "rm",
        stroke=(5 if compact else 4) / 2,
        stroke_fill=OUTLINE if compact else TEXT_OUTLINE,
    )


def _difficulty_pill(r: R, opts: Options, entry: Entry, x, y, align) -> float:
    frm, to = DIFFICULTY_COLORS[entry.chart.difficulty]
    label = level_label(entry.chart, opts.difficulty_text == "short")
    if frm == to:
        return _pill(r, label, x, y, frm, align)
    return _pill(
        r, label, x, y, ((x - 90, y), (x + 90, y + 26), [(0, frm), (1, to)]), align
    )


def _quad(p0, p1, p2, n=10):
    pts = []
    for i in range(n + 1):
        t = i / n
        mt = 1 - t
        x = mt * mt * p0[0] + 2 * mt * t * p1[0] + t * t * p2[0]
        y = mt * mt * p0[1] + 2 * mt * t * p1[1] + t * t * p2[1]
        pts.append((x, y))
    return pts


def _icon_geometry(shape, x, y, size):
    cx, cy = x + size / 2, y + size / 2
    if shape == "diamond":
        rr = size * 0.37
        body = [(cx, cy - rr), (cx + rr, cy), (cx, cy + rr), (cx - rr, cy)]
        highlights = [([(cx - rr, cy), (cx, cy - rr)], size * 0.08)]
        shade = [(cx - rr, cy), (cx, cy + rr), (cx + rr, cy)]
        return body, highlights, shade, size * 0.18, cy - rr, cy + rr
    r = size * 0.32
    notch = size * 0.09
    side = size * 0.08
    l, t, rt, b = cx - r, cy - r, cx + r, cy + r
    body = (
        [(l, t), (cx, t + notch), (rt, t)]
        + _quad((rt, t), (rt - side * 2, cy), (rt, b))
        + [(cx, b - notch), (l, b)]
        + _quad((l, b), (l + side * 2, cy), (l, t))
    )
    top_edge = [(l, t), (cx, t + notch), (rt, t)]
    left_edge = _quad((l + side, cy), (l + side, (cy + b) / 2), (l, b))
    shade = [(l, b), (cx, b - notch), (rt, b)]
    return (
        body,
        [(top_edge, size * 0.11), (left_edge, size * 0.08)],
        shade,
        size * 0.22,
        t,
        b,
    )


def _draw_clear_icon(r: R, clear, shape, x, y, size) -> None:
    body, highlights, shade, outline, top, bottom = _icon_geometry(shape, x, y, size)
    r.polygon(body, fill=ICON_OUTLINE, outline=ICON_OUTLINE, width=outline)
    s = r.s
    xs = [p[0] for p in body]
    ys = [p[1] for p in body]
    minx, miny = min(xs), min(ys)
    maxx, maxy = max(xs), max(ys)
    rw = max(1, round((maxx - minx) * s) + 2)
    rh = max(1, round((maxy - miny) * s) + 2)
    ox, oy = minx * s - 1, miny * s - 1
    stops = ICON_FILLS[clear]
    grad = r._grad_region(rw, rh, ox, oy, (0, top * s), (0, bottom * s), stops)
    mask = Image.new("L", (rw, rh), 0)
    ImageDraw.Draw(mask).polygon(
        [(p[0] * s - ox, p[1] * s - oy) for p in body], fill=255
    )
    grad.putalpha(ImageChops.multiply(grad.getchannel("A"), mask))
    r.img.alpha_composite(grad, (round(ox), round(oy)))
    overlay = Image.new("RGBA", (rw, rh), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    sh_from, sh_to = ICON_SHADES[clear]
    shade_color = tuple((a + b) // 2 for a, b in zip(_rgba(sh_from), _rgba(sh_to)))
    od.line(
        [(p[0] * s - ox, p[1] * s - oy) for p in shade],
        fill=shade_color,
        width=max(1, round(size * 0.15 * s)),
        joint="curve",
    )
    for path, w in highlights:
        od.line(
            [(p[0] * s - ox, p[1] * s - oy) for p in path],
            fill=_rgba(ICON_HIGHLIGHT),
            width=max(1, round(w * s)),
            joint="curve",
        )
    overlay.putalpha(ImageChops.multiply(overlay.getchannel("A"), mask))
    r.img.alpha_composite(overlay, (round(ox), round(oy)))


def _rank_fill(opts: Options, rank, top, height):
    on_light = opts.theme == "light" and opts.card_style == "detailed"
    medals = MEDALS_ON_LIGHT if on_light else MEDALS_ON_DARK
    if rank < 1 or rank > 3 or not opts.medal_ranks:
        return None
    frm, to = medals[rank - 1]
    return ("grad", (0, top), (0, top + height), [(0, frm), (1, to)])


def _draw_detailed_card(r: R, opts: Options, pal, entry: Entry, x, y) -> None:
    w, h = CARD_W["detailed"], CARD_H["detailed"]
    chart = entry.chart
    jacket = DETAILED_JACKET
    r.round_rect((x, y, w, h), 18, fill=pal["card"])
    _stroke_clear(r, entry, x, y, w, h, 18, 2)
    r.paste_jacket(
        chart, (x + 12, y + 12, jacket, jacket), 12, pal["placeholder"], pal["muted"]
    )

    tx = x + 12 + jacket + 16
    right = x + w - 14
    title_width = right - tx

    if opts.show_rank:
        rf = _rank_fill(opts, entry.rank, y + 16, 18)
        r.text(
            f"#{entry.rank}",
            tx,
            y + 31,
            800 if entry.rank <= 3 and opts.medal_ranks else 700,
            17,
            rf or pal["muted"],
            "ls",
        )
    beside_badge = (
        title_width - _clear_badge_width(r, opts, entry) - 10
        if not opts.show_rank and opts.show_clear_badge
        else title_width
    )
    if opts.show_clear_badge:
        _draw_clear_badge(r, opts, entry, right, y + 12)

    title = chart_title(chart, opts.title_language)
    title_top = 58 if opts.show_rank else 36
    for n, line in enumerate(_wrap(r, title, 700, 20, [beside_badge, title_width])):
        r.text(line, tx, y + title_top + n * 23, 700, 20, pal["text"], "ls")

    pill_y = y + h - 38
    pill_width = (
        (_difficulty_pill(r, opts, entry, tx, pill_y, "left") + 8)
        if opts.show_difficulty
        else 0
    )
    if entry.custom:
        _custom_tag(
            r,
            tx + pill_width,
            pill_y + 13,
            "left",
            18,
            pal["text"],
            pal["background"][0],
        )

    r.text(f"{entry.rating:.1f}", right, pill_y + 14, 800, 24, pal["text"], "rm")
    if entry.clear == "fc" and opts.show_base_constant:
        rw = r.text_width(f"{entry.rating:.1f}", 800, 24)
        r.text(
            f"({chart.constant:.1f})",
            right - rw - 8,
            pill_y + 15,
            600,
            15,
            pal["muted"],
            "rm",
        )


def _draw_compact_card(r: R, opts: Options, pal, entry: Entry, x, y) -> None:
    w, h = CARD_W["compact"], CARD_H["compact"]
    chart = entry.chart
    r.paste_jacket(chart, (x, y, w, h), 16, pal["placeholder"], pal["muted"])

    s = r.s
    cw, ch = round(w * s), round(h * s)
    rw, rh = cw, round(78 * s)
    shade = r._grad_region(
        rw, rh, 0, 0, (0, 0), (0, rh), [(0, "rgba(0,0,0,0)"), (1, "rgba(0,0,0,0.82)")]
    )
    clip = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(clip).rounded_rectangle(
        [0, 0, cw - 1, ch - 1], radius=16 * s, fill=255
    )
    botmask = clip.crop((0, ch - rh, cw, ch))
    shade.putalpha(ImageChops.multiply(shade.getchannel("A"), botmask))
    r.img.alpha_composite(shade, (round(x * s), round((y + h - 78) * s)))

    _stroke_clear(r, entry, x, y, w, h, 16, 3)

    if opts.show_rank:
        label = f"#{entry.rank}"
        lw = r.text_width(label, 700, 15) + 16
        r.round_rect((x + 10, y + 10, lw, 26), 13, fill="rgba(0,0,0,0.82)")
        rf = _rank_fill(opts, entry.rank, y + 15, 17)
        r.text(label, x + 10 + lw / 2, y + 23.5, 700, 15, rf or "#ffffff", "mm")
    if opts.show_clear_badge:
        _draw_clear_badge(r, opts, entry, x + w - 10, y + 10)

    r.text(
        f"{entry.rating:.1f}",
        x + 12,
        y + h - 14,
        800,
        26,
        "#ffffff",
        "ls",
        stroke=3,
        stroke_fill=OUTLINE,
    )
    if entry.clear == "fc" and opts.show_base_constant:
        r.text(
            f"({chart.constant:.1f})",
            x + 12,
            y + h - 44,
            700,
            15,
            "rgba(255,255,255,0.9)",
            "ls",
            stroke=2.5,
            stroke_fill=OUTLINE,
        )
    if opts.show_difficulty:
        _difficulty_pill(r, opts, entry, x + w - 10, y + h - 40, "right")
    if entry.custom:
        _custom_tag(
            r,
            x + w - 10,
            (y + h - 54) if opts.show_difficulty else (y + h - 27),
            "right",
            18,
            "rgba(0,0,0,0.82)",
            "#ffffff",
        )


def _stroke_clear(r: R, entry: Entry, x, y, w, h, radius, width) -> None:
    if entry.clear == "ap":
        s = r.s
        rw, rh = round(w * s), round(h * s)
        grad = r._grad_region(
            rw, rh, 0, 0, (0, 0), (rw, rh), [(0, AP_COLORS[0]), (1, AP_COLORS[1])]
        )
        ring = Image.new("L", (rw, rh), 0)
        dd = ImageDraw.Draw(ring)
        lw = max(1, round((width + 1) * s))
        dd.rounded_rectangle(
            [lw / 2, lw / 2, rw - 1 - lw / 2, rh - 1 - lw / 2],
            radius=radius * s,
            outline=255,
            width=lw,
        )
        grad.putalpha(ImageChops.multiply(grad.getchannel("A"), ring))
        r.img.alpha_composite(grad, (round(x * s), round(y * s)))
    else:
        r.round_rect((x, y, w, h), radius, outline=FC_COLOR, width=width)


def _draw_empty_card(r: R, pal, index, x, y, w, h) -> None:
    _dashed_round_rect(r, (x + 1, y + 1, w - 2, h - 2), 18, pal["border"], 2, 8, 8)
    r.text(f"#{index + 1}", x + w / 2, y + h / 2, 700, 22, pal["muted"], "mm")


def _dashed_round_rect(r: R, box, radius, color, width, dash, gap) -> None:
    x, y, w, h = box
    edges = [
        ((x + radius, y), (x + w - radius, y)),
        ((x + w, y + radius), (x + w, y + h - radius)),
        ((x + w - radius, y + h), (x + radius, y + h)),
        ((x, y + h - radius), (x, y + radius)),
    ]
    for (x0, y0), (x1, y1) in edges:
        length = math.hypot(x1 - x0, y1 - y0)
        if length <= 0:
            continue
        ux, uy = (x1 - x0) / length, (y1 - y0) / length
        d = 0.0
        while d < length:
            seg = min(dash, length - d)
            r.line(
                [
                    (x0 + ux * d, y0 + uy * d),
                    (x0 + ux * (d + seg), y0 + uy * (d + seg)),
                ],
                color,
                width,
            )
            d += dash + gap
    s = r.s
    for cx, cy, a0, a1 in [
        (x + radius, y + radius, 180, 270),
        (x + w - radius, y + radius, 270, 360),
        (x + w - radius, y + h - radius, 0, 90),
        (x + radius, y + h - radius, 90, 180),
    ]:
        r.d.arc(
            [
                (cx - radius) * s,
                (cy - radius) * s,
                (cx + radius) * s,
                (cy + radius) * s,
            ],
            a0,
            a1,
            fill=_rgba(color),
            width=max(1, round(width * s)),
        )


def _draw_background(r: R, opts: Options, pal, width, height) -> None:
    if opts.background == "solid":
        r.fill_rect((0, 0, width, height), opts.bg_color)
        return
    if opts.background == "gradient":
        rad = math.radians(opts.bg_angle)
        dx, dy = math.sin(rad), -math.cos(rad)
        half = (abs(width * dx) + abs(height * dy)) / 2
        p0 = (width / 2 - dx * half, height / 2 - dy * half)
        p1 = (width / 2 + dx * half, height / 2 + dy * half)
        r.fill_gradient_full(p0, p1, [(0, opts.bg_from), (1, opts.bg_to)])
        return
    frm, to = pal["background"]
    r.fill_gradient_full((0, 0), (width, height), [(0, frm), (1, to)])


def _halo(pal, opts):
    return None if opts.background == "theme" else pal["halo"]


def _draw_header(r: R, opts: Options, b30: B30, pal, width) -> None:
    game_title = GAME_TITLES.get(opts.game_title, opts.game_title)
    title_width = width - PAD * 2 - RATING_BLOCK
    headline = PAD + 92
    halo = _halo(pal, opts)

    label = _wrap(r, game_title, 700, 24, [title_width], spacing=4)[0]
    _halo_text(r, halo, label, PAD, PAD + 24, 700, 24, pal["muted"], "ls", spacing=4)
    _halo_text(r, halo, f"BEST {b30.size}", PAD, headline, 800, 68, pal["text"], "ls")

    _halo_text(
        r,
        halo,
        "RATING",
        width - PAD - 4,
        PAD + 24,
        700,
        24,
        pal["muted"],
        "rs",
        spacing=4,
    )
    label_width = r.text_width("RATING", 700, 24, spacing=4)
    if b30.custom:
        _custom_tag(
            r,
            width - PAD - 4 - label_width - 10,
            PAD + 15,
            "right",
            22,
            pal["text"],
            pal["background"][0],
        )
    text = f"{b30.rating:.2f}"
    fill = (
        "grad",
        (width - PAD - 260, PAD + 20),
        (width - PAD, PAD + 100),
        [(0, AP_COLORS[0]), (1, AP_COLORS[1])],
    )
    if halo:
        _halo_text(r, halo, text, width - PAD, headline, 800, 76, pal["text"], "rs")
    r.text(text, width - PAD, headline, 800, 76, fill, "rs")


def _draw_footer(r: R, opts: Options, pal, width, height) -> None:
    halo = _halo(pal, opts)
    _halo_text(r, halo, SITE_NAME, PAD, height - 27, 600, 24, pal["muted"], "ls")
    if opts.date_text:
        _halo_text(
            r,
            halo,
            opts.date_text,
            width - PAD,
            height - 27,
            600,
            24,
            pal["muted"],
            "rs",
        )


def _halo_text(r: R, halo, text, x, y, weight, size, fill, anchor, spacing=0) -> None:
    if halo:
        r.text(
            text,
            x,
            y,
            weight,
            size,
            halo,
            anchor,
            spacing=spacing,
            stroke=3,
            stroke_fill=halo,
        )
    r.text(text, x, y, weight, size, fill, anchor, spacing=spacing)


def _break_lines(r: R, text, weight, size, width_of, spacing=0) -> list[str]:
    lines: list[str] = []
    line = ""
    for ch in text:
        cand = line + ch
        if not line or r.text_width(cand, weight, size, spacing) <= width_of(
            len(lines)
        ):
            line = cand
            continue
        space = line.rfind(" ")
        if ch != " " and space > 0:
            lines.append(line[:space])
            line = line[space + 1 :] + ch
        else:
            lines.append(line.rstrip())
            line = "" if ch == " " else ch
    if line:
        lines.append(line)
    return lines


def _wrap(r: R, text, weight, size, widths, spacing=0) -> list[str]:
    def width_of(n):
        return widths[min(n, len(widths) - 1)]

    lines = _break_lines(r, text, weight, size, width_of, spacing)
    if len(lines) <= len(widths):
        return lines
    last = len(widths) - 1
    kept = lines[: len(widths)]
    chars = list(kept[last])
    while chars and r.text_width(
        "".join(chars) + "…", weight, size, spacing
    ) > width_of(last):
        chars = chars[:-1]
    kept[last] = "".join(chars).rstrip() + "…"
    return kept


def render_best30(b30: B30, opts: Options | None = None) -> Image.Image:
    opts = opts or Options()
    pal = PALETTES[opts.theme]
    card_w, card_h = CARD_W[opts.card_style], CARD_H[opts.card_style]
    columns = resolve_columns(opts, b30.size)
    rows = math.ceil(b30.size / columns)
    grid_w = columns * card_w + (columns - 1) * GAP
    grid_h = rows * card_h + (rows - 1) * GAP
    width = max(grid_w + PAD * 2, MIN_WIDTH)
    grid_left = PAD + (width - PAD * 2 - grid_w) / 2
    top = PAD + 120
    grid_top = top
    height = top + grid_h + FOOTER

    s = opts.scale * opts.oversample
    r = R(width, height, s)
    jacket_dim = DETAILED_JACKET if opts.card_style == "detailed" else card_w
    r.tiles = _decode_jackets(b30.entries[: b30.size], round(jacket_dim * s))
    _draw_background(r, opts, pal, width, height)
    _draw_header(r, opts, b30, pal, width)

    for i in range(b30.size):
        col = i % columns
        row = i // columns
        x = grid_left + col * (card_w + GAP)
        y = grid_top + row * (card_h + GAP)
        entry = b30.entries[i] if i < len(b30.entries) else None
        if entry is None:
            _draw_empty_card(r, pal, i, x, y, card_w, card_h)
        elif opts.card_style == "compact":
            _draw_compact_card(r, opts, pal, entry, x, y)
        else:
            _draw_detailed_card(r, opts, pal, entry, x, y)

    _draw_footer(r, opts, pal, width, height)
    return r.result(opts.scale)


def render_best30_png(b30: B30, opts: Options | None = None) -> io.BytesIO:
    out = io.BytesIO()
    render_best30(b30, opts).save(out, "PNG", compress_level=1)
    out.seek(0)
    return out


def render_best30_bytes(b30: B30, opts: Options | None = None) -> bytes:
    out = io.BytesIO()
    render_best30(b30, opts).save(out, "PNG", compress_level=1)
    return out.getvalue()
