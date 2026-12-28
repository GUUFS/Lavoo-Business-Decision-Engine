# api/routes/business_analyzer.py
"""
Business Analyzer API Routes
Provides AI-powered business analysis with bottleneck identification,
action plans, toolkits, and execution roadmaps.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
from datetime import datetime, timezone
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session
from typing import Optional, List, Dict, Any

from database.pg_connections import get_db
from database.pg_models import BusinessAnalysis, User
from api.routes.auth.login import get_current_user
from api.routes.dependencies import admin_required, subscriber_or_ad_checkup_owner
from api.cache import get_cached, set_cached, delete_cached
from decision_engine.text_cleanup import strip_dashes_deep
from decision_engine.checkup_errors import friendly_checkup_error
from decision_engine.tool_discovery import discover_tools_for_analysis
from decision_engine.checkup_limits import (
    checkup_allowance,
    confirm_checkup,
    release_checkup,
    reserve_checkup,
)

logger = logging.getLogger(__name__)

# Every Decision Engine route is for Pro and Premium subscribers only.
router = APIRouter(
    prefix="/api/business",
    tags=["Business Analyzer"],
    dependencies=[Depends(subscriber_or_ad_checkup_owner)],
)


# =========================================================================
# REQUEST/RESPONSE MODELS
# =========================================================================
class AnalyzeRequest(BaseModel):
    """Request model for business analysis."""
    business_goal: str = Field(
        ...,
        min_length=3,
        max_length=2000,
        description="The business challenge or goal to analyze"
    )


class ClarifyRequest(BaseModel):
    """Request model for POST /clarify."""
    # Kept low on purpose: short, vague prompts should reach the
    # clarifying questions, not be rejected.
    business_goal: str = Field(..., min_length=3, max_length=2000)


class ClarificationAnswer(BaseModel):
    """One question/answer pair from the clarifying-questions step, sent
    back on the actual /analyze(/stream) call so it can be folded into the
    analyzed context."""
    question: str
    answer: str = ""


class BottleneckResponse(BaseModel):
    """Bottleneck data structure."""
    id: int
    title: str
    description: str
    priority: str  # HIGH, MEDIUM, LOW
    impact: str


class StrategyResponse(BaseModel):
    """Strategy/action plan data structure."""
    id: int
    bottleneckId: int
    title: str
    description: str
    features: List[str] = []


class AIToolResponse(BaseModel):
    """AI tool recommendation data structure."""
    id: int
    bottleneckId: int
    title: str
    description: str
    price: str
    rating: str
    features: List[str] = []
    pros: List[str] = []
    cons: List[str] = []
    website: str


class AnalysisResponse(BaseModel):
    """Full analysis response matching frontend expectations."""
    analysis_id: int
    business_goal: str
    objective: str
    bottlenecks: List[Dict[str, Any]]
    business_strategies: List[Dict[str, Any]]
    ai_tools: List[Dict[str, Any]]
    roadmap: List[Dict[str, Any]]
    ai_confidence_score: int
    created_at: str
    key_evidence: Optional[List[Dict[str, Any]]] = []
    assumptions: Optional[List[str]] = []
    reasoning_trace: Optional[List[str]] = []


# =========================================================================
# HELPER FUNCTIONS
# =========================================================================
def get_user_id(current_user) -> int:
    """Extract user ID from current_user (handles dict or object)."""
    if isinstance(current_user, dict):
        # Extract id robustly from diverse token payload formats
        user_id = current_user.get("id") or current_user.get("user_id") or current_user.get("sub")
        if not user_id and "user" in current_user:
            user_data = current_user["user"]
            if isinstance(user_data, dict):
                return user_data.get("id") or user_data.get("user_id")
            elif hasattr(user_data, 'id'):
                return user_data.id
        return user_id
    return current_user.id


def _merge_clarifications_into_goal(business_goal: str, clarifications_raw) -> str:
    """Folds the clarifying-questions step's Q&A into the text that
    actually gets analyzed — same "[Additional Context]" append pattern
    already used for uploaded-file content just above this call site, so
    the full pipeline sees one combined prompt with no code change needed
    downstream. Unanswered questions (skipped by the user) are left out
    rather than sent through as blank answers.
    """
    if not clarifications_raw:
        return business_goal
    try:
        pairs = [ClarificationAnswer(**c) if not isinstance(c, ClarificationAnswer) else c for c in clarifications_raw]
    except Exception:
        return business_goal
    qa_lines = [f"Q: {c.question}\nA: {c.answer}" for c in pairs if c.question and c.answer and c.answer.strip()]
    if not qa_lines:
        return business_goal
    qa_text = "\n\n".join(qa_lines)
    return f"{business_goal}\n\n[Clarifying Questions & Answers]:\n{qa_text}".strip()


def _has_answers(clarifications_raw) -> bool:
    """True when at least one clarifying question got a non-empty answer."""
    for c in clarifications_raw or []:
        answer = c.get("answer") if isinstance(c, dict) else getattr(c, "answer", "")
        if (answer or "").strip():
            return True
    return False


# The three tap questions and the answers the page offers (prompt pack 3.5,
# Step 1b and Part 8). Anything else is dropped, so OWNER NOTES only ever
# holds an answer exactly as shown on screen.
TAP_CHOICES = {
    "running": ("Not started yet", "Under 1 year", "1 to 3 years", "Over 3 years"),
    "team": ("Just me", "Me and 1 to 3 people", "A team of 4 or more"),
    "customers": ("Nigeria", "United Kingdom", "United States", "Another country", "More than one country"),
}


def _clean_tap_answers(raw) -> Optional[Dict[str, str]]:
    """The tap answers the page sent, kept only when they are one of the
    offered choices. None when nothing valid was sent (skipped)."""
    # 1. Only a dict of the three questions counts.
    if not isinstance(raw, dict):
        return None
    # 2. Keep each answer that matches a choice on screen.
    out = {key: str(raw.get(key)).strip() for key, choices in TAP_CHOICES.items()
           if str(raw.get(key) or "").strip() in choices}
    return out or None


def parse_json_field(field_value, default=None):
    """Safely parse JSON field from database."""
    if field_value is None:
        return default if default is not None else []

    if isinstance(field_value, (list, dict)):
        return field_value

    if isinstance(field_value, str):
        try:
            return json.loads(field_value)
        except json.JSONDecodeError:
            return default if default is not None else []

    return default if default is not None else []


def format_analysis_for_frontend(analysis: BusinessAnalysis) -> Dict[str, Any]:
    """Transform database analysis to frontend format (NEW SCHEMA ONLY)."""

    # Parse new schema fields
    primary_bottleneck = parse_json_field(analysis.primary_bottleneck, {})
    secondary_constraints = parse_json_field(analysis.secondary_constraints, [])
    action_plans = parse_json_field(analysis.action_plans, [])
    recommended_tool_stacks = parse_json_field(analysis.recommended_tool_stacks, [])
    execution_roadmap = parse_json_field(analysis.execution_roadmap, [])
    single_tool_recommendation = parse_json_field(analysis.single_tool_recommendation, None)

    # Remove dashes from older saved analyses too. The user's own prompt
    # (business_goal) is left as they typed it.
    out = strip_dashes_deep({
        "analysis_id": analysis.id,
        "business_goal": analysis.business_goal or "",
        # Primary bottleneck
        "primary_bottleneck": primary_bottleneck,
        # Secondary constraints
        "secondary_constraints": secondary_constraints,
        # Strategic direction
        "what_to_stop": analysis.what_to_stop,
        "strategic_priority": analysis.strategic_priority,
        # Action plans (with toolkits)
        "action_plans": action_plans,
        # Multi-tool automation stacks
        "recommended_tool_stacks": recommended_tool_stacks,
        "total_phases": analysis.total_phases,
        # Execution roadmap
        "estimated_days": analysis.estimated_days,
        "execution_roadmap": execution_roadmap,
        # Additional context
        "exclusions_note": analysis.exclusions_note,
        "motivational_quote": analysis.motivational_quote,
        "voo_insight": getattr(analysis, "voo_insight", None),
        "voo_insight_line": getattr(analysis, "voo_insight_line", None),
        "voo_insight_type": getattr(analysis, "voo_insight_type", None),
        # The version 3.5 check-up (stages and seven Missions); None for older ones.
        "checkup": parse_json_field(getattr(analysis, "checkup", None), None),
        # "Based on: what you told us and your page (...)" (empty before Dec 2026)
        "based_on": getattr(analysis, "based_on", None),
        # Recommendation mode (single tool vs automation stack)
        "recommendation_mode": analysis.recommendation_mode or "automation_stack",
        "single_tool_recommendation": single_tool_recommendation,
        # Metadata
        "created_at": analysis.created_at.isoformat() if analysis.created_at else "",
        "ai_model_used": analysis.ai_model_used,
        "ai_confidence_score": analysis.confidence_score or 90
    }) | {"business_goal": analysis.business_goal or ""}
    # An older check-up (no v3.5 "checkup") opens in the new layout too: its
    # problem, what to stop and roadmap fitted into the same shape, worked
    # out here and never saved (decision_engine/legacy_checkup.py).
    if not out.get("checkup"):
        from decision_engine.legacy_checkup import from_legacy
        from decision_engine.voo_study import flatten_roadmap_tasks
        try:
            out["checkup"] = from_legacy(out, flatten_roadmap_tasks(analysis))
        except Exception as e:  # never let the conversion break the result page
            logger.warning(f"[analyzer] could not show analysis {analysis.id} in the new layout: {e}")
            out["checkup"] = None
    return out


# =========================================================================
# BACKGROUND TASKS
# =========================================================================

async def _enrich_stacks_background(
    analysis_id: int,
    raw_stacks: list,
    user_query: str,
    bottleneck_title: str,
) -> None:
    """
    BackgroundTask: LLM-enrich automation stacks after response is sent,
    then persist enriched stacks back to the analysis row.
    """
    from database.pg_connections import SessionLocal
    from decision_engine.agentic_analyzer import create_analyzer

    db = SessionLocal()
    try:
        analyzer = create_analyzer(db)
        enriched = await analyzer._enrich_stacks_with_llm(
            stacks=raw_stacks,
            user_query=user_query,
            primary_bottleneck=bottleneck_title,
        )
        db.execute(
            text("UPDATE business_analyses SET recommended_tool_stacks = :stacks WHERE id = :id"),
            {"stacks": json.dumps(enriched), "id": analysis_id},
        )
        db.commit()
        logger.info(f"Background stack enrichment saved for analysis {analysis_id}")
    except Exception as exc:
        logger.error(
            f"Background stack enrichment failed for analysis {analysis_id}: {exc}",
            exc_info=True,
        )
    finally:
        db.close()


# =========================================================================
# API ENDPOINTS
# =========================================================================
@router.post("/clarify")
def get_clarifying_questions(
    request: ClarifyRequest,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Called right after the user submits their business challenge, BEFORE
    /analyze(/stream) runs — decides whether it's missing anything
    load-bearing and, if so, returns up to 3 short targeted questions.
    needs_clarification=False (the common case for an already-detailed
    prompt) means the frontend should skip straight to analysis with no
    added step.

    Zero-LLM: decision_engine/clarity_engine.py matches the submission
    against a reference corpus by embedding similarity rather than calling
    an LLM live — see that module's docstring. The LLM's judgment is baked
    into the corpus offline (bootstrap + periodic teacher job), not spent
    on every submission.

    The frontend collects answers for whatever questions_text are
    returned, then sends them back as `clarifications` (and the returned
    `corpus_id`) on the actual /analyze(/stream) call, which logs whether
    they were answered or skipped against this exact decision — this
    endpoint does not itself start an analysis.
    """
    user_id = get_user_id(current_user)  # validates auth; raises if not resolvable

    from decision_engine.clarity_engine import get_clarifying_questions
    result = get_clarifying_questions(request.business_goal, db, user_id=user_id)
    return {"success": True, "data": result}


