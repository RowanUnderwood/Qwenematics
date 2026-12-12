"""HTTP + websocket API for the GUI.   Run:  python -m harness.server  (then open http://127.0.0.1:8765)"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, UploadFile, WebSocket, WebSocketDisconnect, File, Form
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
import httpx
from PIL import Image
from pydantic import BaseModel
from sqlmodel import select

from . import gallery, mister, power, procs, styles, winshot
from .config import ROOT, load_state, normalize_llm_url, save_state
from .core import DEFAULT_PROJECT_SETTINGS, Harness, HarnessError
from .db import deps
from .db import models as m
from .db.project import Project, reveal_in_explorer
from .events import bus
from .llm.agent import Director
from .llm.client import LLM

log = logging.getLogger("harness")
H: Harness
D: Director
SERVER = None          # the uvicorn.Server, so /api/shutdown can stop it
PORT = 8765


@asynccontextmanager
async def lifespan(app: FastAPI):
    global H, D
    H = Harness()
    D = Director(H)
    H.review_hook = D.queue_review
    async def first_refresh():
        try:
            await H.refresh_servers(full=True)      # ~10 s per ComfyUI: don't hold up the UI
            bus.publish("servers")
        except Exception as e:
            log.warning("server refresh failed: %s", e)
    asyncio.create_task(first_refresh())
    asyncio.create_task(H.power.startup())         # caps this app left behind (crash, hard kill) come off
    last = _state().get("last_project")
    if last and Path(last, "project.db").is_file():
        try:
            await H.open_project(Path(last))
        except Exception as e:
            log.warning("could not reopen %s: %s", last, e)
    yield
    await H.close_project()
    await H.power.shutdown()


app = FastAPI(title="Qwenematics", lifespan=lifespan)


@app.exception_handler(HarnessError)
async def _harness_error(_, exc: HarnessError):
    return JSONResponse({"error": str(exc)}, status_code=400)


@app.exception_handler(ValueError)
async def _value_error(_, exc: ValueError):
    return JSONResponse({"error": str(exc)}, status_code=400)


def proj() -> Project:
    if H.project is None:
        raise HTTPException(409, "no project is open")
    return H.project


# ------------------------------------------------------------------ events
@app.websocket("/ws")
async def ws(sock: WebSocket):
    await sock.accept()
    q = bus.subscribe()
    try:
        while True:
            msg = await q.get()
            await sock.send_text(bus.encode(msg))
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        bus.unsubscribe(q)


# ------------------------------------------------------------------ status / servers
@app.get("/api/ping")
async def ping():
    return {"app": "qwenematics"}


@app.get("/api/status")
async def status(full: bool = False):
    return {"servers": await H.refresh_servers(full), "workflows": H.workflows_status(),
            "gpu_pool": {**H.pool.status(), "krea_on_video_problems": H.krea_on_video[:5]},
            "project": {"name": H.project.name, "path": str(H.project.root),
                        "mode": "image" if H.image_only() else "full"} if H.project else None,
            "director_busy": D.busy, "profile": _profile_view()}


def _profile_view() -> dict:
    s = H.settings
    return {"active": s.profile or "desktop", "source": s.profile_source, "single_gpu": s.single_gpu,
            "available": ["desktop", *s.profiles], "chosen": load_state(s.projects_root).get("profile") or "auto"}


class ProfileIn(BaseModel):
    profile: str                                 # auto | desktop | <profile name>


@app.get("/api/profile")
async def get_profile():
    return _profile_view()


@app.put("/api/profile")
async def put_profile(body: ProfileIn):
    """Pick the machine profile (state file). Servers and the GPU pool are built at start,
    so it applies after a restart."""
    s = H.settings
    if body.profile not in ("auto", "desktop", *s.profiles):
        raise HTTPException(400, f"unknown profile {body.profile}")
    save_state(s.projects_root, profile=None if body.profile == "auto" else body.profile)
    return {**_profile_view(), "restart_needed": True}


@app.post("/api/servers/{name}/launch")
async def launch(name: str):
    s = H.settings
    l = s.llm.get("launcher") if name == "llm" else None
    path = (Path(l) if l else None) if name == "llm" else s.server_launcher(name)
    if not path or not path.exists():
        raise HTTPException(404, f"no launcher for {name}")
    if name != "llm" and name in s.servers:
        # Single GPU: image and video are one ComfyUI. Never start a second one on its port.
        port = httpx.URL(s.servers[name]["url"]).port
        if await asyncio.to_thread(procs.port_in_use, port):
            asyncio.create_task(_announce_when_up(name))
            return {"ok": True, "launcher": str(path), "message": f":{port} is already running"}
    subprocess.Popen(["cmd.exe", "/c", "start", "", str(path)], cwd=str(path.parent))
    asyncio.create_task(_announce_when_up(name))
    return {"ok": True, "launcher": str(path)}


async def _announce_when_up(name: str, timeout: float = 240):
    """After a launch, nothing else re-checks the server: poll it, then refresh (which also
    fetches its node info) and tell the UI, instead of showing 'down' until a reload."""
    client = H.llm if name == "llm" else H.clients.get(name)
    deadline = time.monotonic() + timeout
    while client and time.monotonic() < deadline:
        await asyncio.sleep(3)
        if await client.alive():
            try:
                await H.refresh_servers()
            except Exception as e:
                log.warning("refresh after launching %s failed: %s", name, e)
            bus.publish("servers")
            return


@app.post("/api/servers/{name}/stop")
async def stop_server(name: str):
    """Stop one of the harness's own ComfyUI instances (never other ComfyUIs, e.g. Stability Matrix)."""
    s = H.settings
    if name not in s.servers:
        raise HTTPException(404, f"no harness server {name}")
    shared = [k for k in ("image", "video") if k in s.servers
              and s.servers[k]["url"].rstrip("/") == s.servers[name]["url"].rstrip("/")]
    for k in shared or [name]:
        if H.queue and k in ("image", "video") and H.queue.pending(k):
            raise HTTPException(409, f"{k} jobs are running on it")
    if name in H.extra and H.pool.busy.get(name):
        raise HTTPException(409, "it is rendering")
    port = httpx.URL(s.servers[name]["url"]).port
    msg = await asyncio.to_thread(procs.stop_port, port, s.server_launcher(name))
    bus.publish("servers")
    return {"ok": True, "message": msg}


