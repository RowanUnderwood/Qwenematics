"""settings.yaml loader. One Settings object per process; paths resolved against the repo.

Machine profiles: settings.yaml `profiles: {<name>: {...}}` blocks are deep-merged over the
base settings (a profile's `comfy.servers` replaces the server map whole). The profile is
chosen by env QWENEMATICS_PROFILE, else the state file's `profile` (Settings tab), else the
first profile whose `detect_gpu` appears in nvidia-smi's GPU names. "desktop" (or "none")
means the base settings. A change of profile applies on the next start.
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROFILE_ENV = "QWENEMATICS_PROFILE"
NO_PROFILE = ("", "desktop", "none", "base")
REPLACED = {("comfy", "servers")}       # profile values that replace the base value instead of merging into it


@dataclass
class Settings:
    raw: dict[str, Any]
    path: Path
    profile: str | None = None           # active machine profile; None = base settings (desktop)
    profile_source: str = "none"         # env | state | auto | none
    base_raw: dict[str, Any] | None = field(default=None, repr=False)

    def _p(self, value: str) -> Path:
        p = Path(value)
        return p if p.is_absolute() else ROOT / p

    @property
    def profiles(self) -> list[str]:
        return list(((self.base_raw or self.raw).get("profiles") or {}).keys())

    @property
    def comfy_dir(self) -> Path:
        return Path(self.raw["comfy"]["comfy_dir"])

    def _comfy_sub(self, key: str, default: str) -> Path:
        v = self.raw["comfy"].get(key)
        return Path(v) if v else self.comfy_dir / default

    @property
    def comfy_input_dir(self) -> Path:
        return self._comfy_sub("input_dir", "input")

    @property
    def comfy_output_dir(self) -> Path:
        return self._comfy_sub("output_dir", "output")

    @property
    def comfy_temp_dir(self) -> Path:
        return self._comfy_sub("temp_dir", "temp")

    @property
    def servers(self) -> dict[str, dict]:
        return self.raw["comfy"]["servers"]

    @property
    def single_gpu(self) -> bool:
        """One GPU renders both Krea and MiniMax: the image and video servers are one ComfyUI."""
        if self.raw.get("single_gpu"):
            return True
        sv = self.servers
        return "image" in sv and "video" in sv and sv["image"]["url"].rstrip("/") == sv["video"]["url"].rstrip("/")

    @property
    def mister(self) -> dict:
        """settings.yaml `mister`: the MiSTer SSH config and per-host labels/aspects."""
        return self.raw.get("mister") or {}

    def server_launcher(self, name: str) -> Path | None:
        l = self.servers[name].get("launcher")
        return self._p(l) if l else None

    @property
    def llm(self) -> dict:
        """The active LLM profile: settings.yaml `llm`, or its `remote` block overlaid when the
        GUI (state file `llm`) picked the remote backend. A remote has no launcher/stopper."""
        base = self.llm_local
        st = load_state(self.projects_root).get("llm") or {}
        remote = self.llm_remote
        backend = st.get("backend") or base.get("backend") or "local"
        if backend == "remote":
            base = {k: v for k, v in base.items() if k not in ("launcher", "stopper", "prefer_model")}
            base.update({"media_mode": "frames", **remote})
        base["backend"] = backend
        return base

    @property
    def llm_local(self) -> dict:
        """settings.yaml `llm` without `remote`. With `model: auto` the client asks the server for
        its models; `prefer_model` is the GUI's pick when there are several."""
        base = {k: v for k, v in self.raw["llm"].items() if k != "remote"}
        if base.get("model") == "auto":
            base["prefer_model"] = (load_state(self.projects_root).get("llm") or {}).get("local_model") or None
        return base

    @property
    def llm_remote(self) -> dict:
        """settings.yaml `llm.remote` with the GUI's url/model edits applied."""
        r = dict(self.raw["llm"].get("remote") or {})
        st = load_state(self.projects_root).get("llm") or {}
        if st.get("remote_url"):
            r["base_url"] = st["remote_url"]
        if st.get("remote_model"):
            r["model"] = st["remote_model"]
        if r.get("base_url"):
            r["base_url"] = normalize_llm_url(r["base_url"])
        return r

    @property
    def workflows_root(self) -> Path:
        return self._p(self.raw["workflows"]["root"])

    @property
    def preferred_workflows(self) -> dict[str, str]:
        return self.raw["workflows"].get("preferred", {})

    @property
    def iterate(self) -> dict:
        return self.raw.get("iterate", {})

    @property
    def gpu_sharing(self) -> dict:
        """settings.yaml defaults with GUI overrides from the state file applied."""
        base = {"image_on_video_gpu": "auto", "min_backlog": 2, "image_jobs_in_flight": 3, "shot_jobs_in_flight": 3,
                "est_seconds": {"image": 33, "video": 11}}
        base.update(self.raw.get("gpu_sharing") or {})
        base.update(load_state(self.projects_root).get("gpu_sharing") or {})
        return base

    @property
    def projects_root(self) -> Path:
        return self._p(self.raw.get("projects_root", "projects"))

    def save(self):
        data = self.base_raw if self.base_raw is not None else self.raw     # never bake a profile into the base
        self.path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


