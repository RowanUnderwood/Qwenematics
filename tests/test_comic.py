"""Comics, burned-in text, the collection column and its migration. No GPU, no Qwen."""
import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from PIL import Image
from sqlmodel import select

from harness.core import HarnessError
from harness.db import deps
from harness.db import models as m
from harness.db.project import Project, add_missing_columns
from harness.llm.tools import IMAGE_TOOL_NAMES, TOOLS, ToolBox, tools_for
from harness.render import caption
from test_image_only import harness, pipeline  # noqa: F401  (fixtures)


def _run_local(h):
    """Run local-lane jobs inline when `flush` is awaited."""
    work = []
    h.queue.submit = lambda kind, lane, fn, payload=None: work.append(fn) or len(work)
    ctx = type("Ctx", (), {"job_id": 1, "progress": lambda *a, **k: None, "check": lambda *a: None})()

    async def flush():
        jobs, work[:] = list(work), []
        for fn in jobs:
            await fn(ctx)
    return flush


def _image(h, name="Page", color=(40, 80, 120)) -> int:
    src = Path(h.p().root) / f"{name}.png"
    Image.new("RGB", (400, 300), color).save(src)
    vid = h.import_reference_file(src, name, "concept", "a page")
    with h.p().session() as s:
        return s.get(m.RefVersion, vid).ref_id


def _current(h, ref_id) -> m.RefVersion:
    with h.p().session() as s:
        return s.get(m.RefVersion, s.get(m.Reference, ref_id).current_version_id)


# ------------------------------------------------------------------ caption renderer
def test_wrap_and_normalize():
    font = caption._font(20)
    lines = caption.wrap("one two three four five six seven eight nine ten", font, 120)
    assert len(lines) > 1 and all(font.getlength(l) <= 120 for l in lines)
    assert caption.wrap("x" * 200, font, 80)                        # a word wider than the box is split
    boxes = caption.normalize([{"text": "a", "position": "top"}, {"text": "b", "position": "top", "style": "speech"},
                               {"text": "c", "position": "bottom"}, {"text": "", "position": "bottom"}])
    assert boxes == [{"text": "b", "position": "top", "style": "speech"}]
    with pytest.raises(ValueError):
        caption.normalize([{"text": "a", "position": "side"}])
    with pytest.raises(ValueError):
        caption.normalize([{"text": "a", "position": "auto"}])         # resolved before drawing
    assert caption.normalize([{"text": "a", "position": "Middle"}, {"text": "b", "position": "top_left"}]) == [
        {"text": "b", "position": "top-left", "style": "caption"}, {"text": "a", "position": "center", "style": "caption"}]
    with pytest.raises(ValueError):
        caption.normalize([{"text": "w " * 300}])


def test_boxes_fit_their_words_and_sit_in_their_cell():
    size = (1800, 800)
    short = caption.geometry(size, {"text": "RUN.", "position": "top-left", "style": "caption"})["rect"]
    assert short[0] < 60 and short[1] < 60 and short[2] - short[0] < 400        # shrinks to the word, not the panel
    long = caption.geometry(size, {"text": "Three miles home. In a blizzard. Just me and the snow.",
                                   "position": "top-right", "style": "caption"})
    r = long["rect"]
    assert r[2] > 1740 and r[2] - r[0] <= 1800 * 0.42 + 1 and len(long["lines"]) > 1
    widths = [long["font"].getlength(l) for l in long["lines"]]
    assert min(widths) > 0.5 * max(widths)                                       # balanced: no orphan word
    mid = caption.geometry(size, {"text": "Meanwhile", "position": "center", "style": "caption"})["rect"]
    assert abs((mid[0] + mid[2]) / 2 - 900) < 2 and abs((mid[1] + mid[3]) / 2 - 400) < 2
    bub = caption.geometry(size, {"text": "Hi!", "position": "bottom-left", "style": "speech"})
    assert bub["tail"][2][1] < bub["rect"][1] and bub["rect"][3] < 800           # tail points up into the picture


def test_free_positions_and_quietest():
    size = (1200, 600)
    wide = {"text": "a fairly long line of narration that needs the whole middle column of the page", "style": "caption",
            "position": "top"}
    new = {"text": "Hey", "style": "speech"}
    free = caption.free_positions(size, [wide], new)
    assert "top" not in free and "bottom" in free and "center" in free
    im = Image.new("RGB", size, (90, 90, 90))
    for x in range(0, 1200, 6):                     # busy stripes everywhere but the bottom-right
        im.paste((250, 250, 250) if x % 12 else (0, 0, 0), (x, 0, x + 3, 600))
    im.paste((90, 90, 90), (700, 350, 1200, 600))
    assert caption.quietest(im, new, list(caption.POSITIONS)) == "bottom-right"