class ShutdownReq(BaseModel):
    comfy: bool = False          # also stop the harness's ComfyUI instances (image + video)
    llm: bool = False            # also stop Ninfer (Qwen)


@app.post("/api/shutdown")
async def shutdown(req: ShutdownReq):
    """Stop jobs cleanly, optionally stop the GPU servers, then exit and free the port."""
    async def run():
        done = []
        try:
            await H.close_project()                     # interrupts running renders, saves job states
            done.append("project closed")
            s = H.settings
            if req.comfy:
                for name, cfg in s.servers.items():
                    port = httpx.URL(cfg["url"]).port
                    done.append(await asyncio.to_thread(procs.stop_port, port, s.server_launcher(name)))
            await H.power.shutdown()
            done.append(f"power: {H.power.message or 'stock limits'}")
            if req.llm and s.llm.get("stopper"):
                await asyncio.to_thread(procs.run_bat, Path(s.llm["stopper"]))
                if s.llm.get("launcher"):
                    await asyncio.to_thread(procs.close_windows, Path(s.llm["launcher"]))
                done.append("Ninfer stopped")
        except Exception as e:
            log.exception("shutdown step failed")
            done.append(f"error: {e}")
        log.info("shutdown: %s", "; ".join(done))
        bus.publish("shutdown", steps=done)
        await asyncio.sleep(0.5)                        # let the event reach the browser
        if SERVER is not None:
            SERVER.should_exit = True
    asyncio.create_task(run())
    return {"ok": True}


class GpuSharingIn(BaseModel):
    image_on_video_gpu: str | None = None      # auto | off
    min_backlog: int | None = None
    image_jobs_in_flight: int | None = None


@app.get("/api/gpu_sharing")
async def get_gpu_sharing():
    return {**H.settings.gpu_sharing, "pool": H.pool.status(), "krea_on_video_problems": H.krea_on_video[:5]}


@app.put("/api/gpu_sharing")
async def put_gpu_sharing(body: GpuSharingIn):
    """GUI overrides of settings.yaml gpu_sharing, kept in the harness state file."""
    if body.image_on_video_gpu not in (None, "auto", "off"):
        raise HTTPException(400, "image_on_video_gpu must be auto or off")
    cur = load_state(H.settings.projects_root).get("gpu_sharing") or {}
    cur.update({k: v for k, v in body.model_dump().items() if v is not None})
    save_state(H.settings.projects_root, gpu_sharing=cur)
    H.pool._dispatch()                          # a newly allowed borrow can start now
    bus.publish("servers")
    return await get_gpu_sharing()


class LlmIn(BaseModel):
    backend: str | None = None                 # local | remote
    remote_url: str | None = None              # host:port, with or without http:// and /v1
    remote_model: str | None = None
    local_model: str | None = None             # pick among the local server's models (settings `model: auto`)


def _llm_view() -> dict:
    s = H.settings
    local = {k: s.raw["llm"].get(k) for k in ("base_url", "model")}
    return {"backend": s.llm["backend"], "active": {"url": H.llm.base, "model": H.llm.model,
                                                    "media_mode": s.llm.get("media_mode", "native_video")},
            "local": local, "remote": {k: s.llm_remote.get(k) for k in ("base_url", "model")}}


@app.get("/api/llm")
async def get_llm():
    probe = await H.llm.probe()                 # first: with model "auto" it also settles the name in use
    view = _llm_view()
    cfg = H.settings.llm_local
    if cfg["model"] == "auto":
        if view["backend"] == "local":
            p, name = probe, H.llm.model
        else:
            c = H._make_llm(cfg)
            try:
                p = await c.probe()
            finally:
                await c.close()
            name = c.model
        view["local"].update(auto=True, up=p["up"], models=p["models"], model=name)
    return {**view, "probe": probe}


@app.post("/api/llm/test")
async def test_llm(body: LlmIn):
    """Probe an address without switching to it; checks that images really get through."""
    url = normalize_llm_url(body.remote_url) if body.remote_url else H.settings.llm_remote.get("base_url", "")
    if not url:
        raise HTTPException(400, "no address to test")
    c = LLM(url, body.remote_model or H.settings.llm_remote.get("model", ""), timeout=120)
    try:
        r = await c.probe(check_vision=True)
    finally:
        await c.close()
    return {"url": url, **r}


@app.put("/api/llm")
async def put_llm(body: LlmIn):
    if body.backend not in (None, "local", "remote"):
        raise HTTPException(400, "backend must be local or remote")
    if D.busy or H.llm_jobs():
        raise HTTPException(409, "Qwen is busy (chat or image/video jobs running); switch when they finish")
    if body.backend == "local" and H.settings.llm["backend"] != "local":    # only a switch to Ninfer needs the 4090
        for n in H.extra:
            if H.settings.servers[n].get("requires_llm") == "remote" and await H.clients[n].alive():
                raise HTTPException(409, f"stop the {H.gpu_label(n)} ComfyUI first: Ninfer needs that GPU")
    url = normalize_llm_url(body.remote_url) if body.remote_url else None
    await H.set_llm(backend=body.backend, remote_url=url, remote_model=(body.remote_model or "").strip() or None,
                    local_model=(body.local_model or "").strip() or None)
    if H.llm.auto:
        await H.llm.alive()                     # settle the model name for the reply
    bus.publish("servers")
    return _llm_view()


class PowerIn(BaseModel):
    mode: str | None = None                    # dynamic | off
    caps: dict[str, int] | None = None         # role -> watts


def _power_cfg() -> dict:
    return H.power.cfg()


