"""Shot jobs pipelined on the video lane: the 5090 is held only to render, so the next
shot writes its prompt while this one renders, and the final cut waits for the shots. Offline."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.core import Harness
from harness.db import models as m
from harness.llm import media, roles


@pytest.fixture
def pipe(tmp_path, monkeypatch):
    h = Harness()
    monkeypatch.setattr(h.settings, "raw", {**h.settings.raw, "projects_root": str(tmp_path)})

    async def offline(full=False):
        return {}
    monkeypatch.setattr(h, "refresh_servers", offline)
    log, interrupts = [], []

    async def render(wv, graph, params, *, dest_dir, tag, server, mode=None, pictures=(), on_progress=None, **kw):
        shot = tag.split("_")[0]
        log.append(("render+", shot))
        await asyncio.sleep(0.15)
        log.append(("render-", shot))
        f = Path(dest_dir) / f"{tag}_preview.mp4"
        f.write_bytes(b"x")
        return SimpleNamespace(outputs={"preview": [f]}, leftovers=[])

    async def write(llm, *, shot, **kw):
        log.append(("write+", shot["title"]))
        await asyncio.sleep(0.1)
        log.append(("write-", shot["title"]))
        return "[Shot 1] a prompt"

    critiques = []

    async def critique(llm, **kw):
        critiques.append(kw["intent"])
        await asyncio.sleep(0.1)
        return {"score": 9, "pick": 1}

    async def interrupt():
        interrupts.append(1)

    monkeypatch.setattr(h.runner, "render", render)
    monkeypatch.setattr(roles, "write_h3_prompt", write)
    monkeypatch.setattr(roles, "critique", critique)
    monkeypatch.setattr(media, "clip_parts", lambda *a, **k: ([], None))
    monkeypatch.setattr(h.clients["video"], "interrupt", interrupt)
    h.pool._video_usable = lambda n: False             # no 4090: previews stay on the 5090
    return SimpleNamespace(h=h, log=log, interrupts=interrupts, critiques=critiques)


async def _project(p, n=2):
    h = p.h
    await h.create_project("Pipe")
    h.set_project_settings({**h.project_settings(), "iterate": {"seedhunt_auto_proceed_s": 0.01}})
    wv = h.registry.get("minimax_h3")
    wv.problems = []
    ids = [h.upsert_shot(title=f"shot{k}", description=f"d{k}", mode="t2va", duration_s=5,
                         params={"preview_seeds": 2}) for k in range(1, n + 1)]
    return ids


def _wait_done(h, job_ids, timeout=10):
    async def go():
        for _ in range(int(timeout / 0.05)):
            with h.p().session() as s:
                if all(s.get(m.Job, j).state in ("done", "failed", "cancelled") for j in job_ids):
                    return
            await asyncio.sleep(0.05)
        raise AssertionError("jobs did not finish")
    return go()


def test_next_shot_writes_while_this_one_renders(pipe):
    async def go():
        h = pipe.h
        ids = await _project(pipe)
        jobs = [h.render_shot(i) for i in ids]
        await _wait_done(h, jobs)
        log = pipe.log
        with h.p().session() as s:
            assert [s.get(m.Job, j).state for j in jobs] == ["done", "done"]
        renders = [e for e in log if e[0].startswith("render")]
        assert renders == [("render+", "shot1"), ("render-", "shot1")] * 2 + [("render+", "shot2"), ("render-", "shot2")] * 2
        assert log.index(("write-", "shot2")) < log.index(("render-", "shot1"))   # written during shot 1's render
        assert pipe.critiques == ["d1", "d2"]
        assert h.pool.video_jobs == 0 and not h.pool.busy["video"]
        await h.close_project()
    asyncio.run(go())


def test_cancel_while_writing_does_not_interrupt_another_render(pipe):
    async def go():
        h = pipe.h
        ids = await _project(pipe)
        j1, j2 = h.render_shot(ids[0]), h.render_shot(ids[1])
        for _ in range(100):                     # shot 1 rendering, shot 2 writing
            if ("render+", "shot1") in pipe.log and ("write+", "shot2") in pipe.log:
                break
            await asyncio.sleep(0.01)
        assert ("render-", "shot1") not in pipe.log
        await h.queue.cancel(j2)
        await _wait_done(h, [j1, j2])
        with h.p().session() as s:
            assert s.get(m.Job, j1).state == "done" and s.get(m.Job, j2).state == "cancelled"
        assert pipe.interrupts == []
        await h.close_project()
    asyncio.run(go())


def test_final_cut_waits_for_earlier_shots(pipe, monkeypatch):
    async def go():
        h = pipe.h
        ids = await _project(pipe)
        cut_saw = []

        def sources():
            with h.p().session() as s:
                cut_saw.append([s.get(m.Shot, i).final_render_id for i in ids])
            return []
        monkeypatch.setattr(h, "cut_sources", sources)
        jobs = [h.render_shot(i) for i in ids] + [h.final_cut(upscale=False)]
        await _wait_done(h, jobs)
        assert cut_saw and all(cut_saw[0])        # both shots had a clip before the cut looked
        await h.close_project()
    asyncio.run(go())


def test_cancel_while_judging_does_not_interrupt_the_next_render(pipe):
    async def go():
        h = pipe.h
        ids = await _project(pipe)
        j1, j2 = h.render_shot(ids[0]), h.render_shot(ids[1])
        for _ in range(200):                     # shot 1 rendered and is being judged; shot 2 renders
            if ("render+", "shot2") in pipe.log:
                break
            await asyncio.sleep(0.01)
        assert pipe.critiques == ["d1"] and ("render-", "shot2") not in pipe.log
        await h.queue.cancel(j1)
        await _wait_done(h, [j1, j2])
        with h.p().session() as s:
            assert s.get(m.Job, j1).state == "cancelled" and s.get(m.Job, j2).state == "done"
        assert pipe.interrupts == []
        await h.close_project()
    asyncio.run(go())
