"""Reimagine mode: a live session (live_mode) whose screen is another program's window,
e.g. a video player or a browser playing YouTube. The user watches the source with its sound
beside the viewer, which shows each reimagined frame as it lands (some 15-40 s behind).
"""
from __future__ import annotations

import asyncio
import io
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image

from . import winshot
from .live_mode import Capture, CaptureError, LiveSession
from .llm import roles

if TYPE_CHECKING:
    from .core import Harness

BLACK_WAIT_S = 1.5
BLACK_LIMIT = 20             # consecutive black frames (~30 s) before the session gives up


class ReimagineSession(LiveSession):
    EVENT = "reimagine"
    NOUN = "Reimagine"
    JOB_KIND = "reimagine_image"
    SOURCE = "reimagine"
    capture_errors = (CaptureError, winshot.WinshotError)

    def __init__(self, h: "Harness", window: dict, instructions: str, in_flight: int = 2,
                 skip_unchanged: bool = True, trim: bool = True, crop: dict | None = None):
        super().__init__(h, instructions, in_flight, skip_unchanged)
        self.window, self.trim, self.crop = window, trim, crop
        self.program = Path(window.get("exe") or "").stem or "window"
        self.previous: str | None = None
        self.blacks = 0

    @property
    def source_name(self) -> str:
        return self.window.get("title") or self.program

    def status_extra(self) -> dict:
        return {"window": self.window}

    async def capture(self) -> Capture:
        g = await asyncio.to_thread(winshot.capture, self.window["hwnd"], self.trim, self.crop)
        return Capture(g.png, self.program, {"black": g.black, "size": [g.width, g.height]})

    def skip_reason(self, cap: Capture):
        if not cap.extra.get("black"):
            self.blacks = 0
            return None
        self.blacks += 1
        if self.blacks >= BLACK_LIMIT:
            raise winshot.WinshotError(
                "the window keeps capturing as black: protected (DRM) video can't be captured, and some players "
                "need their video output changed (e.g. VLC: Tools > Preferences > Video > Output: DirectX (DirectDraw))")
        return "black frame; waiting for a picture", BLACK_WAIT_S

    def display(self, cap: Capture) -> Image.Image:
        return Image.open(io.BytesIO(cap.png)).convert("RGB")

    def aspect_of(self, cap: Capture) -> str:
        w, h = cap.extra.get("size") or Image.open(io.BytesIO(cap.png)).size
        return f"{w}:{h}"

    async def describe(self, cap, image_part, style, frame) -> dict:
        return await roles.describe_frame(self.h.llm, image_part=image_part, instructions=self.instructions,
                                          style=style, frame=frame, program=self.program, previous=self.previous)

    def described(self, desc: dict):
        self.previous = desc.get("caption") or self.previous
