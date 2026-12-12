"""Local/remote LLM backend switch: settings view, client probing, clip media mode. Offline."""
import asyncio
from pathlib import Path

import httpx
import pytest

from harness import server
from harness.config import normalize_llm_url
from harness.core import Harness
from harness.llm import media
from harness.llm.agent import Director
from harness.llm.client import LLM


@pytest.fixture
def harness(tmp_path, monkeypatch):
    h = Harness()
    monkeypatch.setattr(h.settings, "raw", {**h.settings.raw, "projects_root": str(tmp_path)})
    async def offline(full=False):
        return {}
    monkeypatch.setattr(h, "refresh_servers", offline)
    return h


@pytest.mark.parametrize("raw,want", [
    ("192.168.2.74:8080/v1", "http://192.168.2.74:8080"),
    ("http://192.168.2.74:8080/v1/", "http://192.168.2.74:8080"),
    (" 10.0.0.5:9000 ", "http://10.0.0.5:9000"),
    ("https://host:1/", "https://host:1"),
])
def test_normalize_llm_url(raw, want):
    assert normalize_llm_url(raw) == want


def test_settings_view_switches_profile(harness):
    s = harness.settings
    local = s.llm
    assert local["backend"] == "local" and local.get("launcher")
    asyncio.run(harness.set_llm(backend="remote", remote_url="http://1.2.3.4:5/v1", remote_model="m2"))
    r = s.llm
    assert r["backend"] == "remote" and r["base_url"] == "http://1.2.3.4:5" and r["model"] == "m2"
    assert r["media_mode"] == "frames" and "launcher" not in r and "stopper" not in r
    assert r["reasoning_effort"] == local["reasoning_effort"]        # shared knobs carry over
    assert harness.llm.base == "http://1.2.3.4:5" and harness.llm.model == "m2"
    asyncio.run(harness.set_llm(backend="local"))
    assert s.llm["base_url"] == local["base_url"] and harness.llm.base == local["base_url"].rstrip("/")
    assert s.llm_remote["base_url"] == "http://1.2.3.4:5"           # the remote edits are kept


def _mock_llm(handler) -> LLM:
    c = LLM("http://x", "qwen36-genesis-hermes")
    c.http = httpx.AsyncClient(base_url="http://x", transport=httpx.MockTransport(handler))
    return c


LLAMA_MODELS = {"object": "list", "data": [{"id": "qwen36-genesis-hermes", "meta": {"n_ctx": 131072},
                                            "architecture": {"input_modalities": ["text", "image"]}}]}


def test_context_window_and_probe_read_llama_cpp():
    def handler(req: httpx.Request):
        if req.url.path == "/v1/models":
            return httpx.Response(200, json=LLAMA_MODELS)
        if req.url.path == "/props":
            return httpx.Response(200, json={"modalities": {"vision": True, "video": True}})
        return httpx.Response(404)

    async def go():
        c = _mock_llm(handler)
        assert await c.context_window() == 131072
        p = await c.probe()
        assert p["up"] and p["model_found"] and p["vision"] and p["video"] and p["n_ctx"] == 131072
        await c.close()
    asyncio.run(go())


def test_probe_down():
    def handler(req):
        raise httpx.ConnectError("refused")

    async def go():
        c = _mock_llm(handler)
        p = await c.probe(check_vision=True)
        assert not p["up"] and "ConnectError" in p["error"] and p["vision_ok"] is None
        await c.close()
    asyncio.run(go())


