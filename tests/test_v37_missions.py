"""
Tests for prototype v37 on the backend:
- Reflection quick questions: only answers the form can give are saved,
  privately, by step; a reflection kept private never reaches the feed.
- Write it for me: the Step 7 "write" tag (known kinds only, at most three),
  the Step 7b prompt, the draft clean-up, and the Premium-only endpoints.
- Stop doing: always two or three.
"""
import pytest
from fastapi import HTTPException

from tests.handler_call import run_handler
from api.routes.user.missions import (
    MissionStepComplete, WriteRequest, WriteSaveRequest, complete_mission_step, get_mission_details,
    save_mission_words, write_mission_words,
)
from database.pg_models import BusinessAnalysis, User
from decision_engine.reflection_answers import clean_answers
from decision_engine.write_for_me import cap_write_tags, clean_draft, write_prompt, write_tag

ROADMAP = [{"phase": "Week 1", "tasks": ["Ask three past customers", "Write the sales guide"]}]
CHECKUP = {
    "business": "A brand design studio", "market": "Nigeria",
    "primary": {"title": "Work comes only from referrals.", "body": ""},
    "missions": [
        {"n": 1, "short": "Ask past customers", "title": "Learn why people chose you.", "done": "Three answers.",
         "bites": [{"t": "Message three past customers.", "how": "Try: \"Hi [name]\""}],
         "write": {"kind": "message", "what": "The message that asks a past customer for 10 minutes"}},
        {"n": 2, "short": "Sales guide", "title": "One page to sell from.", "done": "A guide.",
         "bites": [{"t": "Write the guide.", "how": ""}],
         "write": {"kind": "guide", "what": "Your one-page sales guide"}},
    ],
}


def _mission(db, email, **user_fields):
    """A founder with a 2-step mission and a v3.5 check-up."""
    user = User(name="Ada Founder", email=email, password="x", confirm_password="x", total_chops=0, **user_fields)
    db.add(user)
    db.flush()
    analysis = BusinessAnalysis(user_id=user.id, business_goal="I design brands for small firms",
                                execution_roadmap=ROADMAP, checkup=CHECKUP)
    db.add(analysis)
    db.flush()
    return user, analysis


# ── Reflection quick questions ─────────────────────────────────────────────

def test_only_answers_the_form_can_give_are_kept():
    out = clean_answers({"got": "Partly", "sent": "Maybe", "smaller": "A little",
                         "changed": ["More sales", "Nothing yet", "Made up"],
                         "number": {"value": "40000", "unit": "Money in"}, "extra": "x"})
    # 1. Unknown answers and keys are dropped; "Nothing yet" stands alone.
    assert out == {"got": "Partly", "smaller": "A little", "changed": ["Nothing yet"],
                   "number": {"value": 40000, "unit": "Money in"}}
    # 2. A number needs digits and a known unit.
    assert "number" not in clean_answers({"number": {"value": "lots", "unit": "Sales"}})
    assert "number" not in clean_answers({"number": {"value": 5, "unit": "Likes"}})
    assert clean_answers("nonsense") == {}


def test_answers_are_saved_by_step_and_a_private_reflection_skips_the_feed(db):
    from api.routes.community.community import _extract_user_mission_reflections
    user, analysis = _mission(db, "answers@missions.test")
    # 1. Complete with the answers, kept private.
    body = MissionStepComplete(reflection="Two customers replied with the same words",
                               answers={"got": "Yes", "sent": "Yes, after changes"}, share=False)
    out = run_handler(complete_mission_step(analysis.id, 1, body, db, user))
    assert out["data"]["chops_earned"] == 20
    # 2. The details carry the answers and say it is not shared.
    step = run_handler(get_mission_details(analysis.id, db, user))["data"]["steps"][0]
    assert step["answers"]["got"] == "Yes" and step["answers"]["sent"] == "Yes, after changes"
    assert step["shared"] is False
    # 3. The feed never shows it: not the reflection, not its copy under the task.
    assert _extract_user_mission_reflections(db, user) == []
    # 4. A shared reflection (the default) does show.
    run_handler(complete_mission_step(analysis.id, 2, MissionStepComplete(reflection="The guide is written now"), db, user))
    shown = _extract_user_mission_reflections(db, user)
    assert [x["content"] for x in shown] == ["The guide is written now"]


# ── Write it for me ────────────────────────────────────────────────────────

