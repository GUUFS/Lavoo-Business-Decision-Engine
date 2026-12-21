"""
Training data for a Lavoo model of our own.

The micromodel learns today by memory: trusted examples it copies or
borrows from (clarity_engine). To go further, toward a business model that
answers without calling the outside LLM, we fine-tune an open model on
what the outside LLM and our users have already taught us (distillation).
This module turns that knowledge into fine-tuning files, in the chat JSONL
format most fine-tuning tools accept (one {"messages": [...]} per line):

  questions: a checkup prompt -> the clarifying questions to ask (or none).
             From trusted examples: the LLM's own answers (llm_seed,
             llm_teacher) and live decisions users answered that the LLM
             teacher didn't overrule.
  checkups:  a checkup prompt -> the full checkup the LLM wrote
             (bottleneck, constraints, what to stop, plans, roadmap).
  judging:   a prompt and ONE question -> is it useful, not needed, or
             already answered in the prompt (and why). From every LLM grade
             (question_grader.py, practice_examples.py), so the questions
             the micromodel got WRONG teach too, not only the right ones.

The questions dataset also includes the practice examples
(practice_examples.py): the LLM's graded, corrected answer for each.

training_summary tells the admin how many examples each has and how far
each is from a size worth fine-tuning on.
"""
import json

from sqlalchemy import text
from sqlalchemy.orm import Session

# The instruction each example starts with (the fine-tuned model is given
# the same one when it is used).
QUESTIONS_SYSTEM = (
    "You are Lavoo's checkup assistant. Read a founder's business prompt and decide whether it is clear "
    "enough to analyse. If not, ask the few short questions that would make it clear. Reply with JSON: "
    '{"needs_clarification": true|false, "questions": ["..."]}.'
)
JUDGING_SYSTEM = (
    "You are Lavoo's checkup assistant. Given a founder's business prompt and one clarifying question, "
    "judge the question: \"useful\" (a real answer would change the advice), \"not_needed\" (it would not), "
    "or \"already_answered\" (the prompt already says it). Reply with JSON: "
    '{"verdict": "useful|not_needed|already_answered", "reason": "..."}.'
)
CHECKUPS_SYSTEM = (
    "You are Lavoo, a business decision engine. Read a founder's business prompt and reply with JSON: the "
    "primary bottleneck, the secondary constraints, what to stop doing, the strategic priority, the action "
    "plans and the execution roadmap."
)

# Rough sizes worth fine-tuning on (rules of thumb for a LoRA fine-tune of
# a 7-8B open model; more, and more varied, is better).
TARGETS = {"questions": 1000, "checkups": 2000, "judging": 2000}

# Trusted question examples the LLM teacher didn't overrule, newest first,
# one per distinct prompt. LLM answers a person marked 'wrong' are left out,
# and so are founder answers answer_trust.py didn't trust (junk, over the limit).
_QUESTIONS_SQL = """
    SELECT DISTINCT ON (lower(trim(submission_text)))
           submission_text, needs_clarification, questions
    FROM clarity_corpus
    WHERE ((source IN ('llm_seed', 'llm_teacher') AND COALESCE(person_verdict, '') <> 'wrong'
            AND NOT EXISTS (SELECT 1 FROM clarity_corpus test_src JOIN users test_user
                            ON test_user.id = test_src.user_id WHERE test_user.is_test_account
                            AND test_src.id::text = (clarity_corpus.reasoning::jsonb ->> 'from_grade_of')))
           OR (source = 'live' AND outcome = 'answered' AND teacher_agreed IS NOT FALSE
               AND answer_trusted IS NOT FALSE
               -- team accounts marked as tests never become training examples
               AND (user_id IS NULL OR user_id NOT IN (SELECT id FROM users WHERE is_test_account))))
      AND length(trim(submission_text)) > 0
    ORDER BY lower(trim(submission_text)),
             (source IN ('llm_seed', 'llm_teacher')) DESC, created_at DESC
"""

# Graded practice examples (the LLM's corrected answer for each).
_PRACTICE_SQL = """
    SELECT prompt, should_have_asked, question_verdicts, missing_questions
    FROM micromodel_practice
    WHERE error IS NULL AND should_have_asked IS NOT NULL AND length(trim(prompt)) > 0
    ORDER BY id
"""

# Every graded question: real check-ups (clarity_grades) and practice.
_GRADES_SQL = """
    SELECT c.submission_text AS prompt, g.question_verdicts, g.missing_questions
    FROM clarity_grades g JOIN clarity_corpus c ON c.id = g.corpus_id
    WHERE g.error IS NULL
    UNION ALL
    SELECT prompt, question_verdicts, missing_questions
    FROM micromodel_practice WHERE error IS NULL
"""

# Finished checkups with a bottleneck and plans.
_CHECKUPS_SQL = """
    SELECT business_goal, primary_bottleneck, secondary_constraints, what_to_stop,
           strategic_priority, action_plans, execution_roadmap
    FROM business_analyses
    WHERE primary_bottleneck IS NOT NULL AND action_plans IS NOT NULL
      AND length(trim(business_goal)) > 0
    ORDER BY id DESC
"""


