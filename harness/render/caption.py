"""Comic text burned onto an image: narration boxes and speech balloons on a 3x3 grid.

Krea misspells long text, so comic captions and dialogue are drawn here instead. A captioned
image is always drawn from the clean original, so editing a caption never stacks text.
Boxes shrink to fit their words (lines balanced, no orphan word). "auto" placement is resolved
before drawing (Qwen looks at the panel; `quietest` is the fallback).
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageStat

from ..config import ROOT

# Reading order. "top"/"bottom" are the centre of their row (and the names older versions used).
POSITIONS = ("top-left", "top", "top-right", "left", "center", "right", "bottom-left", "bottom", "bottom-right")
AUTO = "auto"
ALIASES = {"top-center": "top", "bottom-center": "bottom", "middle": "center", "centre": "center",
           "middle-center": "center", "center-left": "left", "middle-left": "left",
           "center-right": "right", "middle-right": "right"}
STYLES = ("caption", "speech")
MAX_CHARS = 400
MAX_W = {"center": 0.62, "left": 0.42, "right": 0.42}     # box width cap, fraction of the image
MAX_H = 0.30
FONT_DIRS = (ROOT / "assets" / "fonts",)
FONT_FILES = (r"C:\Windows\Fonts\comicbd.ttf", r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\arial.ttf")
FILL = {"caption": (250, 228, 120), "speech": (255, 255, 255)}
INK = (12, 12, 12)


def canon(pos: str) -> str:
    p = str(pos or "").strip().lower().replace("_", "-").replace(" ", "-")
    return ALIASES.get(p, p)


def cell(pos: str) -> tuple[str, str]:
    """(row, column) of a position: row top/middle/bottom, column left/center/right."""
    i = POSITIONS.index(pos)
    return ("top", "middle", "bottom")[i // 3], ("left", "center", "right")[i % 3]


def font_path() -> str | None:
    """A .ttf/.otf dropped into assets/fonts wins; else Comic Sans Bold, else Arial."""
    for d in FONT_DIRS:
        for f in sorted(d.glob("*.[ot]tf")) if d.is_dir() else ():
            return str(f)
    return next((f for f in FONT_FILES if Path(f).is_file()), None)


def _font(size: int) -> ImageFont.ImageFont:
    p = font_path()
    return ImageFont.truetype(p, size) if p else ImageFont.load_default(size)


def wrap(text: str, font, width: float) -> list[str]:
    """Greedy word wrap; keeps the writer's own line breaks. A word wider than the box is split."""
    lines: list[str] = []
    for para in text.splitlines() or [""]:
        cur = ""
        for word in para.split():
            while font.getlength(word) > width and len(word) > 1:      # e.g. a long URL
                k = len(word)
                while k > 1 and font.getlength(word[:k]) > width:
                    k -= 1
                if cur:
                    lines.append(cur)
                    cur = ""
                lines.append(word[:k])
                word = word[k:]
            trial = f"{cur} {word}".strip()
            if font.getlength(trial) <= width or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        lines.append(cur)
    return lines


def normalize(boxes: list[dict]) -> list[dict]:
    """One box per position, in reading order; empty text removes it. Raises ValueError for bad input."""
    out: dict[str, dict] = {}
    for b in boxes:
        pos, style = canon(b.get("position") or "bottom"), b.get("style") or "caption"
        if pos not in POSITIONS:
            raise ValueError(f"position must be one of {POSITIONS}" + (" (resolve 'auto' first)" if pos == AUTO else ""))
        if style not in STYLES:
            raise ValueError(f"style must be one of {STYLES}")
        text = " ".join(str(b.get("text") or "").split(" ")).strip()
        if len(text) > MAX_CHARS:
            raise ValueError(f"text is {len(text)} characters; keep a box under {MAX_CHARS} (about 60 words)")
        if text:
            out[pos] = {"text": text, "position": pos, "style": style}
        else:
            out.pop(pos, None)
    return [out[p] for p in POSITIONS if p in out]


