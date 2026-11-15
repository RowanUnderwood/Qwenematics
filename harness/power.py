"""GPU power limits, so three GPUs can render at once on a 1600 W supply.

`nvidia-smi -pl` needs Administrator. An unelevated app writes a plan file and fires an
on-demand Scheduled Task (`QwenematicsGpuPower`, SYSTEM) that validates and applies it;
`tools/register_gpu_power_task.bat` registers it once (one UAC prompt). The handshake
uses a nonce, because `schtasks /run` returns before the work is done. Ported from
H:/Image and Video extender (gpu_power.py); see "gpu power limit plan.md" there.

GPUs are matched by name, never by position. Nothing here raises: every call returns
a value or an (ok, message) pair.

PowerBudget is the dynamic part: stock limits while at most two GPUs render, caps
applied *before* a third starts, stock again once fewer than three have been busy for
`restore_after_s`. Without the helper, the pool must not run three at once.
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import math
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .config import ROOT

log = logging.getLogger(__name__)

TASK_NAME = "QwenematicsGpuPower"
ROLES = ("5090", "4090", "3090")                     # substring of the nvidia-smi name
DEFAULT_CAPS = {"5090": 450, "4090": 350, "3090": 280}
EXCHANGE_DIR = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Qwenematics" / "GpuPowerExchange"
PLAN_FILE = EXCHANGE_DIR / "gpu_power_plan.json"
RESULT_FILE = EXCHANGE_DIR / "gpu_power_result.json"
REGISTER_SCRIPT = ROOT / "tools" / "register_gpu_power_task.ps1"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(args: list[str], timeout: int = 15) -> tuple[int, str]:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, creationflags=_NO_WINDOW)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except FileNotFoundError:
        return 127, f"{args[0]} not found"
    except Exception as e:
        return 1, str(e)


def query_gpus() -> list[dict]:
    """[] means no power-limit support here, not an error."""
    code, out = _run(["nvidia-smi", "--query-gpu=index,name,power.limit,power.default_limit,power.min_limit,"
                      "power.max_limit,power.draw", "--format=csv,noheader,nounits"])
    if code or not out:
        return []
    found = []
    for line in out.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) < 7:
            continue
        try:
            draw = float(p[6]) if p[6] not in ("[N/A]", "N/A") else 0.0
            found.append({"index": int(p[0]), "name": p[1], "limit": float(p[2]), "default_limit": float(p[3]),
                          "min_limit": float(p[4]), "max_limit": float(p[5]), "draw": draw})
        except ValueError:
            continue
    return found


def resolve_roles(gpus: list[dict] | None = None) -> dict[str, dict]:
    gpus = query_gpus() if gpus is None else gpus
    out, used = {}, set()
    for role in ROLES:
        for g in gpus:
            if role in g["name"] and g["index"] not in used:
                out[role] = g
                used.add(g["index"])
                break
    return out


def clamp(role: str, watts: int, gpus: list[dict] | None = None) -> int:
    g = resolve_roles(gpus).get(role)
    if not g:
        return int(watts)
    return max(math.ceil(g["min_limit"]), min(math.floor(g["max_limit"]), int(watts)))


def is_capped(gpus: list[dict] | None = None) -> bool:
    gpus = query_gpus() if gpus is None else gpus
    return any(g["limit"] < g["default_limit"] - 1 for g in gpus)


def helper_installed() -> bool:
    if os.name != "nt":
        return False
    code, out = _run(["schtasks", "/query", "/tn", TASK_NAME])
    return code == 0 or "access is denied" in out.lower()    # an old ACL, but it is installed


def register_helper() -> tuple[bool, str]:
    """Start the one-time registration (a UAC prompt the user must accept)."""
    if not REGISTER_SCRIPT.exists():
        return False, f"missing {REGISTER_SCRIPT}"
    try:
        r = ctypes.windll.shell32.ShellExecuteW(None, "runas", "powershell.exe",
                                                f'-NoProfile -ExecutionPolicy Bypass -File "{REGISTER_SCRIPT}"',
                                                str(REGISTER_SCRIPT.parent), 1)
    except Exception as e:
        return False, str(e)
    if r <= 32:
        return False, "the administrator prompt was declined or could not open"
    return True, "accept the Windows prompt, then press ↻ in Settings"


def _dispatch(mode: str, targets: list[dict], wait_s: float = 25) -> tuple[bool, str]:
    if not helper_installed():
        return False, "the power-limit helper is not installed"
    nonce = uuid.uuid4().hex
    try:
        EXCHANGE_DIR.mkdir(parents=True, exist_ok=True)
        RESULT_FILE.unlink(missing_ok=True)
        PLAN_FILE.write_text(json.dumps({"nonce": nonce, "mode": mode, "targets": targets}, indent=2), encoding="utf-8")
    except OSError as e:
        return False, f"could not write the power request: {e}"
    code, out = _run(["schtasks", "/run", "/tn", TASK_NAME])
    if code:
        return False, f"could not start the power helper: {out}"
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            r = json.loads(RESULT_FILE.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            time.sleep(0.2)
            continue
        if r.get("nonce") != nonce:                  # a leftover from an earlier run
            time.sleep(0.2)
            continue
        if not r.get("ok"):
            return False, str(r.get("error") or "the power helper failed")
        return True, " · ".join(f"{e.get('name', '?')} {e.get('applied', '?')} W" for e in r.get("entries", [])) or mode
    return False, f"the power helper did not report back within {wait_s:g} s"


def apply_caps(caps: dict[str, int]) -> tuple[bool, str]:
    roles = resolve_roles()
    if not roles:
        return False, "no NVIDIA GPUs found"
    gpus = list(roles.values())
    targets = [{"index": g["index"], "watts": clamp(role, caps.get(role, DEFAULT_CAPS[role]), gpus)}
               for role, g in roles.items()]
    return _dispatch("apply", targets)


def restore() -> tuple[bool, str]:
    return _dispatch("restore", [])




def state() -> dict:
    gpus = resolve_roles()
    return {"helper": helper_installed(),
            "gpus": {r: {k: g[k] for k in ("limit", "default_limit", "min_limit", "max_limit", "draw")}
                     for r, g in gpus.items()}}


class PowerBudget:
    """Caps on while all three GPUs render; stock otherwise. `allow_third()` is awaited
    by the pool before a third GPU starts: True once the caps hold, False when they
    can't be applied (then the job waits for a GPU to free up)."""

    def __init__(self, settings_fn, apply=apply_caps, restore_fn=restore, installed=helper_installed,
                 mark=lambda capped: None, marked=lambda: False):
        """`mark`/`marked` persist "we capped" (state file), so only caps this app set are
        ever restored: another app on this machine may hold its own."""
        self._cfg = settings_fn
        self._mark, self._marked = mark, marked
        self._apply, self._restore, self._installed = apply, restore_fn, installed
        self.capped = False
        self.n_busy = 0
        self.message = ""
        self._lock = asyncio.Lock()
        self._restore_task: asyncio.Task | None = None

    def cfg(self) -> dict:
        c = {"mode": "dynamic", "caps": dict(DEFAULT_CAPS), "restore_after_s": 60}
        c.update(self._cfg() or {})
        return c

    def enabled(self) -> bool:
        return self.cfg()["mode"] == "dynamic"

    async def allow_third(self) -> bool:
        if not self.enabled():
            return True                               # mode off: the user takes responsibility
        if self._restore_task and not self._restore_task.done():
            self._restore_task.cancel()
        async with self._lock:
            if self.capped:
                return True
            if not await asyncio.to_thread(self._installed):
                self.message = "power helper not installed: at most two GPUs render at once"
                return False
            ok, msg = await asyncio.to_thread(self._apply, self.cfg()["caps"])
            if ok:
                self._mark(True)
            self.capped, self.message = ok, (f"capped: {msg}" if ok else f"could not cap ({msg}): at most two GPUs")
            log.info("power: %s", self.message)
            return ok

    def busy_changed(self, n_busy: int):
        """Called by the pool whenever a GPU starts or stops. Three busy cancels a pending
        restore: a GPU may start while the caps still hold, and they must stay on."""
        self.n_busy = n_busy
        pending = self._restore_task and not self._restore_task.done()
        if n_busy >= 3 and pending:
            self._restore_task.cancel()
        elif self.capped and n_busy < 3 and not pending:
            self._restore_task = asyncio.get_running_loop().create_task(self._restore_later())

    async def _restore_later(self):
        await asyncio.sleep(float(self.cfg()["restore_after_s"]))
        async with self._lock:
            if not self.capped or self.n_busy >= 3:       # a third started meanwhile: keep the caps
                return
            await self._do_restore()

    async def _do_restore(self):
        ok, msg = await asyncio.to_thread(self._restore)
        self.capped = not ok
        if ok:
            self._mark(False)
        self.message = "stock limits" if ok else f"restore failed: {msg}"
        log.info("power: %s", self.message)

    async def startup(self):
        """Caps this app left behind (crash, hard kill) come off."""
        if self._marked():
            await self._do_restore()

    async def shutdown(self):
        if self._restore_task:
            self._restore_task.cancel()
        if self.capped or self._marked():
            await self._do_restore()


if __name__ == "__main__":                            # python -m harness.power [state|apply|restore]
    cmd = sys.argv[1] if len(sys.argv) > 1 else "state"
    if cmd == "apply":
        print(apply_caps(DEFAULT_CAPS))
    elif cmd == "restore":
        print(restore())
    else:
        print(json.dumps(state(), indent=1))