@app.get("/api/power")
async def get_power():
    st = await asyncio.to_thread(power.state)
    return {**_power_cfg(), **st, "capped_by_us": H.power.capped, "message": H.power.message}


@app.put("/api/power")
async def put_power(body: PowerIn):
    """GUI edits of settings.yaml `power` (kept in the state file, like GPU sharing)."""
    if body.mode not in (None, "dynamic", "off"):
        raise HTTPException(400, "mode must be dynamic or off")
    cur = load_state(H.settings.projects_root).get("power") or {}
    if body.mode:
        cur["mode"] = body.mode
    if body.caps:
        gpus = await asyncio.to_thread(power.resolve_roles)
        cur["caps"] = {r: power.clamp(r, w, list(gpus.values())) for r, w in body.caps.items() if r in power.ROLES}
    save_state(H.settings.projects_root, power=cur)
    if H.power.capped and body.caps:                     # new caps take effect now
        H.power.capped = False
        await H.power.allow_third()
    if body.mode == "off":
        H.pool.power_changed()
    return await get_power()


@app.post("/api/power/install")
async def install_power_helper():
    ok, msg = await asyncio.to_thread(power.register_helper)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "message": msg}


@app.post("/api/settings/restore_defaults")
async def restore_defaults():
    """Reset what the Settings tab controls: GPU sharing (back to settings.yaml) and, if a
    project is open, its video aspect, iterate and parameter overrides. The locked style
    (Bible tab), the bible, shots and renders are untouched."""
    save_state(H.settings.projects_root, gpu_sharing=None)
    H.pool._dispatch()
    if H.project:
        keep = {"krea_style": H.project_settings().get("krea_style")}
        H.set_project_settings({**json.loads(json.dumps(DEFAULT_PROJECT_SETTINGS)), **keep})
    bus.publish("servers")
    return {"gpu_sharing": H.settings.gpu_sharing, "project": H.project_settings() if H.project else None}


@app.get("/api/workflows")
async def workflows():
    out = []
    for wf_id, vs in H.registry.versions.items():
        for v, wv in vs.items():
            oi = H.object_info.get(wv.manifest.get("server"))
            params = {}
            for k, spec in wv.params.items():
                if spec.get("type") == "text":
                    continue
                d = {kk: vv for kk, vv in spec.items() if kk not in ("targets", "choices_from")}
                ch = wv.choices(k, oi)
                if spec.get("type") == "lora" and oi:
                    ch = wv.choices(k, oi) or _lora_choices(wv, k, oi)
                if ch:
                    d["choices"] = ch
                params[k] = d
            out.append({"key": wv.key, "id": wf_id, "version": v, "label": wv.manifest.get("label"),
                        "usable": wv.usable, "problems": wv.problems, "params": params,
                        "modes": {k: mm.get("label", k) for k, mm in wv.modes.items()}})
    return out


def _lora_choices(wv, name, oi):
    t = wv.params[name]["targets"][0]
    for g in wv.graphs.values():
        node = g.get(t["node"])
        if node:
            spec = oi.get(node["class_type"], {}).get("input", {}).get("required", {}).get(t["input"])
            if spec and isinstance(spec[0], list):
                return spec[0]
    return None


# ------------------------------------------------------------------ projects
class NameIn(BaseModel):
    name: str


class ProjectIn(NameIn):
    image_only: bool = False


class PathIn(BaseModel):
    path: str


@app.get("/api/projects")
async def list_projects():
    return Project.list(H.settings.projects_root)


def _state() -> dict:
    return load_state(H.settings.projects_root)


def _remember(p: Project | None):
    save_state(H.settings.projects_root, last_project=str(p.root) if p else None)


@app.post("/api/projects")
async def create_project(body: ProjectIn):
    p = await H.create_project(body.name, body.image_only)
    _remember(p)
    bus.publish("project", name=p.name)
    return {"name": p.name, "path": str(p.root)}


@app.post("/api/projects/open")
async def open_project(body: PathIn):
    p = await H.open_project(Path(body.path))
    _remember(p)
    bus.publish("project", name=p.name)
    return {"name": p.name, "path": str(p.root)}


@app.post("/api/project/upgrade")
async def upgrade_project():
    proj()
    H.upgrade_project()
    bus.publish("project", name=H.project.name)
    return {"ok": True}


@app.post("/api/project/snapshot")
async def snapshot(body: NameIn):
    dest = proj().snapshot(H.settings.projects_root, body.name)
    return {"path": str(dest)}


@app.post("/api/project/archive")
async def archive():
    p = proj()
    z = p.archive(p.root.parent / f"{p.root.name}_archive.zip")
    return {"path": str(z)}


@app.get("/api/project/delete_plan")
async def project_delete_plan():
    return proj().delete_plan()


@app.delete("/api/project")
async def delete_project():
    p = proj()
    await H.queue.stop()
    H.queue = None
    failed = p.delete_everything()
    H.project = None
    _remember(None)
    bus.publish("project", name=None)
    return {"failed": failed}


@app.get("/api/project/settings")
async def get_psettings():
    return H.project_settings()


@app.put("/api/project/settings")
async def put_psettings(cfg: dict[str, Any]):
    H.set_project_settings(cfg)
    return H.project_settings()


class AutoReviewIn(BaseModel):
    on: bool


@app.put("/api/project/auto_review")
async def put_auto_review(body: AutoReviewIn):
    """The chat's quick toggle: changes only this key of the project settings."""
    cfg = H.project_settings()
    cfg["auto_review"] = body.on
    H.set_project_settings(cfg)
    if not body.on:
        D.review_pending.clear()
    return cfg


# ------------------------------------------------------------------ styles
@app.get("/api/styles")
async def list_styles():
    return {"styles": styles.catalog(), "bases": styles.bases(),
            "current": H.project_settings().get("krea_style") if H.project else None}


