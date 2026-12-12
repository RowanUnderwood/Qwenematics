"""The harness's domain layer. The HTTP API and Qwen's tools both call into this.

One Harness per process holds the servers, the workflow registry, the LLM and the
open project. Long work (renders, the final cut) runs as queued jobs; everything
else is a quick DB operation.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from PIL import Image
from sqlmodel import select

from .comfy.client import ComfyClient
from .comfy.manifest import Registry, WorkflowError
from .comfy.runner import Runner
from .config import ROOT, Settings, get_settings, load_state, save_state
from .db import deps
from .db import models as m
from .db.project import Project, next_id
from .events import bus
from .jobs.gpu_pool import GpuPool
from .power import PowerBudget
from .jobs.queue import JobCtx, JobQueue
from . import styles
from .llm import media, roles
from .render import caption
from .llm.client import LLM

log = logging.getLogger(__name__)
PLACE_TEXT_TIMEOUT_S = 45
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

IMAGE_WF, VIDEO_WF = "krea2", "minimax_h3"
ROLE_SLOT_ORDER = {"first_frame": 0, "last_frame": 1, "subject": 2, "style": 3}

DEFAULT_PROJECT_SETTINGS: dict[str, Any] = {
    "video_aspect": "16:9 (Widescreen)",
    "krea_style": None,                          # locked style name from the Krea style library
    "params": {IMAGE_WF: {}, VIDEO_WF: {}},     # user-locked overrides per workflow
    "iterate": {},                               # overrides of settings.yaml 'iterate'
    "auto_review": True,                         # Qwen comments on each finished batch of renders
}


class HarnessError(Exception):
    pass


class Harness:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        s = self.settings
        self.registry = Registry(s.workflows_root, s.preferred_workflows)
        self.clients = {n: ComfyClient(c["url"], n) for n, c in s.servers.items()}
        self.object_info: dict[str, dict] = {}
        self.runner = Runner(self.registry, self.clients, self.object_info, s.comfy_dir,
                             {n: c.get("param_overrides") or {} for n, c in s.servers.items()},
                             input_dir=s.comfy_input_dir, output_dir=s.comfy_output_dir, temp_dir=s.comfy_temp_dir,
                             patches={n: c.get("graph_patches") or {} for n, c in s.servers.items()})
        self.llm = self._make_llm()
        self.review_hook: Callable[[dict], None] | None = None   # set by the server: Director.queue_review
        self.project: Project | None = None
        self.queue: JobQueue | None = None
        self.picks: dict[int, tuple[asyncio.Event, list]] = {}    # job id -> (event, [chosen render id])
        self.mister_session = None                                # mister_mode.MisterSession while one runs
        self.reimagine_session = None                             # reimagine_mode.ReimagineSession while one runs
        self.krea_on_video: list[str] = ["video server not checked yet"]   # problems running Krea there
        g = s.gpu_sharing
        self.extra = [n for n, c in s.servers.items() if c.get("role") == "extra"]
        self.krea_on_extra: dict[str, list[str]] = {n: ["not checked yet"] for n in self.extra}
        self.minimax_on_extra: dict[str, list[str]] = {n: ["not checked yet"] for n in self.extra}
        self.power = PowerBudget(lambda: {**(s.raw.get("power") or {}), **(load_state(s.projects_root).get("power") or {})},
                                 mark=lambda capped: save_state(s.projects_root, power_capped=True if capped else None),
                                 marked=lambda: bool(load_state(s.projects_root).get("power_capped")))
        self._power_task: asyncio.Task | None = None
        self._power_retry = 0.0
        self.pool = GpuPool(free=lambda name: self.clients[name].free(),
                            can_borrow=self._can_borrow_video,
                            backlog=lambda: self.queue.pending("image") if self.queue else 0,
                            min_backlog=self._borrow_threshold,
                            queued=lambda: self.queue.queues["image"].qsize() if self.queue else 0,
                            est={k: float(v) for k, v in (g.get("est_seconds") or {}).items()},
                            on_change=lambda: bus.publish("servers"),
                            extra=self.extra, usable=self._extra_usable,
                            video_extra=[n for n in self.extra if s.servers[n].get("video")],
                            video_usable=lambda n: self._extra_usable(n) and not self.minimax_on_extra.get(n),
                            power_ok=lambda: not self.power.enabled() or self.power.capped,
                            request_power=self._request_power, on_busy=self.power.busy_changed,
                            single=s.single_gpu)

    def _extra_usable(self, name: str) -> bool:
        """An extra GPU takes images when it's up, runs Krea, and its LLM condition holds
        (the 4090 only while Qwen runs on another machine)."""
        need = self.settings.servers[name].get("requires_llm")
        return (name in self.object_info and not self.krea_on_extra.get(name)
                and (not need or self.settings.llm["backend"] == need))

    def _request_power(self):
        """The pool wants a third GPU: cap the limits once (retry at most every 60 s)."""
        if (self._power_task and not self._power_task.done()) or time.monotonic() < self._power_retry:
            return

        async def cap():
            if await self.power.allow_third():
                self.pool.power_changed()
            else:
                self._power_retry = time.monotonic() + 60
                bus.publish("servers")
        self._power_task = asyncio.get_running_loop().create_task(cap())

    def _make_llm(self, c: dict | None = None) -> LLM:
        c = c or self.settings.llm
        return LLM(c["base_url"], c["model"], c.get("reasoning_effort", "low"),
                   thinking_control=c.get("thinking_control") or "reasoning_effort", efforts=c.get("efforts"),
                   prefer=c.get("prefer_model"))

    def llm_jobs(self) -> int:
        """Image and video jobs queued or running: they call the LLM."""
        return sum(self.queue.pending(l) for l in ("image", "video")) if self.queue else 0

    async def set_llm(self, **changes):
        """Switch the LLM backend or edit the remote's url/model or the local model pick (state file `llm`), then
        rebuild the client. The caller makes sure nothing is mid-call."""
        st = dict(load_state(self.settings.projects_root).get("llm") or {})
        st.update({k: v for k, v in changes.items() if v is not None})
        save_state(self.settings.projects_root, llm=st)
        old, self.llm = self.llm, self._make_llm()
        await old.close()

    def _can_borrow_video(self) -> bool:
        return (self.settings.gpu_sharing.get("image_on_video_gpu", "auto") != "off"
                and not self.krea_on_video and "video" in self.object_info)

    def _borrow_threshold(self) -> int:
        """Image jobs needed to borrow a 5090 without Krea loaded. An image-only project has
        no MiniMax to switch back to, so even one image is worth it."""
        return 1 if self.image_only() else int(self.settings.gpu_sharing.get("min_backlog", 2))

    def gpu_label(self, server: str) -> str:
        return self.settings.servers.get(server, {}).get("expect_gpu", server).replace("RTX ", "")

    # ------------------------------------------------------------ servers
    async def refresh_servers(self, full: bool = False) -> dict:
        """Ping servers. object_info (large) is fetched when a server first appears up,
        or on full=True (e.g. after installing nodes or models)."""
        status = {}
        changed = False
        for name, c in self.clients.items():
            up = await c.alive()
            status[name] = {"url": c.base, "up": up}
            if not up and name in self.object_info:
                del self.object_info[name]
                changed = True
            if up:
                try:
                    if full or name not in self.object_info:
                        self.object_info[name] = await c.object_info()
                        changed = True
                    st = await c.system_stats()
                    status[name]["gpu"] = ", ".join(d["name"] for d in st.get("devices", []))
                except Exception as e:
                    status[name]["error"] = str(e)
        if changed:
            if full:
                self.registry.reload()
            self.registry.check_all(self.object_info, self.runner.overrides, self.runner.patches)
            self._check_krea_on_video()
        for name in self.clients:
            if name in status:
                status[name]["loaded"] = self.pool.loaded.get(name)
        c = self.settings.llm
        for n in self.extra:
            need = self.settings.servers[n].get("requires_llm")
            if n in status:
                status[n]["needs_llm"] = need if need and c["backend"] != need else None
                status[n]["extra"] = True
        status["llm"] = {"url": self.llm.base, "up": await self.llm.alive(), "model": self.llm.model,
                         "backend": c["backend"], "remote": c["backend"] == "remote"}
        return status

    def _check_krea_on_video(self):
        """Krea normally targets the image server; check it also runs on the video one
        (same ComfyUI install, so normally yes) before images may borrow the 5090."""
        try:
            wv = self.registry.get(IMAGE_WF)
        except Exception as e:
            self.krea_on_video = [str(e)]
            return
        ov = lambda server, wf: (self.runner.overrides.get(server) or {}).get(wf)
        pt = lambda server, wf: (self.runner.patches.get(server) or {}).get(wf)
        oi = self.object_info.get("video")
        self.krea_on_video = (["video server is down"] if oi is None
                              else wv.problems_on(oi, ov("video", IMAGE_WF), pt("video", IMAGE_WF)))
        for n in self.extra:
            oi = self.object_info.get(n)
            self.krea_on_extra[n] = [f"{n} server is down"] if oi is None else wv.problems_on(oi, ov(n, IMAGE_WF), pt(n, IMAGE_WF))
            try:
                vv = self.registry.get(VIDEO_WF)
                self.minimax_on_extra[n] = ([f"{n} server is down"] if oi is None
                                            else vv.problems_on(oi, ov(n, VIDEO_WF), pt(n, VIDEO_WF)))
            except Exception as e:
                self.minimax_on_extra[n] = [str(e)]

    def workflows_status(self) -> list[dict]:
        out = []
        for wf_id, vs in self.registry.versions.items():
            for v, wv in sorted(vs.items()):
                out.append({"key": wv.key, "label": wv.manifest.get("label"), "server": wv.manifest.get("server"),
                            "checked": wv.manifest.get("server") in self.object_info,
                            "usable": wv.usable, "problems": wv.problems,
                            "preferred": self.registry.preferred.get(wf_id) == v})
        for path, err in self.registry.errors.items():
            out.append({"key": path, "usable": False, "problems": [err]})
        return out

    # ------------------------------------------------------------ projects
    async def open_project(self, path: Path) -> Project:
        await self.close_project()
        self.project = Project.open(path)
        with self.project.session() as s:      # 'rendering' left by a job that died with the old process
            for sh in s.exec(select(m.Shot).where(m.Shot.status == "rendering")).all():
                sh.status = "done" if sh.final_render_id else "draft"
                s.add(sh)
        self._start_queue()
        return self.project

    async def create_project(self, name: str, image_only: bool = False) -> Project:
        await self.close_project()
        self.project = Project.create(self.settings.projects_root, name)
        with self.project.session() as s:
            s.add(m.Meta(key="settings", value=json.dumps(DEFAULT_PROJECT_SETTINGS)))
            if image_only:      # its own row: saving or resetting the settings blob must not touch it
                s.add(m.Meta(key="mode", value="image"))
        self._start_queue()
        return self.project

    def _start_queue(self):
        gs = self.settings.gpu_sharing
        width = max(1, int(gs.get("image_jobs_in_flight", 3)))
        # Shot jobs hold the 5090 only to render, so several run at once: one renders while
        # the next writes its prompt and the last one's previews are judged (video_slot orders them).
        shots = max(1, int(gs.get("shot_jobs_in_flight", 3)))
        self.queue = JobQueue(self.project, {"image": width, "video": shots, "local": 1})
        self.queue.start()

    async def close_project(self):
        await self.mister_stop("the project was closed")
        await self.reimagine_stop("the project was closed")
        if self.queue:
            await self.queue.stop()
        if self.project:
            self.project.close()
        self.project, self.queue = None, None

    # ------------------------------------------------------------ MiSTer Inspired mode
    MISTER_META = "mister"

    def mister_prefs(self) -> dict:
        """The project's MiSTer panel choices (own Meta row: settings saves/resets replace the settings blob)."""
        with self.p().session() as s:
            row = s.get(m.Meta, self.MISTER_META)
        prefs = {"host": None, "preset": "faithful", "instructions": roles.MISTER_PRESETS["faithful"], "in_flight": 2,
                 "skip_unchanged": True, "scaled": False}
        return {**prefs, **(json.loads(row.value) if row else {})}

    def set_mister_prefs(self, prefs: dict):
        keep = {k: prefs[k] for k in ("host", "preset", "instructions", "in_flight", "skip_unchanged", "scaled") if k in prefs}
        with self.p().session() as s:
            s.merge(m.Meta(key=self.MISTER_META, value=json.dumps({**self.mister_prefs(), **keep})))

    def mister_status(self) -> dict:
        return self.mister_session.status() if self.mister_session else {"state": "idle"}

    async def mister_start(self, host: str, instructions: str, in_flight: int = 2, skip_unchanged: bool = True,
                           scaled: bool = False) -> dict:
        from .mister_mode import MisterSession
        if not self.image_only():
            raise HarnessError("MiSTer mode adds images to an image-only project: open or create one first")
        self._no_live_session()
        wv = self.registry.get(IMAGE_WF)
        if not wv.usable:
            raise HarnessError(f"{wv.key} is not usable: {wv.problems[:3]}")
        self.set_mister_prefs({"host": host, "instructions": instructions, "in_flight": in_flight,
                               "skip_unchanged": skip_unchanged, "scaled": scaled})
        self.mister_session = MisterSession(self, host, instructions, in_flight, skip_unchanged, scaled)
        self.mister_session.start()
        return self.mister_status()

    async def mister_stop(self, reason: str = "stopped") -> dict:
        sess = self.mister_session
        if sess and sess.state in ("starting", "running"):
            await sess.stop(reason)
        return self.mister_status()

    def _no_live_session(self):
        """One live session at a time: MiSTer and Reimagine both want every image GPU."""
        for sess in (self.mister_session, self.reimagine_session):
            if sess and sess.live:
                raise HarnessError(f"a {sess.NOUN} session on {sess.source_name} is already running: stop it first")

    # ------------------------------------------------------------ Reimagine mode
    REIMAGINE_META = "reimagine"
    REIMAGINE_KEYS = ("window", "preset", "instructions", "in_flight", "skip_unchanged", "trim", "crop")

    def reimagine_prefs(self) -> dict:
        """The project's Reimagine panel choices. `window` is {exe, title}: hwnds don't survive a restart."""
        with self.p().session() as s:
            row = s.get(m.Meta, self.REIMAGINE_META)
        prefs = {"window": None, "preset": "faithful", "instructions": roles.REIMAGINE_PRESETS["faithful"],
                 "in_flight": 2, "skip_unchanged": True, "trim": True, "crop": None}
        return {**prefs, **(json.loads(row.value) if row else {})}

    def set_reimagine_prefs(self, prefs: dict):
        keep = {k: prefs[k] for k in self.REIMAGINE_KEYS if k in prefs}
        if isinstance(keep.get("window"), dict):
            keep["window"] = {k: keep["window"].get(k) for k in ("exe", "title")}
        with self.p().session() as s:
            s.merge(m.Meta(key=self.REIMAGINE_META, value=json.dumps({**self.reimagine_prefs(), **keep})))

    def reimagine_status(self) -> dict:
        return self.reimagine_session.status() if self.reimagine_session else {"state": "idle"}

    async def reimagine_start(self, window: dict, instructions: str, in_flight: int = 2, skip_unchanged: bool = True,
                              trim: bool = True, crop: dict | None = None) -> dict:
        from .reimagine_mode import ReimagineSession
        if not self.image_only():
            raise HarnessError("Reimagine adds images to an image-only project: open or create one first")
        self._no_live_session()
        wv = self.registry.get(IMAGE_WF)
        if not wv.usable:
            raise HarnessError(f"{wv.key} is not usable: {wv.problems[:3]}")
        self.set_reimagine_prefs({"window": window, "instructions": instructions, "in_flight": in_flight,
                                  "skip_unchanged": skip_unchanged, "trim": trim, "crop": crop})
        self.reimagine_session = ReimagineSession(self, window, instructions, in_flight, skip_unchanged, trim, crop)
        self.reimagine_session.start()
        return self.reimagine_status()

    async def reimagine_stop(self, reason: str = "stopped") -> dict:
        sess = self.reimagine_session
        if sess and sess.live:
            await sess.stop(reason)
        return self.reimagine_status()

    def p(self) -> Project:
        if self.project is None:
            raise HarnessError("no project is open")
        return self.project

    def image_only(self) -> bool:
        if self.project is None:
            return False
        with self.project.session() as s:
            row = s.get(m.Meta, "mode")
        return bool(row) and row.value == "image"

    def _require_video(self, what: str):
        if self.image_only():
            raise HarnessError(f"This is an image-only project, so it has no {what}. "
                               "Upgrade it to a full project in Settings to use them.")

    def upgrade_project(self):
        """Image-only -> full project. One way: a full project may then hold shots."""
        if not self.image_only():
            raise HarnessError("this is already a full project")
        with self.p().session() as s:
            s.delete(s.get(m.Meta, "mode"))
        self.chat_event("Upgraded to a full project: shots, the timeline and the story bible are now available.", [])

    async def ensure_object_info(self, server: str):
        """Fetch node info a server missed at startup (e.g. ComfyUI started after the harness);
        without it, enum checks such as the aspect ratio can't run."""
        if server not in self.object_info:
            await self.refresh_servers()
            if server in self.object_info:
                bus.publish("servers")

    def image_aspects(self) -> list[str] | None:
        """The Krea frames on offer, or None while the image server hasn't been seen."""
        return self.registry.get(IMAGE_WF).choices("aspect_ratio", self.object_info.get("image"))

    def project_settings(self) -> dict:
        with self.p().session() as s:
            row = s.get(m.Meta, "settings")
        cfg = json.loads(row.value) if row else {}
        merged = json.loads(json.dumps(DEFAULT_PROJECT_SETTINGS))
        for k, v in cfg.items():
            merged[k] = v
        return merged

    def set_project_settings(self, cfg: dict):
        with self.p().session() as s:
            s.merge(m.Meta(key="settings", value=json.dumps(cfg)))
        bus.publish("project_settings", settings=cfg)

    def auto_review(self) -> bool:
        return bool(self.project and self.project_settings().get("auto_review", True))

    def _finished(self, item: dict):
        """A render finished: hand it to the director's review queue (if reviews are on)."""
        if self.review_hook and self.auto_review():
            self.review_hook(item)

    def iterate_cfg(self) -> dict:
        return {**self.settings.iterate, **self.project_settings().get("iterate", {})}

    def chat_event(self, text: str, attachments: list[dict]):
        """A non-conversational chat line (render finished, etc.) shown with its media.
        The director's history skips role 'event', so these cost no context."""
        with self.p().session() as s:
            row = m.ChatMessage(role="event", content=text, attachments=attachments)
            s.add(row)
            s.flush()
            rid = row.id
        bus.publish("chat_message", id=rid, role="event", content=text, attachments=attachments)

    # ------------------------------------------------------------ bible
    def bible_text(self, max_chars: int = 6000) -> str:
        with self.p().session() as s:
            rows = s.exec(select(m.BibleEntry).order_by(m.BibleEntry.kind, m.BibleEntry.id)).all()
        parts = [f"[{r.kind}] {r.title}: {r.body}".strip() for r in rows]
        text = "\n".join(parts)
        return text[:max_chars]

    def update_bible(self, kind: str, title: str, body: str, entry_id: int | None = None) -> m.BibleEntry:
        with self.p().session() as s:
            e = s.get(m.BibleEntry, entry_id) if entry_id else s.exec(
                select(m.BibleEntry).where(m.BibleEntry.kind == kind, m.BibleEntry.title == title)).first()
            if e is None:
                e = m.BibleEntry(kind=kind, title=title)
            e.kind, e.title, e.body, e.updated = kind, title, body, m.now()
            s.add(e)
            s.flush()
        bus.publish("bible", id=e.id)
        return e

    def image_digest(self, max_chars: int = 2500, exclude: int | None = None) -> str:
        """Image-only projects have no bible: recent finished images give the Krea writer
        the wording to reuse for recurring subjects."""
        parts, used = [], 0
        with self.p().session() as s:
            for ref in s.exec(select(m.Reference).order_by(m.Reference.id.desc())).all():
                v = s.get(m.RefVersion, ref.current_version_id) if ref.current_version_id else None
                text = (v.caption or ref.description[:200]) if v and ref.id != exclude else ""   # the caption describes what it looks like now
                if not text:
                    continue
                line = f"[{ref.kind}] {ref.name}: {text}"
                if used + len(line) > max_chars:
                    break
                parts.append(line)
                used += len(line) + 1
        return "\n".join(parts)

    # ------------------------------------------------------------ references
    def search_references(self, text: str = "", kind: str | None = None, limit: int = 8) -> list[dict]:
        words = [w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2]
        out = []
        with self.p().session() as s:
            for ref in s.exec(select(m.Reference)).all():
                if kind and ref.kind != kind:
                    continue
                v = s.get(m.RefVersion, ref.current_version_id) if ref.current_version_id else None
                hay = {"name": ref.name.lower(), "tags": " ".join(ref.tags).lower(),
                       "cap": (v.caption if v else "").lower(), "desc": ref.description.lower()}
                score = sum(3 * (w in hay["name"]) + 2 * (w in hay["tags"]) + (w in hay["cap"]) + (w in hay["desc"])
                            for w in words) if words else 1
                if score:
                    out.append((score, self.ref_summary(s, ref)))
        out.sort(key=lambda x: -x[0])
        return [r for _, r in out[:limit]]

    def ref_summary(self, s, ref: m.Reference) -> dict:
        v = s.get(m.RefVersion, ref.current_version_id) if ref.current_version_id else None
        imp = deps.ref_impact(s, ref.id)
        return {"ref_id": ref.id, "name": ref.name, "kind": ref.kind, "tags": ref.tags,
                "description": ref.description, "current_version": v.id if v else None,
                "version_n": v.n if v else None, "caption": v.caption if v else "",
                "file_id": v.file_id if v else None, "collection": ref.collection, "created": ref.created,
                "used_in_shots": sorted({x["shot_id"] for x in imp.shots})}

    def create_reference(self, name: str, kind: str, description: str, tags: list[str] | None = None,
                         render: bool = True, enhance: bool = True, aspect: str | None = None,
                         collection: str = "") -> tuple[int, int | None]:
        """With enhance off, `description` is the exact Krea prompt (Qwen doesn't rewrite it).
        `aspect` overrides the kind's frame, in image-only projects only."""
        if self.image_only():
            if kind == "first_frame":
                raise HarnessError("first_frame is for video; choose another kind")
            aspect = self._check_aspect(aspect)
        else:
            aspect = None
        with self.p().session() as s:
            ref = m.Reference(name=name, kind=kind, description=description, tags=tags or [], collection=collection)
            s.add(ref)
            s.flush()
            ref_id = ref.id
        bus.publish("reference", id=ref_id)
        job = self.queue.submit("ref_image", "image", lambda ctx: self._ref_job(ctx, ref_id, None, None if enhance else description, enhance, aspect=aspect),
                                {"ref_id": ref_id, "name": name}) if render else None
        return ref_id, job

    def _check_aspect(self, aspect: str | None) -> str | None:
        """The exact Krea label for `aspect`; '1:1' or 'square' map to '1:1 (Square)'."""
        aspect = (aspect or "").strip() or None
        choices = self.image_aspects()
        if not aspect or not choices or aspect in choices:
            return aspect
        key = aspect.lower().replace(" ", "")
        for c in choices:
            ratio, _, label = c.partition(" (")
            if key in (ratio.replace(" ", ""), label.rstrip(")").lower().replace(" ", ""), c.lower().replace(" ", "")):
                return c
        raise HarnessError(f"unknown aspect ratio {aspect!r}; choose one of: {', '.join(choices)}")

    def active_ref_render(self, ref_id: int) -> m.Job | None:
        """A running or queued render that will change this reference. Variations don't count."""
        with self.p().session() as s:
            jobs = s.exec(select(m.Job).where(m.Job.kind == "ref_image", m.Job.state.in_(["queued", "running"]))).all()
        return next((j for j in jobs if j.payload.get("ref_id") == ref_id and j.payload.get("change") != "variation"), None)

    def revise_reference(self, ref_id: int, change: str | None = None, prompt: str | None = None,
                         enhance: bool = True, aspect: str | None = None) -> int:
        """A new version from a change request (Qwen rewrites the prompt) or from an edited
        prompt (sent as-is unless enhance, which has Qwen polish it). `aspect` changes the
        frame, in image-only projects only."""
        change, prompt = (change or "").strip() or None, (prompt or "").strip() or None
        if self.image_only():
            aspect = self._check_aspect(aspect)
        else:
            aspect = None
        if aspect and not change and not prompt:
            change = f"Recompose the image for a {aspect} frame."
        if not change and not prompt:
            raise HarnessError("describe a change or give a prompt")
        with self.p().session() as s:
            ref = s.get(m.Reference, ref_id)
            if ref is None:
                raise HarnessError(f"no reference {ref_id}")
            name = ref.name
        return self.queue.submit("ref_image", "image", lambda ctx: self._ref_job(ctx, ref_id, change, prompt, enhance, aspect=aspect),
                                 {"ref_id": ref_id, "name": name, "change": change or "edited prompt"})

    def make_variations(self, ref_id: int, count: int = 3) -> list[int]:
        """Image-only: re-render the current prompt with new seeds. Each result is a new
        version; the current one stays until the user picks another."""
        if not self.image_only():
            raise HarnessError("variations are only available in image-only projects")
        if not 1 <= count <= 8:
            raise HarnessError("make 1 to 8 variations at a time")
        with self.p().session() as s:
            ref = s.get(m.Reference, ref_id)
            if ref is None:
                raise HarnessError(f"no image {ref_id}")
            v = s.get(m.RefVersion, ref.current_version_id) if ref.current_version_id else None
            if v is None or not v.prompt:
                raise HarnessError(f"'{ref.name}' has no finished render with a prompt to vary")
            name, prompt = ref.name, v.prompt
        return [self.queue.submit("ref_image", "image",
                                  lambda ctx: self._ref_job(ctx, ref_id, None, prompt, False, fresh_seed=True, make_current=False),
                                  {"ref_id": ref_id, "name": name, "change": "variation"}) for _ in range(count)]

    # ------------------------------------------------------------ comic text
    def add_text(self, ref_id: int, text: str, position: str = caption.AUTO, style: str = "caption") -> int:
        """Image-only: burn a caption box or speech balloon onto the image as a new current
        version. One box per position (3x3 grid); empty text removes that box. "auto": Qwen
        looks at the panel and picks a free spot. Always drawn from the clean render, so edits
        never stack text."""
        if not self.image_only():
            raise HarnessError("text boxes are only available in image-only projects")
        position = caption.canon(position or caption.AUTO)
        if position == caption.AUTO and not text.strip():
            raise HarnessError("give the position of the box to remove")
        try:                                                        # validate now, not in the job
            caption.normalize([{"text": text, "position": "top" if position == caption.AUTO else position, "style": style}])
        except ValueError as e:
            raise HarnessError(str(e)) from None
        with self.p().session() as s:
            ref = s.get(m.Reference, ref_id)
            if ref is None:
                raise HarnessError(f"no image {ref_id}")
            name, ready = ref.name, bool(ref.current_version_id)
        if not ready and self.active_ref_render(ref_id) is None:
            raise HarnessError(f"'{name}' has no image and none is rendering")
        return self.queue.submit("add_text", "local", lambda ctx: self._text_job(ctx, ref_id, text, position, style),
                                 {"ref_id": ref_id, "name": name, "change": f"text {position}"})

    async def _text_job(self, ctx: JobCtx, ref_id: int, text: str, position: str, style: str) -> dict:
        proj = self.p()
        # Lettering asked for while the image renders waits for it. A revision counts too: lettering the
        # old version now would be replaced, text and all, when the revision finishes.
        while self.active_ref_render(ref_id) is not None:
            ctx.progress(None, "waiting for the image to render")
            await asyncio.sleep(2)
            ctx.check()
        with proj.session() as s:
            if not s.get(m.Reference, ref_id).current_version_id:
                raise HarnessError("the image's render failed, so there's nothing to letter")
        clean, existing = self._lettering(ref_id)
        # The same words again are a move (Qwen re-sends a box to shift it), not a second box.
        moved = {b["position"] for b in existing if _words(b["text"]) == _words(text)} if text.strip() else set()
        existing = [b for b in existing if b["position"] not in moved]
        if position == caption.AUTO:
            position = await self._place_text(ctx, clean, existing, text, style, avoid=moved)
        boxes = caption.normalize(existing + [{"text": text, "position": position, "style": style}])
        vid, fid = await self._save_lettering(ref_id, boxes)
        return {"ref_id": ref_id, "version_id": vid, "file_id": fid, "boxes": len(boxes), "position": position}

    def _lettering(self, ref_id: int) -> tuple[Path, list[dict]]:
        """The current version's clean render and its text boxes."""
        proj = self.p()
        with proj.session() as s:
            cur = s.get(m.RefVersion, s.get(m.Reference, ref_id).current_version_id)
            p = cur.params or {}
            clean_rec = s.get(m.FileRec, p.get("clean_file_id") or cur.file_id)
            if clean_rec is None:
                raise HarnessError("the image file is gone")
            return proj.abspath(clean_rec), caption.normalize(list(p.get("text_boxes") or []))

    async def _save_lettering(self, ref_id: int, boxes: list[dict]) -> tuple[int, int]:
        """Draw `boxes` (all of them) on the current version's clean render as a new current version."""
        proj = self.p()
        clean, _ = self._lettering(ref_id)
        stamp = int(time.time() * 1000)
        # The new version owns a copy of the clean render, so deleting older versions can't break later edits.
        clean_copy = proj.media("refs") / f"ref{ref_id}_clean_{stamp}{clean.suffix}"
        await asyncio.to_thread(shutil.copy2, clean, clean_copy)
        dest = None
        if boxes:
            dest = proj.media("refs") / f"ref{ref_id}_text_{stamp}.png"
            await asyncio.to_thread(caption.caption_image, clean, dest, boxes)
        with proj.session() as s:
            ref = s.get(m.Reference, ref_id)
            base = s.get(m.RefVersion, ref.current_version_id)
            p = dict(base.params or {})
            params = {k: v for k, v in p.items() if k not in ("text_boxes", "clean_file_id", "base_source")}
            orig_source = p.get("base_source") or base.source
            keep = proj.register_file(s, clean_copy, "source" if boxes else "image", "ref_version")
            shown = proj.register_file(s, dest, "image", "ref_version") if dest else keep
            if boxes:
                params.update(text_boxes=boxes, clean_file_id=keep.id, base_source=orig_source)
            n = 1 + max([v.n for v in s.exec(select(m.RefVersion).where(m.RefVersion.ref_id == ref_id)).all()] or [0])
            v = m.RefVersion(id=next_id(s, m.RefVersion), ref_id=ref_id, n=n, file_id=shown.id,
                             source="captioned" if boxes else orig_source,
                             prompt=base.prompt, params=params, workflow=base.workflow, seed=base.seed,
                             caption=base.caption, parent_id=base.id, critic=base.critic)
            s.add(v)
            s.flush()
            for f in {keep.id: keep, shown.id: shown}.values():
                f.owner_id = v.id
                s.add(f)
            ref.current_version_id = v.id
            s.add(ref)
            vid, fid = v.id, v.file_id
        bus.publish("reference", id=ref_id)
        bus.publish("comic", id=None)
        return vid, fid

    async def _carry_text(self, ctx: JobCtx, ref_id: int, boxes: list[dict]) -> int:
        """A revision of a lettered image: letter the new render with the old boxes. A box keeps its
        spot unless it no longer fits there (another frame, or a box placed before it took the room);
        then it's placed again like an auto box. Returns the lettered version's id."""
        clean, _ = self._lettering(ref_id)
        with Image.open(clean) as im:
            size = im.size
        kept: list[dict] = []
        for b in boxes:
            if b["position"] not in caption.free_positions(size, kept, b):
                b = {**b, "position": await self._place_text(ctx, clean, kept, b["text"], b["style"])}
            kept.append(b)
        vid, _ = await self._save_lettering(ref_id, caption.normalize(kept))
        return vid

    async def _place_text(self, ctx: JobCtx, clean: Path, existing: list[dict], text: str, style: str,
                          avoid: set[str] = frozenset()) -> str:
        """Where a new box goes: a spot it fits without touching other text, chosen by Qwen from
        the panel (with the existing boxes drawn in); the least detailed spot if Qwen can't."""
        new = {"text": text, "style": style}
        with Image.open(clean) as im:
            im = im.convert("RGB")
        used = {b["position"] for b in existing}
        options = caption.free_positions(im.size, existing, new) or [q for q in caption.POSITIONS if q not in used]
        options = [q for q in options if q not in avoid] or options      # a moved box goes somewhere else
        if not options:
            raise HarnessError("every position on this image already has text")
        if len(options) == 1:
            return options[0]
        shown = im.copy()
        for b in existing:
            caption.draw_box(shown, b)
        ctx.progress(None, "Qwen is choosing where the text goes")
        try:
            part, _ = media.image_part_from(shown)
            # Bounded: a sleeping Qwen host would otherwise hold the local lane for the client's 900 s timeout.
            return await asyncio.wait_for(roles.place_text(self.llm, image_part=part, text=text, style=style,
                                                           options=options), PLACE_TEXT_TIMEOUT_S)
        except Exception as e:                 # Qwen down, slow or a bad answer: lettering still happens
            log.warning("text placement by Qwen failed (%s); using the quietest spot", e)
            return caption.quietest(im, new, options)

    # ------------------------------------------------------------ comics
    def _comic(self, s, comic_id: int | None) -> m.Comic:
        if comic_id is None:
            comics = s.exec(select(m.Comic).order_by(m.Comic.id)).all()
            if len(comics) == 1:
                return comics[0]
            raise HarnessError("give comic_id" if comics else "there's no comic yet: create one first")
        c = s.get(m.Comic, comic_id)
        if c is None:
            raise HarnessError(f"no comic {comic_id}")
        return c

    def _require_comics(self):
        if not self.image_only():
            raise HarnessError("comics are only available in image-only projects")

    def comic_create(self, title: str) -> int:
        self._require_comics()
        with self.p().session() as s:
            c = m.Comic(title=(title or "").strip() or "Untitled comic")
            s.add(c)
            s.flush()
            cid = c.id
        bus.publish("comic", id=cid)
        return cid

    def comic_rename(self, comic_id: int, title: str):
        with self.p().session() as s:
            c = self._comic(s, comic_id)
            c.title = (title or "").strip() or c.title
            s.add(c)
        bus.publish("comic", id=comic_id)

    def comic_delete(self, comic_id: int):
        """Deletes the comic and its page list, never the images."""
        with self.p().session() as s:
            c = self._comic(s, comic_id)
            for pg in s.exec(select(m.ComicPage).where(m.ComicPage.comic_id == c.id)).all():
                s.delete(pg)
            s.flush()
            s.delete(c)
        bus.publish("comic", id=comic_id, deleted=True)

    def comics(self) -> list[dict]:
        with self.p().session() as s:
            out = []
            for c in s.exec(select(m.Comic).order_by(m.Comic.id)).all():
                pages = s.exec(select(m.ComicPage).where(m.ComicPage.comic_id == c.id).order_by(m.ComicPage.order)).all()
                items = []
                for pg in pages:
                    ref = s.get(m.Reference, pg.ref_id)
                    v = s.get(m.RefVersion, ref.current_version_id) if ref and ref.current_version_id else None
                    items.append({"page_id": pg.id, "ref_id": pg.ref_id, "name": ref.name if ref else "?",
                                  "file_id": v.file_id if v else None, "version_id": v.id if v else None,
                                  "text": [f"{b['position']}: {b['text']}" for b in (v.params or {}).get("text_boxes", [])] if v else []})
                out.append({"comic_id": c.id, "title": c.title, "pages": items})
        return out

    def comic_add_pages(self, comic_id: int | None, ref_ids: list[int], after_ref_id: int | None = None) -> int:
        """Append pages (or insert them after the page showing after_ref_id). An image already in the
        comic is moved instead of added twice."""
        self._require_comics()
        with self.p().session() as s:
            c = self._comic(s, comic_id)
            pages = s.exec(select(m.ComicPage).where(m.ComicPage.comic_id == c.id).order_by(m.ComicPage.order)).all()
            for rid in ref_ids:
                if s.get(m.Reference, rid) is None:
                    raise HarnessError(f"no image {rid}")
            keep = [pg for pg in pages if pg.ref_id not in ref_ids]
            idx = len(keep)
            if after_ref_id is not None:
                pos = next((i for i, pg in enumerate(keep) if pg.ref_id == after_ref_id), None)
                if pos is None:
                    raise HarnessError(f"image {after_ref_id} is not a page of this comic")
                idx = pos + 1
            moved = {pg.ref_id: pg for pg in pages if pg.ref_id in ref_ids}
            new = [moved.get(rid) or m.ComicPage(comic_id=c.id, ref_id=rid) for rid in dict.fromkeys(ref_ids)]
            for i, pg in enumerate(keep[:idx] + new + keep[idx:]):
                pg.order = float(i)
                s.add(pg)
            cid = c.id
        bus.publish("comic", id=cid)
        return cid

    def comic_remove_page(self, comic_id: int | None, ref_id: int) -> int:
        with self.p().session() as s:
            c = self._comic(s, comic_id)
            pg = s.exec(select(m.ComicPage).where(m.ComicPage.comic_id == c.id, m.ComicPage.ref_id == ref_id)).first()
            if pg is None:
                raise HarnessError(f"image {ref_id} is not a page of this comic")
            s.delete(pg)
            cid = c.id
        bus.publish("comic", id=cid)
        return cid

    def comic_reorder(self, comic_id: int, ref_ids: list[int]):
        with self.p().session() as s:
            c = self._comic(s, comic_id)
            pages = {pg.ref_id: pg for pg in s.exec(select(m.ComicPage).where(m.ComicPage.comic_id == c.id)).all()}
            if set(ref_ids) != set(pages):
                raise HarnessError("the new order must list every page exactly once")
            for i, rid in enumerate(ref_ids):
                pages[rid].order = float(i)
                s.add(pages[rid])
        bus.publish("comic", id=comic_id)

    EXPORT_DIR = ROOT / "cache" / "exports"

    def comic_export(self, comic_id: int, fmt: str = "pdf", size: str = "feed", hold_s: float = 4.0,
                     title_page: bool = True) -> tuple[Path, str]:
        """(file, download name). Blocking (ffmpeg): call it in a thread."""
        from .render import comic_export as cx
        self._require_comics()
        if fmt not in ("pdf", "mp4"):
            raise HarnessError("format must be pdf or mp4")
        if size not in cx.SIZES:
            raise HarnessError(f"size must be one of {', '.join(cx.SIZES)}")
        proj = self.p()
        comic = next((c for c in self.comics() if c["comic_id"] == comic_id), None)
        if comic is None:
            raise HarnessError(f"no comic {comic_id}")
        paths = []
        with proj.session() as s:
            for pg in comic["pages"]:
                f = s.get(m.FileRec, pg["file_id"]) if pg["file_id"] else None
                if f is None or not proj.abspath(f).is_file():
                    raise HarnessError(f"page '{pg['name']}' has no image yet")
                paths.append(proj.abspath(f))
        if not paths:
            raise HarnessError("the comic has no pages")
        slug = re.sub(r"[^\w\- ]+", "", comic["title"]).strip()[:60] or "comic"
        dest = self.EXPORT_DIR / f"{re.sub(r'[^\w-]+', '_', proj.root.name)}_{comic_id}.{fmt}"
        if fmt == "pdf":
            cx.to_pdf(paths, comic["title"], dest, title_page)
        else:
            cx.to_mp4(paths, comic["title"], dest, cx.SIZES[size], hold_s, title_card_on=title_page)
        return dest, f"{slug}.{fmt}"

    def import_reference_file(self, src: Path, name: str, kind: str, description: str = "",
                              ref_id: int | None = None) -> int:
        """A user-supplied image becomes a reference version (source=uploaded)."""
        proj = self.p()
        dest = proj.media("uploads") / f"{int(time.time() * 1000)}_{src.name}"
        shutil.copy2(src, dest)
        with proj.session() as s:
            if ref_id is None:
                ref = m.Reference(name=name, kind=kind, description=description)
                s.add(ref)
                s.flush()
            else:
                ref = s.get(m.Reference, ref_id)
            n = 1 + max([v.n for v in s.exec(select(m.RefVersion).where(m.RefVersion.ref_id == ref.id)).all()] or [0])
            f = proj.register_file(s, dest, "image", "ref_version")
            v = m.RefVersion(id=next_id(s, m.RefVersion), ref_id=ref.id, n=n, file_id=f.id, source="uploaded",
                             caption=description)
            s.add(v)
            s.flush()
            f.owner_id = v.id
            ref.current_version_id = v.id
            s.add_all([f, ref])
            vid = v.id
        bus.publish("reference", id=ref.id)
        return vid

    async def _ref_job(self, ctx: JobCtx, ref_id: int, change: str | None, user_prompt: str | None = None,
                       enhance: bool = True, aspect: str | None = None, fresh_seed: bool = False,
                       make_current: bool = True, given_caption: dict | None = None, quiet: bool = False,
                       source_file_id: int | None = None, source: str = "generated") -> dict:
        """`given_caption` ({caption, tags}) skips the caption call. `quiet` posts no chat
        event and no auto-review (MiSTer and Reimagine make one image every few seconds).
        `source_file_id` is the picture this one was made from (a MiSTer or Reimagine capture)."""
        proj = self.p()
        wv = self.registry.get(IMAGE_WF)
        if not wv.usable:
            raise HarnessError(f"{wv.key} is not usable: {wv.problems[:3]}")
        it = self.iterate_cfg()
        # Critic rounds rewrite the prompt, so a verbatim prompt gets one render.
        rounds = 1 + (int(it.get("max_image_iterations", 0)) if it.get("auto", True) and enhance else 0)
        pset = self.project_settings()
        image_only = self.image_only()
        with proj.session() as s:
            ref = s.get(m.Reference, ref_id)
            base = s.get(m.RefVersion, ref.current_version_id) if ref.current_version_id else None
            name, kind, desc = ref.name, ref.kind, ref.description
            prev_prompt = base.prompt if base else None
        render_over: dict[str, Any] = {}       # beat the kind's frame and any Settings values
        frame = None
        if image_only:
            locked = pset["params"].get(IMAGE_WF, {})
            if aspect or (base and (base.params or {}).get("aspect_ratio")):
                render_over["aspect_ratio"] = aspect or base.params["aspect_ratio"]   # a revision keeps its frame
            if fresh_seed:
                render_over["seed"] = -1       # random, even if Settings locks a seed
            elif base and base.seed is not None and locked.get("seed") in (None, "", -1):
                render_over["seed"] = base.seed   # a revision stays as close to the last render as Krea allows
            frame = wv.resolve_params({**locked, "ref_kind": kind, **render_over},
                                      context={"video_aspect": pset["video_aspect"]})["aspect_ratio"]
        bible = self.image_digest(exclude=ref_id) if image_only else self.bible_text()
        style = styles.style_line(pset.get("krea_style"))
        ctx.progress(0.02, "writing image prompt")
        tm = {"write_s": 0.0, "wait_gpu_s": 0.0, "render_s": 0.0, "critic_s": 0.0}
        t0 = time.monotonic()
        if user_prompt and not enhance:
            prompt = styles.enforce_style(user_prompt, style)
        elif user_prompt:
            prompt = await roles.write_krea_prompt(
                self.llm, bible=bible, style=style, name=name, kind=kind, description=desc, previous_prompt=user_prompt,
                change=change or "Polish this prompt for Krea; keep every edit the user made.", image_only=image_only, frame=frame)
        else:
            prompt = await roles.write_krea_prompt(self.llm, bible=bible, style=style, name=name, kind=kind,
                                                   description=desc, previous_prompt=prev_prompt if change else None,
                                                   change=change, image_only=image_only, frame=frame)
        tm["write_s"] += time.monotonic() - t0
        best: tuple[float, int] | None = None
        change_missing = False
        critique_txt = None
        for i in range(rounds):
            ctx.check()
            if i:
                ctx.progress(i / rounds, f"revising prompt (round {i + 1})")
                t0 = time.monotonic()
                prompt = await roles.write_krea_prompt(self.llm, bible=bible, style=style, name=name, kind=kind, description=desc,
                                                       previous_prompt=prompt, change=change, critique=critique_txt,
                                                       image_only=image_only, frame=frame)
                tm["write_s"] += time.monotonic() - t0
            params = wv.resolve_params({**pset["params"].get(IMAGE_WF, {}), "prompt": prompt, "ref_kind": kind, **render_over},
                                       context={"video_aspect": pset["video_aspect"]})
            ctx.progress((i + 0.05) / rounds, f"waiting for a GPU for {name}")
            tag = f"ref{ref_id}_{int(time.time())}"
            t0 = time.monotonic()
            async with self.pool.image_slot(key=ref_id) as server:
                tm["wait_gpu_s"] += time.monotonic() - t0
                ctx.check()
                ctx.progress((i + 0.1) / rounds, f"rendering {name} on {self.gpu_label(server)} (round {i + 1}/{rounds})")
                self.queue.on_cancel[ctx.job_id] = self.clients[server].interrupt
                t0 = time.monotonic()
                res = await self.runner.render(wv, "t2i", params, dest_dir=proj.media("refs"), tag=tag, server=server,
                                               on_progress=_comfy_progress(ctx, i / rounds, 1 / rounds))
                tm["render_s"] += time.monotonic() - t0
            self.queue.on_cancel.pop(ctx.job_id, None)
            params["_server"] = server
            if source_file_id:
                params["source_file_id"] = source_file_id
            img = res.outputs["image"][0]
            crit: dict = {}
            if rounds > 1:
                t0 = time.monotonic()
                part, _ = media.image_part(img)
                crit = await roles.critique(self.llm, intent=f"{kind} {'image' if image_only else 'reference'} '{name}': {desc}",
                                            prompt=prompt, media=[part], image_only=image_only, change=change)
                tm["critic_s"] += time.monotonic() - t0
            with proj.session() as s:
                n = 1 + max([v.n for v in s.exec(select(m.RefVersion).where(m.RefVersion.ref_id == ref_id)).all()] or [0])
                f = proj.register_file(s, img, "image", "ref_version")
                v = m.RefVersion(id=next_id(s, m.RefVersion), ref_id=ref_id, n=n, file_id=f.id, prompt=prompt,
                                 params=_jsonable(params), workflow=wv.key, seed=params.get("seed"), critic=crit,
                                 parent_id=base.id if base else None, source=source)
                s.add(v)
                s.flush()
                f.owner_id = v.id
                s.add(f)
                src = s.get(m.FileRec, source_file_id) if source_file_id else None
                if src is not None and src.owner_id is None:     # the screenshot goes when the version goes
                    src.owner_type, src.owner_id = "ref_version", v.id
                    s.add(src)
                vid = v.id
            bus.publish("ref_version", ref_id=ref_id, version_id=vid, score=crit.get("score"))
            score = float(crit.get("score", 0) or 0)
            if best is None or score > best[0]:
                best = (score, vid)
                change_missing = bool(change) and crit.get("change_visible") is False   # the critic may add the field unasked
            if rounds == 1 or score >= float(it.get("accept_score", 7)):
                break
            critique_txt = crit.get("fix") or "; ".join(crit.get("issues", []))
        # caption + make current
        with proj.session() as s:
            v = s.get(m.RefVersion, best[1])
            img = proj.abspath(s.get(m.FileRec, v.file_id))
        if given_caption is not None:
            cap = given_caption
        else:
            part, _ = media.image_part(img, 512)
            cap = await roles.caption(self.llm, image_part=part, name=name, kind=kind, image_only=image_only)
        with proj.session() as s:
            v = s.get(m.RefVersion, best[1])
            v.caption = cap.get("caption", "")[:400]
            ref = s.get(m.Reference, ref_id)
            if change and not change_missing:      # later writers and critics must not undo an accepted change
                ref.description = f"{ref.description}\nLater change (overrides the above): {change}"
            if cap.get("tags"):
                ref.tags = sorted(set(ref.tags) | {str(t).lower() for t in cap["tags"]})[:12]
            old_current = ref.current_version_id
            old = s.get(m.RefVersion, old_current) if old_current and image_only and make_current else None
            carry = list((old.params or {}).get("text_boxes") or []) if old else []   # as lettered now, not at the start
            in_use = deps.ref_impact(s, ref_id).shots if old_current and make_current else []
            if make_current and not in_use:
                ref.current_version_id = v.id       # nothing depends on it yet: just switch
            s.add_all([v, ref])
        result = {"ref_id": ref_id, "version_id": best[1], "score": best[0], "change_missing": change_missing,
                  **{k: round(v, 1) for k, v in tm.items()}}
        if carry and not in_use:                    # a lettered page keeps its words through a revision
            ctx.progress(0.98, "lettering the new version")
            try:
                result["version_id"] = await self._carry_text(ctx, ref_id, carry)
                result["clean_version_id"] = best[1]
            except HarnessError as e:
                log.warning("couldn't carry the text onto %s: %s", name, e)
                result["text_lost"] = str(e)
        if in_use:
            result["needs_decision"] = {"shots": in_use, "message":
                f"'{name}' is used by {len(in_use)} shot(s). Choose which shots switch to the new version."}
            bus.publish("ref_impact", ref_id=ref_id, version_id=best[1], shots=in_use)
        bus.publish("reference", id=ref_id)
        with proj.session() as s:
            fid = s.get(m.RefVersion, result["version_id"]).file_id
        result["file_id"] = fid
        if quiet:
            return result
        note = f"{'Image' if image_only else 'Reference'} '{name}' ready" + (f" (critic {best[0]:.0f}/10)" if best[0] else "")
        if change_missing:
            note += f" - the requested change still isn't visible after {i + 1} attempt(s)"
        if in_use:
            note += f" - used in {len(in_use)} shot(s): choose which switch to it in the References tab"
        if "text_lost" in result:
            note += f" - its text couldn't be put back ({result['text_lost']})"
        self.chat_event(note, [{"type": "ref_version", "id": result["version_id"], "ref_id": ref_id, "file_id": fid,
                                "label": f"{name} v?"}])
        self._finished({"type": "ref_version", "id": result["version_id"]})
        return result

    def apply_ref_version(self, ref_id: int, version_id: int, shot_ids: list[int] | None) -> list[int]:
        with self.p().session() as s:
            changed = deps.replace_ref_version(s, ref_id, version_id, shot_ids)
        bus.publish("reference", id=ref_id)
        for sid in changed:
            bus.publish("shot", id=sid)
        return changed

    # ------------------------------------------------------------ shots
    def upsert_shot(self, shot_id: int | None = None, **fields) -> int:
        self._require_video("shots")
        allowed = {"title", "description", "dialogue", "audio_notes", "mode", "duration_s", "prompt", "params",
                   "order", "status", "workflow"}
        with self.p().session() as s:
            shot = s.get(m.Shot, shot_id) if shot_id else None
            if shot is None:
                last = s.exec(select(m.Shot).order_by(m.Shot.order.desc())).first()
                shot = m.Shot(order=(last.order + 1) if last else 1)
            for k, v in fields.items():
                if k in allowed and v is not None:
                    if k == "duration_s":
                        v = max(2.0, min(15.0, float(v)))
                    setattr(shot, k, v)
            s.add(shot)
            s.flush()
            sid = shot.id
        bus.publish("shot", id=sid)
        return sid

    def assign_ref(self, shot_id: int, ref_id: int | None = None, version_id: int | None = None,
                   role: str = "subject", slot: int | None = None) -> list[dict]:
        """Put a reference in a shot. Without version_id the slot follows the reference's
        current version; if it has none yet (still rendering) the slot is pending and the
        shot's render waits for it. Slots are re-packed so first/last frames lead and
        <Picture k> numbering stays dense."""
        self._require_video("shots")
        with self.p().session() as s:
            if version_id is not None:
                v = s.get(m.RefVersion, version_id)
                if v is None:
                    raise HarnessError(f"no reference version {version_id}")
                ref_id = v.ref_id
            ref = s.get(m.Reference, ref_id)
            if ref is None:
                raise HarnessError(f"no reference {ref_id}")
            if version_id is None:
                version_id = ref.current_version_id         # may be None: pending
            slots = s.exec(select(m.ShotSlot).where(m.ShotSlot.shot_id == shot_id)).all()
            if any(x.ref_id == ref_id for x in slots):
                raise HarnessError(f"'{ref.name}' is already in this shot")
            if len(slots) >= 9:
                raise HarnessError("a shot holds at most 9 pictures")
            if role in ("first_frame", "last_frame"):
                same = next((x for x in slots if x.role == role), None)
                if same:
                    raise HarnessError(f"this shot already has a {role.replace('_', ' ')} "
                                       f"('{s.get(m.Reference, same.ref_id).name}'); use role subject or remove it first")
            s.add(m.ShotSlot(shot_id=shot_id, ref_id=ref_id, ref_version_id=version_id, role=role, slot=slot or 99))
            s.flush()
            self._repack(s, shot_id)
        bus.publish("shot", id=shot_id)
        return self.shot_slots(shot_id)

    def remove_slot(self, shot_id: int, slot_id: int):
        with self.p().session() as s:
            x = s.get(m.ShotSlot, slot_id)
            if x and x.shot_id == shot_id:
                s.delete(x)
                s.flush()
                self._repack(s, shot_id)
        bus.publish("shot", id=shot_id)

    def _repack(self, s, shot_id: int):
        slots = s.exec(select(m.ShotSlot).where(m.ShotSlot.shot_id == shot_id)).all()
        slots.sort(key=lambda x: (ROLE_SLOT_ORDER.get(x.role, 5), x.slot, x.id))
        for i, x in enumerate(slots, 1):
            x.slot = i
            s.add(x)

    def shot_slots(self, shot_id: int) -> list[dict]:
        out = []
        with self.p().session() as s:
            for x in s.exec(select(m.ShotSlot).where(m.ShotSlot.shot_id == shot_id).order_by(m.ShotSlot.slot)).all():
                ref = s.get(m.Reference, x.ref_id)
                v = s.get(m.RefVersion, x.ref_version_id) if x.ref_version_id else None
                out.append({"slot_id": x.id, "slot": x.slot, "role": x.role, "ref_id": ref.id, "name": ref.name,
                            "kind": ref.kind, "description": ref.description, "pending": v is None,
                            "version_id": v.id if v else None, "version_n": v.n if v else None,
                            "caption": v.caption if v else "", "file_id": v.file_id if v else None,
                            "outdated": bool(v and ref.current_version_id not in (None, v.id))})
        return out

    def missing_refs(self, shot_id: int) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
        """((id, name) of the shot's references with no image and none rendering, those still rendering)."""
        with self.p().session() as s:
            active = {j.payload.get("ref_id") for j in s.exec(select(m.Job).where(
                m.Job.kind == "ref_image", m.Job.state.in_(["queued", "running"]))).all()}
            missing, rendering = [], []
            for x in s.exec(select(m.ShotSlot).where(m.ShotSlot.shot_id == shot_id)).all():
                ref = s.get(m.Reference, x.ref_id)
                if x.ref_version_id is None and not ref.current_version_id:
                    (rendering if ref.id in active else missing).append((ref.id, ref.name))
        return missing, rendering

    async def _resolve_pending_slots(self, ctx: JobCtx, shot_id: int) -> list[dict]:
        """Wait for references that are still rendering, then pin their versions. No time limit:
        their image jobs may queue behind other shots for a long time, and if one ends without
        an image this fails at once. Meanwhile the pool renders those images ahead of others."""
        owner = ("shot", ctx.job_id)
        try:
            return await self._wait_pending_slots(ctx, shot_id, owner)
        finally:
            self.pool.need(owner, set())

    async def _wait_pending_slots(self, ctx: JobCtx, shot_id: int, owner: object) -> list[dict]:
        while True:
            ctx.check()
            waiting, ids = [], set()
            with self.p().session() as s:
                for x in s.exec(select(m.ShotSlot).where(m.ShotSlot.shot_id == shot_id)).all():
                    if x.ref_version_id is not None:
                        continue
                    ref = s.get(m.Reference, x.ref_id)
                    if ref.current_version_id:
                        x.ref_version_id = ref.current_version_id
                        s.add(x)
                        continue
                    active = [j for j in s.exec(select(m.Job).where(m.Job.kind == "ref_image",
                                                                     m.Job.state.in_(["queued", "running"]))).all()
                              if j.payload.get("ref_id") == ref.id]
                    if not active:
                        raise HarnessError(f"reference '{ref.name}' has no image and none is rendering - "
                                           "render or upload it, or remove it from the shot")
                    waiting.append(ref.name)
                    ids.add(ref.id)
            self.pool.need(owner, ids)
            if not waiting:
                return self.shot_slots(shot_id)
            ctx.progress(0.0, f"waiting for reference images: {', '.join(waiting)}")
            await asyncio.sleep(3)

    def active_shot_jobs(self) -> dict[int, m.Job]:
        """shot id -> its queued or running render job."""
        with self.p().session() as s:
            jobs = s.exec(select(m.Job).where(m.Job.kind == "shot", m.Job.state.in_(["queued", "running"]))
                          .order_by(m.Job.id)).all()
        out: dict[int, m.Job] = {}
        for j in jobs:
            out.setdefault(j.payload.get("shot_id"), j)
        return out

    def render_shot(self, shot_id: int, rewrite_prompt: bool = False, change: str | None = None,
                    seeds: int | None = None, enhance: bool = True) -> int:
        """With enhance off the shot's saved prompt goes to MiniMax verbatim and Qwen never rewrites it."""
        self._require_video("video renders")
        busy = self.active_shot_jobs().get(shot_id)
        if busy:
            raise HarnessError(f"shot {shot_id} is already {'rendering' if busy.state == 'running' else 'queued'} "
                               f"(job {busy.id})")
        if not enhance:
            with self.p().session() as s:
                shot = s.get(m.Shot, shot_id)
                if shot is None or not shot.prompt.strip():
                    raise HarnessError("write a video prompt first, or tick Enhance prompt")
            rewrite_prompt, change = False, None
        return self.queue.submit("shot", "video",
                                 lambda ctx: self._shot_job(ctx, shot_id, rewrite_prompt, change, seeds, enhance),
                                 {"shot_id": shot_id, "change": change})

    def choose_preview(self, job_id: int, render_id: int):
        ev = self.picks.get(job_id)
        if not ev:
            raise HarnessError("that job is not waiting for a pick")
        ev[1].append(render_id)
        ev[0].set()

    async def _render_previews(self, ctx: JobCtx, wv, shot_id: int, n: int, base: dict, mode: str, pics: list[Path],
                               prompt: str, slots: list[dict], ihash: str, rnd: int) -> list[tuple[int, dict, Any]]:
        """Stage-1 previews for a seed hunt, split across the 5090 and a free extra video GPU
        (the 4090) when there is one. Call inside pool.video_slot()."""
        main = wv.manifest["server"]
        proj = self.p()
        async with self.pool.extra_video_slot(want=n > 1) as extra:
            servers = [main] + ([extra] if extra else [])

            async def interrupt_all():
                for sv in servers:
                    await self.clients[sv].interrupt()
            self.queue.on_cancel[ctx.job_id] = interrupt_all
            todo, got = list(range(n)), {}

            async def worker(sv: str):
                while todo:
                    ctx.check()
                    i = todo.pop(0)
                    params = wv.resolve_params({k: v for k, v in base.items() if k != "seed"})
                    at = 0.05 + 0.8 * len(got) / n
                    ctx.progress(at, f"preview {i + 1}/{n} (seed {params['seed']}) on the {self.gpu_label(sv)}"
                                 + (f", round {rnd + 1}" if rnd else ""))
                    tag = f"shot{shot_id}_p{int(time.time())}_{i}"
                    try:
                        res = await self.runner.render(wv, "stage1", params, mode=mode, pictures=pics,
                                                       dest_dir=proj.media("previews"), tag=tag, server=sv,
                                                       on_progress=_comfy_progress(ctx, at, 0.8 / n) if len(servers) == 1 else None)
                    except WorkflowError as e:
                        raise HarnessError(f"shot {shot_id}: {e}")
                    used = {**params, "_gpu": self.gpu_label(sv)}
                    if self.runner.overrides.get(sv, {}).get(wv.id):          # what that GPU really ran with
                        used["_gpu_overrides"] = self.runner.overrides[sv][wv.id]
                    rid = self._save_render(shot_id, "preview", wv.key, mode, prompt, used, slots, res, ihash=ihash)
                    got[i] = (rid, params, res)
                    bus.publish("render", id=rid, shot_id=shot_id, stage="preview")
            try:
                async with asyncio.TaskGroup() as tg:
                    for sv in servers:
                        tg.create_task(worker(sv))
            except BaseExceptionGroup as eg:
                raise eg.exceptions[0]
            finally:      # other shot jobs render next: a cancel here must not interrupt theirs
                self.queue.on_cancel.pop(ctx.job_id, None)
        return [got[i] for i in sorted(got)]

    async def _shot_job(self, ctx: JobCtx, shot_id: int, rewrite: bool, change: str | None,
                        seeds: int | None, enhance: bool = True) -> dict:
        proj = self.p()
        it = self.iterate_cfg()
        pset = self.project_settings()
        with proj.session() as s:
            shot = s.get(m.Shot, shot_id)
            wv = self.registry.get_key(shot.workflow) if shot.workflow else self.registry.get(VIDEO_WF)
            shot_d = shot.model_dump()
        if not wv.usable:
            raise HarnessError(f"{wv.key} is not usable: {wv.problems[:3]}")
        slots = await self._resolve_pending_slots(ctx, shot_id)
        pics = []
        with proj.session() as s:
            for x in slots:
                pics.append(proj.abspath(s.get(m.FileRec, x["file_id"])))
        mode = effective_mode(shot_d["mode"], [x["role"] for x in slots])
        if mode != shot_d["mode"]:
            with proj.session() as s:
                sh = s.get(m.Shot, shot_id)
                sh.mode = mode
                s.add(sh)
            self.chat_event(f"Shot '{shot_d['title']}': {_mode_note(mode)} (mode {shot_d['mode']} -> {mode}; "
                            "same model" + (", all pictures still used as references)" if slots else ")"), [])
            shot_d["mode"] = mode
        duration = shot_d["duration_s"]
        bible = self.bible_text()
        prev_clip = self._previous_clip_note(shot_id)
        story = self._story_note(shot_id)
        prompt = shot_d["prompt"]
        rounds = 1 + (int(it.get("max_video_iterations", 0)) if it.get("auto", True) and enhance else 0)
        critique_txt = None
        picked_id = None
        accept = float(it.get("accept_score", 7))
        versions = [x["version_id"] for x in slots]
        # The 5090 is held only while previews render; writing and judging happen outside it so
        # the next shot can render meanwhile. video_reserve keeps Krea from borrowing it between
        # renders. The upscale (stage 2) happens at the final cut.
        async with self.pool.video_reserve():
            for rnd in range(rounds):
                ctx.check()
                if not prompt or rewrite or change or critique_txt:
                    ctx.progress(0.01, "writing video prompt" + (f" (round {rnd + 1})" if rnd else ""))
                    prompt = await roles.write_h3_prompt(
                        self.llm, bible=bible, shot=shot_d, mode=mode, duration=duration, slots=slots,
                        style=styles.get(pset.get("krea_style")),
                        header=wv.prompt_header(mode, duration), previous_clip=prev_clip,
                        previous_prompt=prompt or None, critique=critique_txt, change=change, story=story)
                    change, rewrite = None, False
                    with proj.session() as s:
                        sh = s.get(m.Shot, shot_id)
                        sh.prompt = prompt
                        s.add(sh)
                    bus.publish("shot", id=shot_id)
                if not prompt.strip():
                    raise HarnessError(f"shot {shot_id}: the video prompt is empty")
                ihash = deps.input_hash(m.Shot(**{**shot_d, "prompt": prompt, "mode": mode}), versions, wv.key)
                base = {**pset["params"].get(VIDEO_WF, {}), **(shot_d.get("params") or {}),
                        "prompt": prompt, "duration_s": duration, "aspect_ratio": pset["video_aspect"]}
                n = int(seeds or base.get("preview_seeds") or wv.params["preview_seeds"]["default"])
                more = rnd < rounds - 1
                if self.pool.video_taken():
                    ctx.progress(0.03, f"waiting for the {self.gpu_label(self.pool.V)}")
                async with self.pool.video_slot():
                    previews = await self._render_previews(ctx, wv, shot_id, n, base, mode, pics, prompt, slots,
                                                           ihash, rnd)
                # --- seed hunt: the critic picks and scores (a lone preview is scored only if
                # a review round may follow); the user may override the pick
                pick_idx, crit = 0, {}
                if n > 1 or more:
                    ctx.progress(0.87, "comparing previews" if n > 1 else "reviewing the preview")
                    parts, llm_cfg = [], self.settings.llm
                    for k, (_, _, res) in enumerate(previews, 1):
                        vp, _ = media.clip_parts(res.outputs["preview"][0], proj.media, llm_cfg)
                        parts += ([{"type": "text", "text": f"Candidate {k}:"}] if n > 1 else []) + vp
                    try:
                        crit = await roles.critique(self.llm, intent=shot_d["description"], prompt=prompt,
                                                    media=parts, candidates=n if n > 1 else 0, story=story)
                        pick_idx = max(0, min(n - 1, int(crit.get("pick", 1)) - 1))
                    except Exception as e:
                        log.warning("critic failed: %s", e)
                if n > 1:
                    pick_idx = await self._await_user_pick(ctx, shot_id, previews, pick_idx, crit,
                                                           float(it.get("seedhunt_auto_proceed_s", 10)))
                picked_id, params, _ = previews[pick_idx]
                with proj.session() as s:
                    r = s.get(m.Render, picked_id)
                    r.picked, r.critic = True, crit
                    s.add(r)
                    sh = s.get(m.Shot, shot_id)
                    sh.final_render_id, sh.status = picked_id, "done"
                    s.add(sh)
                    pfid = r.file_id
                bus.publish("render", id=picked_id, shot_id=shot_id, stage="preview")
                bus.publish("shot", id=shot_id)
                score = float(crit.get("score", 0) or 0) if crit else None
                self.chat_event(f"Shot '{shot_d['title']}' ready (preview, seed {params.get('seed')}"
                                + (f", critic {score:.0f}/10" if score is not None else "")
                                + "); it is upscaled at the final cut",
                                [{"type": "render", "id": picked_id, "shot_id": shot_id, "file_id": pfid,
                                  "label": shot_d["title"], "video": True}])
                if not more or score is None or score >= accept:
                    break
                critique_txt = crit.get("fix") or "; ".join(crit.get("issues", [])) or "the critic scored it low"
                self.chat_event(f"Shot '{shot_d['title']}': critic scored {score:.0f}/10 (below {accept:g}), "
                                "rewriting the prompt and running another seed hunt", [])
        self._finished({"type": "render", "id": picked_id})
        return {"shot_id": shot_id, "final_render_id": picked_id}

    async def _upscale(self, ctx: JobCtx, preview_id: int, start: float, span: float) -> int:
        """Stage 2 of a preview from its saved latents. Call inside pool.video_slot()."""
        proj = self.p()
        with proj.session() as s:
            r = s.get(m.Render, preview_id)
            wv = self.registry.get_key(r.workflow)
            pics = [proj.abspath(s.get(m.FileRec, s.get(m.RefVersion, v).file_id)) for v in r.slot_versions]
            lat = {k: proj.abspath(s.get(m.FileRec, fid)) for k, fid in
                   (("video_latent", r.latent_video_file_id), ("audio_latent", r.latent_audio_file_id))}
            shot_id, mode, prompt, params, ihash = r.shot_id, r.mode, r.prompt, dict(r.params), r.input_hash
            slots = [{"version_id": v} for v in r.slot_versions]
        self.queue.on_cancel[ctx.job_id] = self.clients[wv.manifest["server"]].interrupt
        try:
            res = await self.runner.render(wv, "stage2", params, mode=mode, pictures=pics, dest_dir=proj.media("renders"),
                                           tag=f"shot{shot_id}_final_{int(time.time())}", handoff=lat,
                                           on_progress=_comfy_progress(ctx, start, span))
        except WorkflowError as e:
            raise HarnessError(f"shot {shot_id}: {e}")
        finally:
            self.queue.on_cancel.pop(ctx.job_id, None)
        final_id = self._save_render(shot_id, "final", wv.key, mode, prompt, params, slots, res,
                                     parent=preview_id, ihash=ihash)
        bus.publish("render", id=final_id, shot_id=shot_id, stage="final")
        return final_id

    async def _await_user_pick(self, ctx, shot_id, previews, pick_idx, crit, wait_s) -> int:
        ev = asyncio.Event()
        chosen: list[int] = []
        self.picks[ctx.job_id] = (ev, chosen)
        bus.publish("seedhunt", job_id=ctx.job_id, shot_id=shot_id, renders=[p[0] for p in previews],
                    pick=previews[pick_idx][0], reason=crit.get("pick_reason", ""), wait_s=wait_s)
        with self.p().session() as s:
            atts = [{"type": "preview", "id": rid, "shot_id": shot_id, "job_id": ctx.job_id, "video": True,
                     "file_id": s.get(m.Render, rid).file_id, "picked": k == pick_idx, "label": f"preview {k + 1}"}
                    for k, (rid, _, _) in enumerate(previews)]
        why = crit.get("pick_reason", "")
        who = ("Defaulted to (critic unavailable)" if not crit else
               "Defaulted to (Qwen gave no pick)" if crit.get("pick_defaulted") else "Qwen picks")
        self.chat_event(f"Seed hunt: {who} preview {pick_idx + 1}" + (f" - {why}" if why else "")
                        + (f". Upscaling in {wait_s:.0f}s unless you pick another." if wait_s > 0
                           else ". Pick one to upscale."), atts)
        ctx.progress(0.68, f"Qwen picked preview {pick_idx + 1}; "
                     + (f"upscaling in {wait_s:.0f}s unless you choose another" if wait_s > 0 else "waiting for your pick"))
        try:
            if wait_s > 0:
                await asyncio.wait_for(ev.wait(), timeout=wait_s)
            else:
                while not ev.is_set():
                    ctx.check()
                    await asyncio.sleep(0.5)
        except asyncio.TimeoutError:
            pass
        finally:
            self.picks.pop(ctx.job_id, None)
        if chosen:
            ids = [p[0] for p in previews]
            if chosen[-1] in ids:
                return ids.index(chosen[-1])
        return pick_idx

    def _save_render(self, shot_id, stage, wf, mode, prompt, params, slots, res, parent=None, ihash="") -> int:
        """ihash: the input hash of what was actually rendered (the shot row may have been
        edited while the job ran)."""
        proj = self.p()
        with proj.session() as s:
            versions = [x["version_id"] for x in slots]
            r = m.Render(id=next_id(s, m.Render), shot_id=shot_id, stage=stage, parent_id=parent, seed=params.get("seed"),
                         workflow=wf,
                         mode=mode, prompt=prompt, params=_jsonable(params), slot_versions=versions,
                         input_hash=ihash or deps.input_hash(s.get(m.Shot, shot_id), versions, wf))
            s.add(r)
            s.flush()
            main = res.outputs.get("preview" if stage == "preview" else "video", [None])[0]
            if main:
                r.file_id = proj.register_file(s, main, "preview" if stage == "preview" else "video", "render", r.id).id
            for key, attr in (("video_latent", "latent_video_file_id"), ("audio_latent", "latent_audio_file_id")):
                if res.outputs.get(key):
                    setattr(r, attr, proj.register_file(s, res.outputs[key][0], "latent", "render", r.id).id)
            for p in res.leftovers:
                proj.register_file(s, p, "leftover", "render", r.id, location="comfy_output")
            s.add(r)
            return r.id

    def _previous_clip_note(self, shot_id: int) -> str | None:
        with self.p().session() as s:
            shot = s.get(m.Shot, shot_id)
            prev = s.exec(select(m.Shot).where(m.Shot.order < shot.order).order_by(m.Shot.order.desc())).first()
            if not prev:
                return None
            return f"shot '{prev.title}': {prev.description[:400]}"

    def _story_note(self, shot_id: int, max_chars: int = 4000) -> str | None:
        """Every shot in order, this one marked: the writer and critic must not get ahead of the plot."""
        with self.p().session() as s:
            shots = s.exec(select(m.Shot).order_by(m.Shot.order)).all()
            if len(shots) < 2:
                return None
            per = max(120, max_chars // len(shots))
            return "\n".join(f"{k}. {sh.title}: {sh.description[:per]}" + ("  <- THIS SHOT" if sh.id == shot_id else "")
                             for k, sh in enumerate(shots, 1))

    # ------------------------------------------------------------ final cut
    def final_cut(self, name: str | None = None, loudnorm: bool = True, upscale: bool = True) -> int:
        """upscale=False joins the timeline previews as they are (a quick watch-through)."""
        self._require_video("final cut")
        return self.queue.submit("final_cut", "video" if upscale else "local",
                                 lambda ctx: self._final_cut_job(ctx, name, loudnorm, upscale), {"upscale": upscale})

    def cut_sources(self) -> list[dict]:
        """Per shot in timeline order: the render to use now and, for a preview, the upscaled
        child to reuse or whether one must be made."""
        proj = self.p()
        out = []
        with proj.session() as s:
            for sh in s.exec(select(m.Shot).order_by(m.Shot.order)).all():
                r = s.get(m.Render, sh.final_render_id) if sh.final_render_id else None
                if not (r and r.file_id):
                    continue
                d = {"shot_id": sh.id, "title": sh.title, "render_id": r.id, "upscaled_id": None, "can_upscale": False}
                if r.stage == "final":
                    d["upscaled_id"] = r.id
                else:
                    child = s.exec(select(m.Render).where(m.Render.parent_id == r.id, m.Render.stage == "final",
                                                          m.Render.file_id.is_not(None)).order_by(m.Render.id.desc())).first()
                    if child and proj.abspath(s.get(m.FileRec, child.file_id)).is_file():
                        d["upscaled_id"] = child.id
                    lat = [s.get(m.FileRec, x) for x in (r.latent_video_file_id, r.latent_audio_file_id) if x]
                    d["can_upscale"] = len(lat) == 2 and all(proj.abspath(f).is_file() for f in lat)
                out.append(d)
        return out

    async def _wait_for_earlier_shots(self, ctx: JobCtx):
        """Shot jobs run several at once now, so the lane order no longer makes a final cut
        wait for the shots queued before it."""
        while True:
            ctx.check()
            with self.p().session() as s:
                n = len(s.exec(select(m.Job).where(m.Job.kind == "shot", m.Job.id < ctx.job_id,
                                                   m.Job.state.in_(["queued", "running"]))).all())
            if not n:
                return
            ctx.progress(0.0, f"waiting for {n} shot{'s' if n > 1 else ''} to finish")
            await asyncio.sleep(2)

    async def _final_cut_job(self, ctx: JobCtx, name: str | None, loudnorm: bool, upscale: bool = True) -> dict:
        proj = self.p()
        await self._wait_for_earlier_shots(ctx)
        src = self.cut_sources()
        if not src:
            raise HarnessError("no shots have a clip in the timeline yet")
        if upscale:
            todo = [d for d in src if d["upscaled_id"] is None]
            missing = [d["title"] for d in todo if not d["can_upscale"]]
            if missing:
                self.chat_event("Final cut: no latents to upscale " + ", ".join(f"'{t}'" for t in missing)
                                + " - using the preview" + ("s" if len(missing) > 1 else ""), [])
            todo = [d for d in todo if d["can_upscale"]]
            if todo:
                async with self.pool.video_slot():
                    for k, d in enumerate(todo):
                        ctx.check()
                        ctx.progress(0.9 * k / len(todo), f"upscaling '{d['title']}' ({k + 1}/{len(todo)})")
                        d["upscaled_id"] = await self._upscale(ctx, d["render_id"], 0.9 * k / len(todo), 0.9 / len(todo))
                        bus.publish("shot", id=d["shot_id"])
        clips = []
        with proj.session() as s:
            for d in src:
                r = s.get(m.Render, (d["upscaled_id"] if upscale else None) or d["render_id"])
                clips.append(proj.abspath(s.get(m.FileRec, r.file_id)))
        if not upscale:
            name = (name or proj.name) + "_preview"
        biggest = max((media.probe(c) for c in clips), key=lambda i: i["width"] * i["height"])   # previews may be mixed in
        w, h = biggest["width"], biggest["height"]
        out = proj.root / "exports" / f"{re.sub(r'[^\w-]+', '_', name or proj.name)}_{time.strftime('%Y%m%d_%H%M%S')}.mp4"
        cmd = ["ffmpeg", "-v", "error", "-y"]
        filters, labels = [], []
        for i, c in enumerate(clips):
            cmd += ["-i", str(c)]
        for i, c in enumerate(clips):
            info = media.probe(c)
            filters.append(f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,"
                           f"fps=48,format=yuv420p,setsar=1[v{i}]")
            if info["has_audio"]:
                filters.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo[a{i}]")
            else:
                filters.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{info['duration']:.3f}[a{i}]")
            labels.append(f"[v{i}][a{i}]")
        filters.append("".join(labels) + f"concat=n={len(clips)}:v=1:a=1[v][a0]")
        filters.append("[a0]loudnorm=I=-16:TP=-1.5:LRA=11[a]" if loudnorm else "[a0]anull[a]")
        cmd += ["-filter_complex", ";".join(filters), "-map", "[v]", "-map", "[a]", "-c:v", "libx264",
                "-preset", "medium", "-crf", "17", "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", str(out)]
        ctx.progress(0.92 if upscale else 0.1, f"joining {len(clips)} clips")
        proc = await asyncio.create_subprocess_exec(*cmd, stderr=asyncio.subprocess.PIPE, creationflags=NO_WINDOW)
        _, err = await proc.communicate()
        if proc.returncode != 0:
            raise HarnessError("ffmpeg failed: " + err.decode("utf-8", "replace")[-1500:])
        with proj.session() as s:
            f = proj.register_file(s, out, "export", "export")
            fid = f.id
        bus.publish("export", file_id=fid, path=str(out))
        return {"file_id": fid, "path": str(out), "clips": len(clips)}


def effective_mode(mode: str, roles: list[str]) -> str:
    """The mode the slot roles imply. A first/last-frame picture only acts as a frame when
    the mode's guide is on, so the roles win over a mismatched mode."""
    first, last = "first_frame" in roles, "last_frame" in roles
    if first and last:
        return "fl2va"
    if first:
        return "i2va"
    if last:
        return "l2va"
    if mode in ("i2va", "fl2va", "l2va"):
        return "ref2va" if roles else "t2va"
    if mode == "t2va" and roles:
        return "ref2va"
    return mode


def _mode_note(mode: str) -> str:
    """What a mode does to the pictures, for the user (modes only rewire frame guides)."""
    return {"i2va": "using <Picture 1> as the exact first frame",
            "l2va": "using <Picture 1> as the exact last frame",
            "fl2va": "using <Picture 1> as the exact first frame and <Picture 2> as the exact last frame",
            }.get(mode, "no first/last-frame picture any more")


def _comfy_progress(ctx: JobCtx, start: float, span: float):
    last = [0.0]

    def cb(e):
        if e["type"] != "progress" or not e.get("max"):
            return
        now = time.time()
        if now - last[0] < 0.5 and e["value"] != e["max"]:
            return
        last[0] = now
        ctx.progress(start + span * e["value"] / e["max"], None, node=e.get("node"), step=e["value"], steps=e["max"])
    return cb


def _jsonable(d: dict) -> dict:
    return json.loads(json.dumps(d, default=str))


def _words(text: str) -> str:
    """A box's words, ignoring case, punctuation and spacing: how a re-sent box is recognised."""
    return " ".join(re.findall(r"\w+", text.casefold()))
