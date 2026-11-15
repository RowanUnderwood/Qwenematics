"""Can the 4090 (ComfyUI :8191, gpu4090) take Krea images and MiniMax previews?

    .venv\\Scripts\\python tools/bench_4090.py [--krea 3] [--video 5 15] [--no-caps]

a. Krea: one cold image, then warm ones (seconds, peak VRAM, peak watts)
b. MiniMax stage 1 (t2va) at each --video length, with the int4 text encoder, since the
   5090's NVFP4 encoder doesn't run natively on Ada
Caps all three GPUs for the run (someone may render on the others) and restores after.
Writes projects/_bench4090/results.md and .json; renders go to projects/_bench4090/media.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness import power                            # noqa: E402
from harness.cli import _live                         # noqa: E402
from harness.comfy.runner import Runner              # noqa: E402
from harness.config import get_settings              # noqa: E402

SERVER = "gpu4090"                                 # --server video: the same test on the 5090
INT4_TE = "qwen3vl_32b_minimax_h3_int4_convrot.safetensors"
KREA_PROMPTS = ["an old lighthouse keeper with a white beard and a yellow oilskin coat on wet rocks",
                "a young courier in a red cycling jacket leaning on a bicycle in a rainy street",
                "a tall woman in a green wool coat holding an umbrella on a foggy bridge",
                "a boy in a blue raincoat with rubber boots standing in a puddle"]
VIDEO_PROMPT = ("A fisherwoman in a yellow oilskin coat mends a net on a wooden pier at dawn. Gulls cry, "
                "waves lap against the posts. She looks up and says: \"Storm's coming.\"")


class Peak:
    """Polls nvidia-smi for the 4090's memory and power while a render runs."""
    def __init__(self, index: int):
        self.index, self.mem, self.watts, self._stop = index, 0, 0.0, threading.Event()

    def __enter__(self):
        self.t = threading.Thread(target=self._poll, daemon=True)
        self.t.start()
        return self

    def _poll(self):
        while not self._stop.is_set():
            r = subprocess.run(["nvidia-smi", "-i", str(self.index), "--query-gpu=memory.used,power.draw",
                                "--format=csv,noheader,nounits"], capture_output=True, text=True)
            try:
                m, w = (float(x) for x in r.stdout.strip().split(","))
                self.mem, self.watts = max(self.mem, int(m)), max(self.watts, w)
            except ValueError:
                pass
            self._stop.wait(1)

    def __exit__(self, *a):
        self._stop.set()
        self.t.join()


async def main(args):
    s = get_settings()
    clients, ois, reg = await _live(s)
    global SERVER
    SERVER = args.server
    if SERVER not in ois:
        sys.exit(f"{SERVER} ComfyUI must be up (have {list(ois)})")
    idx = power.resolve_roles()[{"gpu4090": "4090", "video": "5090", "image": "3090"}[SERVER]]["index"]
    runner = Runner(reg, clients, ois, s.comfy_dir)
    out = s.projects_root / f"_bench_{SERVER}"
    dest = out / "media"
    results: dict = {"krea": [], "video": [], "errors": []}
    capped = False
    if not args.no_caps:
        capped, msg = power.apply_caps(power.DEFAULT_CAPS)
        print("caps:", msg)
    try:
        krea = reg.get("krea2")
        probs = krea.problems_on(ois[SERVER])
        if probs:
            results["errors"].append(f"krea: {probs[:3]}")
        else:
            for i in range(args.krea):
                params = krea.resolve_params({"prompt": KREA_PROMPTS[i % len(KREA_PROMPTS)], "ref_kind": "character"})
                t = time.time()
                with Peak(idx) as pk:
                    res = await runner.render(krea, "t2i", params, dest_dir=dest, tag=f"b4090_krea{i}", server=SERVER)
                row = {"n": i, "cold": i == 0, "s": round(time.time() - t, 1), "vram_mb": pk.mem, "watts": round(pk.watts),
                       "file": str(res.outputs.get("image", [""])[0])}
                results["krea"].append(row)
                print("krea", row)
        await clients[SERVER].free()                       # Krea out before MiniMax comes in
        mm = reg.get("minimax_h3")
        probs = mm.problems_on(ois[SERVER])
        if probs:
            results["errors"].append(f"minimax: {probs[:3]}")
        for secs in ([] if probs else args.video):
            base = {"prompt": VIDEO_PROMPT, "duration_s": secs, **({"text_encoder": args.te} if args.te else {})}
            header = mm.prompt_header("t2va", secs)
            if header:
                base["prompt"] = f"{header}\n\n{VIDEO_PROMPT}"
            params = mm.resolve_params(base)
            t = time.time()
            try:
                with Peak(idx) as pk:
                    res = await runner.render(mm, "stage1", params, mode="t2va", dest_dir=dest,
                                              tag=f"b{SERVER}_mm{int(secs)}", server=SERVER)
                row = {"seconds": secs, "s": round(time.time() - t, 1), "vram_mb": pk.mem, "watts": round(pk.watts),
                       "file": str(res.outputs.get("preview", [""])[0])}
            except Exception as e:
                row = {"seconds": secs, "s": round(time.time() - t, 1), "error": str(e)[:600]}
            results["video"].append(row)
            print("minimax", row)
        await clients[SERVER].free()
    finally:
        if capped:
            print("restore:", power.restore()[1])
        for c in clients.values():
            await c.close()
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    lines = ["# 4090 benchmark", "", "| Krea | seconds | peak VRAM MB | peak W |", "|---|---|---|---|"]
    lines += [f"| {'cold' if r['cold'] else 'warm'} | {r['s']} | {r['vram_mb']} | {r['watts']} |" for r in results["krea"]]
    lines += ["", "| MiniMax stage 1 | seconds | peak VRAM MB | peak W |", "|---|---|---|---|"]
    lines += [f"| {r['seconds']} s clip | {r['s']} | {r.get('vram_mb', '-')} | {r.get('watts', r.get('error', ''))} |"
              for r in results["video"]]
    if results["errors"]:
        lines += ["", "Errors:"] + [f"- {e}" for e in results["errors"]]
    (out / "results.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--krea", type=int, default=3)
    ap.add_argument("--video", type=float, nargs="*", default=[5, 15])
    ap.add_argument("--no-caps", action="store_true")
    ap.add_argument("--server", default="gpu4090")
    ap.add_argument("--te", default=INT4_TE, help="text encoder; '' keeps the workflow default (NVFP4)")
    asyncio.run(main(ap.parse_args()))