@app.get("/api/styles/{base}/{style_id}/image")
async def style_image(base: str, style_id: str, size: int | None = None):
    try:
        path = await styles.image(base, style_id, size)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except httpx.HTTPError as e:
        raise HTTPException(502, f"could not fetch the sample image: {e}")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=604800"})


class StyleReq(BaseModel):
    name: str | None = None      # None clears the lock


@app.put("/api/project/style")
async def set_style(req: StyleReq):
    if req.name and not styles.get(req.name):
        raise HTTPException(404, f"no style named {req.name!r}")
    cfg = H.project_settings()
    cfg["krea_style"] = styles.get(req.name)["name"] if req.name else None
    H.set_project_settings(cfg)
    existing = "existing images" if H.image_only() else "existing references"
    H.chat_event(f"Project style locked to '{cfg['krea_style']}' - new images use it; {existing} keep their look "
                 "until regenerated." if cfg["krea_style"] else "Project style unlocked.", [])
    return {"current": cfg["krea_style"]}


# ------------------------------------------------------------------ bible
class BibleIn(BaseModel):
    kind: str
    title: str
    body: str
    id: int | None = None


@app.get("/api/bible")
async def bible():
    with proj().session() as s:
        return s.exec(select(m.BibleEntry).order_by(m.BibleEntry.kind, m.BibleEntry.id)).all()


@app.put("/api/bible")
async def put_bible(b: BibleIn):
    return H.update_bible(b.kind, b.title, b.body, b.id)


@app.delete("/api/bible/{entry_id}")
async def del_bible(entry_id: int):
    with proj().session() as s:
        e = s.get(m.BibleEntry, entry_id)
        if e:
            s.delete(e)
    bus.publish("bible", id=entry_id)
    return {"ok": True}


# ------------------------------------------------------------------ references
def _version_json(v: m.RefVersion) -> dict:
    p = v.params or {}
    return {"id": v.id, "n": v.n, "file_id": v.file_id, "caption": v.caption, "prompt": v.prompt,
            "seed": v.seed, "workflow": v.workflow, "source": v.source,
            "score": (v.critic or {}).get("score"), "critic": v.critic, "created": v.created,
            "source_file_id": p.get("source_file_id"), "text_boxes": p.get("text_boxes") or []}


def _refs_json(s, refs: list[m.Reference]) -> list[dict]:
    """In three queries, not three per image: MiSTer sessions put thousands of images in a project."""
    ids = [r.id for r in refs]
    vers: dict[int, list] = {}
    shots: dict[int, set] = {}
    if ids:
        for v in s.exec(select(m.RefVersion).where(m.RefVersion.ref_id.in_(ids)).order_by(m.RefVersion.n)).all():
            vers.setdefault(v.ref_id, []).append(v)
        for sl in s.exec(select(m.ShotSlot).where(m.ShotSlot.ref_id.in_(ids))).all():
            shots.setdefault(sl.ref_id, set()).add(sl.shot_id)
    out = []
    for ref in refs:
        vs = vers.get(ref.id, [])
        cur = next((v for v in vs if v.id == ref.current_version_id), None)
        out.append({"ref_id": ref.id, "name": ref.name, "kind": ref.kind, "tags": ref.tags,
                    "description": ref.description, "current_version": cur.id if cur else None,
                    "version_n": cur.n if cur else None, "caption": cur.caption if cur else "",
                    "file_id": cur.file_id if cur else None, "collection": ref.collection, "created": ref.created,
                    "used_in_shots": sorted(shots.get(ref.id, ())), "versions": [_version_json(v) for v in vs]})
    return out


@app.get("/api/references")
async def references():
    with proj().session() as s:
        return _refs_json(s, s.exec(select(m.Reference).order_by(m.Reference.id)).all())


@app.get("/api/references/{ref_id}")
async def reference(ref_id: int):
    with proj().session() as s:
        ref = s.get(m.Reference, ref_id)
        if ref is None:
            raise HTTPException(404, "no such image")
        return _refs_json(s, [ref])[0]


class RefIdsIn(BaseModel):
    ref_ids: list[int]
    cascade: bool = False
    collection: str | None = None


def _bulk_plan(s, ids: list[int], cascade: bool) -> deps.DeletePlan:
    plan = deps.DeletePlan()
    for rid in dict.fromkeys(ids):
        if s.get(m.Reference, rid) is not None:
            plan.merge(deps.ref_delete_plan(s, rid, cascade))
    return plan


@app.post("/api/references/bulk/delete_plan")
async def bulk_delete_plan(b: RefIdsIn):
    p = proj()
    with p.session() as s:
        return _plan_json(_bulk_plan(s, b.ref_ids, b.cascade), p)


@app.post("/api/references/bulk/delete")
async def bulk_delete(b: RefIdsIn):
    p = proj()
    with p.session() as s:
        failed = deps.apply_delete(p, s, _bulk_plan(s, b.ref_ids, b.cascade))
    bus.publish("reference", id=None)
    bus.publish("comic", id=None)
    bus.publish("shot", id=None)
    return {"failed": failed}


@app.post("/api/references/bulk/collection")
async def bulk_collection(b: RefIdsIn):
    with proj().session() as s:
        for rid in b.ref_ids:
            ref = s.get(m.Reference, rid)
            if ref is not None:
                ref.collection = (b.collection or "").strip()
                s.add(ref)
    bus.publish("reference", id=None)
    return {"ok": True}


class TextIn(BaseModel):
    text: str
    position: str = "auto"
    style: str = "caption"


@app.post("/api/references/{ref_id}/text")
async def add_text(ref_id: int, t: TextIn):
    return {"job_id": H.add_text(ref_id, t.text, t.position, t.style)}


# ------------------------------------------------------------------ comics
class ComicIn(BaseModel):
    title: str = ""


class PagesIn(BaseModel):
    ref_ids: list[int]
    after_ref_id: int | None = None


@app.get("/api/comics")
async def comics():
    proj()
    return H.comics()


@app.post("/api/comics")
async def create_comic(c: ComicIn):
    return {"comic_id": H.comic_create(c.title)}


