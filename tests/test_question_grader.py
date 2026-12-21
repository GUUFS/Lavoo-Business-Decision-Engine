"""
Tests for decision_engine/question_grader.py: the LLM grades the
micromodel's questions after every check-up, and the micromodel learns from
the grade (a corrected example; the decision marked as checked).

The LLM and the embedding model are fakes, so no API calls are made. The
database is the real local test Postgres (rolled back after each test).
"""
import asyncio
import json
from unittest.mock import patch

from database.pg_models import ClarityCorpus, ClarityGrade
from decision_engine import question_grader
from decision_engine.question_grader import corrected_questions, micromodel_was_right, parse_grade

PROMPT = "Sales dropped this month and I don't know why (grader test)"


def add_decision(db, asked: list[str], outcome=None, answers=None, text=PROMPT):
    """A live micromodel decision, as the check-up saved it."""
    row = ClarityCorpus(
        submission_text=text, needs_clarification=bool(asked), gap_types=[],
        questions=[{"id": f"q{i + 1}", "question": q} for i, q in enumerate(asked)],
        source="live", outcome=outcome, answers=answers,
    )
    db.add(row)
    db.commit()
    return row


def grade(db, row, llm_answer):
    """Run the grader with a fake LLM that returns `llm_answer`."""
    async def fake_llm(_db, _prompt):
        if isinstance(llm_answer, Exception):
            raise llm_answer
        return json.dumps(llm_answer), "fake-model"

    with patch.object(question_grader, "_ask_llm", fake_llm), \
         patch("decision_engine.clarity_engine._generate_embedding", return_value=[0.0] * 384):
        return asyncio.run(question_grader.grade_checkup(db, row.id, None))


# ---------------------------------------------------------------- reading the grade
# Since the version 3.5 prompt pack the teacher answers
# {"right_decision", "missing", "small_model_was_right", "why"}, and the
# micromodel asks with one fixed line (clarity_reasoner.START_ASK_LINES).
from decision_engine.clarity_reasoner import START_ASK_LINES  # noqa: E402

ASK_DO = START_ASK_LINES["what they do"]
ASK_NEED = START_ASK_LINES["what they need"]


def test_parse_grade_reads_start_or_ask_and_what_is_missing():
    raw = json.dumps({"right_decision": "ask", "missing": "what they do", "small_model_was_right": True, "why": "no product"})
    g = parse_grade(raw, [ASK_DO])
    assert g["should_have_asked"] is True and g["missing_thing"] == "what they do"
    assert [v["verdict"] for v in g["verdicts"]] == ["useful"]
    assert [m["question"] for m in g["missing"]] == [ASK_DO]


def test_asking_for_the_wrong_missing_thing_is_not_useful():
    raw = json.dumps({"right_decision": "ask", "missing": "what they do", "why": "x"})
    g = parse_grade(raw, [ASK_NEED])
    assert [v["verdict"] for v in g["verdicts"]] == ["not_needed"]
    assert micromodel_was_right(True, g) is False
    assert corrected_questions(g) == [ASK_DO]


def test_start_means_nothing_is_missing():
    raw = json.dumps({"right_decision": "start", "missing": "what they do", "why": "enough"})
    g = parse_grade(raw, [])
    assert g["should_have_asked"] is False and g["missing"] == [] and g["missing_thing"] == ""
    assert micromodel_was_right(False, g) is True
    assert micromodel_was_right(True, g) is False
    assert corrected_questions(g) == []


def test_nothing_is_missing_when_no_questions_were_needed():
    raw = json.dumps({"right_decision": "start", "missing": "", "small_model_was_right": True, "why": "fine"})
    assert parse_grade(raw, [])["missing"] == []


def test_the_grading_prompt_is_the_v35_teacher_prompt():
    """Numbers are never a reason to ask; the teacher decides before looking."""
    prompt = question_grader.build_prompt("My bakery in Lagos sells 40 cakes a week, down from 80.", [], [], None, "x")
    assert "Missing numbers, budget, time, place, customers or past attempts are NEVER a reason to ask." in prompt
    assert "First decide what YOU would do" in prompt
    assert "WHAT THE SMALL MODEL DECIDED: start" in prompt
    assert '"right_decision": "start or ask"' in prompt


# ---------------------------------------------------------------- grading a check-up

def test_a_wrong_skip_is_graded_and_becomes_a_corrected_example(db):
    # 1. The micromodel started; the teacher says it should have asked what they do.
    row = add_decision(db, asked=[])
    saved = grade(db, row, {"right_decision": "ask", "missing": "what they do",
                            "small_model_was_right": False, "why": "no product named"})
    # 2. The grade is saved and says it was wrong.
    assert saved.agreed is False and saved.should_have_asked is True and saved.error is None
    # 3. A corrected example now asks with the fixed line.
    example = db.get(ClarityCorpus, saved.example_id)
    assert example.source == "llm_teacher" and example.needs_clarification is True
    assert [q["question"] for q in example.questions] == [ASK_DO]
    assert example.gap_types == ["what they do"]
    # 4. The decision is marked as checked, so the 3-hourly teacher skips it.
    db.refresh(row)
    assert row.teacher_reviewed_at is not None and row.teacher_agreed is False


def test_a_good_call_is_graded_as_agreed(db):
    row = add_decision(db, asked=[ASK_DO], outcome="answered",
                       answers=[{"question": ASK_DO, "answer": "Candles"}])
    saved = grade(db, row, {"right_decision": "ask", "missing": "what they do",
                            "small_model_was_right": True, "why": "good call"})
    assert saved.agreed is True
    db.refresh(row)
    assert row.teacher_agreed is True


def test_each_check_up_is_graded_once(db):
    row = add_decision(db, asked=[])
    first = grade(db, row, {"right_decision": "start", "missing": "", "why": "fine"})
    assert first is not None
    assert grade(db, row, {"right_decision": "ask", "missing": "both", "why": "x"}) is None
    assert db.query(ClarityGrade).filter(ClarityGrade.corpus_id == row.id).count() == 1


def test_an_llm_failure_is_saved_and_never_breaks_anything(db):
    row = add_decision(db, asked=[])
    saved = grade(db, row, RuntimeError("LLM down"))
    assert saved.error and "LLM down" in saved.error and saved.example_id is None
    db.refresh(row)
    assert row.teacher_reviewed_at is None  # the 3-hourly teacher still checks it


def test_no_second_example_for_a_prompt_the_llm_already_answered(db):
    """One example per prompt under the 3.5 rule. An older example (made
    under the old rule, which asked for numbers) does not block a new one."""
    db.add(ClarityCorpus(submission_text=PROMPT, needs_clarification=False, gap_types=[], questions=[],
                         source="llm_teacher", reasoning={"rule": "3.5"}))
    row = add_decision(db, asked=[])
    saved = grade(db, row, {"right_decision": "ask", "missing": "what they do", "why": "x"})
    assert saved.example_id is None and saved.agreed is False


def test_an_example_made_under_the_old_rule_does_not_block_a_new_one(db):
    db.add(ClarityCorpus(submission_text=PROMPT, needs_clarification=True, gap_types=[], questions=[],
                         source="llm_teacher"))
    row = add_decision(db, asked=[])
    saved = grade(db, row, {"right_decision": "start", "missing": "", "why": "enough"})
    assert saved.example_id is not None and saved.agreed is True


def test_switched_off_means_nothing_is_scheduled(monkeypatch):
    monkeypatch.setenv("MICROMODEL_GRADING", "off")
    assert question_grader.grading_enabled() is False
    question_grader.schedule_grade(1, 2)  # no event loop needed, nothing happens
