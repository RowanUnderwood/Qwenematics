"""Comic export: PDF and MP4 slideshow. No GPU, no Qwen; the MP4 test needs ffmpeg."""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from harness.core import Harness, HarnessError
from harness.db import models as m
from harness.render import comic_export as cx
from test_image_only import harness  # noqa: F401  (fixture)


def _pages(tmp_path) -> list[Path]:
    out = []
    for i, (size, col) in enumerate([((400, 300), (200, 40, 40)), ((300, 400), (40, 200, 40)), ((320, 320), (40, 40, 200))]):
        out.append(tmp_path / f"p{i}.png")
        Image.new("RGB", size, col).save(out[-1])
    return out


def test_pdf_has_a_page_per_panel(tmp_path):
    pages = _pages(tmp_path)
    pdf = cx.to_pdf(pages, "Night run", tmp_path / "a.pdf")
    body = pdf.read_bytes()
    assert body.startswith(b"%PDF") and body.count(b"/Type /Page") - body.count(b"/Type /Pages") == 4
    pdf2 = cx.to_pdf(pages, "Night run", tmp_path / "b.pdf", title_page=False)
    assert pdf2.read_bytes().count(b"/Type /Page") - pdf2.read_bytes().count(b"/Type /Pages") == 3


def test_fit_frame_fills_the_frame(tmp_path):
    with Image.open(_pages(tmp_path)[0]) as im:
        f = cx.fit_frame(im, (1080, 1350))
    assert f.size == (1080, 1350)
    assert f.getpixel((540, 675))[0] > 150                       # the page sits in the middle
    assert sum(f.getpixel((540, 5))) > 0                          # blurred fill, not a black bar
    assert cx.frame_size(_pages(tmp_path)[1], None) == (300, 400)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg")
def test_mp4_duration_and_size(tmp_path):
    out = cx.to_mp4(_pages(tmp_path), "Night run", tmp_path / "a.mp4", (1080, 1350), hold_s=1.0, fade_s=0.3)
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration",
                        "-of", "json", str(out)], capture_output=True, text=True, check=True)
    info = json.loads(r.stdout)
    assert (info["streams"][0]["width"], info["streams"][0]["height"]) == (1080, 1350)
    assert abs(float(info["format"]["duration"]) - (4 * 1.0 + 0.3)) < 0.25      # title + 3 pages, one trailing fade


def test_export_refuses_empty_and_bad_format(harness, monkeypatch, tmp_path):
    monkeypatch.setattr(Harness, "EXPORT_DIR", tmp_path / "exports")

    async def go():
        h = harness
        await h.create_project("Comic", image_only=True)
        cid = h.comic_create("Empty")
        with pytest.raises(HarnessError, match="no pages"):
            h.comic_export(cid, "pdf")
        with pytest.raises(HarnessError, match="pdf or mp4"):
            h.comic_export(cid, "gif")
        src = Path(h.p().root) / "x.png"
        Image.new("RGB", (64, 48), (9, 9, 9)).save(src)
        vid = h.import_reference_file(src, "X", "concept")
        with h.p().session() as s:
            rid = s.get(m.RefVersion, vid).ref_id
        h.comic_add_pages(cid, [rid])
        path, name = h.comic_export(cid, "pdf")
        assert path.is_file() and name == "Empty.pdf"
        await h.close_project()
    asyncio.run(go())