@app.put("/api/comics/{comic_id}")
async def rename_comic(comic_id: int, c: ComicIn):
    H.comic_rename(comic_id, c.title)
    return {"ok": True}


@app.delete("/api/comics/{comic_id}")
async def delete_comic(comic_id: int):
    H.comic_delete(comic_id)
    return {"ok": True}


@app.post("/api/comics/{comic_id}/pages")
async def add_pages(comic_id: int, p: PagesIn):
    H.comic_add_pages(comic_id, p.ref_ids, p.after_ref_id)
    return {"ok": True}


@app.delete("/api/comics/{comic_id}/pages/{ref_id}")
async def remove_page(comic_id: int, ref_id: int):
    H.comic_remove_page(comic_id, ref_id)
    return {"ok": True}


@app.put("/api/comics/{comic_id}/order")
async def reorder_pages(comic_id: int, p: PagesIn):
    H.comic_reorder(comic_id, p.ref_ids)
    return {"ok": True}


class ExportIn(BaseModel):
    format: str = "pdf"
    size: str = "feed"
    hold_s: float = 4.0
    title_page: bool = True


@app.post("/api/comics/{comic_id}/export")
async def export_comic(comic_id: int, e: ExportIn):
    proj()
    try:
        path, name = await asyncio.to_thread(H.comic_export, comic_id, e.format, e.size, e.hold_s, e.title_page)
    except RuntimeError as err:                 # ffmpeg
        raise HarnessError(str(err))
    return FileResponse(path, filename=name, headers=NO_CACHE)


# ------------------------------------------------------------------ MiSTer Inspired mode
class MisterIn(BaseModel):
    host: str | None = None
    preset: str | None = None
    instructions: str | None = None
    in_flight: int | None = None
    skip_unchanged: bool | None = None
    scaled: bool | None = None


@app.get("/api/mister")
async def mister_info():
    from .llm.roles import MISTER_PRESETS
    cfg = H.settings.mister
    return {"hosts": mister.hosts(cfg), "configured": bool(cfg.get("ssh_config")) and Path(cfg["ssh_config"]).is_file(),
            "ssh_config": cfg.get("ssh_config"), "presets": MISTER_PRESETS,
            "prefs": H.mister_prefs() if H.project else None, "status": H.mister_status()}


@app.put("/api/mister")
async def mister_prefs(b: MisterIn):
    proj()
    H.set_mister_prefs(b.model_dump(exclude_none=True))
    return H.mister_prefs()


@app.post("/api/mister/test")
async def mister_test(b: MisterIn):
    try:
        return await mister.MisterLink(H.settings.mister, b.host or "").test()
    except mister.MisterError as e:
        raise HarnessError(str(e))


@app.post("/api/mister/start")
async def mister_start(b: MisterIn):
    proj()
    prefs = {**H.mister_prefs(), **b.model_dump(exclude_none=True)}
    if not prefs.get("host"):
        raise HarnessError("choose a MiSTer")
    H.set_mister_prefs(prefs)
    await H.ensure_object_info("image")
    try:
        return await H.mister_start(prefs["host"], prefs["instructions"], int(prefs["in_flight"]),
                                    bool(prefs["skip_unchanged"]), bool(prefs["scaled"]))
    except mister.MisterError as e:
        raise HarnessError(str(e))


@app.post("/api/mister/stop")
async def mister_stop():
    return await H.mister_stop()


# ------------------------------------------------------------------ Reimagine mode
class ReimagineIn(BaseModel):
    hwnd: int | None = None
    preset: str | None = None
    instructions: str | None = None
    in_flight: int | None = None
    skip_unchanged: bool | None = None
    trim: bool | None = None
    crop: dict | None = None
    clear_crop: bool = False


def _window(hwnd: int | None) -> dict:
    """Only a window the list offers (never our own, never a 'Qwenematics' one)."""
    found = next((x for x in winshot.list_windows() if x["hwnd"] == hwnd), None) if hwnd else None
    if found is None:
        raise HarnessError("that window is gone: refresh the list and pick it again")
    return found


def _reimagine_prefs(b: ReimagineIn) -> dict:
    d = b.model_dump(exclude_none=True, exclude={"hwnd", "clear_crop"})
    if b.clear_crop:
        d["crop"] = None
    return d


@app.get("/api/reimagine")
async def reimagine_info():
    from .llm.roles import REIMAGINE_PRESETS
    wins = await asyncio.to_thread(winshot.list_windows)
    prefs = H.reimagine_prefs() if H.project else None
    pick = winshot.find(wins, *(((prefs or {}).get("window") or {}).get(k) for k in ("exe", "title")))
    return {"available": winshot.available(), "windows": wins, "presets": REIMAGINE_PRESETS, "prefs": prefs,
            "selected": pick["hwnd"] if pick else None, "status": H.reimagine_status()}


@app.get("/api/reimagine/windows")
async def reimagine_windows():
    return await asyncio.to_thread(winshot.list_windows)


@app.put("/api/reimagine")
async def reimagine_prefs(b: ReimagineIn):
    proj()
    d = _reimagine_prefs(b)
    if b.hwnd:
        d["window"] = _window(b.hwnd)
    H.set_reimagine_prefs(d)
    return H.reimagine_prefs()


@app.get("/api/reimagine/preview")
async def reimagine_preview(hwnd: int):
    """One whole-window capture (no crop, no trim), for checking the window and drawing the crop."""
    win = _window(hwnd)
    try:
        g = await asyncio.to_thread(winshot.capture, win["hwnd"], False, None)
    except winshot.WinshotError as e:
        raise HarnessError(str(e))
    return Response(g.png, media_type="image/png", headers={**NO_CACHE, "X-Black": "1" if g.black else "0"})


@app.post("/api/reimagine/start")
async def reimagine_start(b: ReimagineIn):
    proj()
    win = _window(b.hwnd)
    prefs = {**H.reimagine_prefs(), **_reimagine_prefs(b)}
    await H.ensure_object_info("image")
    return await H.reimagine_start(win, prefs["instructions"], int(prefs["in_flight"]), bool(prefs["skip_unchanged"]),
                                   bool(prefs["trim"]), prefs.get("crop"))


