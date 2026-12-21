"""
The LLM grades the micromodel's questions in every finished check-up.

The micromodel (clarity_engine.py) decides, before a check-up, whether to ask
the founder up to 3 clarifying questions. The LLM never writes those
questions. After the check-up's diagnosis is saved, it GRADES them:

  - should the micromodel have asked at all?
  - each question: useful, not needed, or already answered in the prompt?
  - what important question was missing (at most 3)?
  - did the founder's answers change the diagnosis?

HOW THE MICROMODEL LEARNS FROM A GRADE
  1. The grade is saved (clarity_grades), for the admin's Micromodel page.
  2. A corrected example is saved for the micromodel to copy next time
     (a clarity_corpus row, source 'llm_teacher', so every existing rule for
     trusted examples, the person check and the learning stats apply):
       - ask / don't ask: what the grade says it should have done
       - questions: the ones graded useful, plus the missing ones
     Questions graded "not needed" or "already answered" are left out, so
     they stop being asked for similar prompts.
  3. The decision is marked as checked (teacher_reviewed_at, teacher_agreed),
     so the 3-hourly teacher (clarity_teacher.py) doesn't pay to check it
     again. A founder's answered check-up the grade disagrees with is no
     longer copied (FOUNDER_TRUSTED_SQL needs teacher_agreed not False).

Runs in the background (schedule_grade), so the founder never waits for it.
One small call to the fast model per check-up. Turn it off with the
environment variable MICROMODEL_GRADING=off.
"""
import asyncio
import json
import logging
import os
import time
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from database.pg_models import BusinessAnalysis, ClarityCorpus, ClarityGrade
from decision_engine.text_cleanup import as_bool

logger = logging.getLogger(__name__)

# The most questions an example may have (same as the micromodel).
MAX_QUESTIONS = 3
VERDICTS = {"useful", "not_needed", "already_answered"}

# Background tasks still running (kept so Python doesn't drop them early).
_running: set[asyncio.Task] = set()


def grading_enabled() -> bool:
    """False when MICROMODEL_GRADING=off (an instant off switch)."""
    return os.getenv("MICROMODEL_GRADING", "on").strip().lower() not in {"off", "0", "false", "no"}


def _as_obj(value: Any, default: Any) -> Any:
    """A JSON column, whether it was saved as JSON or as a JSON string."""
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def _diagnosis_summary(analysis: Optional[BusinessAnalysis]) -> str:
    """The diagnosis in a few lines: the main problem and the plan titles."""
    if not analysis:
        return "(no diagnosis saved)"
    bottleneck = _as_obj(analysis.primary_bottleneck, {}) or {}
    plans = _as_obj(analysis.action_plans, []) or []
    lines = [f"Main problem: {bottleneck.get('title', '')}. {str(bottleneck.get('description', ''))[:400]}"]
    lines += [f"Plan {i + 1}: {p.get('title', '')}" for i, p in enumerate(plans[:5]) if isinstance(p, dict)]
    return "\n".join(lines)


def build_prompt(submission: str, questions: list[str], answers: list[dict], outcome: Optional[str],
                 diagnosis: str) -> str:
    """The grading prompt for one check-up."""
    # 1. What the micromodel asked, and what the founder said back.
    if questions:
        answer_by_q = {a.get("question"): a.get("answer") for a in answers or []}
        asked = "\n".join(
            f"{i + 1}. {q}\n   Founder's answer: {answer_by_q.get(q) or ('(skipped)' if outcome == 'skipped' else '(none)')}"
            for i, q in enumerate(questions)
        )
    else:
        asked = "(it asked nothing and went straight to the diagnosis)"
    # 2. The task.
    return f"""You are checking the work of a small model that decides whether to ask a founder clarifying questions before a business check-up. You do NOT write questions for founders; you grade what the model did, so it can learn.

THE FOUNDER'S PROMPT: "{submission}"

THE MODEL'S QUESTIONS:
{asked}

THE DIAGNOSIS THE CHECK-UP GAVE:
{diagnosis}

Grade it:
1. should_have_asked: the DEFAULT IS FALSE. Every question slows the founder down, so the check-up should go straight to the diagnosis whenever it can.
   - FALSE when the prompt says what the business sells or does AND what the problem is, with at least one concrete detail (a number, a constraint, or something already tried). Such a prompt can be diagnosed as it is, even if more detail would sharpen the advice.
   - TRUE only when, without asking, the diagnosis would likely be wrong or generic: the prompt doesn't say what the business sells or does, or the problem is too vague to pick a cause ("sales are low", "help me grow", "I'm stuck").
   "More detail would help" is NOT a reason to ask; a consultant can always think of more questions.
2. For EACH of the model's questions: "useful" (a real answer changes the advice), "not_needed" (it would not change the advice), or "already_answered" (the prompt already says it). Copy each question exactly.
3. missing: ONLY when should_have_asked is true, the questions the model left out whose answer would change the diagnosis (at most 3, each answerable in one sentence or a number). Usually empty: if the model's questions already cover the key gap, list none. Always empty when should_have_asked is false.
4. answers_changed_diagnosis: true if the founder's answers clearly shaped the diagnosis, false if not, null if there were no answers.

Return JSON only (should_have_asked is true or false):
{{"should_have_asked": false, "questions": [{{"question": "...", "verdict": "useful", "reason": "one short sentence"}}], "missing": [], "answers_changed_diagnosis": null, "note": "one sentence on the model's biggest mistake, or 'good call'"}}"""


