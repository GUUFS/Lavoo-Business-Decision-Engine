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

def test_parse_grade_keeps_one_verdict_per_asked_question():
    raw = json.dumps({
        "should_have_asked": True,
        "questions": [{"question": "What do you sell?", "verdict": "useful", "reason": "key"},
                      {"question": "What is your name?", "verdict": "weird"}],
        "missing": [{"question": "When did sales drop?", "why": "timing"},
                    {"question": "What do you sell?", "why": "dup of an asked one"}],
    })
    g = parse_grade(raw, ["What do you sell?", "What is your name?", "Never graded?"])
    assert [v["verdict"] for v in g["verdicts"]] == ["useful", "not_needed", "useful"]
    assert [m["question"] for m in g["missing"]] == ["When did sales drop?"]


def test_corrected_questions_drop_unneeded_and_add_missing():
    g = {"should_have_asked": True, "missing": [{"question": "When did sales drop?"}],
         "verdicts": [{"question": "What do you sell?", "verdict": "useful"},
                      {"question": "Where are you based?", "verdict": "already_answered"}]}
    assert corrected_questions(g) == ["What do you sell?", "When did sales drop?"]
    assert micromodel_was_right(True, g) is False
    assert corrected_questions({**g, "should_have_asked": False}) == []


def test_a_question_the_grader_would_add_does_not_make_it_wrong():
    """Right call and every question useful = right, even if the grader would
    have added one (it can always think of one more). Those still go into the
    corrected example."""
    g = {"should_have_asked": True, "missing": [{"question": "When did sales drop?"}],
         "verdicts": [{"question": "What do you sell?", "verdict": "useful"}]}
    assert micromodel_was_right(True, g) is True
    assert corrected_questions(g) == ["What do you sell?", "When did sales drop?"]
    # The wrong call is still wrong, and so is a question that wasn't needed.
    assert micromodel_was_right(False, g) is False
    not_needed = {**g, "verdicts": [{"question": "What is your name?", "verdict": "not_needed"}]}
    assert micromodel_was_right(True, not_needed) is False


def test_nothing_is_missing_when_no_questions_were_needed():
    raw = json.dumps({"should_have_asked": False, "questions": [],
                      "missing": [{"question": "What is your budget?", "why": "nice to know"}]})
    assert parse_grade(raw, [])["missing"] == []


def test_the_grading_prompt_defaults_to_not_asking():
    """The rules say a prompt with the business, the problem and one concrete
    detail needs no questions, and 'more detail would help' is no reason."""
    prompt = question_grader.build_prompt("My bakery in Lagos sells 40 cakes a week, down from 80.", [], [], None, "x")
    assert "DEFAULT IS FALSE" in prompt
    assert '"More detail would help" is NOT a reason to ask' in prompt
    assert '"should_have_asked": true,' not in prompt


# ---------------------------------------------------------------- grading a check-up

def test_a_wrong_skip_is_graded_and_becomes_a_corrected_example(db):
    # 1. The micromodel asked nothing; the LLM says it should have.
    row = add_decision(db, asked=[])
    saved = grade(db, row, {"should_have_asked": True, "questions": [],
                            "missing": [{"question": "What does your business sell?", "why": "unknown"}],
                            "answers_changed_diagnosis": None, "note": "should have asked"})
    # 2. The grade is saved and says it was wrong.
    assert saved.agreed is False and saved.should_have_asked is True and saved.error is None
    # 3. A corrected example now asks the missing question.
    example = db.get(ClarityCorpus, saved.example_id)
    assert example.source == "llm_teacher" and example.needs_clarification is True
    assert [q["question"] for q in example.questions] == ["What does your business sell?"]
    # 4. The decision is marked as checked, so the 3-hourly teacher skips it.
    db.refresh(row)
    assert row.teacher_reviewed_at is not None and row.teacher_agreed is False


def test_a_good_call_is_graded_as_agreed(db):
    row = add_decision(db, asked=["What does your business sell?"], outcome="answered",
                       answers=[{"question": "What does your business sell?", "answer": "Candles"}])
    saved = grade(db, row, {"should_have_asked": True,
                            "questions": [{"question": "What does your business sell?", "verdict": "useful"}],
                            "missing": [], "answers_changed_diagnosis": True, "note": "good call"})
    assert saved.agreed is True and saved.answers_changed_diagnosis is True
    db.refresh(row)
    assert row.teacher_agreed is True


def test_each_check_up_is_graded_once(db):
    row = add_decision(db, asked=[])
    first = grade(db, row, {"should_have_asked": False, "questions": [], "missing": []})
    assert first is not None
    assert grade(db, row, {"should_have_asked": True, "questions": [], "missing": []}) is None
    assert db.query(ClarityGrade).filter(ClarityGrade.corpus_id == row.id).count() == 1


def test_an_llm_failure_is_saved_and_never_breaks_anything(db):
    row = add_decision(db, asked=[])
    saved = grade(db, row, RuntimeError("LLM down"))
    assert saved.error and "LLM down" in saved.error and saved.example_id is None
    db.refresh(row)
    assert row.teacher_reviewed_at is None  # the 3-hourly teacher still checks it


def test_no_second_example_for_a_prompt_the_llm_already_answered(db):
    db.add(ClarityCorpus(submission_text=PROMPT, needs_clarification=False, gap_types=[], questions=[],
                         source="llm_teacher"))
    row = add_decision(db, asked=[])
    saved = grade(db, row, {"should_have_asked": True, "questions": [],
                            "missing": [{"question": "What do you sell?"}]})
    assert saved.example_id is None and saved.agreed is False


def test_switched_off_means_nothing_is_scheduled(monkeypatch):
    monkeypatch.setenv("MICROMODEL_GRADING", "off")
    assert question_grader.grading_enabled() is False
    question_grader.schedule_grade(1, 2)  # no event loop needed, nothing happens
