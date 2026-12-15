"""
Practice examples for training the micromodel's own model.

Real check-ups are few (about 38 a month), too few to train a model on. So
the LLM makes practice:
  1. It writes realistic founder prompts: many industries and countries,
     from vague one-liners to detailed prompts with numbers.
  2. The micromodel decides on each prompt, exactly as it would in a real
     check-up (clarity_engine.decide), but nothing is saved to its example
     library and no founder ever sees it.
  3. The LLM grades that decision the same way it grades real check-ups
     (question_grader.py): should it have asked, was each question useful,
     what was missing.
Each graded prompt is saved in micromodel_practice. Training
(micromodel_training.py) uses these AND the real graded check-ups, both the
good questions (what to ask) and the bad ones (what not to ask).

Started from the admin Micromodel page (POST /api/business/clarify/practice);
runs in the background. About $0.35 per 1,000 examples on the fast model.
"""
import asyncio
import json
import logging
import random
from datetime import UTC, datetime
from typing import Optional

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from database.pg_models import MicromodelPractice

logger = logging.getLogger(__name__)

PROMPTS_PER_CALL = 20      # prompts the LLM writes in one call
GRADES_AT_ONCE = 5         # grading calls running at the same time
MAX_PER_RUN = 2000         # the most one run may make

# The kinds of business the practice covers.
INDUSTRIES = [
    "restaurant", "bakery", "fashion boutique", "online clothing store", "hair salon", "barbershop",
    "beauty and skincare brand", "gym and fitness studio", "personal trainer", "dental clinic",
    "private medical clinic", "pharmacy", "logistics and delivery", "car repair workshop", "car dealership",
    "real estate agency", "property management", "construction company", "interior design studio",
    "cleaning service", "laundry service", "event planning", "wedding photography", "music school",
    "private school", "online course creator", "tutoring service", "software as a service startup",
    "mobile app startup", "web design agency", "digital marketing agency", "recruitment agency",
    "accounting firm", "law firm", "insurance broker", "travel agency", "hotel and short-let apartments",
    "farm and agribusiness", "food processing and packaging", "supermarket", "electronics shop",
    "furniture maker", "printing press", "church or ministry", "non-profit organisation",
    "coffee shop", "catering business", "e-commerce marketplace seller", "solar energy installer",
    "fintech startup", "podcast and media creator", "handmade crafts seller", "pet care business",
]
# Where the business is (and so its currency).
COUNTRIES = ["Nigeria", "United Kingdom", "United States", "Kenya", "Ghana", "South Africa", "Canada", "India"]

_state: dict = {"running": False, "batch": None, "target": 0, "error": None}


def _writer_prompt(industry: str, country: str, n: int) -> str:
    """The instruction for the LLM to write `n` founder prompts."""
    return f"""Write {n} different, realistic messages that a founder of a {industry} in {country} might type into a business check-up tool that diagnoses their biggest problem.

Mix them:
- about a third VAGUE: one short line, missing what they sell or any number ("sales are slow and I'm stressed")
- about a third SOME DETAIL: what they sell and the problem, but few or no numbers
- about a third DETAILED: what they sell, how, real numbers in the local currency, and what they already tried

Vary the problem (sales, customers, cash flow, staff, pricing, marketing, operations, growth), the tone (calm, frustrated, rushed) and the writing (some with typos or local expressions). Write them as the founder, in first person. No names of real people.

Return JSON only:
{{"prompts": [{{"level": "vague", "text": "..."}}, {{"level": "some_detail", "text": "..."}}, {{"level": "detailed", "text": "..."}}]}}"""


def _parse_prompts(raw: str) -> list[dict]:
    """The LLM's prompts as [{"level", "text"}] (bad items skipped)."""
    text_in = raw.strip()
    if "```" in text_in:
        text_in = text_in.split("```")[1].removeprefix("json").strip()
    items = json.loads(text_in).get("prompts") or []
    out = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("text"), str) and len(item["text"].strip()) >= 8:
            level = item.get("level") if item.get("level") in {"vague", "some_detail", "detailed"} else None
            out.append({"level": level, "text": item["text"].strip()[:2000]})
    return out


async def _write_prompts(db: Session, industry: str, country: str, n: int) -> list[dict]:
    """Ask the LLM for `n` founder prompts (temperature high, for variety)."""
    from decision_engine.agentic_analyzer import create_analyzer

    analyzer = create_analyzer(db)
    response = await analyzer._llm(
        model=analyzer.fast_model,
        messages=[{"role": "user", "content": _writer_prompt(industry, country, n)}],
        temperature=0.9,
        max_tokens=3000,
    )
    return _parse_prompts(response.choices[0].message.content or "")