def test_auto_position_asks_qwen_and_falls_back(harness, monkeypatch):
    async def go():
        h = harness
        await h.create_project("Comic", image_only=True)
        flush = _run_local(h)
        rid = _image(h)
        with pytest.raises(HarnessError, match="position of the box"):
            h.add_text(rid, "", "auto")
        seen = {}

        async def place(llm, *, image_part, text, style, options):
            seen.update(text=text, options=options)
            return "bottom-left"
        monkeypatch.setattr("harness.llm.roles.place_text", place)
        h.add_text(rid, "Meanwhile...")                              # position defaults to auto
        await flush()
        assert seen["text"] == "Meanwhile..." and "top" in seen["options"]
        assert [b["position"] for b in _current(h, rid).params["text_boxes"]] == ["bottom-left"]

        async def broken(llm, **k):
            raise RuntimeError("Qwen is down")
        monkeypatch.setattr("harness.llm.roles.place_text", broken)
        h.add_text(rid, "KAI: Hi!", style="speech")
        await flush()
        boxes = _current(h, rid).params["text_boxes"]
        assert len(boxes) == 2 and len({b["position"] for b in boxes}) == 2   # lettered anyway, not over the first box

        async def asleep(llm, **k):                                  # Qwen's host asleep: no answer at all
            await _real_sleep(60)
        monkeypatch.setattr("harness.llm.roles.place_text", asleep)
        monkeypatch.setattr("harness.core.PLACE_TEXT_TIMEOUT_S", 0.05)
        h.add_text(rid, "Later")
        await flush()
        assert len(_current(h, rid).params["text_boxes"]) == 3
        await h.close_project()
    asyncio.run(go())


def test_text_versions_draw_from_the_clean_image(harness):
    async def go():
        h = harness
        await h.create_project("Comic", image_only=True)
        flush = _run_local(h)
        rid = _image(h)
        clean_px = Image.open(h.p().abspath(_file(h, _current(h, rid).file_id))).getpixel((200, 280))
        h.add_text(rid, "Meanwhile...", "top", "caption")
        await flush()
        v1 = _current(h, rid)
        assert v1.source == "captioned" and len(v1.params["text_boxes"]) == 1
        h.add_text(rid, "KAI: Hi!", "bottom", "speech")
        await flush()
        v2 = _current(h, rid)
        assert [b["position"] for b in v2.params["text_boxes"]] == ["top", "bottom"]
        # replacing the bottom box redraws from the clean copy, so only the new balloon is there
        h.add_text(rid, "", "top")
        await flush()
        v3 = _current(h, rid)
        top = Image.open(h.p().abspath(_file(h, v3.file_id))).getpixel((200, 20))
        assert top == (40, 80, 120)                                   # the top box is gone, not painted over
        h.add_text(rid, "", "bottom")
        await flush()
        v4 = _current(h, rid)
        assert v4.source == "uploaded" and not v4.params.get("text_boxes")
        assert Image.open(h.p().abspath(_file(h, v4.file_id))).getpixel((200, 280)) == clean_px
        # deleting every older version keeps re-lettering possible: each version owns its clean copy
        with h.p().session() as s:
            for v in s.exec(select(m.RefVersion).where(m.RefVersion.ref_id == rid, m.RefVersion.id != v2.id)).all():
                deps.apply_delete(h.p(), s, deps.ref_version_delete_plan(s, v.id))
            ref = s.get(m.Reference, rid)
            ref.current_version_id = v2.id
            s.add(ref)
        h.add_text(rid, "Later", "top")
        await flush()
        assert len(_current(h, rid).params["text_boxes"]) == 2
        await h.close_project()
    asyncio.run(go())


def test_resending_a_box_moves_it(harness, monkeypatch):
    async def go():
        h = harness
        await h.create_project("Comic", image_only=True)
        flush = _run_local(h)
        rid = _image(h)
        h.add_text(rid, '"Whiskers?" She knew.', "top-right", "speech")
        h.add_text(rid, "Meanwhile...", "top-left")
        await flush()
        h.add_text(rid, '"whiskers?"  she knew', "bottom-right", "speech")    # same words, new spot: a move
        await flush()
        boxes = {b["position"]: b["text"] for b in _current(h, rid).params["text_boxes"]}
        assert boxes == {"top-left": "Meanwhile...", "bottom-right": '"whiskers?"  she knew'}
        seen = {}

        async def place(llm, *, image_part, text, style, options):
            seen["options"] = options
            return options[0]
        monkeypatch.setattr("harness.llm.roles.place_text", place)
        h.add_text(rid, "Meanwhile...")                              # auto move: anywhere but where it was
        await flush()
        assert "top-left" not in seen["options"]
        assert len(_current(h, rid).params["text_boxes"]) == 2
        await h.close_project()
    asyncio.run(go())


def _file(h, fid):
    with h.p().session() as s:
        return s.get(m.FileRec, fid)