def _layout(text: str, w: int, h: int, col: str):
    """(font, lines, line height, pad): the largest font whose box fits the width and height
    caps, then the narrowest width that keeps the same number of lines, so lines are even."""
    maxw = w * MAX_W[col]
    size = max(14, w // 28)
    while True:
        font = _font(size)
        pad = max(8, size // 2)
        inner = maxw - 2 * pad
        lines = wrap(text, font, inner)
        asc, desc = font.getmetrics()
        lh = int((asc + desc) * 1.1)
        if lh * len(lines) + 2 * pad <= h * MAX_H or size <= 14:
            break
        size = int(size * 0.9)
    lo = min(inner, max(font.getlength(x) for x in text.split()) if text.split() else 1)
    hi, n = inner, len(lines)
    while hi - lo > 2:
        mid = (lo + hi) / 2
        if len(wrap(text, font, mid)) <= n:
            hi = mid
        else:
            lo = mid
    return font, wrap(text, font, hi), lh, pad


def geometry(size: tuple[int, int], box: dict) -> dict:
    """Where a box goes: rect, and for a balloon the tail (which points towards the picture's middle)."""
    w, h = size
    row, col = cell(box["position"])
    font, lines, lh, pad = _layout(box["text"], w, h, col)
    speech = box["style"] == "speech"
    bw = int(max(font.getlength(l) for l in lines) + 2 * pad + (pad if speech else 0))
    bh = int(lh * len(lines) + 2 * pad)
    margin = max(6, w // 60)
    tail = int(min(bh * 0.5, h * 0.07)) if speech else 0
    x0 = {"left": margin, "center": (w - bw) // 2, "right": w - margin - bw}[col]
    y0 = {"top": margin, "middle": (h - bh - tail) // 2, "bottom": h - margin - bh}[row]
    rect = (x0, y0, x0 + bw, y0 + bh)
    g = {"rect": rect, "font": font, "lines": lines, "lh": lh, "pad": pad, "speech": speech, "extent": rect}
    if speech:
        cx = x0 + bw // 2 + {"left": bw // 5, "center": 0, "right": -bw // 5}[col]
        lean = {"left": 1, "center": 0, "right": -1}[col] * bw // 10
        if row == "bottom":                     # tail points up into the picture
            g["tail"] = ((cx - font.size, rect[1]), (cx + font.size, rect[1]), (cx + lean, rect[1] - tail))
            g["extent"] = (rect[0], rect[1] - tail, rect[2], rect[3])
        else:                                   # top and middle rows: down
            g["tail"] = ((cx - font.size, rect[3]), (cx + font.size, rect[3]), (cx + lean, rect[3] + tail))
            g["extent"] = (rect[0], rect[1], rect[2], rect[3] + tail)
    return g


def _overlap(a, b, gap: int = 4) -> bool:
    return a[0] < b[2] + gap and b[0] < a[2] + gap and a[1] < b[3] + gap and b[1] < a[3] + gap


def free_positions(size: tuple[int, int], boxes: list[dict], new: dict) -> list[str]:
    """Positions where `new` fits without touching the existing boxes."""
    taken = [geometry(size, b)["extent"] for b in boxes]
    used = {b["position"] for b in boxes}
    return [p for p in POSITIONS if p not in used
            and not any(_overlap(geometry(size, {**new, "position": p})["extent"], t) for t in taken)]


def quietest(im: Image.Image, new: dict, options: list[str]) -> str:
    """Fallback placement: the option whose box would cover the least detail (edges + contrast)."""
    small = im.convert("L")
    scale = 320 / max(small.size)
    small = small.resize((max(1, int(small.width * scale)), max(1, int(small.height * scale))))
    edges = small.filter(ImageFilter.FIND_EDGES)

    def busy(p: str) -> float:
        x0, y0, x1, y1 = (int(v * scale) for v in geometry(im.size, {**new, "position": p})["extent"])
        crop = (max(0, x0), max(0, y0), max(x0 + 1, x1), max(y0 + 1, y1))
        return ImageStat.Stat(edges.crop(crop)).mean[0] + 0.5 * ImageStat.Stat(small.crop(crop)).stddev[0]
    return min(options, key=busy)


def draw_box(im: Image.Image, box: dict) -> None:
    d = ImageDraw.Draw(im)
    g = geometry(im.size, box)
    font, rect, pad = g["font"], g["rect"], g["pad"]
    border = max(2, im.width // 300)
    if g["speech"]:
        d.rounded_rectangle(rect, radius=min((rect[3] - rect[1]) // 2, font.size * 2),
                            fill=FILL["speech"], outline=INK, width=border)
        a, b, tip = g["tail"]
        inset = border if tip[1] > a[1] else -border          # cover the outline where the tail joins
        a, b = (a[0], a[1] - inset), (b[0], b[1] - inset)
        d.polygon([a, b, tip], fill=FILL["speech"])
        d.line([a, tip, b], fill=INK, width=border)
    else:
        d.rectangle(rect, fill=FILL["caption"], outline=INK, width=border)
    bw = rect[2] - rect[0]
    y = rect[1] + pad
    for line in g["lines"]:
        lx = rect[0] + (bw - font.getlength(line)) / 2 if g["speech"] else rect[0] + pad
        d.text((lx, y), line, font=font, fill=INK)
        y += g["lh"]


def caption_image(src: Path, dest: Path, boxes: list[dict]) -> Path:
    with Image.open(src) as im:
        im = im.convert("RGB")
        for b in normalize(boxes):
            draw_box(im, b)
        im.save(dest, "PNG")
    return dest
