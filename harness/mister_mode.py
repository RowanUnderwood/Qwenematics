"""MiSTer Inspired mode: a live session (live_mode) whose screen is a MiSTer's, over SSH."""
from __future__ import annotations

from typing import TYPE_CHECKING

from PIL import Image

from . import mister
from .live_mode import Capture, LiveSession
from .llm import roles

if TYPE_CHECKING:
    from .core import Harness

MENU_CORES = {"MENU"}        # /tmp/CORENAME while the MiSTer's own menu runs
MENU_WAIT_S = 3.0


class MisterSession(LiveSession):
    EVENT = "mister"
    NOUN = "MiSTer"
    JOB_KIND = "mister_image"
    SOURCE = "mister"
    capture_errors = (mister.MisterError,)

    def __init__(self, h: "Harness", host: str, instructions: str, in_flight: int = 2,
                 skip_unchanged: bool = True, scaled: bool = False, aspect: str | None = None):
        super().__init__(h, instructions, in_flight, skip_unchanged)
        self.host, self.scaled = host, scaled
        cfg = h.settings.mister
        self.aspect = aspect or next((x["aspect"] for x in mister.hosts(cfg) if x["name"] == host), "4:3")
        self.link = mister.MisterLink(cfg, host)

    @property
    def source_name(self) -> str:
        return self.host

    def status_extra(self) -> dict:
        return {"host": self.host, "aspect": self.aspect}

    async def open(self):
        await self.link.start()

    async def close(self):
        await self.link.close()

    async def capture(self) -> Capture:
        shot = await self.link.capture(scaled=self.scaled)
        return Capture(shot.png, shot.core, {"core": shot.core})

    def skip_reason(self, cap: Capture):
        if cap.label.upper() in MENU_CORES:           # the menu's animated static would pass the hash check
            return "on the MiSTer menu; waiting for a game", MENU_WAIT_S
        return None

    def display(self, cap: Capture) -> Image.Image:
        return mister.display_image(cap.png, self.aspect)

    def aspect_of(self, cap: Capture) -> str:
        return self.aspect

    async def describe(self, cap, image_part, style, frame) -> dict:
        return await roles.describe_screenshot(self.h.llm, image_part=image_part, instructions=self.instructions,
                                               style=style, frame=frame, core=cap.label)
