"""MiSTer Inspired mode: screenshot -> Qwen describes -> Krea renders, over and over.

One controller task per session. It captures only when a render slot is free (`in_flight`),
so every image reflects the screen at the moment a GPU could take it, rather than a backlog
of old screenshots. Each capture becomes its own image in the session's collection, and its
render is an ordinary image-lane job (shown in Jobs, cancellable, through the GPU pool).
Renders are quiet: no chat line and no auto-review per image.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import TYPE_CHECKING

from sqlmodel import select

from . import mister, styles
from .db import models as m
from .events import bus
from .llm import media, roles

if TYPE_CHECKING:
    from .core import Harness

log = logging.getLogger(__name__)
UNCHANGED_BITS = 10          # of 256: a paused or idle screen
MAX_FAILURES = 4             # consecutive capture failures before the session stops
IDLE_WAIT_S = 1.5            # after an unchanged screen
MENU_CORES = {"MENU"}        # /tmp/CORENAME while the MiSTer's own menu runs
MENU_WAIT_S = 3.0


class MisterSession:
    def __init__(self, h: "Harness", host: str, instructions: str, in_flight: int = 2,
                 skip_unchanged: bool = True, scaled: bool = False, aspect: str | None = None):
        self.h, self.host, self.instructions = h, host, instructions
        self.in_flight = max(1, min(4, int(in_flight)))
        self.skip_unchanged, self.scaled = skip_unchanged, scaled
        cfg = h.settings.mister
        self.aspect = aspect or next((x["aspect"] for x in mister.hosts(cfg) if x["name"] == host), "4:3")
        self.link = mister.MisterLink(cfg, host)
        self.collection = ""
        self.state, self.step, self.error = "starting", "connecting", ""
        self.count, self.skipped, self.failed = 0, 0, 0
        self.latest: dict | None = None
        self.last_hash: int | None = None
        self.jobs: set[int] = set()
        self.task: asyncio.Task | None = None
        self.slots = asyncio.Semaphore(self.in_flight)
        self.stopping = False

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        return {"state": self.state, "step": self.step, "error": self.error, "host": self.host,
                "collection": self.collection, "count": self.count, "skipped": self.skipped, "failed": self.failed,
                "in_flight": self.in_flight, "rendering": len(self.jobs), "latest": self.latest,
                "aspect": self.aspect, "instructions": self.instructions}

    def _publish(self, **changes):
        for k, v in changes.items():
            setattr(self, k, v)
        bus.publish("mister", **self.status())

    # ------------------------------------------------------------ lifecycle
    def start(self):
        self.task = asyncio.create_task(self._run(), name=f"mister-{self.host}")

    async def stop(self, reason: str = "stopped"):
        """Stop capturing and cancel queued renders. A render already on a GPU finishes and is kept."""
        self.stopping = True
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await self.link.close()
        q = self.h.queue
        if q and self.h.project:
            with self.h.project.session() as s:
                queued = [j.id for j in s.exec(select(m.Job).where(m.Job.state == "queued")).all() if j.id in self.jobs]
            for jid in queued:
                await q.cancel(jid)
        if self.state != "error":
            self._publish(state="stopped", step=reason)
        if self.count and self.h.project:
            self.h.chat_event(f"MiSTer session on {self.host}: {self.count} image(s) in '{self.collection}'", [])

    async def _run(self):
        try:
            await self.link.start()
            self._publish(state="running", step="ready")
            fails = 0
            while not self.stopping:
                await self.slots.acquire()
                if self.stopping:
                    break
                try:
                    self._publish(step="capturing")
                    shot = await self.link.capture(scaled=self.scaled)
                    fails = 0
                except mister.MisterError as e:
                    self.slots.release()
                    fails += 1
                    self.failed += 1
                    self._publish(step=f"capture failed: {e}", error=str(e))
                    if fails >= MAX_FAILURES:
                        raise
                    await asyncio.sleep(2)
                    continue
                if self.skip_unchanged and shot.core.upper() in MENU_CORES:
                    self.slots.release()               # the menu's animated static would pass the hash check
                    self.skipped += 1
                    self._publish(step="on the MiSTer menu; waiting for a game")
                    await asyncio.sleep(MENU_WAIT_S)
                    continue
                hsh = mister.dhash(shot.png)
                if self.skip_unchanged and self.last_hash is not None and mister.hamming(hsh, self.last_hash) <= UNCHANGED_BITS:
                    self.slots.release()
                    self.skipped += 1
                    self._publish(step="screen unchanged; waiting")
                    await asyncio.sleep(IDLE_WAIT_S)
                    continue
                self.last_hash = hsh
                asyncio.create_task(self._make(shot, time.time()), name="mister-image")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("MiSTer session on %s ended: %s", self.host, e)
            self._publish(state="error", step="stopped", error=str(e))
            await self.link.close()

    # ------------------------------------------------------------ one image
    async def _make(self, shot: mister.Shot, captured_at: float):
        """Save the screenshot, have Qwen describe it, queue the render. Frees the slot when done."""
        h = self.h
        src_id = None
        try:
            proj = h.p()
            if not self.collection:
                self.collection = f"MiSTer {shot.core} {datetime.now():%Y-%m-%d %H:%M}"
            path = proj.media("mister") / f"{int(captured_at * 1000)}_{_safe(shot.core)}.png"
            path.write_bytes(shot.png)
            with proj.session() as s:
                src_id = proj.register_file(s, path, "source", "mister_source").id
            self._publish(step="describing")
            frame = h._check_aspect(mister.nearest_aspect(self.aspect, h.image_aspects()) or None)
            style = styles.style_line(h.project_settings().get("krea_style"))
            part, _ = media.image_part_from(mister.display_image(shot.png, self.aspect))
            desc = await roles.describe_screenshot(h.llm, image_part=part, instructions=self.instructions,
                                                   style=style, frame=frame, core=shot.core)
            if self.stopping:
                raise asyncio.CancelledError
            ref_id, _ = h.create_reference(desc["name"], "concept", desc["caption"] or desc["name"],
                                           tags=["mister", shot.core.lower(), *desc["tags"]], render=False,
                                           collection=self.collection, aspect=frame)
            done = asyncio.Event()
            result: dict = {}

            async def work(ctx):
                try:
                    out = await h._ref_job(ctx, ref_id, None, desc["prompt"], False, aspect=frame, quiet=True,
                                           given_caption={"caption": desc["caption"], "tags": desc["tags"]},
                                           source_file_id=src_id, source="mister")
                    result.update(out)
                    return out
                finally:
                    done.set()

            jid = h.queue.submit("mister_image", "image", work, {"ref_id": ref_id, "name": desc["name"],
                                                                  "change": f"MiSTer {shot.core}"})
            self.jobs.add(jid)
            self._publish(step="rendering")
            await self._wait(jid, done)
            self.jobs.discard(jid)
            if result.get("file_id"):
                src_id = None                     # owned by the version now
                self.count += 1
                newer = self.latest and self.latest["captured_at"] > captured_at
                latest = {"ref_id": ref_id, "version_id": result["version_id"], "file_id": result["file_id"],
                          "source_file_id": result.get("source_file_id") or _source_of(h, result["version_id"]),
                          "captured_at": captured_at, "core": shot.core, "name": desc["name"], "caption": desc["caption"]}
                self._publish(latest=self.latest if newer else latest)    # an older capture never replaces a newer one
            else:
                self._publish()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning("MiSTer image failed: %s", e)
            self.failed += 1
            self._publish(step=f"image failed: {e}", error=str(e))
        finally:
            if src_id is not None:
                _drop_file(h, src_id)
            self.slots.release()

    async def _wait(self, jid: int, done: asyncio.Event):
        """Until the job's work ends, or the job ends without running (cancelled in Jobs)."""
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), 3)
            except asyncio.TimeoutError:
                with self.h.p().session() as s:
                    j = s.get(m.Job, jid)
                if j is None or j.state in ("cancelled", "failed", "done"):
                    return


def _safe(core: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in core)[:40] or "core"


def _source_of(h: "Harness", version_id: int) -> int | None:
    with h.p().session() as s:
        v = s.get(m.RefVersion, version_id)
        return (v.params or {}).get("source_file_id") if v else None


def _drop_file(h: "Harness", file_id: int):
    """A screenshot whose image never got made: delete it (it's ours)."""
    if h.project is None:
        return
    with h.project.session() as s:
        f = s.get(m.FileRec, file_id)
        if f is not None and f.owner_id is None:
            h.project.delete_files(s, [f])