async def practise_one(db: Session, batch: str, industry: str, country: str, level: Optional[str],
                       prompt: str, gate: asyncio.Semaphore) -> MicromodelPractice:
    """The micromodel decides on one prompt and the LLM grades it. Returns
    the row (not yet committed). A failure is kept as `error`."""
    from decision_engine import question_grader
    from decision_engine.clarity_engine import decide

    row = MicromodelPractice(batch=batch, industry=industry, country=country, detail_level=level, prompt=prompt)
    try:
        # 1. The micromodel's decision (not saved, nobody sees it).
        decision = decide(prompt, db, exclude_same_prompt=True)
        asked = [q.get("question") for q in decision.get("questions") or [] if isinstance(q, dict) and q.get("question")]
        row.micromodel_asked = bool(decision.get("needs_clarification") and asked)
        row.micromodel_questions = asked
        # 2. The LLM's grade (a few at a time).
        grading_prompt = question_grader.build_prompt(
            prompt, asked, [], None, "(practice prompt: no check-up was run, judge from the prompt alone)")
        async with gate:
            raw, model = await question_grader._ask_llm(db, grading_prompt)
        grade = question_grader.parse_grade(raw, asked)
        row.model = model
        row.should_have_asked = grade["should_have_asked"]
        row.question_verdicts = grade["verdicts"]
        row.missing_questions = grade["missing"]
        row.agreed = question_grader.micromodel_was_right(row.micromodel_asked, grade)
    except Exception as e:
        row.error = str(e)[:2000]
    return row


async def run_practice(db: Session, count: int, batch: Optional[str] = None) -> dict:
    """Make up to `count` graded practice examples. Returns the counts."""
    count = max(1, min(count, MAX_PER_RUN))
    batch = batch or datetime.now(UTC).strftime("practice-%Y%m%d-%H%M%S")
    gate = asyncio.Semaphore(GRADES_AT_ONCE)
    made = 0
    seen = {p.lower() for (p,) in db.query(MicromodelPractice.prompt).all()}
    industries = INDUSTRIES[:]
    random.shuffle(industries)
    turn = 0
    nothing_new = 0  # calls in a row that gave no new prompt

    # 1. Keep going round the industries until there are enough (and stop
    #    if the LLM keeps repeating itself, so a run can't spend for nothing).
    while made < count and turn < len(industries) * 4 and nothing_new < 3:
        industry = industries[turn % len(industries)]
        country = COUNTRIES[turn % len(COUNTRIES)]
        turn += 1
        try:
            prompts = await _write_prompts(db, industry, country, min(PROMPTS_PER_CALL, count - made))
        except Exception as e:
            logger.warning(f"[practice] writing prompts for {industry} failed: {e}")
            continue
        # 2. New prompts only.
        fresh = [p for p in prompts if p["text"].lower() not in seen][: count - made]
        nothing_new = 0 if fresh else nothing_new + 1
        seen.update(p["text"].lower() for p in fresh)
        # 3. Decide and grade them, then save.
        rows = await asyncio.gather(*(practise_one(db, batch, industry, country, p["level"], p["text"], gate)
                                      for p in fresh))
        db.add_all(rows)
        db.commit()
        made += len(rows)
        logger.info(f"[practice] {batch}: {made}/{count} ({industry}, {country})")
    return practice_summary(db, batch)


def practice_summary(db: Session, batch: Optional[str] = None) -> dict:
    """How the practice is going: in this run (or all runs) how many were
    made, graded, failed, and how often the micromodel was already right."""
    q = db.query(
        func.count(MicromodelPractice.id),
        func.count(MicromodelPractice.id).filter(MicromodelPractice.error.isnot(None)),
        func.count(MicromodelPractice.id).filter(MicromodelPractice.agreed.is_(True)),
    )
    if batch:
        q = q.filter(MicromodelPractice.batch == batch)
    total, errors, agreed = q.one()
    graded = total - errors
    return {
        "batch": batch, "made": total, "graded": graded, "errors": errors,
        "micromodel_right_pct": round(100 * agreed / graded, 1) if graded else None,
        "all_practice_examples": db.execute(
            text("SELECT count(*) FROM micromodel_practice WHERE error IS NULL")).scalar(),
    }


def practice_status(db: Session) -> dict:
    """The current (or last) run, for the admin page."""
    return {"running": _state["running"], "target": _state["target"], "error": _state["error"],
            **practice_summary(db, _state["batch"])}


async def _run_in_background(count: int, batch: str) -> None:
    """run_practice with its own database session; records when it ends."""
    from database.pg_connections import SessionLocal

    db = SessionLocal()
    try:
        await run_practice(db, count, batch)
    except Exception as e:
        _state["error"] = str(e)[:500]
        logger.error(f"[practice] run {batch} failed: {e}", exc_info=True)
    finally:
        _state["running"] = False
        db.close()


def start_practice(count: int) -> dict:
    """Start a run in the background (one at a time)."""
    # 1. One run at a time.
    if _state["running"]:
        return {"started": False, "reason": "A practice run is already going.", "batch": _state["batch"]}
    # 2. Start it.
    batch = datetime.now(UTC).strftime("practice-%Y%m%d-%H%M%S")
    _state.update({"running": True, "batch": batch, "target": max(1, min(count, MAX_PER_RUN)), "error": None})
    task = asyncio.get_running_loop().create_task(_run_in_background(_state["target"], batch))
    _state["task"] = task  # kept so Python doesn't drop it early
    return {"started": True, "batch": batch, "target": _state["target"]}