@app.post("/api/reimagine/stop")
async def reimagine_stop():
    return await H.reimagine_stop()


# ------------------------------------------------------------------ gallery (every project, read-only)
@app.get("/api/gallery")
async def gallery_images(project: str = "all", collection: str | None = None, versions: str = "current",
                         sources: bool = False):
    try:
        return await asyncio.to_thread(gallery.images, H.settings.projects_root, project, collection, versions, sources)
    except gallery.GalleryError as e:
        raise HTTPException(404, str(e))


@app.get("/api/gallery/file")
async def gallery_file(project: str, id: int, size: int = 0):
    try:
        path = await asyncio.to_thread(gallery.file_path, H.settings.projects_root, project, id)
    except gallery.GalleryError as e:
        raise HTTPException(404, str(e))
    if not path.is_file():
        raise HTTPException(404, "file missing on disk")
    if size:
        pdir = gallery.project_dir(H.settings.projects_root, project)
        path = await asyncio.to_thread(gallery.thumb, path, pdir / "media" / "thumbs", str(id), min(max(size, 64), 2048))
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


class RefIn(BaseModel):
    name: str
    kind: str
    description: str
    tags: list[str] = []
    enhance: bool = True                   # off: description is the exact Krea prompt
    aspect: str | None = None              # image-only projects: overrides the kind's frame


@app.post("/api/references")
async def create_ref(r: RefIn):
    if r.aspect:
        await H.ensure_object_info("image")
    ref_id, job = H.create_reference(r.name, r.kind, r.description, r.tags, enhance=r.enhance, aspect=r.aspect)
    return {"ref_id": ref_id, "job_id": job}


class ReviseIn(BaseModel):
    change: str | None = None
    prompt: str | None = None              # an edited Krea prompt
    enhance: bool = True


@app.post("/api/references/{ref_id}/revise")
async def revise_ref(ref_id: int, c: ReviseIn):
    return {"job_id": H.revise_reference(ref_id, c.change, c.prompt, c.enhance)}


class VariationsIn(BaseModel):
    count: int = 3


@app.post("/api/references/{ref_id}/variations")
async def ref_variations(ref_id: int, v: VariationsIn):
    return {"job_ids": H.make_variations(ref_id, v.count)}


@app.post("/api/references/upload")
async def upload_ref(file: UploadFile = File(...), name: str = Form(...), kind: str = Form("character"),
                     description: str = Form(""), ref_id: int | None = Form(None)):
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / Path(file.filename or "upload.png").name
        with open(tmp, "wb") as f:
            shutil.copyfileobj(file.file, f)
        vid = H.import_reference_file(tmp, name, kind, description, ref_id)
    return {"version_id": vid}


@app.get("/api/references/{ref_id}/impact")
async def ref_impact(ref_id: int):
    with proj().session() as s:
        imp = deps.ref_impact(s, ref_id)
    return {"shots": imp.shots, "rendered": imp.rendered_count}


class ApplyIn(BaseModel):
    version_id: int
    shot_ids: list[int] | None = None


@app.post("/api/references/{ref_id}/apply_version")
async def apply_version(ref_id: int, a: ApplyIn):
    return {"changed_shots": H.apply_ref_version(ref_id, a.version_id, a.shot_ids)}


def _plan_json(plan: deps.DeletePlan, p: Project) -> dict:
    return {"summary": plan.summary, "blocked_by": plan.blocked_by,
            "files": [str(p.abspath(f)) for f in plan.files],
            "bytes": sum(f.bytes for f in plan.files)}


@app.get("/api/references/{ref_id}/delete_plan")
async def ref_delete_plan(ref_id: int, cascade: bool = False):
    p = proj()
    with p.session() as s:
        return _plan_json(deps.ref_delete_plan(s, ref_id, cascade), p)


@app.delete("/api/references/{ref_id}")
async def delete_ref(ref_id: int, cascade: bool = False):
    p = proj()
    with p.session() as s:
        failed = deps.apply_delete(p, s, deps.ref_delete_plan(s, ref_id, cascade))
    bus.publish("reference", id=ref_id, deleted=True)
    bus.publish("shot", id=None)
    return {"failed": failed}


@app.delete("/api/ref_versions/{version_id}")
async def delete_ref_version(version_id: int, cascade: bool = False):
    p = proj()
    with p.session() as s:
        v = s.get(m.RefVersion, version_id)
        ref_id = v.ref_id if v else None
        failed = deps.apply_delete(p, s, deps.ref_version_delete_plan(s, version_id, cascade))
        ref = s.get(m.Reference, ref_id) if ref_id else None
        if ref and ref.current_version_id is None:
            last = s.exec(select(m.RefVersion).where(m.RefVersion.ref_id == ref_id).order_by(m.RefVersion.n.desc())).first()
            ref.current_version_id = last.id if last else None
            s.add(ref)
    bus.publish("reference", id=ref_id)
    return {"failed": failed}


def _keep_only_plan(s, ref_id: int, version_id: int, cascade: bool) -> deps.DeletePlan:
    v = s.get(m.RefVersion, version_id)
    if v is None or v.ref_id != ref_id:
        raise HTTPException(404, "no such version of this reference")
    plan = deps.DeletePlan()
    for o in s.exec(select(m.RefVersion).where(m.RefVersion.ref_id == ref_id, m.RefVersion.id != version_id)).all():
        plan.merge(deps.ref_version_delete_plan(s, o.id, cascade))
    return plan


@app.get("/api/references/{ref_id}/keep_only/{version_id}")
async def keep_only_plan(ref_id: int, version_id: int, cascade: bool = False):
    p = proj()
    with p.session() as s:
        return _plan_json(_keep_only_plan(s, ref_id, version_id, cascade), p)