@lru_cache(maxsize=1)
def get_settings(path: str | None = None) -> Settings:
    p = Path(path) if path else ROOT / "settings.yaml"
    return build_settings(yaml.safe_load(p.read_text(encoding="utf-8")), p)


def build_settings(base: dict, path: Path, gpu_names=None) -> Settings:
    """Settings from the base yaml with the chosen machine profile merged in."""
    profiles = base.get("profiles") or {}
    name, source = choose_profile(base, gpu_names)
    raw = copy.deepcopy(base)
    if name:
        raw = merge_profile(raw, profiles[name])
    return Settings(raw, path, name, source, base)


def choose_profile(base: dict, gpu_names=None) -> tuple[str | None, str]:
    """(profile name or None, where it came from). gpu_names: callable for tests."""
    profiles = base.get("profiles") or {}

    def pick(v: str | None, src: str):
        v = (v or "").strip()
        if v.lower() in NO_PROFILE:
            return None, src
        if v not in profiles:
            raise ValueError(f"unknown settings profile {v!r} (have {sorted(profiles)})")
        return v, src

    env = os.environ.get(PROFILE_ENV)
    if env is not None:
        return pick(env, "env")
    root = Path(base.get("projects_root", "projects"))
    st = load_state(root if root.is_absolute() else ROOT / root).get("profile")
    if st and (st.lower() in NO_PROFILE or st in profiles):    # a stale name falls through to auto
        return pick(st, "state")
    names = None
    for n, prof in profiles.items():
        want = (prof or {}).get("detect_gpu")
        if want:
            names = names if names is not None else (gpu_names or detect_gpus)()
            if any(want.lower() in g.lower() for g in names):
                return n, "auto"
    return None, "none"


def merge_profile(base: dict, prof: dict, _path: tuple = ()) -> dict:
    out = dict(base)
    for k, v in (prof or {}).items():
        if k == "detect_gpu" and not _path:
            continue
        p = (*_path, k)
        if isinstance(v, dict) and isinstance(out.get(k), dict) and p not in REPLACED:
            out[k] = merge_profile(out[k], v, p)
        else:
            out[k] = copy.deepcopy(v)
    return out


@lru_cache(maxsize=1)
def detect_gpus() -> tuple[str, ...]:
    """NVIDIA GPU names on this machine (empty when nvidia-smi is missing or fails)."""
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], capture_output=True,
                           text=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return tuple(l.strip() for l in r.stdout.splitlines() if l.strip())
    except (OSError, subprocess.SubprocessError):
        return ()


def normalize_llm_url(url: str) -> str:
    """'192.168.2.74:8080/v1' -> 'http://192.168.2.74:8080' (the client adds /v1/...)."""
    u = url.strip().rstrip("/")
    if "://" not in u:
        u = "http://" + u
    if u.endswith("/v1"):
        u = u[:-3].rstrip("/")
    return u


def load_state(projects_root: Path) -> dict:
    """Small harness state (last project, GUI overrides) kept out of settings.yaml so its comments survive."""
    try:
        return json.loads((projects_root / ".harness_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(projects_root: Path, **changes) -> dict:
    st = load_state(projects_root)
    for k, v in changes.items():
        if v is None:
            st.pop(k, None)
        else:
            st[k] = v
    projects_root.mkdir(parents=True, exist_ok=True)
    (projects_root / ".harness_state.json").write_text(json.dumps(st, indent=1), encoding="utf-8")
    return st
