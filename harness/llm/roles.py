"""The specialist roles: Krea prompt writer, H3 prompt writer, critic, captioner.

Each call is a fresh, short conversation (system prompt + one task), so these never
eat into the director's context. The writers get the bible text the director keeps.
"""
from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from .. import styles as style_lib
from ..config import ROOT
from .client import LLM, LLMError, Reply, role_effort as _effort

log = logging.getLogger(__name__)
PROMPTS = ROOT / "prompts"


@lru_cache(maxsize=None)
def prompt_file(name: str) -> str:
    return (PROMPTS / name).read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def _poses() -> dict:
    return json.loads((PROMPTS / "knowledge" / "krea_poses.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _styles() -> dict:
    return json.loads((PROMPTS / "knowledge" / "krea_styles.json").read_text(encoding="utf-8"))


def lookup_pose(name: str) -> str:
    poses = _poses()
    key = next((k for k in poses if k.lower() == name.lower()), None) or \
        next((k for k in poses if name.lower() in k.lower()), None)
    if not key:
        return f"No pose named '{name}'. Available: {', '.join(poses)}. Or write your own block."
    return f"Pose: {key}\n\n{poses[key]['block']}"


def search_styles(query: str, limit: int = 8) -> list[str]:
    """Rank style names by keyword hits: name x3, categories x2, paragraph x1."""
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2]
    scored = []
    for k, v in _styles().items():
        hay = (k.lower(), " ".join(v.get("categories") or [v.get("family", "")]).lower(),
               (v.get("paragraph") or "").lower())
        score = sum(3 * (w in hay[0]) + 2 * (w in hay[1]) + (w in hay[2]) for w in words)
        if score:
            scored.append((-score, k))
    return [k for _, k in sorted(scored)[:limit]]


def lookup_style(name: str) -> str:
    styles = _styles()
    key = next((k for k in styles if k.lower() == name.lower()), None) or \
        next((k for k in styles if name.lower() in k.lower()), None)
    if not key:
        hits = search_styles(name)
        if hits:
            return (f"No style named exactly '{name}'. Closest matches: {', '.join(hits)}. "
                    "Look one of these up, or write your own paragraph with the style formula.")
        fams: dict[str, list[str]] = {}
        for k, v in styles.items():
            fams.setdefault(v.get("family", "?"), []).append(k)
        sample = "; ".join(f"{f}: {', '.join(n[:8])}" for f, n in fams.items())
        return f"No style named '{name}'. Some names by family - {sample}"
    para = styles[key].get("paragraph")
    if para:
        return f"Style: {key}. {para}"
    return (f"'{key}' ({styles[key].get('family')}) exists in the library but its paragraph is not loaded. "
            "Write a 60-150 word paragraph for it yourself using the style formula.")


WRITER_TOOLS = [
    {"type": "function", "function": {
        "name": "lookup_pose", "description": "Get the descriptor block for a named pose.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "lookup_style", "description": "Get the tested style paragraph for a named style "
        "(288 styles: anime, illustration, photography, painting, comics, 3D, cinema...). "
        "A partial name or a few keywords (e.g. 'noir photography', 'watercolor') returns the closest names.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}},
]


def _clean(text: str) -> str:
    t = text.strip()
    t = re.sub(r"^```\w*\n|\n?```$", "", t).strip()
    return t


async def _non_empty(llm: LLM, messages: list[dict], reply: Reply, what: str) -> str:
    """An empty reply usually means reasoning used up max_tokens: ask once more without
    reasoning, then fail rather than render from an empty prompt."""
    text = _clean(reply.content)
    if text:
        return text
    log.warning("empty %s (finish_reason=%s, usage=%s, reasoning %d chars); retrying",
                what, reply.finish_reason, reply.usage, len(reply.reasoning))
    retry = await llm.chat(messages + [{"role": "user", "content": "Write the final prompt now. Output only the prompt."}],
                           effort="none", max_tokens=16000)
    text = _clean(retry.content)
    if not text:
        raise LLMError(f"Qwen returned an empty {what} twice (finish_reason={retry.finish_reason or reply.finish_reason})")
    return text


async def _with_lookups(llm: LLM, messages: list[dict], max_rounds: int = 3, effort: str | None = None) -> str:
    for _ in range(max_rounds):
        reply = await llm.chat(messages, tools=WRITER_TOOLS, max_tokens=8000, effort=effort)
        if not reply.tool_calls:
            return await _non_empty(llm, messages, reply, "image prompt")
        messages = messages + [reply.as_message()]
        for tc in reply.tool_calls:
            args = tc.args()
            out = lookup_pose(args.get("name", "")) if tc.name == "lookup_pose" else lookup_style(args.get("name", ""))
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": out})
    msgs = messages + [{"role": "user", "content": "Now write the final prompt."}]
    return await _non_empty(llm, msgs, await llm.chat(msgs, max_tokens=8000, effort=effort), "image prompt")


MISSING_CHANGE_SCORE = 4
MISSING_TRAIT_SCORE = 6     # below accept_score, so the job retries


_FRAME_CLAIM = re.compile(r"(<Picture (\d+)>) is the (first|last) frame of", re.I)
_BEGINS_FROM = re.compile(r"begins from (<Picture (\d+)>)", re.I)


def fix_frame_claims(prompt: str, slots: list[dict]) -> tuple[str, int]:
    """The writer sometimes calls a subject picture the clip's first/last frame. Only a
    first_frame/last_frame slot may be one; reword the other claims."""
    roles_by_pic = {int(s["slot"]): s["role"] for s in slots}
    fixed = 0

    def frame(mt: re.Match) -> str:
        nonlocal fixed
        if roles_by_pic.get(int(mt.group(2))) == f"{mt.group(3).lower()}_frame":
            return mt.group(0)
        fixed += 1
        return f"{mt.group(1)} is a reference picture for"

    def begins(mt: re.Match) -> str:
        nonlocal fixed
        if roles_by_pic.get(int(mt.group(2))) == "first_frame":
            return mt.group(0)
        fixed += 1
        return f"opens in the setting of {mt.group(1)}"

    out = _BEGINS_FROM.sub(begins, _FRAME_CLAIM.sub(frame, prompt))
    if not any(s["role"] in ("first_frame", "last_frame") for s in slots):
        out = re.sub(r"\s*\+\s*keyframe completion|keyframe completion\s*\+\s*", "", out)
    return out, fixed


async def write_krea_prompt(llm: LLM, *, bible: str, name: str, kind: str, description: str,
                            previous_prompt: str | None = None, change: str | None = None,
                            critique: str | None = None, style: str | None = None, image_only: bool = False,
                            frame: str | None = None) -> str:
    """`style` is the project's locked Style line; it overrides any style in the bible
    and is written into the prompt verbatim whatever the model does. With `image_only`,
    `bible` is the digest of existing images and the result is a finished image."""
    task = [f"{'Image' if image_only else 'Reference'} to make: {name}", f"Kind: {kind}", f"What it must show: {description}"]
    if frame:
        task.append(f"Frame: {frame}")
    if style:
        task.append("\nLOCKED PROJECT STYLE (chosen by the user; it overrides any style notes in the bible). "
                    "Use this exact line as the Style block, do not call lookup_style, and keep the other "
                    f"blocks (medium words, lighting, palette) consistent with it:\n{style}")
    if previous_prompt:
        task.append(f"\nPrevious prompt:\n{previous_prompt}")
    if change:
        task.append(f"\nRequested change: {change}")
    if critique:
        task.append(f"\nCritic's notes on the last result: {critique}")
    context = "EXISTING IMAGES (reuse this wording for recurring subjects)" if image_only else "PROJECT BIBLE (style, characters, places)"
    msgs = [{"role": "system", "content": prompt_file("krea_writer_image.md" if image_only else "krea_writer.md")},
            {"role": "user", "content": f"{context}:\n{bible or '(empty)'}\n\n" + "\n".join(task)}]
    effort = _effort(llm, "krea_revision" if previous_prompt or change or critique else "krea_draft")
    return style_lib.enforce_style(await _with_lookups(llm, msgs, effort=effort), style)


async def write_h3_prompt(llm: LLM, *, bible: str, shot: dict, mode: str, duration: float,
                          slots: list[dict], header: str | None, previous_clip: str | None = None,
                          previous_prompt: str | None = None, critique: str | None = None,
                          change: str | None = None, style: dict | None = None, story: str | None = None) -> str:
    lines = [f"MODE: {mode}", f"DURATION: {duration:.2f} seconds"]
    if style:
        lines.append(f"VISUAL STYLE (locked by the user for the whole project; the reference pictures are in it): "
                     f"{style['name']} - {style['paragraph']}\nState this style in the opening style sentence "
                     "and keep the whole clip in it; never call it live-action unless the style is photographic.")
    full_ref = any(s["role"] == "subject" for s in slots)
    lines.append("FORMAT: B (full-reference, six sections)" if full_ref else "FORMAT: A (base, three fields)")
    if header and not full_ref:
        lines.append(f"FIRST LINE (copy exactly): {header}")
    if slots:
        lines.append("LOADED PICTURES:")
        for s in slots:
            lines.append(f"  <Picture {s['slot']}> role={s['role']} kind={s['kind']} - {s['name']}: {s['caption'] or s['description']}")
    else:
        lines.append("LOADED PICTURES: none")
    if story:
        lines.append(f"\nSTORY (every shot in order; write only the one marked THIS SHOT):\n{story}")
    lines.append(f"\nSHOT: {shot.get('title', '')}\nWhat happens: {shot.get('description', '')}")
    if shot.get("dialogue"):
        lines.append(f"Dialogue (verbatim): {shot['dialogue']}")
    if shot.get("audio_notes"):
        lines.append(f"Sound/music notes: {shot['audio_notes']}")
    if previous_clip:
        lines.append(f"\nThe previous clip ends on: {previous_clip}")
    if previous_prompt:
        lines.append(f"\nPrevious prompt for this shot:\n{previous_prompt}")
    if change:
        lines.append(f"\nRequested change: {change}")
    if critique:
        lines.append(f"\nCritic's notes on the last render: {critique}")
    msgs = [{"role": "system", "content": prompt_file("h3_writer.md")},
            {"role": "user", "content": f"PROJECT BIBLE:\n{bible or '(empty)'}\n\n" + "\n".join(lines)}]
    text = await _non_empty(llm, msgs, await llm.chat(msgs, max_tokens=10000, effort=_effort(llm, "h3_writer")), "video prompt")
    text, fixed = fix_frame_claims(text, slots)
    if fixed:
        log.info("video prompt: reworded %d first/last-frame claim(s) about subject pictures", fixed)
    return text


async def critique(llm: LLM, *, intent: str, prompt: str, media: list[dict],
                   transcript: str | None = None, candidates: int = 0, image_only: bool = False,
                   change: str | None = None, story: str | None = None) -> dict[str, Any]:
    """`change` is what this render was asked to alter; a result that doesn't show it can't pass.
    `story` is the whole shot list, so a clip that gets ahead of the plot is caught."""
    text = [f"INTENT: {intent}", f"PROMPT USED:\n{prompt[:6000]}"]
    if story:
        text.insert(0, f"STORY (every shot in order; the INTENT is the one marked THIS SHOT):\n{story}")
    if change:
        text.insert(0, f"REQUESTED CHANGE: {change}")
    if transcript:
        text.append(f"SPEECH TRANSCRIPT: {transcript}")
    if candidates:
        text.append(f"There are {candidates} candidates, shown in order 1..{candidates}. Score the best one and "
                    f'set "pick" to its number (1-{candidates}); "pick" is required.')
    content = list(media) + [{"type": "text", "text": "\n\n".join(text)}]
    msgs = [{"role": "system", "content": prompt_file("critic_image.md" if image_only else "critic.md")},
            {"role": "user", "content": content}]
    out = await llm.json_call(msgs, max_tokens=5000, effort=_effort(llm, "critic"))
    if candidates and _pick(out, candidates) is None:
        log.warning("critic gave no valid pick (%r); asking again", out.get("pick"))
        again = await llm.json_call(msgs + [
            {"role": "assistant", "content": json.dumps(out)},
            {"role": "user", "content": f'Your reply has no valid "pick". Reply with the same JSON object plus '
                                        f'"pick": the number (1-{candidates}) of the candidate you scored.'}],
            max_tokens=5000, effort="none")
        if _pick(again, candidates) is not None:
            out = again
    if candidates:
        k = _pick(out, candidates)
        out["pick"], out["pick_defaulted"] = k or 1, k is None
    out.setdefault("score", 0)
    out.setdefault("issues", [])
    out.setdefault("fix", "")
    if change and out.get("change_visible") is False:      # enforced here: the job retries only on a low score
        out["score"] = min(float(out["score"] or 0), MISSING_CHANGE_SCORE)
        out["fix"] = out["fix"] or f"The requested change is not visible. Make it dominant: {change}"
    missing = [str(x) for x in (out.get("missing") or []) if str(x).strip()] if isinstance(out.get("missing"), list) else []
    if missing:
        out["missing"] = missing
        out["score"] = min(float(out["score"] or 0), MISSING_TRAIT_SCORE)
        out["fix"] = out["fix"] or f"Make these defining traits clearly visible: {'; '.join(missing)}"
    return out


def _pick(out: dict, n: int) -> int | None:
    try:
        k = int(out.get("pick"))
    except (TypeError, ValueError):
        return None
    return k if 1 <= k <= n else None


async def caption(llm: LLM, *, image_part: dict, name: str, kind: str, image_only: bool = False) -> dict[str, Any]:
    what = f"the image '{name}' (kind: {kind})" if image_only else f"the reference image '{name}' (kind: {kind}) for a film project"
    msgs = [{"role": "user", "content": [image_part, {"type": "text", "text":
            f"This is {what}. Reply with only JSON: "
            '{"caption": "<one line, <=30 words, the concrete visual facts a reader needs to recognise it>", '
            '"tags": ["<3-8 short lowercase tags>"]}'}]}]
    try:
        return await llm.json_call(msgs, max_tokens=600, effort="none")
    except Exception:
        return {"caption": "", "tags": []}


MISTER_PRESETS = {
    "faithful": "Stay close to the screenshot: the same scene, subjects, layout, camera view and colours, "
                "rendered as a detailed high-quality illustration of that moment.",
    "reimagine": "Reimagine the scene as if it were real: a cinematic photograph of the same moment, with "
                 "the same subjects, layout and camera view, but realistic materials, lighting and detail.",
    "restyle": "Keep the scene, subjects and layout, and render it in the project's locked style "
               "(or a striking art style of your choice if none is locked).",
}


async def place_text(llm: LLM, *, image_part: dict, text: str, style: str, options: list[str]) -> str:
    """One vision call: where on the panel a new caption box or balloon covers the least. Returns one of options."""
    from ..render.caption import canon
    task = f"NEW BOX: {'speech balloon' if style == 'speech' else 'caption box'} with the words: \"{text}\"\nOPTIONS: {', '.join(options)}"
    msgs = [{"role": "system", "content": prompt_file("place_text.md")},
            {"role": "user", "content": [image_part, {"type": "text", "text": task}]}]
    out = await llm.json_call(msgs, max_tokens=3000, effort=_effort(llm, "place_text"))
    pos = canon(str(out.get("position") or ""))
    if pos not in options:
        raise LLMError(f"Qwen placed the text at {pos!r}, not one of the options")
    return pos


async def describe_screenshot(llm: LLM, *, image_part: dict, instructions: str, style: str | None = None,
                              frame: str | None = None, core: str | None = None) -> dict[str, Any]:
    """One vision call: a MiSTer screenshot -> {name, prompt, caption, tags} with a ready Krea prompt."""
    task = [f"Running core: {core}" if core and core != "?" else "", f"Frame: {frame}" if frame else "",
            f"USER'S INSTRUCTIONS: {instructions.strip() or MISTER_PRESETS['faithful']}"]
    return await _describe_capture(llm, "mister_describe.md", image_part, task, style,
                                   _effort(llm, "mister"), "MiSTer scene")


REIMAGINE_PRESETS = {
    "faithful": "Stay close to the frame: the same scene, people, layout, camera angle and colours, "
                "as a detailed high-quality still of that moment.",
    "painted": "Keep the moment, people and composition, and paint it as a rich, textured oil painting "
               "with visible brushwork and dramatic light.",
    "anime": "Keep the moment, people and composition, and redraw it as a frame from a lavish hand-drawn "
             "anime feature: clean line art, cel shading, painted backgrounds.",
    "noir": "Keep the moment, people and composition, and turn it into a high-contrast black-and-white "
            "film noir still: hard shadows, venetian-blind light, smoke and rain.",
    "storybook": "Keep the moment and the people, and retell it as a gentle children's storybook "
                 "illustration in soft watercolour and ink.",
}


async def describe_frame(llm: LLM, *, image_part: dict, instructions: str, style: str | None = None,
                         frame: str | None = None, program: str | None = None,
                         previous: str | None = None) -> dict[str, Any]:
    """One vision call: a frame of a video playing in another program -> {name, prompt, caption, tags}.
    `previous` is the last frame's caption, so recurring people and places keep one look."""
    task = [f"Captured from: {program}" if program else "", f"Frame: {frame}" if frame else "",
            f"PREVIOUS FRAME (keep recurring people and places consistent with it): {previous}" if previous else "",
            f"USER'S INSTRUCTIONS: {instructions.strip() or REIMAGINE_PRESETS['faithful']}"]
    return await _describe_capture(llm, "reimagine_describe.md", image_part, task, style,
                                   (getattr(llm, "efforts", None) or {}).get("reimagine") or _effort(llm, "mister"), "Scene")


async def _describe_capture(llm: LLM, prompt_name: str, image_part: dict, task: list[str], style: str | None,
                            effort: str | None, default_name: str) -> dict[str, Any]:
    if style:
        task.append(f"LOCKED STYLE (use this exact line as the Style block):\n{style}")
    msgs = [{"role": "system", "content": prompt_file(prompt_name)},
            {"role": "user", "content": [image_part, {"type": "text", "text": "\n".join(t for t in task if t)}]}]
    out = await llm.json_call(msgs, max_tokens=8000, effort=effort)
    prompt = str(out.get("prompt") or "").strip()
    if not prompt:
        raise LLMError("Qwen described the picture without a prompt")
    tags = [str(t).lower()[:30] for t in (out.get("tags") or []) if str(t).strip()][:8]
    return {"name": str(out.get("name") or default_name).strip()[:60], "prompt": style_lib.enforce_style(prompt, style),
            "caption": str(out.get("caption") or "").strip()[:400], "tags": tags}