def test_clip_parts_follows_media_mode(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(media, "frame_parts", lambda p, d, n=8, edge=768: (seen.append(("frames", d.name)) or [{"f": 1}], 5))
    monkeypatch.setattr(media, "video_part", lambda p, d, e=768, f=2: (seen.append(("video", d.name)) or {"v": 1}, 7))
    md = lambda sub: tmp_path / sub
    assert media.clip_parts(Path("x.mp4"), md, {"media_mode": "frames"}) == ([{"f": 1}], 5)
    assert media.clip_parts(Path("x.mp4"), md, {}) == ([{"v": 1}], 7)
    assert seen == [("frames", "frames"), ("video", "proxies")]


def test_put_llm_refuses_while_busy(harness, monkeypatch):
    d = Director(harness)
    monkeypatch.setattr(server, "H", harness, raising=False)
    monkeypatch.setattr(server, "D", d, raising=False)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as c:
            assert (await c.put("/api/llm", json={"backend": "bogus"})).status_code == 400
            d.busy = True
            assert (await c.put("/api/llm", json={"backend": "remote"})).status_code == 409
            d.busy = False
            r = await c.put("/api/llm", json={"backend": "remote", "remote_url": "9.9.9.9:80/v1"})
            assert r.status_code == 200 and r.json()["active"]["url"] == "http://9.9.9.9:80"
            assert r.json()["active"]["media_mode"] == "frames"
    asyncio.run(go())


# ------------------------------------------------------------------ stalls and Stop
class _Slow(httpx.AsyncByteStream):
    """SSE body that sends one delta, then (optionally) goes silent for `pause` s."""
    def __init__(self, pause: float):
        self.pause = pause

    async def __aiter__(self):
        yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        await asyncio.sleep(self.pause)
        yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'


def _stall_llm(pause: float, alive: bool) -> LLM:
    def handler(req: httpx.Request):
        return httpx.Response(200, stream=_Slow(pause), headers={"content-type": "text/event-stream"})
    c = _mock_llm(handler)
    c.stall_check_s = 0.05

    async def reachable():                    # the TCP check: a busy server still accepts connections
        return alive
    c._reachable = reachable
    return c


def test_silent_dead_server_fails_fast():
    from harness.llm.client import LLMError

    async def go():
        c = _stall_llm(pause=30, alive=False)
        t0 = asyncio.get_running_loop().time()
        with pytest.raises(LLMError, match="stopped answering"):
            await c.chat([{"role": "user", "content": "x"}])
        assert asyncio.get_running_loop().time() - t0 < 5
        await c.close()
    asyncio.run(go())


def test_reachable_is_a_tcp_check():
    async def go():
        import socket
        srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)       # accepts, never answers HTTP
        port = srv.getsockname()[1]
        assert await LLM(f"http://127.0.0.1:{port}", "m")._reachable()
        srv.close()
        assert not await LLM(f"http://127.0.0.1:{port}", "m")._reachable()
    asyncio.run(go())


def test_silent_busy_server_is_waited_for():
    async def go():
        c = _stall_llm(pause=0.4, alive=True)        # ~8 stall checks, all answered
        r = await c.chat([{"role": "user", "content": "x"}])
        assert r.content == "hi" and r.finish_reason == "stop"
        await c.close()
    asyncio.run(go())


def test_stop_ends_the_turn_and_saves_a_reply(harness):
    from sqlmodel import select
    from harness.db import models as m

    class Hang:
        model, base = "x", "http://x"
        async def chat(self, *a, **k):
            await asyncio.sleep(30)
        async def context_window(self, default=65536):
            return default
        async def close(self):
            pass

    async def go():
        await harness.create_project("StopTest", image_only=True)
        harness.llm = Hang()
        d = Director(harness)
        t = asyncio.create_task(d.turn("hello"))
        await asyncio.sleep(0.2)
        assert d.busy and d.stop()
        with pytest.raises(asyncio.CancelledError):
            await t
        assert not d.busy and not d.stop()
        with harness.p().session() as s:
            last = s.exec(select(m.ChatMessage).order_by(m.ChatMessage.id.desc())).first()
        assert last.role == "assistant" and "Stopped" in last.content
        await harness.close_project()
    asyncio.run(go())


