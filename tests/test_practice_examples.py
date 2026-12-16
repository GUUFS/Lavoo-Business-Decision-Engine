"""
Tests for decision_engine/practice_examples.py: the LLM writes practice
founder prompts, the micromodel decides on each, the LLM grades it.
The LLM and the embedding model are fakes (no API calls); the database is
the local test Postgres (rolled back after each test).
"""
import asyncio
import json
from unittest.mock import patch

from database.pg_models import ClarityCorpus, MicromodelPractice
from decision_engine import practice_examples, question_grader


class FakeLLM:
    """Answers the writer prompt with practice prompts, and the grading
    prompt with a grade that says the micromodel should have asked."""

    def __init__(self):
        self.calls = 0

    async def write(self, _db, industry, country, n):
        self.calls += 1
        return [{"level": "vague", "text": f"practice test: {industry} {country} sales are slow #{i}"}
                for i in range(n)]

    async def grade(self, _db, _prompt):
        self.calls += 1
        return json.dumps({"should_have_asked": True, "questions": [],
                           "missing": [{"question": "What do you sell?", "why": "unknown"}]}), "fake-model"


def run(db, count, writer=None):
    """One practice run with the fakes (`writer` replaces the prompt writer)."""
    fake = FakeLLM()
    with patch.object(practice_examples, "_write_prompts", writer or fake.write), \
         patch.object(question_grader, "_ask_llm", fake.grade), \
         patch("decision_engine.clarity_engine._generate_embedding", return_value=[0.0] * 384):
        return asyncio.run(practice_examples.run_practice(db, count, batch="test-batch")), fake


def test_parse_prompts_keeps_good_items_only():
    raw = json.dumps({"prompts": [{"level": "vague", "text": "sales are slow"},
                                  {"level": "odd", "text": "my shop needs more customers"},
                                  {"level": "detailed", "text": "hi"}, "not a dict"]})
    out = practice_examples._parse_prompts(raw)
    assert [(p["level"], p["text"]) for p in out] == [("vague", "sales are slow"),
                                                       (None, "my shop needs more customers")]


def test_a_run_makes_graded_examples_and_touches_nothing_else(db):
    library_before = db.query(ClarityCorpus).count()
    summary, _ = run(db, 25)
    rows = db.query(MicromodelPractice).filter(MicromodelPractice.batch == "test-batch").all()
    # 1. 25 examples, each decided by the micromodel and graded.
    assert summary["made"] == 25 and summary["errors"] == 0 and len(rows) == 25
    assert all(r.should_have_asked is True and r.missing_questions for r in rows)
    # 2. Practice never goes into the micromodel's example library.
    assert db.query(ClarityCorpus).count() == library_before


def test_prompts_already_practised_are_not_repeated(db):
    # The fake writes the very same 5 prompts every time, whatever the industry.
    async def same_prompts(_db, _industry, _country, n):
        return [{"level": "vague", "text": f"practice test: the same prompt #{i}"} for i in range(5)][:n]

    run(db, 5, same_prompts)
    summary, _ = run(db, 5, same_prompts)
    # The fake writes the same prompts again: none are new, nothing more is made.
    assert db.query(MicromodelPractice).filter(MicromodelPractice.batch == "test-batch").count() == 5
    assert summary["made"] == 5


def test_a_grading_failure_is_kept_as_an_error(db):
    async def broken(_db, _prompt):
        raise RuntimeError("LLM down")

    fake = FakeLLM()
    with patch.object(practice_examples, "_write_prompts", fake.write), \
         patch.object(question_grader, "_ask_llm", broken), \
         patch("decision_engine.clarity_engine._generate_embedding", return_value=[0.0] * 384):
        summary = asyncio.run(practice_examples.run_practice(db, 3, batch="test-batch"))
    assert summary["errors"] == 3 and summary["graded"] == 0


def test_practice_and_wrong_questions_reach_the_training_files(db):
    # 1. A practice example where one question was useful and one not needed.
    from decision_engine.training_data import export_jsonl, training_summary
    db.add(MicromodelPractice(
        batch="test-batch", prompt="practice test: my bakery sales fell", should_have_asked=True,
        micromodel_asked=True, micromodel_questions=["What do you sell?", "Where is your bakery?"],
        question_verdicts=[{"question": "When did sales fall?", "verdict": "useful", "reason": "timing"},
                           {"question": "What do you sell?", "verdict": "already_answered", "reason": "bakery"}],
        missing_questions=[{"question": "Did your prices change?", "why": "price"}], agreed=False,
    ))
    db.flush()
    # 2. Questions file: the corrected answer (useful + missing, not the answered one).
    body, _ = export_jsonl(db, "questions")
    line = next(json.loads(x) for x in body.splitlines() if "my bakery sales fell" in x)
    assert json.loads(line["messages"][2]["content"])["questions"] == ["When did sales fall?", "Did your prices change?"]
    # 3. Judging file: the wrong question is kept, labelled as wrong.
    body, _ = export_jsonl(db, "judging")
    verdicts = [json.loads(json.loads(x)["messages"][2]["content"])["verdict"]
                for x in body.splitlines() if "my bakery sales fell" in x]
    assert sorted(verdicts) == ["already_answered", "useful", "useful"]
    assert training_summary(db)["judging"]["examples"] >= 3


def test_regrading_replaces_old_grades_and_keeps_every_example(db):
    """New grading rules: every practice example is graded again. The prompt
    and the micromodel's questions stay; the grade is replaced; a row whose
    decision failed before is decided again; nothing is deleted."""
    # 1. Two old examples: one graded "should ask" by the old rules, one that failed.
    old = MicromodelPractice(batch="old", detail_level="detailed", prompt="regrade test: my bakery sells 40 cakes a week, down from 80",
                             micromodel_asked=True, micromodel_questions=["How many cakes do you sell?"],
                             should_have_asked=True, question_verdicts=[], missing_questions=[{"question": "x"}],
                             agreed=False, model="old")
    failed = MicromodelPractice(batch="old", detail_level="vague", prompt="regrade test: sales are slow", error="LLM timeout")
    db.add_all([old, failed])
    db.commit()
    before = db.query(MicromodelPractice).count()

    # 2. The new grade: a detailed prompt needs no questions.
    async def grade(_db, prompt):
        should = "sales are slow" in prompt
        return json.dumps({"should_have_asked": should, "questions": [], "missing": []}), "new-model"

    with patch.object(question_grader, "_ask_llm", grade), \
         patch("decision_engine.clarity_engine._generate_embedding", return_value=[0.0] * 384):
        summary = asyncio.run(practice_examples.regrade_practice(db, chunk=1))

    # 3. Same rows, new grades; the failed one now has a decision and a grade.
    db.refresh(old)
    db.refresh(failed)
    assert db.query(MicromodelPractice).count() == before
    assert old.should_have_asked is False and old.model == "new-model" and old.missing_questions == []
    assert old.micromodel_questions == ["How many cakes do you sell?"] and old.agreed is False
    assert failed.error is None and failed.micromodel_asked is not None and failed.should_have_asked is True
    # 4. The summary shows the grader's ask rate by detail level.
    assert summary["should_ask_pct_by_detail"]["detailed"] < 100
