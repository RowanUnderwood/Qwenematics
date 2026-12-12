"""Reimagine mode, offline: a fake window capture, stubbed Krea and Qwen. Plus winshot's pure helpers
and, on Windows, a real capture of a window we open ourselves."""
import asyncio
import io
import sys

import pytest
from PIL import Image
from sqlmodel import select

from harness import live_mode, reimagine_mode, winshot
from harness.core import HarnessError
from harness.db import models as m
from harness.llm import agent, roles
from test_image_only import harness, pipeline  # noqa: F401  (fixtures)
from test_mister import FakeLink, _png

WINDOW = {"hwnd": 4242, "title": "Big Movie - VLC media player", "exe": "vlc.exe"}


def _grab(color, size=(160, 90), black=False):
    return winshot.Grab(_png(color, size), size[0], size[1], black)


# ------------------------------------------------------------------ pure helpers
def test_trim_bars_crops_letterbox_but_not_dark_scenes():
    im = Image.new("RGB", (400, 300), (0, 0, 0))
    im.paste(Image.new("RGB", (400, 200), (120, 90, 60)), (0, 50))
    out = winshot.trim_bars(im)
    assert out.size == (400, 200)
    dark = Image.new("RGB", (400, 300), (5, 5, 5))
    dark.paste(Image.new("RGB", (40, 40), (200, 200, 200)), (180, 130))     # one lamp in a night scene
    assert winshot.trim_bars(dark).size == (400, 300)
    assert winshot.trim_bars(Image.new("RGB", (100, 100), (90, 90, 90))).size == (100, 100)


def test_crop_and_find():
    im = Image.new("RGB", (200, 100))
    assert winshot.apply_crop(im, {"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.5}).size == (100, 50)
    assert winshot.apply_crop(im, {"x": 0.9, "y": 0.9, "w": 0.9, "h": 0.9}).size == (200, 100)  # too small: ignored
    assert winshot.apply_crop(im, None) is im
    wins = [{"hwnd": 1, "exe": "vlc.exe", "title": "a"}, {"hwnd": 2, "exe": "chrome.exe", "title": "YouTube"}]
    assert winshot.find(wins, "chrome.exe", "YouTube")["hwnd"] == 2
    assert winshot.find(wins, "vlc.exe", "another film")["hwnd"] == 1          # titles change per video
    assert winshot.find(wins, None, None) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 capture")
def test_real_window_capture():
    import tkinter as tk
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.title("winshot test window")
    root.geometry("320x200+40+40")
    tk.Frame(root, bg="#d04020", width=320, height=200).pack()
    root.update()
    try:
        wins = winshot.list_windows()
        assert all(w["pid"] != __import__("os").getpid() for w in wins)        # our own windows are left out
        hwnd = int(root.wm_frame(), 16)
        g = winshot.capture(hwnd, trim=False)
        im = Image.open(io.BytesIO(g.png)).convert("RGB")
        assert not g.black and im.getpixel((im.width // 2, im.height // 2))[0] > 150
    finally:
        root.destroy()


# ------------------------------------------------------------------ the session
class FakeGrabs:
    def __init__(self, grabs):
        self.grabs = list(grabs)
        self.calls = []

    def __call__(self, hwnd, trim=True, crop=None):
        self.calls.append((hwnd, trim, crop))
        if not self.grabs:
            import time
            time.sleep(0.05)
            raise winshot.WinshotError("no more frames")
        return self.grabs.pop(0)


def test_reimagine_makes_images_with_continuity(pipeline, monkeypatch):
    async def go():
        p = pipeline
        h = p.h
        await h.create_project("Movie", image_only=True)
        flush = p.capture()
        described = []

        async def describe(llm, **kw):
            described.append(kw)
            return {"name": f"Moment {len(described)}", "prompt": "a scene", "caption": f"cap {len(described)}",
                    "tags": ["film"]}

        monkeypatch.setattr(roles, "describe_frame", describe)
        monkeypatch.setattr(live_mode, "IDLE_WAIT_S", 0)
        grabs = FakeGrabs([_grab((200, 0, 0)), _grab((0, 0, 200), (90, 160))])
        monkeypatch.setattr(winshot, "capture", grabs)
        await h.reimagine_start(WINDOW, "paint it", in_flight=1, crop={"x": 0, "y": 0, "w": 1, "h": 0.8})
        with pytest.raises(HarnessError, match="already running"):
            await h.reimagine_start(WINDOW, "x")
        with pytest.raises(HarnessError, match="already running"):
            await h.mister_start("m", "x")
        for _ in range(100):
            await asyncio.sleep(0.01)
            await flush()
            if h.reimagine_session.count >= 2:
                break
        sess = h.reimagine_session
        assert sess.count == 2 and grabs.calls[0] == (4242, True, {"x": 0, "y": 0, "w": 1, "h": 0.8})
        assert described[0]["program"] == "vlc" and described[0]["instructions"] == "paint it"
        assert described[0]["previous"] is None and described[1]["previous"] == "cap 1"
        with h.p().session() as s:
            refs = s.exec(select(m.Reference)).all()
            assert {r.collection for r in refs} == {sess.collection} and sess.collection.startswith("Reimagine vlc")
            assert all("reimagine" in r.tags for r in refs)
            v = s.get(m.RefVersion, refs[0].current_version_id)
            assert v.source == "reimagine"
            assert s.get(m.FileRec, v.params["source_file_id"]).owner_id == v.id
        state = agent.Director(h).project_state()
        assert "Moment 1" not in state                                           # streamed images stay out of context
        assert h.reimagine_prefs()["window"] == {"exe": "vlc.exe", "title": WINDOW["title"]}
        await h.reimagine_stop()
        assert sess.state == "stopped"
        await h.close_project()
    asyncio.run(go())


def test_reimagine_waits_out_black_frames_then_gives_up(pipeline, monkeypatch):
    async def go():
        h = pipeline.h
        await h.create_project("Dark", image_only=True)
        monkeypatch.setattr(reimagine_mode, "BLACK_WAIT_S", 0)
        monkeypatch.setattr(reimagine_mode, "BLACK_LIMIT", 3)
        monkeypatch.setattr(winshot, "capture", FakeGrabs([_grab((0, 0, 0), black=True)] * 5))
        await h.reimagine_start(WINDOW, "x", in_flight=1)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if h.reimagine_session.state == "error":
                break
        sess = h.reimagine_session
        assert sess.state == "error" and "DRM" in sess.error and sess.skipped == 2 and sess.count == 0
        await h.close_project()
    asyncio.run(go())


def test_reimagine_needs_an_image_only_project(harness):
    async def go():
        await harness.create_project("Film")
        with pytest.raises(HarnessError, match="image-only"):
            await harness.reimagine_start(WINDOW, "x")
        await harness.close_project()
    asyncio.run(go())
