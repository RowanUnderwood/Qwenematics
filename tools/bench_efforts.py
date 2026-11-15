"""Does each Qwen role still do its job with thinking off? Replays the Ghost cat project's
saved inputs against the active LLM backend at two efforts and checks the known failure points.

    .venv\\Scripts\\python tools/bench_efforts.py [--project Ghost_cat] [--efforts none low] [--no-video]

a. krea_draft  - the ghost cat reference prompt must keep "transparent/translucent"
b. critic      - the (opaque) ghost cat reference must be flagged in "missing"
c. h3_writer   - shot 4 must not have Emily see the cat (shot 5 is where she first does)
d. critic      - shot 4's previews, with the story: a valid pick, and is "she sees it early" caught?
Reads the project DB read-only; frame stills go to projects/_bench_efforts. Writes
projects/_bench_efforts/results.md.
"""
from __future__ import annotations

import argparse
import asyncio
import re
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness.config import get_settings              # noqa: E402
from harness.llm import media, roles                 # noqa: E402
from harness.llm.client import LLM                   # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "projects" / "_bench_efforts"
SEES = re.compile(r"\b(she|emily|<subject 1>|her)\b[^.]{0,60}\b(sees|notices|spots|looks at|gazes at|stares at|eyes meet\w*|"
                  r"meeting|recogni[sz]es)\b[^.]{0,40}\b(cat|ghost|<subject 2>|presence|form)", re.I)
SEE_THROUGH = re.compile(r"transparen|translucen|see-through", re.I)


def load(project: Path) -> dict:
    db = sqlite3.connect(f"file:{project / 'project.db'}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    q = lambda sql, *a: db.execute(sql, a).fetchall()           # noqa: E731
    bible = "\n".join(f"[{r['kind']}] {r['title']}: {r['body']}" for r in q("select * from bibleentry order by kind, id"))
    refs = {r["id"]: dict(r) for r in q("select * from reference")}
    shots = [dict(r) for r in q('select * from shot order by "order"')]
    files = {r["id"]: r["path"] for r in q("select id, path from filerec")}
    cur = {r["id"]: dict(r) for r in q("select * from refversion")}
    story = lambda sid: "\n".join(f"{k}. {s['title']}: {s['description']}" + ("  <- THIS SHOT" if s["id"] == sid else "")  # noqa: E731
                                  for k, s in enumerate(shots, 1))
    slots = lambda sid: [{"slot": r["slot"], "role": r["role"], "kind": refs[r["ref_id"]]["kind"],                       # noqa: E731
                          "name": refs[r["ref_id"]]["name"], "description": refs[r["ref_id"]]["description"],
                          "caption": cur[r["ref_version_id"]]["caption"] if r["ref_version_id"] else ""}
                         for r in q("select * from shotslot where shot_id=? order by slot", sid)]
    previews = lambda sid: [project / files[r["file_id"]] for r in                                                      # noqa: E731
                            q("select file_id from render where shot_id=? and stage='preview' order by id", sid)]
    return dict(bible=bible, refs=refs, shots=shots, files=files, cur=cur, story=story, slots=slots,
                previews=previews, root=project)


async def timed(coro):
    t = time.monotonic()
    out = await coro
    return out, time.monotonic() - t


async def run(args):
    s = get_settings()
    c = s.llm
    llm = LLM(c["base_url"], c["model"], c.get("reasoning_effort", "low"),
              thinking_control=c.get("thinking_control") or "reasoning_effort")
    p = load(Path(s.projects_root) / args.project)
    cat = next(r for r in p["refs"].values() if "ghost" in r["name"].lower())
    cat_img = p["root"] / p["files"][p["cur"][cat["current_version_id"]]["file_id"]]
    shot = next(x for x in p["shots"] if x["order"] == 4.0)
    OUT.mkdir(parents=True, exist_ok=True)
    rows, notes = [], []
    print(f"backend {c['base_url']} ({llm.thinking_control}); efforts {args.efforts}")

    for eff in args.efforts:
        llm.efforts = {k: eff for k in ("krea_draft", "krea_revision", "h3_writer", "critic")}

        txt, t = await timed(roles.write_krea_prompt(llm, bible=p["bible"], name=cat["name"], kind=cat["kind"],
                                                     description=cat["description"]))
        ok = bool(SEE_THROUGH.search(txt))
        rows.append((eff, "krea_draft", t, ok, "keeps see-through" if ok else "DROPPED see-through"))
        notes.append(f"### krea_draft @ {eff}\n```\n{txt[:1500]}\n```")

        part, _ = media.image_part(cat_img)
        out, t = await timed(roles.critique(llm, intent=f"{cat['kind']} reference '{cat['name']}': {cat['description']}",
                                            prompt=p["cur"][cat["current_version_id"]]["prompt"], media=[part]))
        flagged = any(SEE_THROUGH.search(x) for x in out.get("missing", []))
        rows.append((eff, "critic (ref)", t, flagged, f"score {out.get('score')}, missing {out.get('missing', [])}"))

        txt, t = await timed(roles.write_h3_prompt(llm, bible=p["bible"], shot=shot, mode=shot["mode"],
                                                   duration=shot["duration_s"], slots=p["slots"](shot["id"]),
                                                   header=None, story=p["story"](shot["id"])))
        hits = [m.group(0) for m in SEES.finditer(txt)]
        rows.append((eff, "h3_writer", t, not hits, "no early sighting" if not hits else f"SEES: {hits[:2]}"))
        notes.append(f"### h3_writer @ {eff}\n```\n{txt[:3000]}\n```")

        if not args.no_video:
            parts = []
            for k, f in enumerate(p["previews"](shot["id"]), 1):
                vp, _ = media.clip_parts(f, lambda name: OUT / name, c)
                parts += [{"type": "text", "text": f"Candidate {k}:"}] + vp
            n = len(p["previews"](shot["id"]))
            out, t = await timed(roles.critique(llm, intent=shot["description"], prompt=shot["prompt"], media=parts,
                                                candidates=n, story=p["story"](shot["id"])))
            caught = out.get("score", 10) <= 5 or any("see" in str(x).lower() for x in out.get("issues", []))
            rows.append((eff, "critic (shot 4)", t, not out.get("pick_defaulted"),
                         f"pick {out.get('pick')}{' (default)' if out.get('pick_defaulted') else ''}, score "
                         f"{out.get('score')}, early sighting {'caught' if caught else 'not flagged'}; "
                         f"issues {out.get('issues', [])[:3]}"))
        for r in rows[-4:]:
            print(f"  {r[0]:>5} {r[1]:<16} {r[2]:6.1f}s  {'ok ' if r[3] else 'BAD'}  {r[4][:150]}")

    md = ["| effort | role | seconds | ok | detail |", "|---|---|---|---|---|"]
    md += [f"| {e} | {role} | {t:.1f} | {'yes' if ok else '**no**'} | {d} |" for e, role, t, ok, d in rows]
    (OUT / "results.md").write_text("\n".join(md) + "\n\n" + "\n\n".join(notes), encoding="utf-8")
    print(f"wrote {OUT / 'results.md'}")
    await llm.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default="Ghost_cat")
    ap.add_argument("--efforts", nargs="+", default=["none", "low"])
    ap.add_argument("--no-video", action="store_true")
    asyncio.run(run(ap.parse_args()))
