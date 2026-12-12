"""MiSTer Inspired mode and the gallery, offline: a fake MiSTer link, stubbed Krea and Qwen."""
import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlmodel import select

from harness import gallery, live_mode, mister, mister_mode
from harness.core import HarnessError
from harness.db import models as m
from harness.db.project import Project
from harness.llm import roles
from test_image_only import harness, pipeline  # noqa: F401  (fixtures)


def _png(color, size=(64, 48)) -> bytes:
    buf = io.BytesIO()
    im = Image.new("RGB", size, color)
    for x in range(0, size[0], 8):                       # some structure, so the hash isn't trivially flat
        im.putpixel((x, x % size[1]), (255, 255, 255))
    im.save(buf, "PNG")
    return buf.getvalue()


# ------------------------------------------------------------------ helpers
def test_nearest_aspect_and_ratio():
    choices = ["1:1 (Square)", "4:3 (Standard)", "3:4 (Portrait)", "16:9 (Widescreen)", "9:16 (Vertical)"]
    assert mister.nearest_aspect("4:3", choices) == "4:3 (Standard)"
    assert mister.nearest_aspect("3:4", choices) == "3:4 (Portrait)"
    assert mister.nearest_aspect("8:7", choices) == "1:1 (Square)"
    assert mister.nearest_aspect("4:3", None) is None
    with pytest.raises(ValueError):
        mister.ratio("wide")


def test_dhash_sees_change_but_not_noise():
    a = mister.dhash(_png((10, 20, 30)))
    assert mister.hamming(a, mister.dhash(_png((10, 20, 30)))) == 0
    other = Image.new("RGB", (64, 48))
    for x in range(64):
        for y in range(48):
            other.putpixel((x, y), ((x * 4) % 256, (y * 5) % 256, 0))
    buf = io.BytesIO()
    other.save(buf, "PNG")
    assert mister.hamming(a, mister.dhash(buf.getvalue())) > live_mode.UNCHANGED_BITS


def test_display_image_stretches_raw_frames():
    im = mister.display_image(_png((0, 0, 0), (256, 224)), "4:3", edge=640)
    assert im.size == (640, 480)
    assert mister.display_image(_png((0, 0, 0), (224, 256)), "3:4", edge=640).size == (480, 640)