def parse_grade(raw: str, asked: list[str]) -> dict:
    """The LLM's answer as a clean grade. Unknown verdicts count as
    "not_needed"; questions it graded that weren't asked are ignored."""
    # 1. The JSON (with or without ``` fences).
    text_in = raw.strip()
    if "```" in text_in:
        text_in = text_in.split("```")[1].removeprefix("json").strip()
    data = json.loads(text_in)
    # 2. One verdict per asked question, in the order they were asked.
    by_q = {}
    for item in data.get("questions") or []:
        if isinstance(item, dict) and item.get("question"):
            by_q[" ".join(str(item["question"]).lower().split())] = item
    verdicts = []
    for q in asked:
        item = by_q.get(" ".join(q.lower().split()), {})
        verdict = item.get("verdict") if item.get("verdict") in VERDICTS else ("useful" if not item else "not_needed")
        verdicts.append({"question": q, "verdict": verdict, "reason": str(item.get("reason") or "")[:300]})
    # 3. The missing questions (at most 3, no repeats of asked ones).
    asked_keys = {" ".join(q.lower().split()) for q in asked}
    missing = []
    for item in data.get("missing") or []:
        q = (item.get("question") if isinstance(item, dict) else str(item or "")).strip()
        if q and " ".join(q.lower().split()) not in asked_keys:
            missing.append({"question": q[:300], "why": str(item.get("why") if isinstance(item, dict) else "")[:300]})
    changed = data.get("answers_changed_diagnosis")
    # Read strictly: the text "false" must count as no (see text_cleanup.as_bool).
    should_ask = as_bool(data.get("should_have_asked"))
    # 4. No questions were needed: nothing can be missing.
    if not should_ask:
        missing = []
    return {
        "should_have_asked": should_ask,
        "verdicts": verdicts,
        "missing": missing[:MAX_QUESTIONS],
        "answers_changed_diagnosis": changed if isinstance(changed, bool) else None,
        "note": str(data.get("note") or "")[:500],
    }


def corrected_questions(grade: dict) -> list[str]:
    """The questions the micromodel SHOULD have asked: the useful ones it
    asked, then the missing ones, at most 3. Empty if it shouldn't ask."""
    if not grade["should_have_asked"]:
        return []
    keep = [v["question"] for v in grade["verdicts"] if v["verdict"] == "useful"]
    keep += [m["question"] for m in grade["missing"]]
    return keep[:MAX_QUESTIONS]


def micromodel_was_right(asked: bool, grade: dict) -> bool:
    """Right when it made the same ask/don't-ask call and every question it
    asked was useful. A question the grader would have ADDED doesn't make it
    wrong (the grader can always think of one more); those still go into the
    corrected example, so the micromodel learns them anyway."""
    # 1. The ask / don't-ask call.
    if asked != grade["should_have_asked"]:
        return False
    # 2. Every question it asked earned its place.
    return all(v["verdict"] == "useful" for v in grade["verdicts"])


async def _ask_llm(db: Session, prompt: str) -> tuple[str, str]:
    """One call to the fast model. Returns (answer text, model name)."""
    from decision_engine.agentic_analyzer import create_analyzer

    analyzer = create_analyzer(db)
    response = await analyzer._llm(
        model=analyzer.fast_model,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.1,
        max_tokens=700,
    )
    return response.choices[0].message.content or "", analyzer.fast_model