@router.get("/clarify/stats")
def get_clarity_stats(
    days: int = 30,
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: weekly numbers on how the micromodel is doing. The key one is
    how often the LLM agrees with it; that going up means it's improving."""
    from decision_engine.clarity_teacher import clarity_stats
    return {"success": True, "data": clarity_stats(db, days=max(1, min(days, 365)))}


@router.post("/clarify/teach")
async def run_clarity_teacher_now(
    limit: int = 20,
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: run the teacher job now instead of waiting 3 hours.
    Each prompt it checks costs one LLM call."""
    from decision_engine.clarity_teacher import run_teacher_batch
    result = await run_teacher_batch(db, limit=max(1, min(limit, 50)), trigger="manual")
    return {"success": True, "data": result}


@router.post("/clarify/practice")
async def start_micromodel_practice(
    count: int = 1000,
    admin=Depends(admin_required),
):
    """Admin: the LLM writes `count` practice founder prompts, the micromodel
    decides on each, and the LLM grades it (training data for the
    micromodel's own model; decision_engine/practice_examples.py). Runs in
    the background; about $0.35 per 1,000."""
    from decision_engine.practice_examples import start_practice
    return {"success": True, "data": start_practice(count)}


@router.post("/clarify/practice/regrade")
async def regrade_micromodel_practice(
    admin=Depends(admin_required),
):
    """Admin: grade every saved practice example again with the current
    grading rules (the prompts and the micromodel's questions stay, the
    grades are replaced, nothing is deleted). Runs in the background; about
    $0.15 per 1,000. Progress: GET /clarify/practice (mode "regrade")."""
    from decision_engine.practice_examples import start_regrade
    return {"success": True, "data": start_regrade()}


@router.get("/clarify/practice")
def get_micromodel_practice(
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: how the current (or last) practice run is going."""
    from decision_engine.practice_examples import practice_status
    return {"success": True, "data": practice_status(db)}


@router.get("/clarify/learning")
def get_clarity_learning(
    days: int = 7,
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: is the micromodel learning? Trusted examples gained from users'
    answers and from the LLM teacher, how often new prompts use them, and a
    working/broken check on each link of that loop."""
    from decision_engine.clarity_teacher import learning_progress
    return {"success": True, "data": learning_progress(db, days=max(1, min(days, 90)))}


class ExamQuestionRequest(BaseModel):
    """One exam question an admin writes: a prompt and the right answer."""
    prompt: str = Field(..., min_length=1, max_length=4000)
    should_ask: bool
    expected_questions: List[str] = []
    note: Optional[str] = None


class VerdictRequest(BaseModel):
    """A person's verdict on one LLM answer."""
    verdict: str = Field(..., pattern="^(good|wrong)$")
    note: Optional[str] = None


@router.get("/clarify/exam")
def get_micromodel_exam(
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: the weekly exam: its questions, recent results and the latest
    mistakes (decision_engine/micromodel_exam.py)."""
    from decision_engine.micromodel_exam import exam_summary
    return {"success": True, "data": exam_summary(db)}


@router.post("/clarify/exam")
def add_micromodel_exam_question(
    body: ExamQuestionRequest,
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: add an exam question."""
    from decision_engine.micromodel_exam import add_exam_question
    # 1. Save it; a bad one gets a 400 with the reason.
    try:
        question = add_exam_question(db, body.prompt, body.should_ask, body.expected_questions,
                                     body.note, created_by=get_user_id(admin))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "data": {"id": question.id}}


@router.delete("/clarify/exam/{question_id}")
def remove_micromodel_exam_question(
    question_id: int,
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: take a question out of future exams."""
    from decision_engine.micromodel_exam import remove_exam_question
    if not remove_exam_question(db, question_id):
        raise HTTPException(status_code=404, detail="Exam question not found")
    return {"success": True}


@router.post("/clarify/exam/starter")
def add_micromodel_starter_exam(
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: add the 30 starter exam questions that aren't in the exam yet
    (decision_engine/micromodel_exam_starter.py)."""
    from decision_engine.micromodel_exam_starter import add_starter_questions
    return {"success": True, "data": add_starter_questions(db, created_by=get_user_id(admin))}


@router.post("/clarify/exam/run")
def run_micromodel_exam_now(
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: run the exam now (no LLM calls; only the micromodel answers)."""
    from decision_engine.micromodel_exam import run_exam
    return {"success": True, "data": run_exam(db, trigger="manual")}


@router.get("/clarify/llm-answers-to-check")
def get_llm_answers_to_check(
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: this week's LLM answers for a person to mark good or wrong
    (decision_engine/micromodel_person_check.py)."""
    from decision_engine.micromodel_person_check import answers_to_check_this_week, person_check_summary
    return {"success": True, "data": {"answers": answers_to_check_this_week(db), "summary": person_check_summary(db)}}


@router.post("/clarify/llm-answers-to-check/{answer_id}")
def save_llm_answer_verdict(
    answer_id: int,
    body: VerdictRequest,
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: mark one LLM answer good or wrong. Wrong answers are never
    copied by the micromodel or used as training data again."""
    from decision_engine.micromodel_person_check import save_verdict
    if not save_verdict(db, answer_id, body.verdict, get_user_id(admin), body.note):
        raise HTTPException(status_code=404, detail="LLM answer not found")
    return {"success": True}


@router.get("/clarify/history")
def get_clarity_history(
    view: str = "all",
    limit: int = 25,
    offset: int = 0,
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: every prompt the micromodel handled, start to finish: what it
    asked and why, what the user did, what the LLM asked and whether they
    agreed (or why it hasn't checked yet), and what was learned from it.
    view: all | disagreed | agreed | unchecked | answered | skipped | used_learning."""
    from decision_engine.clarity_teacher import decision_history
    return {"success": True, "data": decision_history(
        db, view=view, limit=max(1, min(limit, 100)), offset=max(0, offset))}


@router.get("/clarify/training-data")
def get_clarity_training_data(
    dataset: str = "questions",
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: download what Lavoo has learned as a fine-tuning file (JSONL,
    one chat example per line). dataset=questions: prompt -> the trusted
    clarifying questions; dataset=checkups: prompt -> the full checkup the
    LLM wrote. This is the data a Lavoo model of our own is trained on."""
    from fastapi.responses import Response

    from decision_engine.training_data import export_jsonl
    # 1. Build the file.
    body, count = export_jsonl(db, dataset)
    # 2. Send it as a download, with the example count in a header.
    return Response(content=body, media_type="application/jsonl", headers={
        "Content-Disposition": f'attachment; filename="lavoo-{dataset}-training.jsonl"',
        "X-Example-Count": str(count),
    })


@router.get("/clarify/training-summary")
def get_clarity_training_summary(
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: how many training examples each dataset has, and how far each
    is from the size worth fine-tuning on."""
    from decision_engine.training_data import training_summary
    return {"success": True, "data": training_summary(db)}


@router.get("/tools/discoveries")
def get_tool_discoveries(
    status: str = "all",
    limit: int = 50,
    offset: int = 0,
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: tools analyses suggested that the catalog didn't have, and what
    happened to each (added, already in the catalog, rejected, not found,
    failed), with the reason. status: all | one of those."""
    from decision_engine.tool_discovery import discovery_activity
    return {"success": True, "data": discovery_activity(
        db, status=status, limit=max(1, min(limit, 200)), offset=max(0, offset))}


@router.post("/tools/discover")
async def run_tool_discovery_now(
    limit: int = 10,
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: look up pending and failed tool names now instead of waiting
    for the hourly job. Each name costs 1-2 LLM calls."""
    from decision_engine.tool_discovery import process_pending
    return {"success": True, "data": await process_pending(db, limit=max(1, min(limit, 25)))}


@router.get("/clarify/activity")
def get_clarity_teacher_activity(
    runs: int = 20,
    calls: int = 50,
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin: when the micromodel's teacher last called the LLM, what each
    check found (micromodel vs LLM, agreed or not), and when the next run is."""
    from decision_engine.clarity_teacher import teacher_activity
    return {"success": True, "data": teacher_activity(db, runs=max(1, min(runs, 100)), calls=max(1, min(calls, 200)))}


@router.get("/engine/health")
async def get_engine_health(
    live: bool = False,
    section: str = "engine",
    admin=Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin health checks (decision_engine/health.py), one section a page:
    engine (Engine Health: everything a check-up needs, and the check-up
    log), buildroom (Build Room Health) or integrity (Data Integrity).
    live=true also makes one tiny real LLM call."""
    from decision_engine.health import SECTIONS, run_health_checks
    # 1. Only the three known sections.
    if section not in SECTIONS:
        raise HTTPException(status_code=400, detail=f"section must be one of {', '.join(SECTIONS)}")
    # 2. That section's checks.
    return {"success": True, "data": await run_health_checks(db, live=live, section=section)}


@router.get("/checkups/allowance")
def get_checkup_allowance(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """How many checkups the user has left this week (Pro 1, Premium 2;
    see decision_engine/checkup_limits.py). The app reads this before
    starting a checkup, so a user who has none left is told straight away."""
    user = db.get(User, get_user_id(current_user))
    return {"success": True, "data": checkup_allowance(db, user)}


@router.post("/analyze", response_model=dict)
async def analyze_business_goal(
    request: Request,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Non-streaming analysis endpoint.  Prefer /analyze/stream for production
    since that streams progress while the analysis runs.
    """
    from decision_engine.agentic_analyzer import create_analyzer
    from decision_engine.multimodal.handler import MultimodalHandler

    # The weekly checkup this analysis uses (see checkup_limits). Given back
    # if the analysis fails.
    checkup = None
    try:
        user_id = get_user_id(current_user)
        logger.info(f"🚀 Starting analysis for user {user_id}")

        content_type = request.headers.get("content-type", "")
        business_goal = ""
        files = []
        clarifications = None
        clarity_corpus_id = None

        if "application/json" in content_type:
            body = await request.json()
            business_goal = body.get("business_goal", "")
            clarifications = body.get("clarifications")
            clarity_corpus_id = body.get("clarity_corpus_id")
        elif "multipart/form-data" in content_type:
            form_data = await request.form()
            business_goal = form_data.get("business_goal", "")
            files = form_data.getlist("files")
            raw_clar = form_data.get("clarifications")
            if raw_clar:
                try:
                    clarifications = json.loads(raw_clar)
                except Exception:
                    clarifications = None
            raw_corpus_id = form_data.get("clarity_corpus_id")
            clarity_corpus_id = int(raw_corpus_id) if raw_corpus_id else None
        else:
            raise HTTPException(status_code=400, detail="Invalid Content-Type")

        if clarity_corpus_id:
            from decision_engine.clarity_engine import update_outcome
            update_outcome(db, clarity_corpus_id, clarifications, user_id)

        business_goal = _merge_clarifications_into_goal(business_goal, clarifications)

        from sqlalchemy import desc as _desc
        _goal_str = business_goal or ""
        if _goal_str.strip():
            recent = (
                db.query(BusinessAnalysis)
                .filter(BusinessAnalysis.user_id == user_id, BusinessAnalysis.business_goal == _goal_str)
                .order_by(_desc(BusinessAnalysis.created_at))
                .first()
            )
            if recent:
                logger.info(f"⚡ Returning existing analysis {recent.id} for user {user_id}")
                return {"success": True, "message": "Analysis completed successfully", "data": format_analysis_for_frontend(recent)}

        # No check-up without the person's own words (see the streaming route).
        if len((business_goal or "").split()) < MIN_GOAL_WORDS:
            raise HTTPException(status_code=400, detail="Tell us about your business first: what you sell, who buys it, and what you want to know.")

        # Uses one of this week's checkups; HTTP 429 if none are left.
        checkup = reserve_checkup(db, db.get(User, user_id))

        business_goal = business_goal or ""
        if files:
            # Read the files at the same time, without holding up the server.
            uploads = await _split_uploads(files)
            if uploads:
                business_goal = await _read_uploads(business_goal, uploads)

        if not business_goal:
            raise HTTPException(status_code=400, detail="Could not extract any content from the uploaded files to analyze.")

        from decision_engine.founder_context import build_founder_context
        founder_context = build_founder_context(db, user_id, _has_answers(clarifications))

        analyzer = create_analyzer(db)
        result = await analyzer.analyze(user_query=business_goal, user_id=user_id, founder_context=founder_context)

        logger.info(f"✅ Analysis completed: ID {result['data']['analysis_id']}")
        await delete_cached(f"analyses:user:{user_id}:limit:*")

        _raw_stacks = result["data"].get("recommended_tool_stacks", [])
        _bottleneck_title = result["data"].get("primary_bottleneck", {}).get("title", "")
        if _raw_stacks:
            background_tasks.add_task(
                _enrich_stacks_background,
                analysis_id=result["data"]["analysis_id"],
                raw_stacks=_raw_stacks,
                user_query=business_goal,
                bottleneck_title=_bottleneck_title,
            )
        # Tools the analysis suggested that the catalog doesn't have: look
        # them up and add them (decision_engine/tool_discovery.py).
        background_tasks.add_task(discover_tools_for_analysis, result["data"].get("analysis_id"), result["data"])
        from decision_engine.voo_study import prewarm_voo_study_background
        background_tasks.add_task(
            prewarm_voo_study_background,
            user_id=user_id,
            analysis_id=result["data"].get("analysis_id"),
        )

        confirm_checkup(db, checkup, result["data"].get("analysis_id"))
        # The micromodel's decision for this checkup -> the diagnosis it led to.
        from decision_engine.clarity_engine import link_analysis
        link_analysis(db, clarity_corpus_id, result["data"].get("analysis_id"), user_id)
        # The LLM grades the micromodel's questions in the background (question_grader.py).
        from decision_engine.question_grader import schedule_grade
        schedule_grade(clarity_corpus_id, result["data"].get("analysis_id"))
        return {"success": True, "message": "Analysis completed successfully", "data": result["data"]}

    except HTTPException as e:
        # Keep 400/429 responses as they are (previously turned into 500s).
        release_checkup(db, checkup, error=str(e.detail))
        raise
    except Exception as e:
        release_checkup(db, checkup, error=str(e))
        err_str = str(e)
        if err_str.startswith("UNSAFE_QUERY::"):
            parts = err_str.split("::", 2)
            reason = parts[1] if len(parts) > 1 else "This query cannot be processed."
            try:
                import ast as _ast
                suggestions = _ast.literal_eval(parts[2]) if len(parts) > 2 else []
            except Exception:
                suggestions = []
            raise HTTPException(status_code=422, detail={
                "blocked": True, "reason": reason, "suggestions": suggestions,
                "message": "Our engine can't process this request as described. We're built to help with legitimate business challenges.",
            })
        logger.error(f"❌ Analysis failed: {e}", exc_info=True)
        # Plain words for the person; the real cause is in the log above (checkup_errors.py).
        raise HTTPException(status_code=500, detail=friendly_checkup_error(e))


@router.get("/analyses")
async def get_user_analyses(
    limit: int = 10,
    fresh: bool = False,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Get user's previous business analyses.

    Query Parameters:
    - limit: Maximum number of analyses to return (default: 10)

    Returns list of analyses in frontend format.
    """
    try:
        user_id = get_user_id(current_user)

        # Keyed by limit too — without this, a limit=1 caller (e.g. the
        # decision-engine page's own "check for an existing/just-created
        # analysis" calls, or the home-feed page's preview widget) and a
        # limit=10 caller (the same page's "previous reports" list) shared
        # one cache entry. Whichever request landed first within the 30s TTL
        # decided what every other limit got served for the rest of that
        # window — the actual cause of "sometimes only one analysis shows
        # under the search box" despite the user having several.
        cache_key = f"analyses:user:{user_id}:limit:{limit}"
        # fresh=true (the sidebar's Check-up tab) skips the cache: it must open
        # the check-up run last, even one made a moment ago on another worker
        # whose in-memory cache this one cannot clear.
        cached = None if fresh else await get_cached(cache_key)
        if cached is not None:
            return cached

        logger.info(f"📋 Fetching analyses for user {user_id}, limit={limit}")

        analyses = (
            db.query(BusinessAnalysis)
            .filter(BusinessAnalysis.user_id == user_id)
            .order_by(BusinessAnalysis.created_at.desc())
            .limit(limit)
            .all()
        )

        logger.info(f"Found {len(analyses)} analyses for user {user_id}")

        # Transform to frontend format
        ui_analyses = []
        for analysis in analyses:
            try:
                ui_data = format_analysis_for_frontend(analysis)
                ui_analyses.append(ui_data)
            except Exception as e:
                logger.warning(f"Failed to format analysis {analysis.id}: {e}")
                continue

        response = {
            "success": True,
            "count": len(ui_analyses),
            "data": ui_analyses
        }
        await set_cached(cache_key, response, ttl_seconds=30)
        return response

    except Exception as e:
        logger.error(f"❌ Failed to fetch analyses: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to fetch analyses: {str(e)}"
        )


@router.get("/analyses/{analysis_id}")
def get_analysis_detail(
    analysis_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Get detailed view of a specific analysis.

    Path Parameters:
    - analysis_id: ID of the analysis to retrieve

    Returns complete analysis in frontend format.
    """
    try:
        user_id = get_user_id(current_user)

        analysis = (
            db.query(BusinessAnalysis)
            .filter(
                BusinessAnalysis.id == analysis_id,
                BusinessAnalysis.user_id == user_id
            )
            .first()
        )

        if not analysis:
            raise HTTPException(status_code=404, detail="Analysis not found")

        ui_data = format_analysis_for_frontend(analysis)

        return {
            "success": True,
            "data": ui_data
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Failed to fetch analysis {analysis_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to fetch analysis: {str(e)}"
        )


# ── Uploaded files (pictures and documents) ──────────────────────────────
# Every file a user sends is read, however many there are:
#   - all at the same time, in a thread pool of their own (FILE_READERS), so
#     reading them never holds up the server or waits behind other work;
#   - on the streaming route, after the reply has started (with keep-alives
#     and "Read 3 of 8 files" as each one finishes);
#   - a picture that fails or is too slow is tried again (3 tries, the last
#     one with the slower, more careful vision model); one that still cannot
#     be read is named in the check-up as unreadable, never silently dropped.
# Measured: 8 dense screenshots read together in about 15 s.
IMAGE_ENDINGS = ('.png', '.jpg', '.jpeg', '.gif', '.webp')
# Fewest words of the person's own description before a check-up runs.
MIN_GOAL_WORDS = 3
DOCUMENT_ENDINGS = ('.pdf', '.docx', '.doc', '.xlsx', '.xls', '.csv', '.txt')
# The tries for one picture: (vision model, longest wait in seconds).
# A dense screenshot normally takes 10-15 s on the fast model.
PICTURE_TRIES = (
    ("grok-4-1-fast-non-reasoning", 60),
    ("grok-4-1-fast-non-reasoning", 60),
    ("grok-4-1-fast-reasoning", 150),
)
# A picture still not back after this many seconds gets a second copy of the
# request (the 2nd fast try starts alongside the 1st); whichever answers
# first is used. Most pictures take 10-15 s, so only the slow ones (30 s+)
# cost an extra call.
PICTURE_SECOND_COPY_SECONDS = 25
# Longest wait for one document (read on the server, no model).
DOCUMENT_READ_SECONDS = 60
# Files read at the same time (more wait for a free reader).
FILE_READERS = ThreadPoolExecutor(max_workers=16, thread_name_prefix="file-reader")


async def _split_uploads(files) -> List[tuple]:
    """The uploaded files' bytes as (bytes, lower-case name, "image" or "document");
    files of other kinds are left out."""
    uploads = []
    for file in files:
        file_bytes = await file.read()
        filename = (getattr(file, "filename", "") or "").lower()
        if filename.endswith(IMAGE_ENDINGS):
            uploads.append((file_bytes, filename, "image"))
        elif filename.endswith(DOCUMENT_ENDINGS):
            uploads.append((file_bytes, filename, "document"))
    return uploads


def _uploads_key(uploads: List[tuple]) -> tuple:
    """The same files give the same key (names and sizes), so a repeat
    request with the same text and files is known as the same check-up."""
    return tuple(sorted((name, len(data)) for data, name, _kind in uploads))


async def _read_uploads(business_goal: str, uploads: List[tuple], on_progress=None, raw: bool = False):
    """
    Read every uploaded file and return the goal with what they say added.
    With raw=True, return each file's (kind, result) instead, for Step 2 of
    the version 3.5 prompts (step2_reader.step2_notes).

    All files are read at the same time in FILE_READERS. A picture gets up to
    3 tries (PICTURE_TRIES); a file that still cannot be read is listed as
    unreadable. on_progress(done, total), if given, is awaited each time a
    file is finished, so the page can show "Read 3 of 8 files".
    """
    from decision_engine.multimodal.handler import MultimodalHandler
    handler = MultimodalHandler(use_vision_for_images=True)
    loop = asyncio.get_running_loop()
    done = 0

    async def _in_reader(seconds, work, *args):
        """Run one blocking read in the file readers, with a time limit."""
        return await asyncio.wait_for(loop.run_in_executor(FILE_READERS, work, *args), seconds)

    async def _try_picture(data, name, attempt, model, seconds):
        """One try at one picture: its result, or an error saying why it failed."""
        try:
            result = await _in_reader(seconds, handler.read_picture, data, name, business_goal, model)
        except Exception as exc:  # too slow, or the call itself failed
            raise RuntimeError(f"try {attempt} of {len(PICTURE_TRIES)} failed ({exc!r})") from exc
        if result.get("success") and result.get("text"):
            return result
        raise RuntimeError(f"try {attempt} of {len(PICTURE_TRIES)} failed ({result.get('error') or 'no text'})")

    async def _read_picture(data, name):
        """
        One picture, tried up to 3 times; the result or an 'unreadable' note.

        The next try starts as soon as a try fails. The 2nd try also starts
        if the 1st is still running after PICTURE_SECOND_COPY_SECONDS: both
        then run and the first good answer wins. The last try (the careful
        model) starts only once every earlier try has failed.
        """
        running = set()
        for index, (model, seconds) in enumerate(PICTURE_TRIES):
            # 1. Start this try (earlier ones may still be running).
            running.add(asyncio.create_task(_try_picture(data, name, index + 1, model, seconds)))
            # 2. Only a try with another fast try after it may be joined by a
            #    second copy; otherwise wait for everything still running.
            second_copy_allowed = index < len(PICTURE_TRIES) - 2
            wait_limit = PICTURE_SECOND_COPY_SECONDS if second_copy_allowed else None
            while running:
                finished, running = await asyncio.wait(running, timeout=wait_limit,
                                                       return_when=asyncio.FIRST_COMPLETED)
                # 3. A good answer: use it, and stop the copies still running.
                for task in finished:
                    if task.exception() is None:
                        for other in running:
                            other.cancel()
                        return task.result()
                    logger.warning(f"Picture {name}: {task.exception()}")
                # 4. Still nothing after the wait: start the next try alongside.
                if not finished:
                    break
                # 5. This try failed: move on to the next try.
                if second_copy_allowed:
                    break
        return {"success": False, "unreadable": True, "text": "", "metadata": {"filename": name}}

    async def _read_document(data, name):
        """One document (read on the server); the result or an 'unreadable' note."""
        try:
            result = await _in_reader(DOCUMENT_READ_SECONDS, handler.read_document, data, name)
            if result.get("success") and result.get("text"):
                result.setdefault("metadata", {})["filename"] = name
                return result
            problem = result.get("error") or "no text"
        except Exception as exc:
            problem = repr(exc)
        logger.warning(f"Document {name} could not be read ({problem})")
        return {"success": False, "unreadable": True, "text": "", "metadata": {"filename": name}}

    async def _read_one(data, name, kind):
        """Read one file, then count it as done (and tell the page)."""
        nonlocal done
        result = await (_read_picture(data, name) if kind == "image" else _read_document(data, name))
        done += 1
        if on_progress:
            await on_progress(done, len(uploads))
        return kind, result

    # 1. Every file at the same time; gather keeps the order they were sent in.
    results = await asyncio.gather(*(_read_one(data, name, kind) for data, name, kind in uploads))
    # Version 3.5: Step 2 writes the notes from these (OWNER NOTES).
    if raw:
        return list(results)

    # 2. Put what was found together (unreadable files named, not dropped).
    found = {"images": [], "documents": []}
    for kind, result in results:
        found["images" if kind == "image" else "documents"].append(result)
    if not any(r.get("success") for _kind, r in results):
        return business_goal
    combined = handler._combine_context(business_goal, found)
    return f"{business_goal}\n\n[Additional Context from Uploaded Files]:\n{combined}".strip()


def plan_preview(preview: Dict[str, Any]) -> Dict[str, Any]:
    """
    The small "preview" event for the Decision Engine page, made from the
    analyzer's early preview: the main problem's title and each plan's title
    and first step (the full result, with tools and roadmap, follows).
    """
    # 1. The main problem's title.
    problem = (preview.get("primary_bottleneck") or {}).get("title") or ""
    # 2. Each plan's title and its first "What to do" step.
    plans = []
    for plan in preview.get("action_plans") or []:
        steps = plan.get("what_to_do") or []
        first = steps[0] if steps else ""
        if isinstance(first, dict):  # a step can be {"step": "..."} as well as text
            first = first.get("step") or first.get("text") or ""
        plans.append({"title": plan.get("title") or "", "first_step": str(first)})
    return {"problem": problem, "plans": plans}


# Sent first on every stream: an empty 2 KB comment. Some mobile-network
# proxies hold a reply back until about 2 KB has arrived, which made the
# check-up look stuck on mobile data while it worked on wifi.
STREAM_PADDING = ":" + " " * 2048 + "\n\n"
# "no-transform" asks mobile-network proxies not to compress or rewrite the
# stream (they hold it back to do that).
STREAM_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}

# Logged-in check-ups running now, by (user id, goal text). When the page's
# connection drops (mobile data) and it asks again with the same text, the
# new request waits for the one already running instead of starting a
# second one (and using a second check-up from the weekly allowance).
# Each entry: {"task": the running analysis, "listeners": pages waiting,
# "outcome": the final event once it has one}.
_running_analyses: Dict[tuple, Dict[str, Any]] = {}


@router.post("/analyze/stream")
async def analyze_business_goal_stream(
    request: Request,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    SSE streaming analysis endpoint — production path used by the frontend.
    Emits: progress {pct, msg} | result {data} | error {message} | unsafe {reason, suggestions}

    AsyncOpenAI handles all concurrency natively: every user's analysis runs
    truly in parallel via async I/O. Rate-limit 429s from xAI are retried
    automatically with exponential backoff (max_retries=5 on the client).
    No semaphores, no queues, no rejections.
    """
    from decision_engine.agentic_analyzer import create_analyzer
    from decision_engine.multimodal.handler import MultimodalHandler

    try:
        user_id = get_user_id(current_user)
    except Exception as e:
        raise HTTPException(status_code=401, detail=str(e))

    content_type = request.headers.get("content-type", "")
    business_goal = ""
    files = []
    business_link = None
    clarifications = None
    clarity_corpus_id = None
    tap_answers = None

    try:
        if "application/json" in content_type:
            body = await request.json()
            business_goal = body.get("business_goal", "")
            business_link = body.get("business_link")
            clarifications = body.get("clarifications")
            clarity_corpus_id = body.get("clarity_corpus_id")
            tap_answers = _clean_tap_answers(body.get("tap_answers"))
        elif "multipart/form-data" in content_type:
            form_data = await request.form()
            business_goal = form_data.get("business_goal", "")
            business_link = form_data.get("business_link")
            files = form_data.getlist("files")
            raw_clar = form_data.get("clarifications")
            if raw_clar:
                try:
                    clarifications = json.loads(raw_clar)
                except Exception:
                    clarifications = None
            raw_corpus_id = form_data.get("clarity_corpus_id")
            clarity_corpus_id = int(raw_corpus_id) if raw_corpus_id else None
            raw_tap = form_data.get("tap_answers")
            try:
                tap_answers = _clean_tap_answers(json.loads(raw_tap)) if raw_tap else None
            except Exception:
                tap_answers = None
        else:
            raise HTTPException(status_code=400, detail="Invalid Content-Type")

        if clarity_corpus_id:
            from decision_engine.clarity_engine import update_outcome
            update_outcome(db, clarity_corpus_id, clarifications, user_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to parse request: {e}")

    # No check-up runs until the person has described their business in
    # their own words: files or a link alone are not enough (owner's
    # decision, 7 December 2026). The page checks this too.
    if len((business_goal or "").split()) < MIN_GOAL_WORDS:
        raise HTTPException(status_code=400, detail="Tell us about your business first: what you sell, who buys it, and what you want to know.")
    # The business's own page, if given (a bad address is refused here).
    from decision_engine.business_link import based_on_line, clean_link, link_notes, read_link
    try:
        business_link = clean_link(business_link if isinstance(business_link, str) else None)
    except ValueError as bad_link:
        raise HTTPException(status_code=400, detail=str(bad_link))

    business_goal = _merge_clarifications_into_goal(business_goal, clarifications) or ""

    # Only the files' bytes here (quick). They are read (the slow part) inside
    # the check-up below, after the reply has started and with keep-alives.
    uploads = await _split_uploads(files) if files else []

    if not business_goal and not uploads:
        raise HTTPException(status_code=400, detail="Could not read the uploaded files. Use PNG, JPG, GIF, PDF, Word, Excel, CSV or TXT.")

    from sqlalchemy import desc as _desc
    # The saved result for the same text (with files the saved text includes
    # what the files said, so this only applies without files).
    if business_goal.strip() and not uploads and not business_link:
        recent = (
            db.query(BusinessAnalysis)
            .filter(BusinessAnalysis.user_id == user_id, BusinessAnalysis.business_goal == business_goal)
            .order_by(_desc(BusinessAnalysis.created_at))
            .first()
        )
        if recent:
            async def _cached_stream():
                data = format_analysis_for_frontend(recent)
                yield f"event: progress\ndata: {json.dumps({'pct': 100, 'msg': 'Returning your previous analysis'})}\n\n"
                yield f"event: result\ndata: {json.dumps({'data': data})}\n\n"
            return StreamingResponse(
                _cached_stream(),
                media_type="text/event-stream",
                headers=STREAM_HEADERS,
            )

    # The same check-up is already running (the page lost its connection
    # and asked again): wait for that one and send its result here.
    # Keyed on what the user sent (text + file names and sizes), not on what
    # the files are read as, which can differ from one reading to the next.
    run_key = (user_id, business_goal, _uploads_key(uploads), business_link)
    running = _running_analyses.get(run_key)
    if running and not running["task"].done():
        running["listeners"] += 1

        async def _join_stream():
            """Keep-alives while the earlier run finishes, then its final event."""
            try:
                # 1. The filler, then a line so the page knows it was picked up.
                yield STREAM_PADDING
                yield f"event: progress\ndata: {json.dumps({'pct': 60, 'msg': 'Picking up your check-up where it left off'})}\n\n"
                # 2. Wait for the earlier run, with a keep-alive every 4 seconds.
                while not running["task"].done():
                    await asyncio.wait({running["task"]}, timeout=4.0)
                    if not running["task"].done():
                        yield ": keepalive\n\n"
                # 3. Its result, error or unsafe message (nothing if it was stopped).
                outcome = running.get("outcome")
                if outcome:
                    event_type = outcome["type"]
                    payload = {k: v for k, v in outcome.items() if k != "type"}
                    yield f"event: {event_type}\ndata: {json.dumps(payload)}\n\n"
                else:
                    yield f"event: error\ndata: {json.dumps({'message': 'The check-up was stopped. Please run it again.'})}\n\n"
            finally:
                # This page left too: if nobody is waiting any more, stop the run.
                running["listeners"] -= 1
                if running["listeners"] <= 0 and not running["task"].done():
                    running["task"].cancel()

        return StreamingResponse(_join_stream(), media_type="text/event-stream", headers=STREAM_HEADERS)

    # Uses one of this week's checkups; HTTP 429 if none are left. Given
    # back below if the analysis fails or the user leaves before it ends.
    checkup = reserve_checkup(db, db.get(User, user_id))

    queue: asyncio.Queue = asyncio.Queue()
    # This run, so a repeat request from the same page can wait for it.
    run_entry: Dict[str, Any] = {"task": None, "listeners": 1, "outcome": None}

    async def _finish(item: Dict[str, Any]):
        """Keep the final event for any page that joins, then send it here."""
        run_entry["outcome"] = dict(item)
        await queue.put(item)

    async def _progress_callback(pct: int, msg: str):
        await queue.put({"type": "progress", "pct": pct, "msg": msg})

    async def _preview_callback(preview: Dict[str, Any]):
        """The problem and the plans' first steps, as soon as the plans are
        written: the page shows them while the tools and roadmap finish."""
        await queue.put({"type": "preview", **plan_preview(preview)})

    async def _run_analysis():
        try:
            # 1. Read the business's page and the uploaded files, all at the
            #    same time (the page in its own task, the pictures together).
            link_task = asyncio.create_task(read_link(business_link)) if business_link else None
            if link_task and not uploads:
                await _progress_callback(5, "Reading your page")
            goal = business_goal
            file_results = []
            from decision_engine.step2_reader import quick_model_ask, step2_notes, use_v35
            v35 = use_v35()
            if uploads:
                await _progress_callback(5, f"Reading your {len(uploads)} file{'s' if len(uploads) != 1 else ''}")

                async def _file_read(done, total):
                    """One more file read: show it (5% to 15% while reading)."""
                    await _progress_callback(5 + (10 * done) // total, f"Read {done} of {total} file{'s' if total != 1 else ''}")

                if v35:
                    # Version 3.5: keep each file's result; Step 2 writes the notes below.
                    file_results = await _read_uploads(business_goal, uploads, on_progress=_file_read, raw=True)
                else:
                    goal = await _read_uploads(business_goal, uploads, on_progress=_file_read)
                if not goal.strip():
                    raise ValueError("Could not read anything from the uploaded files. Please add a short description.")

            found_link = await link_task if link_task else None

            # 2. The check-up itself. The page's text goes in the extra notes
            #    (not saved as their goal), with what it was based on.
            from decision_engine.founder_context import build_founder_context
            founder_context = build_founder_context(db, user_id, _has_answers(clarifications))
            analyzer = create_analyzer(db)
            could_not_read = ""
            if v35:
                # Version 3.5, Step 2: one quick read of the page and of each file,
                # all at once, into OWNER NOTES ("Read from their link or files",
                # "Could not be read"). Their own words stay their goal.
                if found_link or file_results:
                    await _progress_callback(15, "Reading what you added")
                notes, could_not_read = await step2_notes(quick_model_ask(analyzer), business_goal,
                                                          found_link, file_results)
            else:
                # The older pipeline adds the page's text to the extra notes itself.
                notes = link_notes(found_link)

            result = await analyzer.analyze(
                user_query=goal,
                user_id=user_id,
                progress_callback=_progress_callback,
                preview_callback=_preview_callback,
                founder_context=founder_context,
                based_on=based_on_line(found_link, len(uploads)),
                tap_answers=tap_answers,
                link_text=notes or "",
                could_not_read=could_not_read,
            )
            _raw_stacks = result["data"].get("recommended_tool_stacks", [])
            _bottleneck_title = result["data"].get("primary_bottleneck", {}).get("title", "")
            if _raw_stacks:
                background_tasks.add_task(
                    _enrich_stacks_background,
                    analysis_id=result["data"]["analysis_id"],
                    raw_stacks=_raw_stacks,
                    user_query=goal,
                    bottleneck_title=_bottleneck_title,
                )
            # Tools the analysis suggested that the catalog doesn't have
            # (decision_engine/tool_discovery.py).
            background_tasks.add_task(discover_tools_for_analysis, result["data"].get("analysis_id"), result["data"])
            from decision_engine.voo_study import prewarm_voo_study_background
            background_tasks.add_task(
                prewarm_voo_study_background,
                user_id=user_id,
                analysis_id=result["data"].get("analysis_id"),
            )
            await delete_cached(f"analyses:user:{user_id}:limit:*")
            confirm_checkup(db, checkup, result["data"].get("analysis_id"))
            # The micromodel's decision for this checkup -> the diagnosis it led to.
            from decision_engine.clarity_engine import link_analysis
            link_analysis(db, clarity_corpus_id, result["data"].get("analysis_id"), user_id)
            # The LLM grades the micromodel's questions in the background (question_grader.py).
            from decision_engine.question_grader import schedule_grade
            schedule_grade(clarity_corpus_id, result["data"].get("analysis_id"))
            await _finish({"type": "result", "data": result["data"]})
        except asyncio.CancelledError:
            # The user left before the analysis finished: don't charge them.
            release_checkup(db, checkup, cancelled=True)
            raise
        except Exception as exc:
            logger.error(f"SSE analysis failed: {exc}", exc_info=True)
            release_checkup(db, checkup, error=str(exc))
            err_str = str(exc)
            if err_str.startswith("UNSAFE_QUERY::"):
                parts = err_str.split("::", 2)
                try:
                    import ast as _ast
                    suggestions = _ast.literal_eval(parts[2]) if len(parts) > 2 else []
                except Exception:
                    suggestions = []
                await _finish({"type": "unsafe", "reason": parts[1] if len(parts) > 1 else "This query cannot be processed.", "suggestions": suggestions})
            else:
                # Plain words, never the AI provider's raw error (e.g. "Error code: 429").
                await _finish({"type": "error", "message": friendly_checkup_error(exc)})
        finally:
            # Finished: a new request with the same text starts fresh (or gets the saved result).
            if _running_analyses.get(run_key) is run_entry:
                _running_analyses.pop(run_key, None)
            await queue.put(None)

    async def _generate():
        """The filler first, then the events, with a keep-alive every 4 seconds."""
        task = asyncio.create_task(_run_analysis())
        run_entry["task"] = task
        _running_analyses[run_key] = run_entry
        try:
            yield STREAM_PADDING
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=4.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    break
                event_type = item.pop("type")
                yield f"event: {event_type}\ndata: {json.dumps(item)}\n\n"
        finally:
            # This page left. Stop the analysis (and give the check-up back)
            # only if no other request from the page is waiting for it.
            run_entry["listeners"] -= 1
            if run_entry["listeners"] <= 0:
                task.cancel()

    return StreamingResponse(
        _generate(),
        media_type="text/event-stream",
        headers=STREAM_HEADERS,
    )


@router.delete("/analyses/{analysis_id}")
def delete_analysis(
    analysis_id: int,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Delete a specific analysis.

    Path Parameters:
    - analysis_id: ID of the analysis to delete
    """
    try:
        user_id = get_user_id(current_user)

        analysis = (
            db.query(BusinessAnalysis)
            .filter(
                BusinessAnalysis.id == analysis_id,
                BusinessAnalysis.user_id == user_id
            )
            .first()
        )

        if not analysis:
            raise HTTPException(status_code=404, detail="Analysis not found")

        db.delete(analysis)
        db.commit()

        logger.info(f"🗑️ Deleted analysis {analysis_id} for user {user_id}")

        return {
            "success": True,
            "message": "Analysis deleted successfully"
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Failed to delete analysis {analysis_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to delete analysis: {str(e)}"
        )