def _question_texts(questions) -> list[str]:
    """Just the question wording, from either stored shape."""
    out = []
    for q in questions or []:
        text_ = q.get("question") if isinstance(q, dict) else q
        if isinstance(text_, str) and text_.strip():
            out.append(text_.strip())
    return out


def _example(system: str, prompt: str, answer: dict) -> str:
    """One JSONL line: system, user prompt, assistant JSON answer."""
    return json.dumps({"messages": [
        {"role": "system", "content": system},
        {"role": "user", "content": prompt.strip()},
        {"role": "assistant", "content": json.dumps(answer, ensure_ascii=False)},
    ]}, ensure_ascii=False)


def question_examples(db: Session) -> list[str]:
    """The questions dataset, one JSONL line per prompt."""
    lines = []
    for row in db.execute(text(_QUESTIONS_SQL)).mappings():
        # 1. The answer the model should learn to give.
        questions = _question_texts(row["questions"]) if row["needs_clarification"] else []
        answer = {"needs_clarification": bool(row["needs_clarification"]) and bool(questions), "questions": questions}
        # 2. As one chat example.
        lines.append(_example(QUESTIONS_SYSTEM, row["submission_text"], answer))
    # 3. The practice examples: the questions graded useful plus the missing
    #    ones, or none when the LLM says it shouldn't ask.
    for row in db.execute(text(_PRACTICE_SQL)).mappings():
        questions = []
        if row["should_have_asked"]:
            questions = [v["question"] for v in row["question_verdicts"] or [] if v.get("verdict") == "useful"]
            questions += [m["question"] for m in row["missing_questions"] or [] if m.get("question")]
        answer = {"needs_clarification": bool(questions), "questions": questions[:3]}
        lines.append(_example(QUESTIONS_SYSTEM, row["prompt"], answer))
    return lines


def judging_examples(db: Session) -> list[str]:
    """The judging dataset: one line per graded question. The questions the
    LLM graded not needed or already answered are kept here on purpose: they
    teach the model what NOT to ask."""
    lines = []
    for row in db.execute(text(_GRADES_SQL)).mappings():
        # 1. Each question the micromodel asked, with its grade.
        for v in row["question_verdicts"] or []:
            if v.get("question") and v.get("verdict"):
                lines.append(_example(JUDGING_SYSTEM, f"Prompt: {row['prompt']}\nQuestion: {v['question']}",
                                      {"verdict": v["verdict"], "reason": v.get("reason") or ""}))
        # 2. Each question it missed is a useful one.
        for m in row["missing_questions"] or []:
            if m.get("question"):
                lines.append(_example(JUDGING_SYSTEM, f"Prompt: {row['prompt']}\nQuestion: {m['question']}",
                                      {"verdict": "useful", "reason": m.get("why") or ""}))
    return lines


def checkup_examples(db: Session) -> list[str]:
    """The checkups dataset, one JSONL line per finished checkup."""
    lines = []
    for row in db.execute(text(_CHECKUPS_SQL)).mappings():
        # 1. The parts of the checkup the model should learn to write.
        answer = {
            "primary_bottleneck": row["primary_bottleneck"],
            "secondary_constraints": row["secondary_constraints"],
            "what_to_stop": row["what_to_stop"],
            "strategic_priority": row["strategic_priority"],
            "action_plans": row["action_plans"],
            "execution_roadmap": row["execution_roadmap"],
        }
        # 2. As one chat example.
        lines.append(_example(CHECKUPS_SYSTEM, row["business_goal"], answer))
    return lines


def export_jsonl(db: Session, dataset: str) -> tuple[str, int]:
    """(file text, example count) for "questions" or "checkups"."""
    # 1. Pick the dataset.
    if dataset == "checkups":
        lines = checkup_examples(db)
    elif dataset == "questions":
        lines = question_examples(db)
    elif dataset == "judging":
        lines = judging_examples(db)
    else:
        raise ValueError(f"Unknown dataset {dataset!r}: use 'questions', 'checkups' or 'judging'")
    # 2. One example per line.
    return "\n".join(lines) + ("\n" if lines else ""), len(lines)


def training_summary(db: Session) -> dict:
    """Example counts per dataset and progress toward a size worth
    fine-tuning on."""
    # 1. Count each dataset with the same queries the export uses.
    counts = {
        "questions": (db.execute(text(f"SELECT count(*) FROM ({_QUESTIONS_SQL}) q")).scalar() or 0)
                     + (db.execute(text(f"SELECT count(*) FROM ({_PRACTICE_SQL}) p")).scalar() or 0),
        "checkups": db.execute(text(f"SELECT count(*) FROM ({_CHECKUPS_SQL}) c")).scalar() or 0,
        "judging": len(judging_examples(db)),
    }
    # 2. Progress toward each target.
    return {name: {
        "examples": counts[name],
        "target": TARGETS[name],
        "ready": counts[name] >= TARGETS[name],
        "progress_pct": min(100, round(100 * counts[name] / TARGETS[name])),
    } for name in counts}
