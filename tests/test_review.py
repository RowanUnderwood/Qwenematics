"""Qwen reviews finished renders: one batch comment, no tools, dropped when the user speaks. Offline."""
import asyncio

import pytest
from PIL import Image
from sqlmodel import select

from harness.core import Harness
from harness.db import models as m
from harness.llm import agent
from harness.llm.agent import Director
from harness.llm.client import Reply
from test_agent import ScriptedLLM


@pytest.fixture
def setup(tmp_path, monkeypatch):
    h = Harness()
    monkeypatch.setattr(h.settings, "raw", {**h.settings.raw, "projects_root": str(tmp_path)})
    async def offline(full=False):
        return {}
    monkeypatch.setattr(h, "refresh_servers", offline)
    img = tmp_path / "a.png"
    Image.new("RGB", (64, 64), (200, 30, 30)).save(img)
    d = Director(h)
    h.review_hook = d.queue_review
    return h, d, img


def test_one_comment_per_batch_without_tools(setup):
    h, d, img = setup

    async def go():
        await h.create_project("Rev", image_only=True)
        h.llm = ScriptedLLM([Reply(content="Lovely reds. Maybe try a wider frame.")])
        v1 = h.import_reference_file(img, "A", "concept")
        v2 = h.import_reference_file(img, "B", "concept")
        h._finished({"type": "ref_version", "id": v1})
        h._finished({"type": "ref_version", "id": v2})
        for _ in range(60):
            await asyncio.sleep(0.1)
            if not d.review_pending and not d.busy and h.llm.seen:
                break
        assert len(h.llm.seen) == 1 and h.llm.tools == [None]          # one call, no tools
        last = h.llm.seen[0][-1]["content"]
        assert sum(1 for p in last if p.get("type") == "image_url") == 2
        assert "These renders just finished" in last[-1]["text"]
        with h.p().session() as s:
            row = s.exec(select(m.ChatMessage).order_by(m.ChatMessage.id.desc())).first()
        assert row.role == "review" and "Lovely reds" in row.content
        hist = d.history()
        assert hist[-2]["role"] == "user" and "renders finished" in hist[-2]["content"]
        assert hist[-1] == {"role": "assistant", "content": row.content}
        await h.close_project()
    asyncio.run(go())


def test_off_setting_and_user_message_skip_the_review(setup):
    h, d, img = setup

    async def go():
        await h.create_project("Rev2", image_only=True)
        v1 = h.import_reference_file(img, "A", "concept")
        cfg = h.project_settings(); cfg["auto_review"] = False; h.set_project_settings(cfg)
        h._finished({"type": "ref_version", "id": v1})
        assert not d.review_pending                                     # off: nothing queued
        cfg["auto_review"] = True; h.set_project_settings(cfg)
        h._finished({"type": "ref_version", "id": v1})
        assert len(d.review_pending) == 1
        h.llm = ScriptedLLM([Reply(content="Hi!")])
        await d.turn("hello")                                           # the user spoke first
        assert not d.review_pending
        await asyncio.sleep(1.5)
        assert len(h.llm.seen) == 1                                     # only the user's turn ran
        await h.close_project()
    asyncio.run(go())
