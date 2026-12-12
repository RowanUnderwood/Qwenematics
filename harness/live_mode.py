"""A live session: capture a screen -> Qwen describes it -> Krea renders, over and over.

MiSTer mode (mister_mode) and Reimagine (reimagine_mode) are subclasses that supply the
capture source and the description call.

One controller task per session. It captures only when a render slot is free (`in_flight`),
so every image reflects the screen at the moment a GPU could take it, rather than a backlog
of old captures. Each capture becomes its own image in the session's collection, and its
render is an ordinary image-lane job (shown in Jobs, cancellable, through the GPU pool).
Renders are quiet: no chat line and no auto-review per image.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from PIL import Image
from sqlmodel import select

from . import styles
from .db import models as m
from .events import bus
from .llm import media
from .mister import dhash, hamming

if TYPE_CHECKING:
    from .core import Harness

log = logging.getLogger(__name__)
UNCHANGED_BITS = 10          # of 256: a paused or idle screen
MAX_FAILURES = 4             # consecutive capture failures before the session stops
IDLE_WAIT_S = 1.5            # after an unchanged screen


@dataclass
class Capture:
    png: bytes
    label: str                                       # MiSTer core / window's program
    extra: dict[str, Any] = field(default_factory=dict)


class CaptureError(Exception):
    pass


class LiveSession:
    EVENT = "live"               # bus event and Meta key
    NOUN = "Live"                # in messages and collection names
    JOB_KIND = "live_image"
    SOURCE = "live"              # RefVersion.source, FileRec owner_type prefix, tag
    capture_errors: tuple[type[Exception], ...] = (CaptureError,)

    def __init__(self, h: "Harness", instructions: str, in_flight: int = 2, skip_unchanged: bool = True):
        self.h, self.instructions = h, instructions
        self.in_flight = max(1, min(4, int(in_flight)))
        self.skip_unchanged = skip_unchanged
        self.collection = ""
        self.state, self.step, self.error = "starting", "connecting", ""
        self.count, self.skipped, self.failed = 0, 0, 0
        self.latest: dict | None = None
        self.last_hash: int | None = None
        self.jobs: set[int] = set()
        self.task: asyncio.Task | None = None
        self.slots = asyncio.Semaphore(self.in_flight)
        self.stopping = False

    # ------------------------------------------------------------ for subclasses
    @property
    def source_name(self) -> str:
        return self.NOUN

    async def open(self): ...

    async def capture(self) -> Capture:
        raise NotImplementedError

    async def close(self): ...

    def skip_reason(self, cap: Capture) -> tuple[str, float] | None:
        """(status line, seconds to wait) to skip this capture before the hash check. May raise to end the session."""
        return None

    def display(self, cap: Capture) -> Image.Image:
        """The capture as Qwen should see it."""
        raise NotImplementedError

    def aspect_of(self, cap: Capture) -> str:
        raise NotImplementedError

    def collection_for(self, cap: Capture) -> str:
        return f"{self.NOUN} {cap.label} {time.strftime('%Y-%m-%d %H:%M')}"

    async def describe(self, cap: Capture, image_part: dict, style: str | None, frame: str | None) -> dict:
        raise NotImplementedError

    def described(self, desc: dict): ...

    def status_extra(self) -> dict:
        return {}

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        return {"state": self.state, "step": self.step, "error": self.error, "source": self.source_name,
                "collection": self.collection, "count": self.count, "skipped": self.skipped, "failed": self.failed,
                "in_flight": self.in_flight, "rendering": len(self.jobs), "latest": self.latest,
                "instructions": self.instructions, **self.status_extra()}

    def _publish(self, **changes):
        for k, v in changes.items():
            setattr(self, k, v)
        bus.publish(self.EVENT, **self.status())

    @property
    def live(self) -> bool:
        return self.state in ("starting", "running")

    # ------------------------------------------------------------ lifecycle
    def start(self):
        self.task = asyncio.create_task(self._run(), name=f"{self.EVENT}-session")

    async def stop(self, reason: str = "stopped"):
        """Stop capturing and cancel queued renders. A render already on a GPU finishes and is kept."""
        self.stopping = True
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await self.close()
        q = self.h.queue
        if q and self.h.project:
            with self.h.project.session() as s:
                queued = [j.id for j in s.exec(select(m.Job).where(m.Job.state == "queued")).all() if j.id in self.jobs]
            for jid in queued:
                await q.cancel(jid)
        if self.state != "error":
            self._publish(state="stopped", step=reason)
        if self.count and self.h.project:
            self.h.chat_event(f"{self.NOUN} session on {self.source_name}: {self.count} image(s) in '{self.collection}'", [])

    async def _run(self):
        try:
            await self.open()
            self._publish(state="running", step="ready")
            fails = 0
            while not self.stopping:
                await self.slots.acquire()
                if self.stopping:
                    break
                try:
                    self._publish(step="capturing")
                    cap = await self.capture()
                    fails = 0
                except self.capture_errors as e:
                    self.slots.release()
                    fails += 1
                    self.failed += 1
                    self._publish(step=f"capture failed: {e}", error=str(e))
                    if fails >= MAX_FAILURES:
                        raise
                    await asyncio.sleep(2)
                    continue
                skip = self.skip_reason(cap) if self.skip_unchanged else None
                if skip:
                    self.slots.release()
                    self.skipped += 1
                    self._publish(step=skip[0])
                    await asyncio.sleep(skip[1])
                    continue
                hsh = dhash(cap.png)
                if self.skip_unchanged and self.last_hash is not None and hamming(hsh, self.last_hash) <= UNCHANGED_BITS:
                    self.slots.release()
                    self.skipped += 1
                    self._publish(step="screen unchanged; waiting")
                    await asyncio.sleep(IDLE_WAIT_S)
                    continue
                self.last_hash = hsh
                asyncio.create_task(self._make(cap, time.time()), name=f"{self.EVENT}-image")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("%s session on %s ended: %s", self.NOUN, self.source_name, e)
            self._publish(state="error", step="stopped", error=str(e))
            await self.close()

    # ------------------------------------------------------------ one image
    async def _make(self, cap: Capture, captured_at: float):
        """Save the capture, have Qwen describe it, queue the render. Frees the slot when done."""
        h = self.h
        src_id = None
        try:
            proj = h.p()
            if not self.collection:
                self.collection = self.collection_for(cap)
            path = proj.media(self.SOURCE) / f"{int(captured_at * 1000)}_{safe_name(cap.label)}.png"
            path.write_bytes(cap.png)
            with proj.session() as s:
                src_id = proj.register_file(s, path, "source", f"{self.SOURCE}_source").id
            self._publish(step="describing")
            frame = h._check_aspect(self._nearest(self.aspect_of(cap)) or None)
            style = styles.style_line(h.project_settings().get("krea_style"))
            part, _ = media.image_part_from(self.display(cap))
            desc = await self.describe(cap, part, style, frame)
            if self.stopping:
                raise asyncio.CancelledError
            self.described(desc)
            ref_id, _ = h.create_reference(desc["name"], "concept", desc["caption"] or desc["name"],
                                           tags=[self.SOURCE, cap.label.lower(), *desc["tags"]], render=False,
                                           collection=self.collection, aspect=frame)
            done = asyncio.Event()
            result: dict = {}

            async def work(ctx):
                try:
                    out = await h._ref_job(ctx, ref_id, None, desc["prompt"], False, aspect=frame, quiet=True,
                                           given_caption={"caption": desc["caption"], "tags": desc["tags"]},
                                           source_file_id=src_id, source=self.SOURCE)
                    result.update(out)
                    return out
                finally:
                    done.set()

            jid = h.queue.submit(self.JOB_KIND, "image", work, {"ref_id": ref_id, "name": desc["name"],
                                                                "change": f"{self.NOUN} {cap.label}"})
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
                          "captured_at": captured_at, "label": cap.label, "name": desc["name"],
                          "caption": desc["caption"], **cap.extra}
                self._publish(latest=self.latest if newer else latest)    # an older capture never replaces a newer one
            else:
                self._publish()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning("%s image failed: %s", self.NOUN, e)
            self.failed += 1
            self._publish(step=f"image failed: {e}", error=str(e))
        finally:
            if src_id is not None:
                _drop_file(h, src_id)
            self.slots.release()

    def _nearest(self, aspect: str) -> str | None:
        from .mister import nearest_aspect
        return nearest_aspect(aspect, self.h.image_aspects())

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


def safe_name(label: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in label)[:40] or "screen"


def _source_of(h: "Harness", version_id: int) -> int | None:
    with h.p().session() as s:
        v = s.get(m.RefVersion, version_id)
        return (v.params or {}).get("source_file_id") if v else None


def _drop_file(h: "Harness", file_id: int):
    """A capture whose image never got made: delete it (it's ours)."""
    if h.project is None:
        return
    with h.project.session() as s:
        f = s.get(m.FileRec, file_id)
        if f is not None and f.owner_id is None:
            h.project.delete_files(s, [f])
