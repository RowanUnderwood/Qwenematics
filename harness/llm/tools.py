"""The director's tools: JSON schemas for Qwen plus handlers that call the Harness.

Results are short JSON so they don't flood the context. Media is never returned in a
tool result; `view` queues an attachment for the next model call instead.
"""
from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from sqlmodel import select

from ..db import deps
from ..db import models as m
from ..render import caption

KINDS = ["character", "character_closeup", "location", "establishing", "prop", "first_frame", "concept"]
IMAGE_KINDS = [k for k in KINDS if k != "first_frame"]
ROLES_ = ["subject", "first_frame", "last_frame"]
MODES = ["ref2va", "i2va", "fl2va", "l2va", "t2va"]
BIBLE_KINDS = ["plot", "character", "location", "style", "audio", "dialogue", "note"]
SHOT_FIELDS = {"title", "description", "dialogue", "audio_notes", "mode", "duration_s"}


def _fn(name: str, description: str, props: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": props, "required": required or []}}}


TOOLS = [
    _fn("get_bible", "Read the full project bible (plot, characters, locations, style, audio notes).", {}),
    _fn("update_bible", "Create or replace one bible entry, matched by kind+title.", {
        "kind": {"type": "string", "enum": BIBLE_KINDS}, "title": {"type": "string"},
        "body": {"type": "string", "description": "The full text of the entry (replaces the old body)."}},
        ["kind", "title", "body"]),
    _fn("search_references", "Find existing reference images to REUSE. Always call before create_reference.", {
        "text": {"type": "string", "description": "Words describing what you need, e.g. 'old fisherman full body'."},
        "kind": {"type": "string", "enum": KINDS}}, ["text"]),
    _fn("get_reference", "Details of one reference: versions, captions, which shots use it.", {
        "ref_id": {"type": "integer"}}, ["ref_id"]),
    _fn("create_reference", "Design a NEW reference image and queue its render (Krea 2).", {
        "name": {"type": "string", "description": "Short unique name, e.g. 'Mara - full body'."},
        "kind": {"type": "string", "enum": KINDS},
        "description": {"type": "string", "description": "Everything it must show: identity, clothing, colours, setting, pose, framing."},
        "tags": {"type": "array", "items": {"type": "string"}},
        "reuse_checked": {"type": "boolean", "description": "true only after search_references found nothing reusable."}},
        ["name", "kind", "description", "reuse_checked"]),
    _fn("revise_reference", "Make a new version of a reference with a change (keeps the old version).", {
        "ref_id": {"type": "integer"}, "change": {"type": "string"}}, ["ref_id", "change"]),
    _fn("list_shots", "The shot list in order with status.", {}),
    _fn("get_shot", "Full details of one shot, including its pictures and current video prompt.", {
        "shot_id": {"type": "integer"}}, ["shot_id"]),
    _fn("upsert_shot", "Create a shot (omit shot_id) or update fields of an existing one.", {
        "shot_id": {"type": "integer"}, "title": {"type": "string"},
        "description": {"type": "string", "description": "What happens on screen, in order, in plain words."},
        "dialogue": {"type": "string", "description": "Spoken lines, verbatim, with who says them."},
        "audio_notes": {"type": "string"}, "mode": {"type": "string", "enum": MODES},
        "duration_s": {"type": "number", "description": "2-15 seconds"},
        "after_shot_id": {"type": "integer", "description": "Insert right after this shot (new shots only)."}}),
    _fn("assign_ref", "Put a reference into a shot. role: subject (default), first_frame or last_frame "
                       "(at most one first_frame and one last_frame per shot).", {
        "shot_id": {"type": "integer"}, "ref_id": {"type": "integer"},
        "role": {"type": "string", "enum": ROLES_}}, ["shot_id", "ref_id"]),
    _fn("unassign_ref", "Remove a reference from a shot.", {
        "shot_id": {"type": "integer"}, "ref_id": {"type": "integer"}}, ["shot_id", "ref_id"]),
    _fn("render_shot", "Queue the video render of a shot (writes its prompt, seed-hunts; the upscale happens at the final cut).", {
        "shot_id": {"type": "integer"},
        "change": {"type": "string", "description": "Optional change to make versus the last render."},
        "rewrite_prompt": {"type": "boolean"}}, ["shot_id"]),
    _fn("view", "Look at an item yourself. It is attached to your next turn only.", {
        "item": {"type": "string", "description": "'ref:<ref_id>' for a reference's current image, or 'shot:<shot_id>' for a shot's final clip."}},
        ["item"]),
    _fn("job_status", "Status of queued and running render jobs.", {}),
    _fn("ask_user", "Ask the user a question and stop until they answer.", {
        "question": {"type": "string"}}, ["question"]),
]

_SHARED = {t["function"]["name"]: t for t in TOOLS}
RENDER_NOTE = "You won't be told when it finishes. Tell the user it's rendering and end your turn; don't promise to check it."
REVIEW_NOTE = ("When it finishes you'll be shown it and asked for a short comment. Tell the user it's rendering "
               "and end your turn; don't call job_status to wait for it.")
FINISH_NOTE = ("Do the rest of the request in this turn first: add_text and comic add_pages work on images still "
               "rendering. You can't act when the render finishes.")
IMAGE_TOOL_NAMES = {"search_references", "get_reference", "create_reference", "revise_reference",
                    "make_variations", "add_text", "comic", "view", "job_status", "ask_user"}
COMIC_ACTIONS = ["create", "add_pages", "remove_page", "reorder", "rename", "list"]


def _image_tools(aspects: list[str] | None) -> list[dict]:
    aspect = {"type": "string", "description": "Optional frame, overriding the kind's. Revisions and variations keep it."}
    if aspects:
        aspect["enum"] = aspects
    return [
        _fn("search_references", "Find existing images, e.g. to revise one or to match a recurring subject.", {
            "text": {"type": "string", "description": "Words describing what you need."},
            "kind": {"type": "string", "enum": IMAGE_KINDS}}, ["text"]),
        _fn("get_reference", "Details of one image: versions and captions.", {"ref_id": {"type": "integer"}}, ["ref_id"]),
        _fn("create_reference", "Design a NEW image and queue its render (Krea 2).", {
            "name": {"type": "string", "description": "Short unique name, e.g. 'Harbour poster'."},
            "kind": {"type": "string", "enum": IMAGE_KINDS},
            "description": {"type": "string", "description": "Everything it must show: subject, setting, mood, composition."},
            "tags": {"type": "array", "items": {"type": "string"}},
            "aspect_ratio": aspect}, ["name", "kind", "description"]),
        _fn("revise_reference", "Make a new version of an image with a change (keeps the old version).", {
            "ref_id": {"type": "integer"}, "change": {"type": "string"},
            "aspect_ratio": {**aspect, "description": "Optional new frame. Without it the image keeps its frame."}},
            ["ref_id", "change"]),
        _fn("make_variations", "Re-render an image's current prompt with new seeds, for alternatives to an image the user "
                               "likes. It can't add anything missing: use revise_reference for that. Results are new "
                               "versions; its current version stays until the user picks another.", {
            "ref_id": {"type": "integer"}, "count": {"type": "integer", "description": "1-8"}}, ["ref_id"]),
        _fn("add_text", "Letter a caption box or speech balloon onto an image (a new version; the clean render is kept). "
                        "Use it for comic narration and dialogue instead of asking Krea for words. Leave position "
                        "out: you look at the finished panel and place the box where it covers nothing important. "
                        "One box per position: calling it with a box's position replaces that box, and empty text "
                        "removes it (comic list shows each box's position). To move a box, send the same text with the new "
                        "position (or auto): the old box goes. Revisions keep the text. You can call it right after "
                        "create_reference: it waits for the render.", {
            "ref_id": {"type": "integer"},
            "text": {"type": "string", "description": "The exact words, at most about 25. Dialogue as 'NAME: line'."},
            "position": {"type": "string", "enum": [caption.AUTO, *caption.POSITIONS],
                         "description": "Default auto. Name one only to replace or remove a box, or when the user asks."},
            "style": {"type": "string", "enum": ["caption", "speech"], "description": "caption = narration box, speech = balloon"}},
            ["ref_id", "text"]),
        _fn("comic", "Manage comics: ordered lists of images, one per page. Add pages right after create_reference; "
                      "they needn't be finished.", {
            "action": {"type": "string", "enum": COMIC_ACTIONS},
            "comic_id": {"type": "integer", "description": "Optional when the project has one comic."},
            "title": {"type": "string", "description": "For create and rename."},
            "ref_ids": {"type": "array", "items": {"type": "integer"},
                        "description": "add_pages: images to add, in order. reorder: every page's ref_id in the new order."},
            "ref_id": {"type": "integer", "description": "remove_page: the page's image."},
            "after_ref_id": {"type": "integer", "description": "add_pages: insert after this page (default: at the end)."}},
            ["action"]),
        _fn("view", "Look at an image yourself. It is attached to your next turn only.", {
            "item": {"type": "string", "description": "'ref:<ref_id>'"}}, ["item"]),
        _SHARED["job_status"],
        _SHARED["ask_user"],
    ]


def tools_for(image_only: bool, aspects: list[str] | None = None) -> list[dict]:
    return _image_tools(aspects) if image_only else TOOLS


class ToolBox:
    """Executes tool calls for one agent turn. `pending_media` collects view() requests."""

    def __init__(self, harness):
        self.h = harness
        self.pending_media: list[str] = []
        self.asked: str | None = None
        self.image_only = harness.image_only()
        self.handlers: dict[str, Callable[..., Awaitable[Any] | Any]] = {
            n: getattr(self, "t_" + n) for n in (*_SHARED, "make_variations", "add_text", "comic")}

    async def run(self, name: str, args: dict) -> str:
        fn = self.handlers.get(name)
        if fn is None:
            return json.dumps({"error": f"unknown tool {name}"})
        if name not in (IMAGE_TOOL_NAMES if self.image_only else _SHARED):   # a call to a tool it wasn't offered
            return json.dumps({"error": f"{name} is not available in this project"})
        try:
            out = fn(**args)
            if hasattr(out, "__await__"):
                out = await out
            return json.dumps(out, default=str)[:6000]
        except TypeError as e:
            return json.dumps({"error": f"bad arguments for {name}: {e}"})
        except Exception as e:
            return json.dumps({"error": f"{type(e).__name__}: {e}"})

    # ---------------------------------------------------------------- bible
    def t_get_bible(self):
        return {"bible": self.h.bible_text(20000) or "(empty)"}

    def t_update_bible(self, kind, title, body):
        e = self.h.update_bible(kind, title, body)
        return {"ok": True, "entry_id": e.id}

    # ---------------------------------------------------------------- references
    def t_search_references(self, text, kind=None):
        hits = self.h.search_references(text, kind)
        keys = ("ref_id", "name", "kind", "caption", "description", "version_n") + (() if self.image_only else ("used_in_shots",))
        return {"matches": [{k: r[k] for k in keys}
                            for r in hits]} if hits else {"matches": [], "note": "nothing similar exists"}

    def t_get_reference(self, ref_id):
        with self.h.p().session() as s:
            ref = s.get(m.Reference, ref_id)
            if not ref:
                return {"error": f"no reference {ref_id}"}
            out = self.h.ref_summary(s, ref)
            if self.image_only:
                del out["used_in_shots"]
            out["versions"] = [{"version_id": v.id, "n": v.n, "caption": v.caption, "score": (v.critic or {}).get("score")}
                               for v in s.exec(select(m.RefVersion).where(m.RefVersion.ref_id == ref_id)).all()]
        return out

    def t_create_reference(self, name, kind, description, tags=None, reuse_checked=False, aspect_ratio=None):
        if self.image_only:
            ref_id, job = self.h.create_reference(name, kind, description, tags, aspect=aspect_ratio)
            return {"ref_id": ref_id, "job_id": job, "status": "rendering", "note": self._note()}
        if not reuse_checked:
            hits = self.h.search_references(f"{name} {description}", kind)
            return {"not_created": True, "reason": "check for reusable references first",
                    "candidates": [{k: r[k] for k in ("ref_id", "name", "kind", "caption")} for r in hits]}
        ref_id, job = self.h.create_reference(name, kind, description, tags)
        return {"ref_id": ref_id, "job_id": job, "status": "rendering - it can be assigned to shots once it finishes"}

    def _note(self) -> str:
        note = REVIEW_NOTE if self.h.auto_review() else RENDER_NOTE
        return f"{FINISH_NOTE} {note}" if self.image_only else note

    def _busy_render(self, ref_id) -> dict | None:
        j = self.h.active_ref_render(ref_id)
        return {"not_started": True, "reason": f"job {j.id} is already rendering this image. Don't start another: a "
                "revision made now would start from the old version and lose that job's change. Tell the user this change "
                "was NOT started, and ask them to send it again once that render finishes. You can't do it later "
                "yourself, because nothing wakes you."} if j else None

    def t_revise_reference(self, ref_id, change, aspect_ratio=None):
        busy = self._busy_render(ref_id)
        if busy:
            return busy
        job = self.h.revise_reference(ref_id, change, aspect=aspect_ratio)
        with self.h.p().session() as s:
            imp = deps.ref_impact(s, ref_id)
        out = {"job_id": job, "status": "rendering a new version"}
        if self.image_only:
            out["note"] = self._note()
        if imp.shots:
            out["warning"] = (f"used in {len(imp.shots)} shot(s) ({imp.rendered_count} with finished clips). "
                              "The user will choose which shots switch to the new version.")
        return out

    def t_make_variations(self, ref_id, count=3):
        busy = self._busy_render(ref_id)
        if busy:
            return busy
        return {"job_ids": self.h.make_variations(ref_id, count), "status": "rendering; each result is a new version",
                "note": self._note()}

    # ---------------------------------------------------------------- shots
    def t_list_shots(self):
        wf = self.h.registry.get("minimax_h3").key
        jobs = self.h.active_shot_jobs()
        with self.h.p().session() as s:
            rows = s.exec(select(m.Shot).order_by(m.Shot.order)).all()
            return {"shots": [{"shot_id": x.id, "title": x.title, "mode": x.mode, "duration_s": x.duration_s,
                               "status": ("rendering" if jobs[x.id].state == "running" else "queued") if x.id in jobs else x.status,
                               "pictures": len(deps.slot_versions(s, x.id)),
                               "stale": x.id not in jobs and deps.is_stale(s, x, x.workflow or wf)} for x in rows]}

    def t_get_shot(self, shot_id):
        with self.h.p().session() as s:
            x = s.get(m.Shot, shot_id)
            if not x:
                return {"error": f"no shot {shot_id}"}
            d = {k: getattr(x, k) for k in ("id", "title", "description", "dialogue", "audio_notes", "mode",
                                             "duration_s", "status", "final_render_id")}
            d["prompt"] = x.prompt[:3000]
        d["pictures"] = [{k: v for k, v in sl.items() if k in ("slot", "role", "ref_id", "name", "kind", "caption", "outdated")}
                         for sl in self.h.shot_slots(shot_id)]
        return d

    def _busy_note(self, shot_id) -> dict:
        j = self.h.active_shot_jobs().get(shot_id)
        return {"warning": f"shot {shot_id} is {'rendering' if j.state == 'running' else 'queued'} (job {j.id}); "
                           "this change makes that render stale"} if j else {}

    def t_upsert_shot(self, shot_id=None, after_shot_id=None, **fields):
        # only the schema's fields: prompt, status, params... are not Qwen's to set here
        ignored = sorted(k for k in fields if k not in SHOT_FIELDS)
        fields = {k: v for k, v in fields.items() if k in SHOT_FIELDS}
        with self.h.p().session() as s:
            if shot_id is not None and s.get(m.Shot, shot_id) is None:
                return {"error": f"no shot {shot_id}"}
            if shot_id is None:
                title = str(fields.get("title") or "").strip().lower()
                dup = title and next((x for x in s.exec(select(m.Shot)).all() if x.title.strip().lower() == title), None)
                if dup:
                    return {"error": f"shot {dup.id} already has the title '{dup.title}'. Pass shot_id={dup.id} "
                                     "to update it, or choose another title for a new shot."}
                if after_shot_id is not None:
                    a = s.get(m.Shot, after_shot_id)
                    if a is None:
                        return {"error": f"no shot {after_shot_id} to insert after"}
                    nxt = s.exec(select(m.Shot).where(m.Shot.order > a.order).order_by(m.Shot.order)).first()
                    fields["order"] = (a.order + nxt.order) / 2 if nxt else a.order + 1
        sid = self.h.upsert_shot(shot_id, **fields)
        return {"shot_id": sid, **({"ignored": ignored} if ignored else {}),
                **(self._busy_note(shot_id) if shot_id is not None else {})}

    def t_assign_ref(self, shot_id, ref_id, role="subject"):
        slots = self.h.assign_ref(shot_id, ref_id=ref_id, role=role)
        return {"pictures": [{"slot": x["slot"], "role": x["role"], "name": x["name"],
                              **({"pending": True} if x["pending"] else {})} for x in slots], **self._busy_note(shot_id)}

    def t_unassign_ref(self, shot_id, ref_id):
        for x in self.h.shot_slots(shot_id):
            if x["ref_id"] == ref_id:
                self.h.remove_slot(shot_id, x["slot_id"])
                return {"ok": True, **self._busy_note(shot_id)}
        return {"error": "that reference is not in the shot"}

    def t_render_shot(self, shot_id, change=None, rewrite_prompt=False):
        slots = self.h.shot_slots(shot_id)
        with self.h.p().session() as s:
            shot = s.get(m.Shot, shot_id)
            mode = shot.mode
        if mode != "t2va" and not slots:
            return {"error": f"mode {mode} needs pictures; assign references first or use t2va"}
        missing, rendering = self.h.missing_refs(shot_id)
        if missing:
            return {"error": "not queued: no image and none rendering for "
                             + ", ".join(f"ref {i} '{n}'" for i, n in missing)
                             + ". Render it, or unassign it from the shot."}
        job = self.h.render_shot(shot_id, rewrite_prompt=rewrite_prompt, change=change)
        out = {"job_id": job, "status": "queued on the video GPU"}
        if rendering:
            out["note"] = "it will start once these references finish rendering: " + ", ".join(n for _, n in rendering)
        return out

    # ---------------------------------------------------------------- comics
    def t_add_text(self, ref_id, text, position=caption.AUTO, style="caption"):
        job = self.h.add_text(ref_id, text, position, style)
        return {"job_id": job, "status": "lettering queued; it is applied as soon as the image is rendered"}

    def t_comic(self, action, comic_id=None, title=None, ref_ids=None, ref_id=None, after_ref_id=None):
        h = self.h
        if action == "create":
            return {"comic_id": h.comic_create(title or "")}
        if action == "list":
            return {"comics": [{"comic_id": c["comic_id"], "title": c["title"],
                                "pages": [{"ref_id": p["ref_id"], "name": p["name"], "text": p["text"]} for p in c["pages"]]}
                               for c in h.comics()]}
        if action == "add_pages":
            if not ref_ids:
                return {"error": "give ref_ids"}
            return {"ok": True, "comic_id": h.comic_add_pages(comic_id, [int(x) for x in ref_ids], after_ref_id)}
        if action == "remove_page":
            return {"ok": True, "comic_id": h.comic_remove_page(comic_id, int(ref_id))}
        if action == "reorder":
            h.comic_reorder(comic_id, [int(x) for x in ref_ids or []])
            return {"ok": True}
        if action == "rename":
            h.comic_rename(comic_id, title or "")
            return {"ok": True}
        return {"error": f"unknown action {action}"}

    # ---------------------------------------------------------------- misc
    def t_view(self, item):
        if self.image_only and not item.startswith("ref:"):
            return {"error": "only images can be viewed here: use 'ref:<ref_id>'"}
        self.pending_media.append(item)
        return {"ok": True, "note": f"{item} will be attached to your next turn"}

    def t_job_status(self):
        with self.h.p().session() as s:
            jobs = s.exec(select(m.Job).where(m.Job.state.in_(["queued", "running"])).order_by(m.Job.id)).all()
            recent = s.exec(select(m.Job).where(m.Job.state.in_(["done", "failed"])).order_by(m.Job.id.desc()).limit(5)).all()
        fmt = lambda j: {"job_id": j.id, "kind": j.kind, "state": j.state, "progress": round(j.progress, 2),
                         "message": j.message[:1200 if j.state == "failed" else 200], "payload": j.payload}
        return {"active": [fmt(j) for j in jobs], "recent": [fmt(j) for j in recent]}

    def t_ask_user(self, question):
        self.asked = question
        return {"ok": True, "note": "The question is shown to the user. End your turn now."}
