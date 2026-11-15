"""Version browsing: keep only one version of a reference. Offline."""
import asyncio

import httpx
import pytest
from PIL import Image
from sqlmodel import select

from harness import server
from harness.core import Harness
from harness.db import models as m
from harness.llm.agent import Director


@pytest.fixture
def harness(tmp_path, monkeypatch):
    h = Harness()
    monkeypatch.setattr(h.settings, "raw", {**h.settings.raw, "projects_root": str(tmp_path)})
    async def offline(full=False):
        return {}
    monkeypatch.setattr(h, "refresh_servers", offline)
    monkeypatch.setattr(server, "H", h, raising=False)
    monkeypatch.setattr(server, "D", Director(h), raising=False)
    return h


def test_keep_only_deletes_the_other_versions(harness, tmp_path):
    img = tmp_path / "a.png"
    Image.new("RGB", (64, 64), (10, 200, 30)).save(img)

    async def go():
        h = harness
        await h.create_project("Keep", image_only=True)
        v1 = h.import_reference_file(img, "Cat", "concept")
        with h.p().session() as s:
            ref_id = s.get(m.RefVersion, v1).ref_id
        v2 = h.import_reference_file(img, "Cat", "concept", ref_id=ref_id)
        v3 = h.import_reference_file(img, "Cat", "concept", ref_id=ref_id)
        with h.p().session() as s:
            gone = [h.p().abspath(s.get(m.FileRec, s.get(m.RefVersion, v).file_id)) for v in (v1, v3)]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as c:
            plan = (await c.get(f"/api/references/{ref_id}/keep_only/{v2}")).json()
            assert len(plan["files"]) == 2 and not plan["blocked_by"]
            assert (await c.post(f"/api/references/{ref_id}/keep_only/999")).status_code == 404
            r = await c.post(f"/api/references/{ref_id}/keep_only/{v2}")
            assert r.status_code == 200 and r.json()["removed"] == 2
        with h.p().session() as s:
            left = s.exec(select(m.RefVersion).where(m.RefVersion.ref_id == ref_id)).all()
            assert [v.id for v in left] == [v2]
            assert s.get(m.Reference, ref_id).current_version_id == v2
        assert not any(p.exists() for p in gone)
        await h.close_project()
    asyncio.run(go())
