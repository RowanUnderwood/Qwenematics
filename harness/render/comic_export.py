"""A comic as one shareable file: a PDF (every page at full size) or an MP4 slideshow for social sites.

Pages are the comic's current versions, already lettered. Outputs are regenerable derivatives,
written under cache/exports, never into the project.
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from . import caption

SIZES = {"feed": (1080, 1350), "story": (1080, 1920), "square": (1080, 1080), "source": None}
BG = (14, 14, 18)
MAX_EDGE = 1920                     # "source" size cap: social sites re-encode anything bigger
FPS = 30


def title_card(title: str, size: tuple[int, int]) -> Image.Image:
    im = Image.new("RGB", size, BG)
    w, h = size
    font = caption._font(max(24, w // 12))
    lines = caption.wrap(title.strip() or "Untitled comic", font, w * 0.8)
    asc, desc = font.getmetrics()
    lh = int((asc + desc) * 1.15)
    y = (h - lh * len(lines)) / 2
    d = ImageDraw.Draw(im)
    for line in lines:
        d.text(((w - font.getlength(line)) / 2, y), line, font=font, fill=(240, 236, 228))
        y += lh
    return im


def to_pdf(paths: list[Path], title: str, dest: Path, title_page: bool = True) -> Path:
    pages = [Image.open(p).convert("RGB") for p in paths]
    if title_page:
        pages.insert(0, title_card(title, pages[0].size))
    dest.parent.mkdir(parents=True, exist_ok=True)
    pages[0].save(dest, "PDF", save_all=True, append_images=pages[1:], resolution=150, quality=92, title=title)
    return dest


def _even(n: float) -> int:
    return max(2, int(round(n / 2)) * 2)


def frame_size(first: Path, size: tuple[int, int] | None) -> tuple[int, int]:
    if size:
        return _even(size[0]), _even(size[1])
    with Image.open(first) as im:
        w, h = im.size
    k = min(1.0, MAX_EDGE / max(w, h))
    return _even(w * k), _even(h * k)


def fit_frame(im: Image.Image, size: tuple[int, int]) -> Image.Image:
    """The page whole in the frame, over a blurred, darkened cover-fill of itself (no black bars)."""
    im = im.convert("RGB")
    W, H = size
    cover = max(W / im.width, H / im.height)
    bg = im.resize((max(1, round(im.width * cover)), max(1, round(im.height * cover))), Image.BILINEAR)
    bg = bg.crop(((bg.width - W) // 2, (bg.height - H) // 2, (bg.width - W) // 2 + W, (bg.height - H) // 2 + H))
    bg = ImageEnhance.Brightness(bg.filter(ImageFilter.GaussianBlur(max(W, H) / 40))).enhance(0.45)
    k = min(W / im.width, H / im.height)
    fg = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
    bg.paste(fg, ((W - fg.width) // 2, (H - fg.height) // 2))
    return bg


def to_mp4(paths: list[Path], title: str, dest: Path, size: tuple[int, int] | None = SIZES["feed"],
           hold_s: float = 4.0, fade_s: float = 0.6, title_card_on: bool = True) -> Path:
    hold_s = max(0.5, float(hold_s))
    fade_s = max(0.0, min(float(fade_s), hold_s / 2))
    W, H = frame_size(paths[0], size)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        frames = []
        if title_card_on:
            frames.append(Path(tmp) / "title.png")
            title_card(title, (W, H)).save(frames[-1])
        for i, p in enumerate(paths):
            frames.append(Path(tmp) / f"p{i:04d}.png")
            with Image.open(p) as im:
                fit_frame(im, (W, H)).save(frames[-1])
        n, dur = len(frames), hold_s + fade_s
        cmd = ["ffmpeg", "-v", "error", "-y"]
        for f in frames:
            cmd += ["-loop", "1", "-framerate", str(FPS), "-t", f"{dur:.3f}", "-i", str(f)]
        if n == 1:
            graph = "[0:v]format=yuv420p[v]"
        elif fade_s > 0:
            # Input k starts its fade at k*hold: each lasts hold+fade and overlaps the next by fade.
            parts, last = [], "[0:v]"
            for k in range(1, n):
                out = f"[x{k}]"
                parts.append(f"{last}[{k}:v]xfade=transition=fade:duration={fade_s:.3f}:offset={k * hold_s:.3f}{out}")
                last = out
            graph = ";".join(parts) + f";{last}format=yuv420p[v]"
        else:
            graph = "".join(f"[{k}:v]" for k in range(n)) + f"concat=n={n}:v=1:a=0,format=yuv420p[v]"
        cmd += ["-filter_complex", graph, "-map", "[v]", "-r", str(FPS), "-c:v", "libx264", "-preset", "medium",
                "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dest)]
        r = subprocess.run(cmd, capture_output=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError("ffmpeg export failed: " + r.stderr.decode("utf-8", "replace")[-800:])
    return dest