@app.post("/api/references/{ref_id}/keep_only/{version_id}")
async def keep_only(ref_id: int, version_id: int, cascade: bool = False):
    """Make this version current and delete every other version of the reference."""
    p = proj()
    with p.session() as s:
        plan = _keep_only_plan(s, ref_id, version_id, cascade)
        if plan.blocked_by:
            raise HTTPException(409, "other versions are in use: " + "; ".join(plan.blocked_by))
        ref = s.get(m.Reference, ref_id)
        ref.current_version_id = version_id
        s.add(ref)
        s.flush()
        failed = deps.apply_delete(p, s, plan)
    bus.publish("reference", id=ref_id)
    bus.publish("shot", id=None)
    return {"failed": failed, "removed": len(plan.files)}


@app.post("/api/references/{ref_id}/current/{version_id}")
async def set_current(ref_id: int, version_id: int):
    with proj().session() as s:
        ref = s.get(m.Reference, ref_id)
        ref.current_version_id = version_id
        s.add(ref)
    bus.publish("reference", id=ref_id)
    return {"ok": True}


# ------------------------------------------------------------------ shots
def _shot_json(s, x: m.Shot, wf: str, jobs: dict[int, m.Job]) -> dict:
    d = x.model_dump()
    d["slots"] = H.shot_slots(x.id)
    j = jobs.get(x.id)
    d["job"] = {"id": j.id, "state": j.state, "progress": j.progress, "message": j.message} if j else None
    d["stale"] = not j and deps.is_stale(s, x, x.workflow or wf)    # a running job replaces the clip anyway
    d["renders"] = [{"id": r.id, "stage": r.stage, "seed": r.seed, "file_id": r.file_id, "picked": r.picked,
                     "parent_id": r.parent_id, "score": (r.critic or {}).get("score"), "critic": r.critic,
                     "created": r.created, "prompt": r.prompt}
                    for r in s.exec(select(m.Render).where(m.Render.shot_id == x.id).order_by(m.Render.id)).all()]
    return d


@app.get("/api/shots")
async def shots():
    wf = H.registry.get("minimax_h3").key
    jobs = H.active_shot_jobs()
    with proj().session() as s:
        return [_shot_json(s, x, wf, jobs) for x in s.exec(select(m.Shot).order_by(m.Shot.order)).all()]


@app.post("/api/shots")
async def create_shot(fields: dict[str, Any]):
    return {"shot_id": H.upsert_shot(None, **fields)}


@app.patch("/api/shots/{shot_id}")
async def update_shot(shot_id: int, fields: dict[str, Any]):
    return {"shot_id": H.upsert_shot(shot_id, **fields)}


@app.post("/api/shots/reorder")
async def reorder(ids: list[int]):
    with proj().session() as s:
        for i, sid in enumerate(ids, 1):
            x = s.get(m.Shot, sid)
            if x:
                x.order = float(i)
                s.add(x)
    bus.publish("shot", id=None)
    return {"ok": True}


class SlotIn(BaseModel):
    ref_id: int | None = None
    version_id: int | None = None
    role: str = "subject"


@app.post("/api/shots/{shot_id}/slots")
async def add_slot(shot_id: int, sl: SlotIn):
    return H.assign_ref(shot_id, ref_id=sl.ref_id, version_id=sl.version_id, role=sl.role)


@app.delete("/api/shots/{shot_id}/slots/{slot_id}")
async def del_slot(shot_id: int, slot_id: int):
    H.remove_slot(shot_id, slot_id)
    return {"ok": True}


class RenderIn(BaseModel):
    change: str | None = None
    rewrite_prompt: bool = False
    seeds: int | None = None
    enhance: bool = True                   # off: the saved prompt goes through verbatim


@app.post("/api/shots/{shot_id}/render")
async def render(shot_id: int, r: RenderIn):
    return {"job_id": H.render_shot(shot_id, r.rewrite_prompt, r.change, r.seeds, r.enhance)}


@app.post("/api/shots/{shot_id}/final/{render_id}")
async def set_final(shot_id: int, render_id: int):
    with proj().session() as s:
        x, r = s.get(m.Shot, shot_id), s.get(m.Render, render_id)
        if x is None or r is None or r.shot_id != shot_id:
            raise HarnessError(f"render {render_id} does not belong to shot {shot_id}")
        x.final_render_id = render_id
        s.add(x)
    bus.publish("shot", id=shot_id)
    return {"ok": True}


@app.get("/api/shots/{shot_id}/delete_plan")
async def shot_delete_plan(shot_id: int, orphan_refs: bool = False):
    p = proj()
    with p.session() as s:
        return _plan_json(deps.shot_delete_plan(s, shot_id, orphan_refs), p)


@app.delete("/api/shots/{shot_id}")
async def delete_shot(shot_id: int, orphan_refs: bool = False):
    p = proj()
    with p.session() as s:
        failed = deps.apply_delete(p, s, deps.shot_delete_plan(s, shot_id, orphan_refs), force=True)
    bus.publish("shot", id=shot_id, deleted=True)
    return {"failed": failed}


@app.delete("/api/renders/{render_id}")
async def delete_render(render_id: int):
    p = proj()
    with p.session() as s:
        r = s.get(m.Render, render_id)
        sid = r.shot_id if r else None
        failed = deps.apply_delete(p, s, deps.render_delete_plan(s, render_id))
    bus.publish("shot", id=sid)
    return {"failed": failed}


# ------------------------------------------------------------------ jobs
@app.get("/api/jobs")
async def jobs(limit: int = 50):
    with proj().session() as s:
        return s.exec(select(m.Job).order_by(m.Job.id.desc()).limit(limit)).all()


@app.post("/api/jobs/{job_id}/cancel")
async def cancel(job_id: int):
    await H.queue.cancel(job_id)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/pick/{render_id}")
async def pick(job_id: int, render_id: int):
    H.choose_preview(job_id, render_id)
    return {"ok": True}


# ------------------------------------------------------------------ chat
class ChatIn(BaseModel):
    text: str
    attachments: list[dict] = []


