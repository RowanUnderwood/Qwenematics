"""Fixes from the Ghost cat review: story context, defining traits, a real seed-hunt pick,
and no first-frame claims about subject pictures."""
import asyncio

import pytest

from harness.core import Harness
from harness.llm import roles

SUBJECTS = [{"slot": 1, "role": "subject"}, {"slot": 2, "role": "subject"}, {"slot": 3, "role": "subject"}]


class JsonLLM:
    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    async def json_call(self, msgs, **kw):
        self.seen.append(msgs)
        return dict(self.replies.pop(0))


def crit(llm, **kw):
    return asyncio.run(roles.critique(llm, intent="i", prompt="p", media=[], **kw))


# ------------------------------------------------------------------ first-frame claims
def test_subject_pictures_lose_first_frame_claims():
    text = ("subject_definitions:\n"
            "<Picture 3> is the first frame of [Shot 1], showing Emily's cozy bedroom.\n"
            "<Picture 1> is the first frame of [Shot 1], showing Emily sitting on the bed.\n"
            "summary:\n[reference generation + keyframe completion] The target video ...\n"
            "[Shot 1] At 00:00.000, the shot begins from <Picture 3>, a medium-wide shot.")
    out, n = roles.fix_frame_claims(text, SUBJECTS)
    assert n == 3
    assert "first frame" not in out and "begins from" not in out and "keyframe completion" not in out
    assert "the shot opens in the setting of <Picture 3>, a medium-wide shot." in out
    assert "<Picture 3> is a reference picture for [Shot 1], showing Emily's cozy bedroom." in out
    assert "<Picture 1> is a reference picture for [Shot 1], showing Emily sitting" in out
    assert "[reference generation] The target" in out


def test_real_frame_slots_keep_their_claims():
    slots = [{"slot": 1, "role": "first_frame"}, {"slot": 2, "role": "subject"}]
    text = ("<Picture 1> is the first frame of [Shot 1], showing the hall.\n"
            "[reference generation + keyframe completion] ...\nthe shot begins from <Picture 1>.")
    out, n = roles.fix_frame_claims(text, slots)
    assert n == 0 and out == text


def test_video_writer_applies_the_fix_and_passes_the_story():
    from harness.llm.client import Reply
    seen = []

    class LLM:
        async def chat(self, msgs, **kw):
            seen.append(msgs)
            return Reply(content="<Picture 2> is the first frame of [Shot 1], showing a room.")
    slots = [{"slot": 2, "role": "subject", "kind": "location", "name": "Room", "caption": "a room", "description": ""}]
    out = asyncio.run(roles.write_h3_prompt(LLM(), bible="", shot={"title": "t", "description": "d"}, mode="ref2va",
                                            duration=5, slots=slots, header=None, story="1. a  <- THIS SHOT\n2. b"))
    assert out == "<Picture 2> is a reference picture for [Shot 1], showing a room."
    assert "STORY (every shot in order" in seen[0][1]["content"] and "<- THIS SHOT" in seen[0][1]["content"]
    assert "role=subject picture is never a first or last frame" in roles.prompt_file("h3_writer.md")


# ------------------------------------------------------------------ seed-hunt pick
def test_missing_pick_is_asked_for_again():
    llm = JsonLLM({"score": 8}, {"score": 8, "pick": 3})
    out = crit(llm, candidates=3)
    assert out["pick"] == 3 and not out["pick_defaulted"] and len(llm.seen) == 2
    assert '"pick" is required' in llm.seen[0][1]["content"][-1]["text"]


def test_pick_still_missing_is_marked_as_a_default():
    llm = JsonLLM({"score": 8}, {"score": 8, "pick": 7})
    out = crit(llm, candidates=3)
    assert out["pick"] == 1 and out["pick_defaulted"]


def test_valid_pick_needs_no_second_call():
    llm = JsonLLM({"score": 8, "pick": "2"})
    out = crit(llm, candidates=3)
    assert out["pick"] == 2 and not out["pick_defaulted"] and len(llm.seen) == 1
    assert "pick" not in crit(JsonLLM({"score": 8})) # a single result has nothing to pick


# ------------------------------------------------------------------ defining traits and story
def test_missing_defining_trait_caps_the_score():
    out = crit(JsonLLM({"score": 9, "missing": ["semi-transparent body"], "fix": ""}))
    assert out["score"] == roles.MISSING_TRAIT_SCORE and "semi-transparent body" in out["fix"]
    assert crit(JsonLLM({"score": 9, "missing": []}))["score"] == 9
    assert crit(JsonLLM({"score": 9, "missing": "n/a"}))["score"] == 9    # not a list: ignored
    assert '"missing"' in roles.prompt_file("critic.md")


def test_critic_gets_the_story():
    llm = JsonLLM({"score": 8})
    crit(llm, story="1. a  <- THIS SHOT\n2. she sees him")
    assert llm.seen[0][1]["content"][-1]["text"].startswith("STORY (every shot in order")


@pytest.fixture
def harness(tmp_path, monkeypatch):
    h = Harness()
    monkeypatch.setattr(h.settings, "raw", {**h.settings.raw, "projects_root": str(tmp_path)})
    return h


def test_story_note_marks_this_shot(harness):
    async def go():
        h = harness
        await h.create_project("Story")
        ids = [h.upsert_shot(title=t, description=d) for t, d in
               (("Alone", "She sits."), ("Seen", "She sees the cat for the first time."))]
        note = h._story_note(ids[0])
        assert note.splitlines() == ["1. Alone: She sits.  <- THIS SHOT", "2. Seen: She sees the cat for the first time."]
        assert h._story_note(ids[1]).endswith("first time.  <- THIS SHOT")
        await h.close_project()
    asyncio.run(go())
