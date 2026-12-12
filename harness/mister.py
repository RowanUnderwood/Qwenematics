"""The link to a MiSTer FPGA: screenshots over SSH.

Uses the system OpenSSH client with the shared MiSTer SSH config (settings.yaml `mister.ssh_config`),
so its strict host-key checking and batch mode stay in force; nothing here changes them.
The only file written on the device is /tmp/qwen_mister_shot.py (tools/mister/), which runs in
a --serve loop for the whole session: one virtual keyboard, one SSH connection, and each shot
returns the PNG inline and deletes only the file that shot created.
"""
from __future__ import annotations

import asyncio
import base64
import io
import math
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from .config import ROOT

HELPER = ROOT / "tools" / "mister" / "qwen_mister_shot.py"
REMOTE_HELPER = "/tmp/qwen_mister_shot.py"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WIN_SSH = Path(r"C:\Windows\System32\OpenSSH\ssh.exe")


class MisterError(Exception):
    pass


def ssh_exe(cfg: dict) -> str:
    """settings `mister.ssh`, else Windows' OpenSSH (it reads the config's Windows paths), else PATH."""
    if cfg.get("ssh"):
        return str(cfg["ssh"])
    if WIN_SSH.is_file():
        return str(WIN_SSH)
    found = shutil.which("ssh")
    if not found:
        raise MisterError("no ssh client found; install Windows' OpenSSH client or set mister.ssh in settings.yaml")
    return found


def config_hosts(cfg: dict) -> list[str]:
    """Host aliases in the SSH config, in file order (no wildcards)."""
    path = Path(cfg.get("ssh_config") or "")
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        mt = re.match(r"\s*Host\s+(.+)", line, re.I)
        if mt:
            out += [h for h in mt.group(1).split() if not any(c in h for c in "*?!")]
    return out


def hosts(cfg: dict) -> list[dict]:
    """Every host in the SSH config, with labels and display aspects from settings."""
    extra = cfg.get("hosts") or {}
    names = list(dict.fromkeys(config_hosts(cfg) + list(extra)))
    return [{"name": n, "label": (extra.get(n) or {}).get("label", n),
             "aspect": (extra.get(n) or {}).get("aspect", cfg.get("default_aspect", "4:3"))} for n in names]


def ratio(aspect: str) -> float:
    mt = re.match(r"\s*(\d+(?:\.\d+)?)\s*[:x/]\s*(\d+(?:\.\d+)?)", aspect or "")
    if not mt:
        raise ValueError(f"not an aspect ratio: {aspect!r}")
    return float(mt.group(1)) / float(mt.group(2))


def nearest_aspect(target: str, choices: list[str] | None) -> str | None:
    """The Krea frame label closest to `target` (e.g. '4:3' -> '4:3 (Standard)'), by log ratio."""
    labels = []
    for c in choices or []:
        try:
            labels.append((abs(math.log(ratio(c) / ratio(target))), c))
        except (ValueError, ZeroDivisionError):
            continue
    return min(labels)[1] if labels else None


def dhash(png: bytes, size: int = 16) -> int:
    """A difference hash: near-identical screens (a paused game, a menu) differ by a few bits."""
    with Image.open(io.BytesIO(png)) as im:
        g = im.convert("L").resize((size + 1, size), Image.BILINEAR)
        px = list(g.tobytes())
    bits = 0
    for y in range(size):
        row = px[y * (size + 1):(y + 1) * (size + 1)]
        for x in range(size):
            bits = (bits << 1) | (row[x] > row[x + 1])
    return bits


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def display_image(png: bytes, aspect: str, edge: int = 768) -> Image.Image:
    """The raw core frame stretched to how the screen shows it (e.g. 256x224 -> 4:3)."""
    im = Image.open(io.BytesIO(png)).convert("RGB")
    r = ratio(aspect)
    w, h = (edge, round(edge / r)) if r >= 1 else (round(edge * r), edge)
    return im.resize((w, h), Image.NEAREST if im.width * 2 <= w else Image.LANCZOS)


@dataclass
class Shot:
    png: bytes
    core: str
    remote_path: str