def _save_example(db: Session, row: ClarityCorpus, questions: list[str], agreed: bool) -> Optional[int]:
    """Save the corrected decision as a trusted example (unless the LLM
    already has one for this exact prompt). Returns its id."""
    from decision_engine.clarity_engine import _generate_embedding
    from decision_engine.clarity_reasoner import classify_question

    # 1. One LLM example per prompt is enough.
    existing = db.execute(text("""
        SELECT id FROM clarity_corpus
        WHERE source IN ('llm_seed', 'llm_teacher') AND lower(submission_text) = lower(:t) LIMIT 1
    """), {"t": row.submission_text}).first()
    if existing:
        return None
    # 2. The example, in the same shape as the teacher's.
    items = [{"id": f"q{i + 1}", "question": q, "gap_type": classify_question(q)} for i, q in enumerate(questions)]
    example = ClarityCorpus(
        submission_text=row.submission_text,
        needs_clarification=bool(items),
        gap_types=[q["gap_type"] for q in items],
        questions=items,
        source="llm_teacher",
        reasoning={"from_grade_of": row.id, "micromodel_agreed": agreed},
    )
    db.add(example)
    db.flush()
    # 3. Its meaning (embedding), so similar prompts find it.
    embedding = _generate_embedding(row.submission_text)
    db.execute(
        text("UPDATE clarity_corpus SET embedding = CAST(:emb AS vector) WHERE id = :id"),
        {"emb": f"[{','.join(map(str, embedding))}]", "id": example.id},
    )
    return example.id


async def grade_checkup(db: Session, corpus_id: int, analysis_id: Optional[int]) -> Optional[ClarityGrade]:
    """Grade one check-up's micromodel decision and learn from it. Returns
    the saved grade (None if there was nothing to grade). Never raises: a
    failure is saved on the grade as `error`."""
    # 1. The decision: only live ones, and each only once.
    row = db.get(ClarityCorpus, corpus_id)
    if not row or row.source != "live":
        return None
    if db.query(ClarityGrade).filter(ClarityGrade.corpus_id == corpus_id).first():
        return None
    analysis = db.get(BusinessAnalysis, analysis_id) if analysis_id else None
    asked_list = [q.get("question") for q in (_as_obj(row.questions, []) or [])
                  if isinstance(q, dict) and q.get("question")]
    asked = bool(row.needs_clarification and asked_list)
    grade_row = ClarityGrade(corpus_id=corpus_id, analysis_id=analysis_id, micromodel_asked=asked)
    started = time.monotonic()

    try:
        # 2. Ask the LLM for its grade.
        prompt = build_prompt(row.submission_text, asked_list, _as_obj(row.answers, []) or [], row.outcome,
                              _diagnosis_summary(analysis))
        raw, model = await _ask_llm(db, prompt)
        grade = parse_grade(raw, asked_list)
        agreed = micromodel_was_right(asked, grade)

        # 3. Save the grade.
        grade_row.model = model
        grade_row.should_have_asked = grade["should_have_asked"]
        grade_row.question_verdicts = grade["verdicts"]
        grade_row.missing_questions = grade["missing"]
        grade_row.answers_changed_diagnosis = grade["answers_changed_diagnosis"] if asked else None
        grade_row.agreed = agreed
        grade_row.note = grade["note"]

        # 4. Learn: the corrected example, and the decision marked as checked.
        grade_row.example_id = _save_example(db, row, corrected_questions(grade), agreed)
        db.execute(text("""
            UPDATE clarity_corpus SET teacher_reviewed_at = now(), teacher_agreed = :agreed WHERE id = :id
        """), {"agreed": agreed, "id": corpus_id})
    except Exception as e:
        # A failed grade is kept (with its error) so it isn't retried forever;
        # the 3-hourly teacher still checks this decision as before.
        db.rollback()
        grade_row = ClarityGrade(corpus_id=corpus_id, analysis_id=analysis_id, micromodel_asked=asked,
                                 error=str(e)[:2000])
        logger.warning(f"[question-grader] grading corpus {corpus_id} failed: {e}")

    grade_row.duration_ms = int((time.monotonic() - started) * 1000)
    db.add(grade_row)
    db.commit()
    logger.info(f"[question-grader] corpus {corpus_id}: agreed={grade_row.agreed} "
                f"should_ask={grade_row.should_have_asked} error={bool(grade_row.error)}")
    return grade_row


async def _grade_in_background(corpus_id: int, analysis_id: Optional[int]) -> None:
    """grade_checkup with its own database session (the request's is closed)."""
    from database.pg_connections import SessionLocal

    db = SessionLocal()
    try:
        await grade_checkup(db, corpus_id, analysis_id)
    except Exception as e:
        logger.warning(f"[question-grader] background grade for corpus {corpus_id} failed: {e}")
    finally:
        db.close()


def schedule_grade(corpus_id: Optional[int], analysis_id: Optional[int]) -> None:
    """Grade this check-up in the background (called once its diagnosis is
    saved). Does nothing without a micromodel decision, or when switched off."""
    # 1. Nothing to grade, or grading is off.
    if not corpus_id or not analysis_id or not grading_enabled():
        return
    # 2. Start it without waiting for it.
    try:
        task = asyncio.get_running_loop().create_task(_grade_in_background(corpus_id, analysis_id))
    except RuntimeError:
        return  # no event loop (e.g. a plain script): skip
    _running.add(task)
    task.add_done_callback(_running.discard)