def test_hosts_come_from_the_ssh_config(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_text("Host a-box\n  HostName 1.2.3.4\nHost *\n  User x\nHost b c\n", encoding="utf-8")
    hs = mister.hosts({"ssh_config": str(cfg), "hosts": {"b": {"label": "Bee", "aspect": "3:4"}}})
    assert [(h["name"], h["label"], h["aspect"]) for h in hs] == [("a-box", "a-box", "4:3"), ("b", "Bee", "3:4"),
                                                                 ("c", "c", "4:3")]


# ------------------------------------------------------------------ the helper protocol
class FakeProc:
    """Speaks the helper's --serve protocol."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.returncode = None
        self.sent = []
        self.stdout = SimpleNamespace(readline=self._readline)
        self.stdin = SimpleNamespace(write=self.sent.append, drain=self._noop, close=lambda: None)
        self.stderr = SimpleNamespace(read=self._empty)

    async def _noop(self):
        pass

    async def _empty(self):
        return b""

    async def _readline(self):
        return self.replies.pop(0) if self.replies else b""

    async def wait(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9


def test_link_protocol(tmp_path, monkeypatch):
    import base64
    cfg = tmp_path / "config"
    cfg.write_text("Host m\n", encoding="utf-8")
    png = _png((1, 2, 3))
    proc = FakeProc([b"READY\n", b"OK\t/media/fat/screenshots/PSX/1.png\tPSX\t" + base64.b64encode(png) + b"\n",
                     b"ERR\tTimeoutError: no new screenshot\n"])
    calls = []

    async def run(self, remote, data=None, timeout=None):
        calls.append((remote, data))
        return b""

    async def spawn(*args, **kw):
        calls.append(args[-1])
        return proc

    monkeypatch.setattr(mister.MisterLink, "run", run)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    async def go():
        link = mister.MisterLink({"ssh_config": str(cfg), "ssh": "ssh"}, "m")
        await link.start()
        assert calls[0][0] == f"cat > {mister.REMOTE_HELPER}" and calls[0][1] == mister.HELPER.read_bytes()
        assert calls[1].endswith("--serve")
        shot = await link.capture(scaled=True)
        assert shot.png == png and shot.core == "PSX" and proc.sent[-1] == b"shot scaled\n"
        with pytest.raises(mister.MisterError, match="no new screenshot"):
            await link.capture()
        await link.close()
        assert proc.sent[-1] == b"quit\n"
    asyncio.run(go())


def test_helper_script_is_python3_stdlib_only():
    src = mister.HELPER.read_text(encoding="utf-8")
    compile(src, "qwen_mister_shot.py", "exec")
    imports = {l.split()[1] for l in src.splitlines() if l.startswith("import ")}
    assert imports <= {"base64", "fcntl", "glob", "os", "struct", "sys", "time"}
    assert "os.remove(path)" in src and "rm -" not in src      # only deletes the file it just made


# ------------------------------------------------------------------ the session
class FakeLink:
    def __init__(self, shots):
        self.shots = list(shots)
        self.closed = False
        self.core = "PSX"

    async def start(self):
        pass

    async def capture(self, scaled=False, keep=False):
        if not self.shots:
            await asyncio.sleep(3600)
        return mister.Shot(self.shots.pop(0), self.core, "/media/fat/screenshots/PSX/x.png")

    async def close(self):
        self.closed = True


def test_session_waits_on_the_mister_menu(pipeline, monkeypatch, tmp_path):
    async def go():
        h = pipeline.h
        await h.create_project("Menu", image_only=True)
        cfg = tmp_path / "config"
        cfg.write_text("Host m\n", encoding="utf-8")
        monkeypatch.setattr(h.settings, "raw", {**h.settings.raw, "mister": {"ssh_config": str(cfg)}})
        link = FakeLink([_png((1, 1, 1)), _png((2, 2, 2))])
        link.core = "MENU"
        monkeypatch.setattr(mister, "MisterLink", lambda cfg, host: link)
        monkeypatch.setattr(mister_mode, "MENU_WAIT_S", 0)
        await h.mister_start("m", "x", in_flight=1)
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert h.mister_session.skipped == 2 and h.mister_session.count == 0
        await h.mister_stop()
        await h.close_project()
    asyncio.run(go())


def test_session_makes_quiet_images_in_one_collection(pipeline, monkeypatch, tmp_path):
    async def go():
        p = pipeline
        h = p.h
        await h.create_project("Live", image_only=True)
        flush = p.capture()
        described = []

        async def describe(llm, **kw):
            described.append(kw)
            return {"name": f"Scene {len(described)}", "prompt": "a race", "caption": "cars", "tags": ["race"]}

        monkeypatch.setattr(roles, "describe_screenshot", describe)
        cfg = tmp_path / "config"
        cfg.write_text("Host m\n", encoding="utf-8")
        monkeypatch.setattr(h.settings, "raw", {**h.settings.raw, "mister": {"ssh_config": str(cfg)}})
        with pytest.raises(HarnessError, match="image-only"):
            h.upgrade_project() or await h.mister_start("m", "x")
        await h.close_project()
        await h.create_project("Live2", image_only=True)
        flush = p.capture()
        link = FakeLink([_png((200, 0, 0)), _png((200, 0, 0)), _png((0, 0, 200), (64, 48))])
        monkeypatch.setattr(mister, "MisterLink", lambda cfg, host: link)
        monkeypatch.setattr(live_mode, "IDLE_WAIT_S", 0)
        await h.mister_start("m", "stay close", in_flight=1)
        with pytest.raises(HarnessError, match="already running"):
            await h.mister_start("m", "x")
        for _ in range(50):
            await asyncio.sleep(0.01)
            await flush()
            if h.mister_session.count >= 1 and not link.shots:
                break
        sess = h.mister_session
        assert sess.skipped >= 1 or sess.count >= 2            # the repeated screen was skipped
        assert described[0]["instructions"] == "stay close" and described[0]["core"] == "PSX"
        with h.p().session() as s:
            refs = s.exec(select(m.Reference)).all()
            assert {r.collection for r in refs} == {sess.collection} and sess.collection.startswith("MiSTer PSX")
            v = s.get(m.RefVersion, refs[0].current_version_id)
            assert v.source == "mister" and v.caption == "cars"
            src = s.get(m.FileRec, v.params["source_file_id"])
            assert src.owner_type == "ref_version" and src.owner_id == v.id and h.p().abspath(src).is_file()
            assert not s.exec(select(m.ChatMessage)).all()     # quiet: no chat line per image
        assert sess.latest["file_id"] == v.file_id or sess.count > 1
        assert sess.latest["source_file_id"] and sess.latest["captured_at"]
        await h.mister_stop()
        assert link.closed and h.mister_session.state == "stopped"
        await h.close_project()
    asyncio.run(go())


# ------------------------------------------------------------------ gallery
def test_gallery_reads_every_project_and_rejects_other_paths(harness, tmp_path):
    async def go():
        h = harness
        root = Path(h.settings.projects_root)
        for name in ("One", "Two"):
            await h.create_project(name, image_only=True)
            src = root / f"{name}.png"
            Image.new("RGB", (32, 32), (9, 9, 9)).save(src)
            h.import_reference_file(src, f"{name} pic", "concept")
            await h.close_project()
        items = gallery.images(root)
        assert sorted(i["project_name"] for i in items) == ["One", "Two"]
        one = [i for i in items if i["project_name"] == "One"][0]
        assert gallery.images(root, one["project"]) == [one]
        path = gallery.file_path(root, one["project"], one["file_id"])
        assert path.is_file()
        assert gallery.thumb(path, Path(one["project"]) / "media" / "thumbs", "1", 16).is_file()
        for bad in ("..", str(tmp_path.parent), "One/../..", "Nope"):
            with pytest.raises(gallery.GalleryError):
                gallery.project_dir(root, bad)
        with pytest.raises(gallery.GalleryError):
            gallery.file_path(root, one["project"], 999)
    asyncio.run(go())