class MisterLink:
    def __init__(self, cfg: dict, host: str):
        self.cfg, self.host = cfg, host
        if not Path(cfg.get("ssh_config") or "").is_file():
            raise MisterError(f"MiSTer SSH config not found: {cfg.get('ssh_config')!r} (settings.yaml mister.ssh_config)")
        self.timeout = float(cfg.get("connect_timeout_s", 8))
        self.proc: asyncio.subprocess.Process | None = None
        self.lock = asyncio.Lock()

    def _args(self, remote: str) -> list[str]:
        return [ssh_exe(self.cfg), "-F", str(self.cfg["ssh_config"]), "-o", f"ConnectTimeout={int(self.timeout)}",
                self.host, remote]

    def _explain(self, err: str) -> str:
        e = err.strip().splitlines()[-1] if err.strip() else "no output"
        if "timed out" in e.lower() or "no route" in e.lower():
            return f"{self.host} is not answering on SSH (powered off or off the network?): {e}"
        if "permission denied" in e.lower():
            return f"{self.host} refused the key (authorized_keys replaced by an update?): {e}"
        if "host key" in e.lower():
            return f"{self.host}: host key problem. Verify the device before touching known_hosts: {e}"
        return f"{self.host}: {e}"

    async def run(self, remote: str, data: bytes | None = None, timeout: float | None = None) -> bytes:
        proc = await asyncio.create_subprocess_exec(*self._args(remote), stdin=asyncio.subprocess.PIPE,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                    creationflags=NO_WINDOW)
        try:
            out, err = await asyncio.wait_for(proc.communicate(data), timeout or self.timeout + 10)
        except asyncio.TimeoutError:
            proc.kill()
            raise MisterError(f"{self.host} did not answer within {timeout or self.timeout + 10:.0f} s")
        if proc.returncode:
            raise MisterError(self._explain(err.decode("utf-8", "replace")))
        return out

    async def test(self) -> dict:
        """Read-only: the running core and whether screenshots can be triggered."""
        out = await self.run("cat /tmp/CORENAME 2>/dev/null; echo; test -e /dev/uinput && echo UINPUT; "
                             "command -v python3 >/dev/null && echo PY; pidof MiSTer >/dev/null && echo MAIN")
        lines = out.decode("utf-8", "replace").splitlines()
        flags = set(lines[1:])
        problems = [p for f, p in (("UINPUT", "no /dev/uinput"), ("PY", "no python3"), ("MAIN", "Main_MiSTer is not running"))
                    if f not in flags]
        return {"host": self.host, "core": (lines[0].strip() if lines else "") or "?", "ok": not problems,
                "problems": problems}

    async def start(self):
        """Upload the helper and start its serve loop (pays the 1.5 s keyboard setup once)."""
        await self.run(f"cat > {REMOTE_HELPER}", HELPER.read_bytes())
        self.proc = await asyncio.create_subprocess_exec(
            *self._args(f"python3 -u {REMOTE_HELPER} --serve"), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, creationflags=NO_WINDOW,
            limit=64 * 1024 * 1024)
        try:
            line = await asyncio.wait_for(self.proc.stdout.readline(), self.timeout + 10)
        except asyncio.TimeoutError:
            line = b""
        if line.strip() != b"READY":
            err = b""
            if self.proc.returncode is not None or not line:
                try:
                    err = await asyncio.wait_for(self.proc.stderr.read(), 2)
                except asyncio.TimeoutError:
                    pass
            await self.close()
            raise MisterError(self._explain((line + err).decode("utf-8", "replace")))

    async def capture(self, scaled: bool = False, keep: bool = False) -> Shot:
        async with self.lock:
            if self.proc is None or self.proc.returncode is not None:
                raise MisterError(f"the screenshot session on {self.host} has ended")
            cmd = "shot" + (" scaled" if scaled else "") + (" keep" if keep else "") + "\n"
            self.proc.stdin.write(cmd.encode())
            await self.proc.stdin.drain()
            try:
                line = await asyncio.wait_for(self.proc.stdout.readline(), 15)
            except asyncio.TimeoutError:
                raise MisterError(f"{self.host} took over 15 s to take a screenshot")
        if not line:
            raise MisterError(f"the screenshot session on {self.host} ended unexpectedly")
        parts = line.decode("ascii", "replace").rstrip("\n").split("\t")
        if parts[0] != "OK" or len(parts) != 4:
            raise MisterError(f"{self.host}: " + (parts[1] if len(parts) > 1 else line[:200].decode("ascii", "replace")))
        return Shot(png=base64.b64decode(parts[3]), core=parts[2] or "?", remote_path=parts[1])

    async def close(self):
        p, self.proc = self.proc, None
        if p is None or p.returncode is not None:
            return
        try:
            p.stdin.write(b"quit\n")
            await p.stdin.drain()
            p.stdin.close()
            await asyncio.wait_for(p.wait(), 5)
        except (asyncio.TimeoutError, ConnectionError, OSError):
            p.kill()