def test_write_tags_keep_known_kinds_and_at_most_three():
    # 1. Unknown kinds or nothing to write: dropped.
    assert write_tag({"kind": "poem", "what": "x"}) is None
    assert write_tag({"kind": "post", "what": "  "}) is None
    assert write_tag({"kind": "post", "what": "Your launch post"}) == {"kind": "post", "what": "Your launch post"}
    # 2. Only the first three Missions keep theirs.
    missions = [{"write": {"kind": "message", "what": str(i)}} for i in range(5)]
    cap_write_tags(missions)
    assert [bool(m["write"]) for m in missions] == [True, True, True, False, False]


def test_the_step7b_prompt_fits_the_place_and_rewrites_only_when_asked():
    m = CHECKUP["missions"][0]
    first = write_prompt(checkup=CHECKUP, told="I design brands", mission=m, market="Nigeria",
                         owner="Ada", where="WhatsApp", note="")
    assert "WhatsApp: under 80 words" in first and "WHERE IT WILL GO: WhatsApp" in first
    assert "THE LAST DRAFT" not in first and 'ANYTHING NEW FROM THE OWNER: """None"""' in first
    again = write_prompt(checkup=CHECKUP, told="", mission=m, market=None, owner=None, where="WhatsApp",
                         note="Price is 50k", change="Make it shorter", last="Hi there, old draft")
    assert "CHANGE IT LIKE THIS: Make it shorter." in again and "Hi there, old draft" in again
    # A guide has no place: it uses the guide shape.
    guide = write_prompt(checkup=CHECKUP, told="", mission=CHECKUP["missions"][1], market=None, owner=None,
                         where="", note="")
    assert "One-page guide" in guide and "WHERE IT WILL GO: Not chosen" in guide


def test_a_draft_is_cleaned_like_the_prototype():
    assert clean_draft('Here is your message:\n\n"Hi [name] \u2014 could you spare 10 minutes?"') == \
        "Hi [name] - could you spare 10 minutes?"
    assert clean_draft("Too short") is None
    assert clean_draft("As an AI I cannot write messages for you today.") is None


def test_writing_is_premium_only_and_saves_a_private_draft(db, monkeypatch):
    # 1. A Pro member is told it is part of Premium.
    pro, analysis = _mission(db, "pro-write@missions.test")
    monkeypatch.setattr("decision_engine.checkup_limits.checkup_allowance", lambda _db, _u: {"tier": "pro"})
    with pytest.raises(HTTPException) as no:
        run_handler(write_mission_words(analysis.id, 1, WriteRequest(where="WhatsApp"), db, pro))
    assert no.value.status_code == 403

    # 2. Premium: where it goes must fit the kind; then the draft is saved.
    monkeypatch.setattr("decision_engine.checkup_limits.checkup_allowance", lambda _db, _u: {"tier": "premium"})
    monkeypatch.setattr("decision_engine.agentic_analyzer.create_analyzer", lambda _db: object())
    async def fake_draft(ask, **args):
        assert args["where"] == "WhatsApp" and args["market"] == "Nigeria"
        return "Hi [name], could you spare 10 minutes this week?"
    monkeypatch.setattr("decision_engine.write_for_me.write_draft", fake_draft)
    with pytest.raises(HTTPException) as bad:
        run_handler(write_mission_words(analysis.id, 1, WriteRequest(where="Fax"), db, pro))
    assert bad.value.status_code == 400
    out = run_handler(write_mission_words(analysis.id, 1, WriteRequest(where="WhatsApp"), db, pro))
    assert out["data"]["text"].startswith("Hi [name]")

    # 3. Their changes are saved, and come back with the Mission.
    run_handler(save_mission_words(analysis.id, 1, WriteSaveRequest(text="Hi Tolu, 10 minutes?"), db, pro))
    writes = run_handler(get_mission_details(analysis.id, db, pro))["data"]["writes"]
    assert writes["1"]["text"] == "Hi Tolu, 10 minutes?" and writes["1"]["edited"] is True

    # 4. A Mission with nothing to write, or a failed draft, is a clear error.
    with pytest.raises(HTTPException) as none:
        run_handler(write_mission_words(analysis.id, 5, WriteRequest(), db, pro))
    assert none.value.status_code == 400
    async def empty(ask, **args):
        return None
    monkeypatch.setattr("decision_engine.write_for_me.write_draft", empty)
    with pytest.raises(HTTPException) as failed:
        run_handler(write_mission_words(analysis.id, 2, WriteRequest(), db, pro))
    assert failed.value.status_code == 502


# ── Stop doing: always two or three ────────────────────────────────────────

def test_stop_doing_always_has_two_or_three():
    from decision_engine import checkup_v35
    assert len(checkup_v35.STOP_BACKUP) == 2
    assert all(x["title"].endswith(".") and x["body"] for x in checkup_v35.STOP_BACKUP)