def test_thinking_control_and_role_efforts(harness):
    """llama.cpp ignores reasoning_effort, so the remote profile switches thinking via the
    chat template; Ninfer keeps reasoning_effort. Roles get their own effort from settings."""
    import json as _json
    bodies = []

    def handler(req: httpx.Request):
        bodies.append(_json.loads(req.content))
        sse = 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    async def go():
        for control in ("enable_thinking", "reasoning_effort"):
            c = LLM("http://x", "m", "low", thinking_control=control, efforts={"critic": "none"})
            c.http = httpx.AsyncClient(base_url="http://x", transport=httpx.MockTransport(handler))
            await c.chat([{"role": "user", "content": "hi"}], effort="none")
            await c.chat([{"role": "user", "content": "hi"}])
            await c.chat([{"role": "user", "content": "hi"}], effort=c.effort_for("critic"))
            assert c.effort_for("h3_writer") == "low"
            await c.close()
        remote, local = bodies[:3], bodies[3:]
        assert [b["chat_template_kwargs"]["enable_thinking"] for b in remote] == [False, True, False]
        assert all("reasoning_effort" not in b for b in remote)
        assert [b.get("reasoning_effort") for b in local] == ["none", "low", "none"]
        assert all("chat_template_kwargs" not in b for b in local)
        bodies.clear()                                  # Qwen4: the template takes off/low/high/xhigh
        c = LLM("http://x", "m", "low", thinking_control="template_effort")
        c.http = httpx.AsyncClient(base_url="http://x", transport=httpx.MockTransport(handler))
        for eff in ("none", "low", "medium", "xhigh"):
            await c.chat([{"role": "user", "content": "hi"}], effort=eff)
        await c.close()
        assert [b["chat_template_kwargs"] for b in bodies] == [
            {"enable_thinking": False}, {"enable_thinking": True, "reasoning_effort": "low"},
            {"enable_thinking": True, "reasoning_effort": "high"}, {"enable_thinking": True, "reasoning_effort": "xhigh"}]
    asyncio.run(go())
    asyncio.run(harness.set_llm(backend="remote"))
    assert harness.llm.thinking_control == "enable_thinking" and harness.llm.efforts.get("krea_draft") == "none"
    asyncio.run(harness.set_llm(backend="local"))
    assert harness.llm.thinking_control == "reasoning_effort"


def _serving(c: LLM, ids: list[str], sent: list[str]) -> LLM:
    """Point a client at a fake server offering `ids` (mutable); chat model names go to `sent`."""
    import json as _json

    def handler(req: httpx.Request):
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": i, "meta": {"n_ctx": 1000 * len(i)}} for i in ids]})
        if req.url.path == "/props":
            return httpx.Response(404)
        sent.append(_json.loads(req.content)["model"])
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')
    c.http = httpx.AsyncClient(base_url="http://x", transport=httpx.MockTransport(handler))
    return c


def test_auto_model_follows_the_server():
    async def go():
        ids, sent = ["a", "bbb"], []
        msg = [{"role": "user", "content": "x"}]
        c = _serving(LLM("http://x", "auto", prefer="bbb"), ids, sent)
        await c.chat(msg)
        assert await c.context_window() == 3000                  # the picked model's, not the first one's
        ids[:] = ["cc"]                                          # restarted with another model
        await c.chat(msg)
        assert await c.context_window() == 2000
        ids[:] = ["a", "bbb"]
        await c.chat(msg)
        assert sent == ["bbb", "cc", "bbb"] and (await c.probe())["model_found"]
        fixed = _serving(LLM("http://x", "named"), ids, sent)    # a configured name is never replaced
        await fixed.chat(msg)
        assert sent[-1] == "named" and not (await fixed.probe())["model_found"]
    asyncio.run(go())


def test_llm_api_lists_and_picks_local_models(harness, monkeypatch):
    raw = harness.settings.raw
    monkeypatch.setattr(harness.settings, "raw", {**raw, "llm": {**raw["llm"], "model": "auto"}})
    make = harness._make_llm
    monkeypatch.setattr(harness, "_make_llm", lambda c=None: _serving(make(c), ["a", "b"], []))
    harness.llm = harness._make_llm()
    monkeypatch.setattr(server, "H", harness, raising=False)
    monkeypatch.setattr(server, "D", Director(harness), raising=False)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as c:
            r = (await c.get("/api/llm")).json()
            assert r["local"]["models"] == ["a", "b"] and r["local"]["model"] == r["active"]["model"] == "a"
            r = (await c.put("/api/llm", json={"backend": "local", "local_model": "b"})).json()
            assert r["active"]["model"] == "b"
            await c.put("/api/llm", json={"backend": "remote", "remote_model": "r"})
            r = (await c.get("/api/llm")).json()                 # still listed while Remote is active
            assert r["active"]["model"] == "r" and r["local"]["model"] == "b" and r["local"]["models"] == ["a", "b"]
            for n in harness.extra:                              # the 4090 ComfyUI is up: Ninfer can't have it
                async def up():
                    return True
                monkeypatch.setattr(harness.clients[n], "alive", up)
            if harness.extra:
                r = await c.put("/api/llm", json={"backend": "local"})
                assert r.status_code == 409 and "stop the" in r.json()["detail"]
    asyncio.run(go())