@app.get("/api/chat")
async def chat_history(limit: int = 200):
    with proj().session() as s:
        rows = s.exec(select(m.ChatMessage).order_by(m.ChatMessage.id.desc()).limit(limit)).all()
    return list(reversed(rows))


@app.post("/api/chat")
async def chat(c: ChatIn):
    proj()
    if D.busy:
        raise HTTPException(409, "Qwen is still answering")

    async def run():
        try:
            await D.turn(c.text, c.attachments)
        except Exception as e:
            log.exception("chat turn failed")
            bus.publish("chat_error", error=f"{type(e).__name__}: {e}")
    asyncio.create_task(run())
    return {"ok": True}


@app.post("/api/chat/stop")
async def chat_stop():
    """Stop Qwen's current turn; renders it already started keep going."""
    return {"stopped": D.stop()}


# ------------------------------------------------------------------ files
def _file(file_id: int) -> tuple[m.FileRec, Path]:
    p = proj()
    with p.session() as s:
        f = s.get(m.FileRec, file_id)
    if f is None:
        raise HTTPException(404, "no such file")
    return f, p.abspath(f)


# File ids restart at 1 in every project (and can be reused after a delete), so the
# same URL can mean a different file: make the browser revalidate (cheap 304s).
NO_CACHE = {"Cache-Control": "no-cache"}


@app.get("/api/files/{file_id}")
async def get_file(file_id: int):
    _, path = _file(file_id)
    if not path.exists():
        raise HTTPException(404, "file missing on disk")
    return FileResponse(path, headers=NO_CACHE)


@app.get("/api/files/{file_id}/thumb")
async def thumb(file_id: int, size: int = 320):
    f, path = _file(file_id)
    if not path.exists():
        raise HTTPException(404, "file missing on disk")
    tdir = proj().media("thumbs")
    stamp = int(path.stat().st_mtime)
    out = tdir / f"{file_id}_{stamp}_{size}.jpg"
    if not out.exists():
        src = path
        if path.suffix.lower() in (".mp4", ".webm", ".mov"):
            frame = tdir / f"{file_id}_{stamp}_frame.jpg"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "1", "-i", str(path), "-frames:v", "1", str(frame)],
                           capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            src = frame
        with Image.open(src) as im:
            im = im.convert("RGB")
            im.thumbnail((size, size))
            im.save(out, "JPEG", quality=85)
    return FileResponse(out, headers=NO_CACHE)


@app.post("/api/files/{file_id}/reveal")
async def reveal(file_id: int):
    _, path = _file(file_id)
    reveal_in_explorer(path)
    return {"ok": True}


class SaveAsIn(BaseModel):
    dest: str


@app.post("/api/files/{file_id}/save_as")
async def save_as(file_id: int, body: SaveAsIn):
    _, path = _file(file_id)
    dest = Path(body.dest)
    if dest.is_dir():
        dest = dest / path.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, dest)
    return {"path": str(dest)}


# ------------------------------------------------------------------ cleanup / export
@app.get("/api/cleanup/plan")
async def cleanup_plan():
    p = proj()
    with p.session() as s:
        return _plan_json(deps.orphan_plan(s), p)


@app.post("/api/cleanup")
async def cleanup():
    p = proj()
    with p.session() as s:
        plan = deps.orphan_plan(s)
        failed = deps.apply_delete(p, s, plan, force=True)
    for cache in ("proxies", "frames", "thumbs"):
        shutil.rmtree(p.media(cache), ignore_errors=True)
    bus.publish("shot", id=None)
    bus.publish("reference", id=None)
    return {"failed": failed, "removed": len(plan.files)}


class CutIn(BaseModel):
    name: str | None = None
    loudnorm: bool = True
    upscale: bool = True                   # off: join the timeline previews as they are


@app.post("/api/final_cut")
async def final_cut(c: CutIn):
    return {"job_id": H.final_cut(c.name, c.loudnorm, c.upscale)}


@app.get("/api/final_cut/plan")
async def final_cut_plan():
    return H.cut_sources()


@app.get("/api/exports")
async def exports():
    with proj().session() as s:
        return s.exec(select(m.FileRec).where(m.FileRec.kind == "export").order_by(m.FileRec.id.desc())).all()


# ------------------------------------------------------------------ frontend
DIST = ROOT / "frontend" / "dist"


class UI(StaticFiles):
    """index.html must be revalidated, or browsers keep loading the previous build's
    hashed bundle after a rebuild. The hashed assets themselves may cache."""
    async def get_response(self, path, scope):
        r = await super().get_response(path, scope)
        if not path.startswith("assets/"):
            r.headers["Cache-Control"] = "no-cache"
        return r


if DIST.exists():
    app.mount("/", UI(directory=DIST, html=True), name="ui")


APP_IDS = {"qwenematics", "qwen-video-harness"}   # the old id, so a copy started before the rename is found


def main():
    global SERVER
    import uvicorn
    import webbrowser
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    url = f"http://127.0.0.1:{PORT}"
    if procs.port_in_use(PORT):
        try:
            running = httpx.get(f"{url}/api/ping", timeout=5).json().get("app") in APP_IDS
        except (httpx.HTTPError, ValueError):
            running = False
        if running:
            print(f"Qwenematics is already running at {url} - opening it. "
                  "Use the Shut down button (top right) to stop it.")
            webbrowser.open(url)
            raise SystemExit(0)
        who = procs.listener(PORT) or {}
        print(f"Port {PORT} is used by another program ({who.get('name', '?')}, pid {who.get('pid', '?')}). "
              "Close it and start Qwenematics again.")
        raise SystemExit(1)
    SERVER = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="info",
                                          timeout_graceful_shutdown=3))   # don't wait on open browser tabs
    if "--open" in __import__("sys").argv:
        import threading
        threading.Timer(2.5, webbrowser.open, (url,)).start()
    SERVER.run()


if __name__ == "__main__":
    main()