def test_text_waits_for_a_rendering_image(harness, monkeypatch):
    async def go():
        h = harness
        await h.create_project("Comic", image_only=True)
        flush = _run_local(h)
        ref_id, _ = h.create_reference("Page", "concept", "x", render=False)
        with pytest.raises(HarnessError, match="none is rendering"):
            h.add_text(ref_id, "Hi")
        rendering = [True]
        monkeypatch.setattr(h, "active_ref_render", lambda rid: object() if rendering[0] else None)
        monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
        h.add_text(ref_id, "Hi", "top")
        task = asyncio.ensure_future(flush())
        await _yield()
        assert not task.done()                                # waiting for the render
        src = Path(h.p().root) / "r.png"
        Image.new("RGB", (300, 200)).save(src)
        h.import_reference_file(src, "Page", "concept", ref_id=ref_id)
        await _yield()
        assert not task.done()                                # an image, but a render still to land: keep waiting
        rendering[0] = False
        await task
        assert _current(h, ref_id).params["text_boxes"][0]["text"] == "Hi"
        # a revision under way: lettering waits for it instead of lettering the old version
        rendering[0] = True
        h.add_text(ref_id, "Later", "bottom")
        task = asyncio.ensure_future(flush())
        await _yield()
        assert not task.done()
        rendering[0] = False
        await task
        assert len(_current(h, ref_id).params["text_boxes"]) == 2
        rendering[0] = True
        # a render that fails ends the wait with an error instead of waiting forever
        ref2, _ = h.create_reference("Page 2", "concept", "x", render=False)
        h.add_text(ref2, "Hi")
        rendering[0] = False
        with pytest.raises(HarnessError, match="render failed"):
            await flush()
        await h.close_project()
    asyncio.run(go())


_real_sleep = asyncio.sleep


async def _fast_sleep(t, *a):
    await _real_sleep(0)


async def _yield():
    for _ in range(5):
        await _real_sleep(0)


def test_text_and_comics_refuse_in_full_projects(harness):
    async def go():
        h = harness
        await h.create_project("Film")
        with pytest.raises(HarnessError, match="image-only"):
            h.add_text(1, "x")
        with pytest.raises(HarnessError, match="image-only"):
            h.comic_create("x")
        await h.close_project()
    asyncio.run(go())


# ------------------------------------------------------------------ comics
def test_comic_pages_order_move_and_delete(harness):
    async def go():
        h = harness
        await h.create_project("Comic", image_only=True)
        a, b, c = (_image(h, n) for n in "ABC")
        with pytest.raises(HarnessError, match="no comic"):
            h.comic_add_pages(None, [a])
        cid = h.comic_create("Night run")
        h.comic_add_pages(None, [a, b])                  # one comic: no id needed
        h.comic_add_pages(cid, [c], after_ref_id=a)
        assert [p["ref_id"] for p in h.comics()[0]["pages"]] == [a, c, b]
        h.comic_add_pages(cid, [a])                      # already a page: moved to the end, not duplicated
        assert [p["ref_id"] for p in h.comics()[0]["pages"]] == [c, b, a]
        h.comic_reorder(cid, [a, b, c])
        with pytest.raises(HarnessError):
            h.comic_reorder(cid, [a, b])
        # deleting an image removes its page and doesn't block
        with h.p().session() as s:
            plan = deps.ref_delete_plan(s, b)
            assert not plan.blocked_by
            deps.apply_delete(h.p(), s, plan)
        assert [p["ref_id"] for p in h.comics()[0]["pages"]] == [a, c]
        h.comic_delete(cid)
        assert h.comics() == []
        with h.p().session() as s:                       # the images stay
            assert {r.id for r in s.exec(select(m.Reference)).all()} == {a, c}
        await h.close_project()
    asyncio.run(go())


def test_comic_tools_are_image_only(harness):
    async def go():
        h = harness
        assert {"add_text", "comic"} <= IMAGE_TOOL_NAMES
        names = {t["function"]["name"] for t in TOOLS}
        assert not names & {"add_text", "comic"}
        assert {"add_text", "comic"} <= {t["function"]["name"] for t in tools_for(True)}
        await h.create_project("Comic", image_only=True)
        a = _image(h)
        tb = ToolBox(h)
        cid = json.loads(await tb.run("comic", {"action": "create", "title": "T"}))["comic_id"]
        assert json.loads(await tb.run("comic", {"action": "add_pages", "ref_ids": [a]}))["ok"]
        listed = json.loads(await tb.run("comic", {"action": "list"}))
        assert listed["comics"][0]["comic_id"] == cid and listed["comics"][0]["pages"][0]["ref_id"] == a
        assert "error" in json.loads(await tb.run("add_text", {"ref_id": a, "text": "x", "position": "side"}))
        await h.close_project()
        await h.create_project("Film")
        assert "not available" in json.loads(await ToolBox(h).run("comic", {"action": "list"}))["error"]
        await h.close_project()
    asyncio.run(go())


# ------------------------------------------------------------------ migration
def test_old_project_gets_the_collection_column(tmp_path):
    p = Project.create(tmp_path, "Old")
    p.close()
    db = tmp_path / "Old" / "project.db"
    con = sqlite3.connect(db)
    con.execute("drop index if exists ix_reference_collection")
    con.execute("alter table reference drop column collection")
    con.execute("insert into reference (name, kind, tags, description, created) values ('x', 'concept', '[]', '', '2026-01-01')")
    con.commit()
    con.close()
    p = Project.open(tmp_path / "Old")
    with p.session() as s:
        ref = s.exec(select(m.Reference)).one()
        assert ref.collection == ""
    assert add_missing_columns(p.engine) == []           # idempotent
    p.close()
