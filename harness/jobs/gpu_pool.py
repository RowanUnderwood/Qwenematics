"""Which GPU renders each image: the 3090 (image ComfyUI) or a borrowed, idle 5090 (video ComfyUI).

Measured (tools/bench_gpu_split.py, 2026-10-14): Krea takes ~33 s/image on the 3090 and
~11 s on the 5090 (+~3 s for the first after MiniMax was there). Switching the 5090 back to
MiniMax costs ~26 s, and the two models can't share its 32 GB, so it's emptied each way.

Rules
- Video first: while a shot job holds or waits for the video slot, no image starts on the
  5090; the shot waits only for the image already rendering there.
- Borrow the 5090 when it already has Krea loaded, or when at least `min_backlog` image
  jobs are in flight (one image alone isn't worth the switch back; an image-only project
  never switches back, so its threshold is 1).
- The 3090 joins in once the images left would keep the 5090 busy for longer than the 3090
  takes to render one, from running averages of each GPU's render time. That's about 4
  images, so a short batch queues for the fast 5090 rather than taking the slow 3090.
- Extra servers (the 4090 ComfyUI, while Qwen runs on another machine) follow the same rule
  in general form: a waiter takes the fastest free GPU unless the faster busy ones would
  clear the queue before it finished there. `usable(name)` says whether one may be used now.
- Power: a third busy GPU needs `power_ok()` (caps applied, or capping off); otherwise the
  pool calls `request_power()` and leaves that GPU idle until the caps hold.
- Single GPU (`single=True`, e.g. the RTX Spark laptop): image and video are one ComfyUI on
  one GPU. Every image takes the video slot, so Krea and MiniMax never overlap and the
  existing swap logic empties one model before the other loads. Video still comes first:
  no image starts while a shot waits for the GPU.
- Needed images first: a shot job waiting for reference images registers them (`needed`).
  Those waiters go ahead of other images, and on a single GPU they may start even while
  shots wait for it; otherwise a busy shot line starves the images a waiting shot needs.
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Awaitable, Callable

KREA, MINIMAX = "krea", "minimax"
log = logging.getLogger(__name__)


class GpuPool:
    def __init__(self, *, image: str = "image", video: str = "video",
                 free: Callable[[str], Awaitable[None]],
                 can_borrow: Callable[[], bool],
                 backlog: Callable[[], int],
                 min_backlog: Callable[[], int] = lambda: 2,
                 queued: Callable[[], int] = lambda: 0,
                 est: dict[str, float] | None = None,
                 on_change: Callable[[], None] = lambda: None,
                 extra: list[str] = (),
                 video_extra: list[str] = (),
                 usable: Callable[[str], bool] = lambda name: True,
                 video_usable: Callable[[str], bool] = lambda name: True,
                 power_ok: Callable[[], bool] = lambda: True,
                 request_power: Callable[[], None] = lambda: None,
                 on_busy: Callable[[int], None] = lambda n: None,
                 single: bool = False):
        self.single = single
        if single:              # one GPU: images run where video does; no extra servers
            image, extra, video_extra = video, (), ()
        self.I, self.V = image, video
        self.X = list(extra)                                         # Krea-capable extra servers
        self.XV = [x for x in video_extra if x in self.X]           # ...that also take MiniMax previews
        self._usable, self._power_ok, self._request_power, self._on_busy = usable, power_ok, request_power, on_busy
        self._video_usable = video_usable
        self._free, self._can_borrow, self._backlog, self._min_backlog = free, can_borrow, backlog, min_backlog
        self._queued = queued
        self.est = {image: 33.0, video: 11.0, **{x: 18.0 for x in self.X}, **(est or {})}   # running average s/image
        self.busy = {image: False, video: False, **{x: False for x in self.X}}
        self.started = {image: 0.0, video: 0.0, **{x: 0.0 for x in self.X}}
        self.loaded: dict[str, str | None] = {image: KREA, video: None, **{x: None for x in self.X}}   # None = unknown / not Krea
        self.video_demand = 0
        self.video_jobs = 0                     # shot jobs in flight (writing, rendering or judging)
        self._video_line: list[object] = []     # video_slot waiters, first come first served
        self._waiters: list[asyncio.Future] = []
        self._keys: dict[asyncio.Future, object] = {}  # waiter -> its key (a reference id), if any
        self._needed: dict[object, set] = {}           # owner (a shot job) -> keys it waits for
        self._video_wait: asyncio.Event = asyncio.Event()
        self._on_change = on_change

    def _set_loaded(self, server: str, family: str | None):
        if self.loaded[server] != family:
            self.loaded[server] = family
            self._on_change()

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        return {"busy": dict(self.busy), "loaded": dict(self.loaded), "waiting_images": len(self._waiters),
                "video_demand": self.video_demand, "video_jobs": self.video_jobs, "est_s": {k: round(v, 1) for k, v in self.est.items()}}

    def video_taken(self) -> bool:
        """A video_slot asked now would have to wait."""
        return self.busy[self.V] or bool(self._video_line)

    def borrowable(self) -> bool:
        if self.video_demand or self.video_jobs or not self._can_borrow():
            return False
        return self.loaded[self.V] == KREA or self._backlog() >= self._min_backlog()

    def _remaining(self, server: str) -> float:
        if not self.busy[server]:
            return 0.0
        return max(1.0, self.est[server] - (time.monotonic() - self.started[server]))

    # ------------------------------------------------------------ dispatch
    def _candidates(self) -> list[str]:
        """Free extra servers that may take an image now, fastest first."""
        return sorted((x for x in self.X if not self.busy[x] and self._usable(x)), key=lambda x: self.est[x])

    def _third_ok(self) -> bool:
        """Starting one more GPU is fine power-wise (at most two busy, or the caps hold)."""
        if sum(self.busy.values()) < 2 or self._power_ok():
            return True
        self._request_power()
        return False

    def _urgent(self, fut: asyncio.Future) -> bool:
        k = self._keys.get(fut)
        return k is not None and any(k in keys for keys in self._needed.values())

    def _dispatch(self):
        self._waiters = [w for w in self._waiters if not w.done()]
        self._waiters.sort(key=lambda w: not self._urgent(w))         # stable: needed images first
        if self.single:
            # Video first. The shot already rendering holds busy; one waiting blocks new images
            # so they can't keep taking the GPU each time it frees. Images a waiting shot needs
            # still go next, or that shot could wait behind the whole line.
            while self._waiters and not self.busy[self.V] and (
                    not (self.video_demand or self._video_line) or self._urgent(self._waiters[0])):
                self._take(self._waiters.pop(0), self.V)
            return
        if self.X:
            return self._dispatch_n()
        while self._waiters:
            borrow = self.borrowable()
            if borrow and not self.busy[self.V]:
                self._take(self._waiters.pop(0), self.V)
                continue
            if self.busy[self.I]:
                return
            if not borrow:
                self._take(self._waiters.pop(0), self.I)
                continue
            # 5090 busy, 3090 free. Count jobs not started too: image_jobs_in_flight caps the
            # waiters, so a long batch would otherwise never reach the 3090. Not the running jobs:
            # those in the critic have rendered, and counting them could put a batch's last image
            # on the slow GPU. The newest waiter goes, as those ahead are next for the 5090.
            left = len(self._waiters) + self._queued()
            if self._remaining(self.V) + left * self.est[self.V] > self.est[self.I]:
                self._take(self._waiters.pop(), self.I)
            return

    def _dispatch_n(self):
        """With extra servers: each waiter goes to the fastest free GPU (the 5090 when it may
        be borrowed), unless the faster busy GPUs would clear the waiting jobs before a
        render there finished."""
        while self._waiters:
            free = self._candidates()
            if not self.busy[self.V] and self.borrowable():
                free.insert(0, self.V)
            if not self.busy[self.I]:
                free.append(self.I)
            free.sort(key=lambda s: self.est[s])
            if not free:
                return
            best = free[0]
            faster = [s for s in [self.V, *self.X] if self.busy[s] and self.est[s] < self.est[best]
                      and (s != self.V or self.borrowable() or self.loaded[self.V] == KREA)]
            if faster:
                left = len(self._waiters) + self._queued()
                rate = sum(1 / self.est[s] for s in faster)
                if min(self._remaining(s) for s in faster) + left / rate <= self.est[best]:
                    return                                   # queueing for a faster GPU is quicker
                fut = self._waiters.pop()                    # those ahead are next for the fast GPUs
            else:
                fut = self._waiters.pop(0)
            if not self._third_ok():
                self._waiters.append(fut) if faster else self._waiters.insert(0, fut)
                return
            self._take(fut, best)

    @asynccontextmanager
    async def extra_video_slot(self, want: bool = True):
        """A second GPU for MiniMax previews, if one is free right now (never waits: the 5090
        alone is the fallback). Yields its name or None. Krea is emptied out of it first."""
        name = None
        if want:
            name = next((x for x in self.XV if not self.busy[x] and self._video_usable(x)), None)
            if name and not self._third_ok():
                name = None
        if name is None:
            yield None
            return
        self.busy[name] = True
        self.started[name] = time.monotonic()
        self._on_busy(sum(self.busy.values()))
        try:
            if self.loaded[name] != MINIMAX:
                await self._free(name)
                self._set_loaded(name, MINIMAX)
            log.info("video previews also on %s", name)
            yield name
        finally:
            self.busy[name] = False
            self._on_busy(sum(self.busy.values()))
            self._video_wait.set()
            self._dispatch()

    def power_changed(self):
        """The caps now hold (or capping was turned off): start what was waiting for them."""
        self._video_wait.set()
        self._dispatch()

    def need(self, owner: object, keys: set):
        """`owner` waits for images with these keys (empty: no longer)."""
        if keys:
            self._needed[owner] = set(keys)
        else:
            self._needed.pop(owner, None)
        self._dispatch()

    def _take(self, fut: asyncio.Future, server: str):
        log.info("image -> %s (waiting %d, backlog %d, video has %s)", server, len(self._waiters),
                 self._backlog(), self.loaded[self.V])
        self.busy[server] = True
        self.started[server] = time.monotonic()
        fut.set_result(server)
        self._on_busy(sum(self.busy.values()))

    def _release(self, server: str, seconds: float | None):
        if seconds:
            self.est[server] = 0.7 * self.est[server] + 0.3 * seconds
        self.busy[server] = False
        self._on_busy(sum(self.busy.values()))
        self._video_wait.set()
        self._dispatch()

    # ------------------------------------------------------------ slots
    @asynccontextmanager
    async def image_slot(self, key: object = None):
        """Yields the server name to render one Krea image on. `key` (a reference id) lets a
        shot waiting for that image move it ahead (see `need`)."""
        fut = asyncio.get_running_loop().create_future()
        self._waiters.append(fut)
        if key is not None:
            self._keys[fut] = key
        self._dispatch()
        try:
            server = await fut
        except BaseException:
            if fut.done() and not fut.cancelled():        # assigned just as we were cancelled
                self._release(fut.result(), None)
            else:
                fut.cancel()
                self._dispatch()
            raise
        finally:
            self._keys.pop(fut, None)
        t, ok = time.monotonic(), False
        cold = server in (self.V, *self.X) and self.loaded[server] != KREA
        try:
            if cold:
                if server == self.V or self.loaded[server] == MINIMAX:
                    await self._free(server)                  # MiniMax out before Krea comes in
                self._set_loaded(server, KREA)
            yield server
            ok = True
        finally:      # a cold load isn't a typical render: it would make short batches overflow to the 3090
            self._release(server, time.monotonic() - t if ok and not cold else None)

    @asynccontextmanager
    async def video_reserve(self):
        """For a whole shot job: keeps Krea from borrowing the 5090 while the job writes or
        judges between renders, so MiniMax isn't swapped out and back in between shots."""
        self.video_jobs += 1
        try:
            yield
        finally:
            self.video_jobs -= 1
            self._dispatch()

    @asynccontextmanager
    async def video_slot(self):
        """Hold the 5090 for MiniMax: blocks new image borrows at once, waits for an image
        already rendering there, and empties Krea out of it first. Waiters go in arrival order."""
        self.video_demand += 1
        held = False
        me = object()
        self._video_line.append(me)
        t = time.monotonic()
        try:
            while self._video_line[0] is not me or self.busy[self.V] or not self._third_ok():
                self._video_wait.clear()
                await self._video_wait.wait()
            self._video_line.remove(me)
            self.busy[self.V] = held = True
            self._on_busy(sum(self.busy.values()))
            emptied = self.loaded[self.V] == KREA
            if emptied:
                await self._free(self.V)
            log.info("video slot after %.1f s wait%s", time.monotonic() - t, " (Krea emptied)" if emptied else "")
            self._set_loaded(self.V, MINIMAX)
            yield
        finally:
            if me in self._video_line:
                self._video_line.remove(me)
            self.video_demand -= 1
            if held:
                self.busy[self.V] = False
                self._on_busy(sum(self.busy.values()))
            self._video_wait.set()
            self._dispatch()
