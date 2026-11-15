"""A seed hunt's previews split across the 5090 and a free 4090. Offline."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.core import Harness
from harness.db import models as m


@pytest.fixture
def harness(tmp_path, monkeypatch):
    h = Harness()
    monkeypatch.setattr(h.settings, "raw", {**h.settings.raw, "projects_root": str(tmp_path)})
    async def offline(full=False):
        return {}
    monkeypatch.setattr(h, "refresh_servers", offline)
    return h


def test_previews_split_across_two_gpus(harness, monkeypatch):
    h = harness
    seen = []

    async def render(wv, graph, params, *, dest_dir, tag, server, mode=None, pictures=(), on_progress=None, **kw):
        seen.append(server)
        await asyncio.sleep(0.05 if server == "video" else 0.06)
        f = Path(dest_dir) / f"{tag}_preview.mp4"
        f.write_bytes(b"x")
        return SimpleNamespace(outputs={"preview": [f]}, leftovers=[])

    async def go():
        await h.create_project("Split")
        with h.p().session() as s:
            shot = m.Shot(title="t", mode="t2va", duration_s=5)
            s.add(shot)
            s.flush()
            sid = shot.id
        monkeypatch.setattr(h.runner, "render", render)
        h.pool._video_usable = lambda n: True
        frees = []

        async def free(name):
            frees.append(name)
        h.pool._free = free
        ctx = SimpleNamespace(job_id=1, progress=lambda *a, **k: None, check=lambda: None)
        wv = h.registry.get("minimax_h3")
        out = await h._render_previews(ctx, wv, sid, 4, {"prompt": "x", "duration_s": 5}, "t2va", [], "x", [], "h", 0)
        assert len(out) == 4 and len({p["seed"] for _, p, _ in out}) == 4
        assert sorted(set(seen)) == ["gpu4090", "video"] and seen.count("video") >= 2
        assert not h.pool.busy["gpu4090"] and frees == ["gpu4090"]
        with h.p().session() as s:
            rows = s.exec(m.Render.__table__.select()).all()
        on4090 = [r.params for r in rows if r.params.get("_gpu") == "4090"]
        assert on4090 and all("int4" in p["_gpu_overrides"]["text_encoder"] for p in on4090)
        one = await h._render_previews(ctx, wv, sid, 1, {"prompt": "x", "duration_s": 5}, "t2va", [], "x", [], "h", 0)
        assert len(one) == 1 and seen[-1] == "video"                     # a single preview stays on the 5090
        await h.close_project()
    asyncio.run(go())


def test_runner_applies_overrides_only_on_their_server(harness):
    assert harness.runner.overrides["gpu4090"]["minimax_h3"]["text_encoder"].endswith("int4_convrot.safetensors")
    assert harness.runner.overrides.get("video") == {}
