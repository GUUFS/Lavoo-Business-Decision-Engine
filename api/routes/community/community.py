"""
Community Feature — Channels, Discussions, Events, Leaderboard, Saved Items
"""
import asyncio
import logging
import re
import threading
from typing import Optional, List, Dict, Tuple, Any, Sequence
from datetime import datetime, timezone, timedelta
import json
import os
import hashlib

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy import func, or_, String, text, inspect as sa_inspect

from database.pg_connections import get_db, SessionLocal
from database.pg_models import (
    User,
    CommunityChannel, ChannelMember,
    CommunityDiscussion, DiscussionReply, DiscussionLike, DiscussionBookmark, DiscussionPollVote,
    CommunityEvent, EventRegistration,
    CommunityActivity, SavedItem,
    UserSettings, BusinessAnalysis,
    FounderInsightCard,
    VooAngleLog,
    VooFollowupLog,
    VooCallLog,
    ChopsAward,
)
from api.routes.auth.login import get_current_user
from api.routes.dependencies import admin_required, get_current_user_optional
from decision_engine.build_room_weekly_insight import (
    get_cached_weekly_insight,
    get_or_generate_weekly_insight,
)
from api.services.buildroom_respect import (
    compute_most_respected,
    non_bot_active_user_filters,
)
from api.routes.user.missions import _flatten_roadmap_tasks
from api.cache import get_cached, set_cached, delete_cached
from api.services.notification_service import NotificationService
# The Build Room index rule (each public post's "indexable" flag and the sitemap list).
from api.services.buildroom_seo import indexable_posts, is_indexable
from decision_engine.voo_llm import (
    call_voo_llm as _call_voo_llm,
    clean_dashes as _clean_dashes,
    extract_responses_text as _extract_responses_text,
    parse_json_object as _parse_json_response,
    strip_web_citations as _strip_web_citations,
)
from decision_engine.voo_checks import (
    BANNED_OPENINGS,
    BANNED_PHRASES,
    CheckResult,
    LAVOO_PROTECTED_TERMS,
    LAVOO_TERM_PATTERNS,
    check_angle as _voo_check_angle,
    check_followup as _voo_check_followup,
    check_summary as _voo_check_summary,
    clean_visible_text,
    extract_opening_snippet as _extract_opening,
    is_pidgin_text as _is_pidgin_text,
    lavoo_term_in_text as _lavoo_term_in_text,
    mentions_lavoo as _mentions_lavoo,
    render_template_single_pass as _render_voo_template,
    sanitize_user_tags as _sanitize_voo_tags,
    shares_topic as _shares_topic,
)

from passlib.context import CryptContext

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/community", tags=["community"])

pwd_context = CryptContext(schemes=["argon2"], deprecated="auto")


def _notify_community(db: Session, user_id: int, type: str, title: str, message: str, link: str):
    """Route Build Room notifications through preference checks and WebSocket delivery."""
    return NotificationService.create_notification(
        db=db, user_id=user_id, type=type, title=title, message=message, link=link
    )


def ensure_voo_bot_user(db: Session) -> User:
    """
    Ensures the system bot user "Voo's Angle" exists in the database.
    """
    bot = db.query(User).filter(func.lower(User.username) == "voo").first()
    if not bot:
        bot = db.query(User).filter(User.email == "voo@lavoo.io").first()
    if not bot:
        bot_pw = pwd_context.hash("voo_bot_secure_password_99x")
        bot = User(
            name="Voo's Angle",
            email="voo@lavoo.io",
            username="voo",
            is_bot=True,
            role="ai_bot",
            avatar_url="/assets/img/lavoo-logo.png",
            bio="Lavoo's intelligent AI assistant in The Build Room.",
            password=bot_pw,
            confirm_password=bot_pw
        )
        db.add(bot)
        db.commit()
        db.refresh(bot)
        logger.info(f"[voo-bot] Created Voo's Angle bot user account (id={bot.id})")
    else:
        changed = False
        if not getattr(bot, "is_bot", False):
            bot.is_bot = True
            changed = True
        if getattr(bot, "role", "") != "ai_bot":
            bot.role = "ai_bot"
            changed = True
        if bot.name != "Voo's Angle":
            bot.name = "Voo's Angle"
            changed = True
        if bot.avatar_url in (None, "", "https://lavoo.io/logo.png"):
            bot.avatar_url = "/assets/img/lavoo-logo.png"
            changed = True
        if changed:
            db.commit()
    return bot


def _is_question_discussion(post_type: str = "", title: str = "", content: str = "") -> bool:
    """
    Intelligently identifies if a discussion is an inquiry, question, or advice request.
    Strictly avoids false-positive matches on ordinary reflections, statements, and updates.
    """
    p_type = (post_type or "").strip().lower()
    if p_type in ("questions", "question", "ask-the-community", "decision-help", "ask", "help", "inquiry", "advice", "poll", "polls"):
        return True

    # Explicit non-question sharing categories receive Voo's Summary rather than
    # getting reclassified by rhetorical question marks (e.g. "guess what?").
    # Tagging @voo explicitly still triggers Voo's Angle via `is_voo_tagged`.
    if p_type in (
        "reflection", "reflections", "mission_reflection",
        "shared-wins", "shared_win", "shared win", "win",
        "what-worked", "what_worked", "what worked",
        "tool-recommendations", "tool_recommendation", "tool recommendation",
        "collaboration-offers", "collaboration", "collaborations",
        "resources", "resource",
    ):
        return False

    # Strip query strings inside URLs so "?utm_source=..." never triggers question detection.
    t_no_url = re.sub(r"https?://\S+", "", title or "").strip().lower()
    c_no_url = re.sub(r"https?://\S+", "", content or "").strip().lower()

    # Ignore rhetorical "guess what?" / "you know what?" filler before '?' detection
    t_q = re.sub(r"\b(?:guess|know)\s+what\?", "", t_no_url)
    c_q = re.sub(r"\b(?:guess|know)\s+what\?", "", c_no_url)

    # 1. Explicit question mark in title or content (outside links)
    if "?" in t_q or "?" in c_q:
        return True

    t = t_no_url
    c = c_no_url

    # 2. Strict question phrase starters (checked only at the beginning of title or sentence/line starters)
    explicit_inquiry_phrases = (
        "how do i", "how can i", "how should", "how to", "how do you", "how would", "how did",
        "what is", "what are", "what would", "what should", "what do you", "what can i", "what's the best",
        "why is", "why does", "why did", "why do", "why would",
        "where can i", "where should", "where do i", "where to find",
        "when should", "when is the best",
        "which one", "which tool", "which platform",
        "who has experience", "who has used",
        "can anyone", "can somebody", "could someone", "could anyone",
        "does anyone", "has anyone", "have you ever", "is anyone here",
        "need help with", "need advice on", "need recommendations", "need input on",
        "help me with", "help me decide",
        "any recommendation", "any recommendations", "any advice on", "any thoughts on", "any suggestions for",
        "wondering if", "curious if anyone", "looking for advice", "seeking advice", "seeking recommendations",
        "what are your thoughts", "would love your feedback", "would love feedback",
        "wetin ", "wetin be", "wetin i ", "wetin we ", "wetin you ",
        "abeg who ", "abeg which ", "abeg wetin ", "abeg how ", "abeg help ",
        "who sabi ", "how i go ", "how we go ", "which one better", "make i ",
    )

    # Check title prefix
    for phrase in explicit_inquiry_phrases:
        if t.startswith(phrase):
            return True

    # Check beginning of the first 3 lines of content
    lines = [line.strip() for line in c.split("\n") if line.strip()]
    for line in lines[:3]:
        for phrase in explicit_inquiry_phrases:
            if line.startswith(phrase):
                return True

    return False


def _normalize_paragraph_spacing(text: str) -> str:
    """
    Ensures that every paragraph, greeting, numbered point, and closing note
    is cleanly separated by standard newlines without rendering literal escaped tokens.
    """
    if not text:
        return ""
    # Strip literal \n or \\n characters outputted by LLMs, and cleanse em/en dashes
    cleaned = text.replace("\\n", "\n").replace("\\r", "").replace("/n", "\n")
    cleaned = cleaned.replace("—", ", ").replace("–", ", ")
    # Split on newlines, strip each chunk, filter out empty ones and raw slash-n tokens
    chunks = [c.strip() for c in cleaned.split("\n") if c.strip() and c.strip().lower() not in ("\\n", "/n", r"\n")]
    return "\n\n".join(chunks)


VOO_CORE_TEXT: Optional[str] = None
VOO_GLOSSARY_TEXT: Optional[str] = None
VOO_ANGLE_SYSTEM_PROMPT: Optional[str] = None
VOO_FOLLOWUP_SYSTEM_PROMPT: Optional[str] = None
VOO_ANGLE_SYSTEM_PROMPT_HASH: Optional[str] = None
VOO_FOLLOWUP_SYSTEM_PROMPT_HASH: Optional[str] = None

VOO_SUMMARY_SYSTEM_PROMPT: Optional[str] = None
VOO_SUMMARY_SYSTEM_PROMPT_HASH: Optional[str] = None
VOO_QUESTION_CHECK_SYSTEM_PROMPT: Optional[str] = None

ANGLE_PROMPT_VERSION = "angle_v3.0"
SUMMARY_PROMPT_VERSION = "summary_v3.0"
FOLLOWUP_PROMPT_VERSION = "followup_v2.0"


def _load_voo_core() -> str:
    """Loads shared static Voo persona and writing/truth rules from voo_core.txt."""
    global VOO_CORE_TEXT
    if VOO_CORE_TEXT is not None:
        return VOO_CORE_TEXT
    core_path = os.path.join(os.path.dirname(__file__), "voo_core.txt")
    try:
        with open(core_path, "r", encoding="utf-8") as f:
            VOO_CORE_TEXT = f.read().strip()
    except Exception as e:
        logger.error(f"[voo-bot] Failed to read voo_core.txt: {e}")
        VOO_CORE_TEXT = ""
    return VOO_CORE_TEXT


def _load_voo_glossary() -> str:
    """
    Loads facts from voo_lavoo_facts.txt (falling back to voo_glossary.txt).
    Refuses to start in production if unfilled [FILL IN] placeholders exist.
    """
    global VOO_GLOSSARY_TEXT
    if VOO_GLOSSARY_TEXT is not None:
        return VOO_GLOSSARY_TEXT

    base_dir = os.path.dirname(__file__)
    facts_path = os.path.join(base_dir, "voo_lavoo_facts.txt")
    target_path = facts_path if os.path.exists(facts_path) else os.path.join(base_dir, "voo_glossary.txt")
    try:
        with open(target_path, "r", encoding="utf-8") as f:
            text = f.read().strip()
    except Exception as e:
        logger.error(f"[voo-bot] Failed to read {target_path}: {e}")
        text = ""

    if "[FILL IN]" in text:
        env = (os.getenv("ENVIRONMENT") or os.getenv("ENV") or "").lower()
        err_msg = "CRITICAL: voo_lavoo_facts.txt contains '[FILL IN]' placeholders. Fill all details before running in production."
        if env in ("production", "prod"):
            logger.critical(f"[voo-bot] {err_msg}")
            raise RuntimeError(err_msg)
        else:
            logger.warning(f"[voo-bot] {err_msg}")

    VOO_GLOSSARY_TEXT = text
    return VOO_GLOSSARY_TEXT


def _compose_static_system_prompt(task_filename: str, *, include_facts: bool = True) -> str:
    """Compose `voo_core` + optional `voo_lavoo_facts` + task prompt for prompt caching."""
    base_dir = os.path.dirname(__file__)
    task_path = os.path.join(base_dir, task_filename)
    with open(task_path, "r", encoding="utf-8") as f:
        task_text = f.read().strip()
    parts = [_load_voo_core()]
    if include_facts:
        facts = _load_voo_glossary()
        if facts:
            parts.append(facts)
    if "{{GLOSSARY}}" in task_text:
        task_text = task_text.replace("{{GLOSSARY}}", _load_voo_glossary())
        if include_facts and len(parts) > 1:
            parts.pop(1)
    parts.append(task_text)
    return "\n\n".join(p for p in parts if p)


def get_voo_angle_system_prompt() -> str:
    """Returns static, cacheable system prompt for Voo's Angle (`voo_core` + `voo_lavoo_facts` + task)."""
    global VOO_ANGLE_SYSTEM_PROMPT, VOO_ANGLE_SYSTEM_PROMPT_HASH
    if VOO_ANGLE_SYSTEM_PROMPT is None:
        try:
            VOO_ANGLE_SYSTEM_PROMPT = _compose_static_system_prompt("voo_angle_system_prompt.txt", include_facts=True)
            VOO_ANGLE_SYSTEM_PROMPT_HASH = hashlib.sha256(VOO_ANGLE_SYSTEM_PROMPT.encode("utf-8")).hexdigest()
        except Exception as e:
            logger.error(f"[voo-bot] Failed to build voo_angle_system_prompt.txt: {e}")
            VOO_ANGLE_SYSTEM_PROMPT = ""
            VOO_ANGLE_SYSTEM_PROMPT_HASH = ""
    return VOO_ANGLE_SYSTEM_PROMPT


def get_voo_summary_system_prompt() -> str:
    """Returns static, cacheable system prompt for Voo's Summary (`voo_core` + `voo_summary_system_prompt`)."""
    global VOO_SUMMARY_SYSTEM_PROMPT, VOO_SUMMARY_SYSTEM_PROMPT_HASH
    if VOO_SUMMARY_SYSTEM_PROMPT is None:
        try:
            VOO_SUMMARY_SYSTEM_PROMPT = _compose_static_system_prompt("voo_summary_system_prompt.txt", include_facts=False)
            VOO_SUMMARY_SYSTEM_PROMPT_HASH = hashlib.sha256(VOO_SUMMARY_SYSTEM_PROMPT.encode("utf-8")).hexdigest()
        except Exception as e:
            logger.error(f"[voo-bot] Failed to load voo_summary_system_prompt.txt: {e}")
            VOO_SUMMARY_SYSTEM_PROMPT = ""
            VOO_SUMMARY_SYSTEM_PROMPT_HASH = ""
    return VOO_SUMMARY_SYSTEM_PROMPT


def get_voo_followup_system_prompt() -> str:
    """Returns static, cacheable system prompt for Voo Follow-ups (`voo_core` + `voo_lavoo_facts` + task)."""
    global VOO_FOLLOWUP_SYSTEM_PROMPT, VOO_FOLLOWUP_SYSTEM_PROMPT_HASH
    if VOO_FOLLOWUP_SYSTEM_PROMPT is None:
        try:
            VOO_FOLLOWUP_SYSTEM_PROMPT = _compose_static_system_prompt("voo_followup_system_prompt.txt", include_facts=True)
            VOO_FOLLOWUP_SYSTEM_PROMPT_HASH = hashlib.sha256(VOO_FOLLOWUP_SYSTEM_PROMPT.encode("utf-8")).hexdigest()
        except Exception as e:
            logger.error(f"[voo-bot] Failed to build voo_followup_system_prompt.txt: {e}")
            VOO_FOLLOWUP_SYSTEM_PROMPT = ""
            VOO_FOLLOWUP_SYSTEM_PROMPT_HASH = ""
    return VOO_FOLLOWUP_SYSTEM_PROMPT


def get_voo_question_check_system_prompt() -> str:
    """Returns static, cacheable system prompt for the zero-temp Question + Distress classifier."""
    global VOO_QUESTION_CHECK_SYSTEM_PROMPT
    if VOO_QUESTION_CHECK_SYSTEM_PROMPT is None:
        prompt_path = os.path.join(os.path.dirname(__file__), "voo_question_check_system_prompt.txt")
        try:
            with open(prompt_path, "r", encoding="utf-8") as f:
                VOO_QUESTION_CHECK_SYSTEM_PROMPT = f.read().strip()
        except Exception as e:
            logger.error(f"[voo-bot] Failed to load voo_question_check_system_prompt.txt: {e}")
            VOO_QUESTION_CHECK_SYSTEM_PROMPT = ""
    return VOO_QUESTION_CHECK_SYSTEM_PROMPT


def _get_voo_memory(
    db: Session,
    author_user_id: Optional[int] = None,
) -> Tuple[str, str, str, List[str], List[str]]:
    """
    Retrieves recent openings, tests, and lenses from `voo_angle_log` (excluding `care`
    crisis replies): global last 10 across the room plus up to 4 recent rows for the same author.
    """
    try:
        global_logs = (
            db.query(VooAngleLog)
            .filter(VooAngleLog.angle_type != "care")
            .order_by(VooAngleLog.created_at.desc())
            .limit(10)
            .all()
        )
        author_logs = []
        if author_user_id:
            seen_ids = {row.id for row in global_logs}
            extra = (
                db.query(VooAngleLog)
                .join(CommunityDiscussion, VooAngleLog.post_id == CommunityDiscussion.id)
                .filter(
                    CommunityDiscussion.user_id == author_user_id,
                    VooAngleLog.angle_type != "care",
                )
                .order_by(VooAngleLog.created_at.desc())
                .limit(4)
                .all()
            )
            author_logs = [row for row in extra if row.id not in seen_ids]

        logs = [*global_logs, *author_logs]
        if not logs:
            return "None", "None", "None", [], []

        raw_openings = [log.opening.strip() for log in logs if log.opening]
        raw_tests = [log.test.strip() for log in logs if log.test]
        openings = [f'"{op}"' for op in raw_openings[:12]]
        tests = [f'"{t}"' for t in raw_tests[:12]]
        types = [log.angle_type.strip() for log in global_logs if log.angle_type]

        openings_str = "\n".join(openings) if openings else "None"
        tests_str = "\n".join(tests) if tests else "None"
        types_str = ", ".join(types) if types else "None"
        return openings_str, tests_str, types_str, raw_openings, raw_tests
    except Exception as e:
        logger.error(f"[voo-bot] Error retrieving Voo memory: {e}")
        return "None", "None", "None", [], []


def _clean_text_extras(text: str, replier_handle: Optional[str] = None) -> str:
    return clean_visible_text(text, replier_handle=replier_handle)


def _run_angle_checks(
    data: dict,
    *,
    input_text: str = "",
    recent_raw_openings: Sequence[str] = (),
    recent_raw_tests: Sequence[str] = (),
    thread_replies_str: str = "",
    post_type: str = "",
    post_title: str = "",
    post_content: str = "",
    author_role: str = "member",
) -> CheckResult:
    """Delegate Voo's Angle verification to `decision_engine.voo_checks.check_angle`."""
    is_team_poll = author_role == "lavoo_team" or (post_type or "").strip().lower() == "platform poll"
    post_text = f"{post_title} {post_content}".lower()
    allow_lavoo = is_team_poll or _mentions_lavoo(post_text)
    require_pidgin = _is_pidgin_text(f"{post_title}\n{post_content}")
    allowed_handles = re.findall(r"@([a-zA-Z0-9_]+)", thread_replies_str or "")
    return _voo_check_angle(
        data,
        input_text=input_text,
        recent_openings=recent_raw_openings,
        recent_tests=recent_raw_tests,
        allowed_handles=allowed_handles,
        allow_lavoo_terms=allow_lavoo,
        prior_lavoo_context=post_text,
        allow_empty_direct_test=True,
        require_pidgin=require_pidgin,
    )


def _validate_angle_data(
    data: dict,
    recent_raw_openings: List[str],
    thread_replies_str: str,
    post_type: str,
    post_title: str,
    post_content: str,
    recent_raw_tests: Sequence[str] = (),
    input_text: str = "",
    author_role: str = "member",
) -> Tuple[bool, Optional[str], Optional[dict]]:
    """Backwards-compatible validator wrapper around `_run_angle_checks`."""
    res = _run_angle_checks(
        data,
        input_text=input_text,
        recent_raw_openings=recent_raw_openings,
        recent_raw_tests=recent_raw_tests,
        thread_replies_str=thread_replies_str,
        post_type=post_type,
        post_title=post_title,
        post_content=post_content,
        author_role=author_role,
    )
    if res.ok:
        return True, None, res.cleaned
    return False, res.summary_reason(), res.cleaned


def _run_followup_checks(
    data: dict,
    *,
    input_text: str = "",
    original_angle_text: str = "",
    conversation_str: str = "",
    post_type: str = "",
    post_title: str = "",
    post_content: str = "",
    latest_reply_text: str = "",
    is_explicit_voo_question: bool = False,
    author_role: str = "member",
) -> CheckResult:
    """Delegate Voo Follow-up verification to `decision_engine.voo_checks.check_followup`."""
    is_team_poll = author_role == "lavoo_team" or (post_type or "").strip().lower() == "platform poll"
    cleaned_latest = re.sub(
        r"\[(?:EXPLICIT @voo MENTION IN COMMENT|DIRECT QUESTION / FOLLOW-UP TO VOO?|PARENT COMMENT BEING REPLIED TO)\]|@voo\b",
        " ",
        latest_reply_text or "",
        flags=re.IGNORECASE,
    )
    prior_context = f"{post_title} {post_content} {conversation_str} {cleaned_latest}".lower()
    allow_lavoo = is_team_poll or _mentions_lavoo(prior_context)
    latest_only = latest_reply_text or ""
    for marker in ("[DIRECT QUESTION / FOLLOW-UP TO VOO]\n", "[EXPLICIT @voo MENTION IN COMMENT]\n"):
        if marker in latest_only:
            latest_only = latest_only.split(marker, 1)[1]
    require_pidgin = _is_pidgin_text(latest_only)
    allowed_handles = re.findall(
        r"@([a-zA-Z0-9_]+)",
        f"{post_title} {post_content} {conversation_str} {latest_reply_text}",
    )
    prior_voo_texts = [
        line.split(":", 1)[1].strip()
        for line in (conversation_str or "").splitlines()
        if line.startswith("Voo:")
    ]
    return _voo_check_followup(
        data,
        input_text=input_text,
        original_angle=original_angle_text,
        prior_voo_replies=prior_voo_texts,
        allowed_handles=allowed_handles,
        allow_lavoo_terms=allow_lavoo,
        prior_lavoo_context=prior_context,
        is_explicit_voo_question=is_explicit_voo_question,
        require_pidgin=require_pidgin,
    )


def _validate_followup_data(
    data: dict,
    original_angle_text: str,
    conversation_str: str,
    post_type: str,
    post_title: str,
    post_content: str,
    latest_reply_text: str = "",
    is_explicit_voo_question: bool = False,
    input_text: str = "",
    author_role: str = "member",
) -> Tuple[bool, Optional[str], Optional[dict]]:
    """Backwards-compatible validator wrapper around `_run_followup_checks`."""
    res = _run_followup_checks(
        data,
        input_text=input_text,
        original_angle_text=original_angle_text,
        conversation_str=conversation_str,
        post_type=post_type,
        post_title=post_title,
        post_content=post_content,
        latest_reply_text=latest_reply_text,
        is_explicit_voo_question=is_explicit_voo_question,
        author_role=author_role,
    )
    if res.ok:
        return True, None, res.cleaned
    return False, res.summary_reason(), res.cleaned


def _log_voo_call(
    db: Session,
    post_id: Optional[int],
    mode: str,
    prompt_version: str,
    assembled_user_prompt: str,
    system_prompt_hash: str,
    raw_response: str,
    validation_result: str,
    retry_count: int
):
    try:
        call_log = VooCallLog(
            post_id=post_id,
            mode=mode,
            prompt_version=prompt_version,
            assembled_user_prompt=assembled_user_prompt,
            system_prompt_hash=system_prompt_hash,
            raw_response=raw_response,
            validation_result=validation_result,
            retry_count=retry_count
        )
        with db.begin_nested():
            db.add(call_log)
            db.flush()
    except Exception as e:
        logger.warning(f"[voo-bot] Failed to record VooCallLog: {e}")


_DISTRESS_HINT_RE = re.compile(
    r"\b(?:suicid\w*|kill myself|end my life|no reason to live|no reason to go on|hurt myself|self[- ]harm|want to die|better off dead|can'?t go on|not coping|cannot cope|give up on life|lose hope|hopeless)\b",
    re.IGNORECASE,
)


def _classify_post_intent(
    *,
    post_type: str,
    title: str,
    content: str,
    is_voo_tagged: bool = False,
) -> Dict[str, Any]:
    """Run v2 zero-temperature Question + Distress classifier with fast safe fallback."""
    t_str = (title or "").strip()
    c_str = (content or "").strip()
    combined = f"{t_str} {c_str}".strip()
    explicit_distress = bool(_DISTRESS_HINT_RE.search(combined))

    p_lower = (post_type or "").strip().lower()
    word_cnt = len(combined.split())

    def _fallback() -> Dict[str, Any]:
        asks_fallback = bool(
            is_voo_tagged
            or p_lower in ("questions", "question", "poll", "polls", "platform poll")
            or _is_question_discussion(post_type=post_type, title=t_str, content=c_str)
        )
        return {"asks": asks_fallback, "distress": explicit_distress, "source": "fallback"}

    if word_cnt < 3 and not explicit_distress and p_lower not in ("questions", "question", "poll", "polls"):
        return _fallback()

    sys_prompt = get_voo_question_check_system_prompt()
    usr_path = os.path.join(os.path.dirname(__file__), "voo_question_check_user_prompt.txt")
    if not sys_prompt or not os.path.exists(usr_path):
        return _fallback()

    try:
        with open(usr_path, "r", encoding="utf-8") as f:
            usr_tpl = f.read()
    except Exception:
        return _fallback()

    user_msg = _render_voo_template(
        usr_tpl,
        {
            "post_title": t_str[:250],
            "post_content": " ".join(c_str.split()[:350]),
        },
    )

    raw, _model = _call_voo_llm(
        system_prompt=sys_prompt,
        user_prompt=user_msg,
        mode="question_check",
        temperature=0.0,
        max_tokens=60,
        use_web_search=False,
        timeout_seconds=8.0,
    )
    parsed = _parse_json_response(raw or "")
    if isinstance(parsed, dict) and isinstance(parsed.get("asks"), bool) and isinstance(parsed.get("distress"), bool):
        distress = bool(parsed["distress"] or explicit_distress)
        asks = bool(parsed["asks"] or is_voo_tagged or p_lower in ("questions", "question", "poll", "polls"))
        return {"asks": asks, "distress": distress, "source": "llm"}

    return _fallback()


def _generate_voo_angle_reply(
    db: Session,
    post_id: int,
    post_type: str,
    question_title: str,
    question_content: str,
    member_details: str,
    thread_replies: str,
    community_context: str,
    recent_openings: str,
    recent_tests: str,
    recent_angle_types: str,
    recent_raw_openings: List[str],
    author_handle: str = "@builder",
    author_role: str = "member",
    post_topic: str = "General",
    poll_options: str = "None",
    recent_raw_tests: Sequence[str] = (),
) -> Tuple[Optional[dict], Optional[str]]:
    """
    Executes Voo's Angle pipeline (v3.0) with static cached system message (`voo_core` +
    `voo_lavoo_facts` + task), single-pass tag-sanitized user message, targeted `{retry_note}`
    repair on attempt 2, and single backup failover when hard checks fail.
    """
    system_prompt = get_voo_angle_system_prompt()
    if not system_prompt:
        logger.error("[voo-bot] Angle system prompt is empty: cannot generate Voo Angle")
        return None, None

    prompt_path = os.path.join(os.path.dirname(__file__), "voo_angle_user_prompt.txt")
    try:
        with open(prompt_path, "r", encoding="utf-8") as f:
            user_template = f.read()
    except Exception as e:
        logger.error(f"[voo-bot] Failed to read voo_angle_user_prompt.txt: {e}")
        return None, None

    base_values = {
        "author_handle": author_handle or "@builder",
        "author_role": author_role or "member",
        "author_context": member_details or "None",
        "post_type": post_type or "Question",
        "post_title": question_title or "",
        "post_content": question_content or "",
        "question_title": question_title or "",
        "question_content": question_content or "",
        "member_details": member_details or "None",
        "poll_options": poll_options or "None",
        "thread_replies": thread_replies or "None",
        "community_context": community_context or "None",
        "recent_openings": recent_openings or "None",
        "recent_tests": recent_tests or "None",
        "recent_angle_types": recent_angle_types or "None",
    }

    require_pidgin = _is_pidgin_text(f"{question_title}\n{question_content}")
    retry_note = (
        "Language requirement: This member wrote in Nigerian Pidgin. "
        "Write both \"angle\" and \"test\" in clear, simple Nigerian Pidgin, not standard English, "
        "even if the post uses English business words or asks about Lavoo."
        if require_pidgin
        else ""
    )
    last_soft_candidate: Optional[Tuple[dict, Optional[str], List[str]]] = None

    # Attempt 1 on primary provider (with configured web search);
    # Attempt 2 retries primary WITHOUT web_search (avoids tool timeouts on current-event posts);
    # Attempt 3 fails over to backup provider (`nvidia`) without web_search.
    attempts_plan = [
        ("primary", None, None),
        ("primary_retry", None, False),
        ("backup", "nvidia", False),
    ]

    for attempt_idx, (stage_name, provider_override, web_search_override) in enumerate(attempts_plan, start=1):
        user_prompt = _render_voo_template(
            user_template,
            {**base_values, "retry_note": retry_note},
        )
        raw_content, model_name = _call_voo_llm(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            mode="angle",
            temperature=0.6 if attempt_idx == 1 else 0.4,
            max_tokens=1800,
            use_web_search=web_search_override,
            primary_provider=provider_override,
        )
        if not raw_content:
            logger.warning(f"[voo-bot] Angle LLM returned empty response on {stage_name}")
            _log_voo_call(
                db=db,
                post_id=post_id,
                mode="angle",
                prompt_version=ANGLE_PROMPT_VERSION,
                assembled_user_prompt=user_prompt,
                system_prompt_hash=VOO_ANGLE_SYSTEM_PROMPT_HASH or "",
                raw_response="",
                validation_result="empty_llm_response",
                retry_count=attempt_idx - 1,
            )
            retry_note = "Your previous try returned nothing. Return the complete JSON object now."
            continue

        parsed = _parse_json_response(raw_content)
        if not parsed:
            logger.warning(f"[voo-bot] Failed to parse JSON on {stage_name}: {raw_content[:200]}")
            _log_voo_call(
                db=db,
                post_id=post_id,
                mode="angle",
                prompt_version=ANGLE_PROMPT_VERSION,
                assembled_user_prompt=user_prompt,
                system_prompt_hash=VOO_ANGLE_SYSTEM_PROMPT_HASH or "",
                raw_response=raw_content,
                validation_result="json_parse_error",
                retry_count=attempt_idx - 1,
            )
            retry_note = "Your last response was not valid JSON. Return ONLY valid JSON with no markdown or extra text."
            continue

        check_res = _run_angle_checks(
            parsed,
            input_text=user_prompt,
            recent_raw_openings=recent_raw_openings,
            recent_raw_tests=recent_raw_tests,
            thread_replies_str=thread_replies,
            post_type=post_type,
            post_title=question_title,
            post_content=question_content,
            author_role=author_role,
        )

        _log_voo_call(
            db=db,
            post_id=post_id,
            mode="angle",
            prompt_version=ANGLE_PROMPT_VERSION,
            assembled_user_prompt=user_prompt,
            system_prompt_hash=VOO_ANGLE_SYSTEM_PROMPT_HASH or "",
            raw_response=raw_content,
            validation_result="passed" if check_res.ok else check_res.summary_reason(),
            retry_count=attempt_idx - 1,
        )

        if check_res.ok:
            cleaned = dict(check_res.cleaned)
            cleaned["_warnings"] = []
            return cleaned, model_name

        if not check_res.hard_failed and check_res.cleaned:
            last_soft_candidate = (dict(check_res.cleaned), model_name, list(check_res.problems))
            if attempt_idx >= 2:
                # Per voo_code_spec Section 6: after retry, if `must` is empty, post and record `problems` as warnings.
                cleaned, mdl, warns = last_soft_candidate
                cleaned["_warnings"] = warns
                return cleaned, mdl

        logger.warning(f"[voo-bot] Angle check failed on {stage_name}: {check_res.summary_reason()}")
        retry_note = check_res.format_retry_note()

    if last_soft_candidate is not None:
        cleaned, mdl, warns = last_soft_candidate
        cleaned["_warnings"] = warns
        return cleaned, mdl

    return None, None


def _get_member_details(user: Optional[User]) -> str:
    """
    Extracts non-stage public profile information (`voo_code_spec.md` Section 4):
    business/trade, industry, town/country. Never injects venture stage or private data.
    """
    if not user:
        return "None"

    is_staff = bool(getattr(user, "is_admin", False) or getattr(user, "is_staff", False))
    if is_staff:
        return "None"

    bits = []
    company = getattr(user, "company_name", None)
    if company and company.strip().lower() not in ("lavoo", "lavoo creators", "lavoo team"):
        bits.append(f"Business: {company.strip()}")
    if getattr(user, "industry", None):
        bits.append(f"Industry: {user.industry.strip()}")
    if getattr(user, "location", None):
        bits.append(f"Location: {user.location.strip()}")

    return " | ".join(bits) if bits else "None"


def _generate_voo_followup_reply(
    db: Session,
    post_id: int,
    post_type: str,
    question_title: str,
    question_content: str,
    voo_angle: str,
    voo_test: str,
    conversation: str,
    latest_reply_from: str,
    latest_reply_text: str,
    author_handle: str = "@builder",
    author_role: str = "member",
    author_context: str = "None",
    earlier_voo_questions: str = "None",
    thread_replies: str = "None",
    asker_handle: str = "@builder",
    asker_is_author: str = "yes",
    asker_context: str = "None",
) -> Tuple[Optional[dict], Optional[str]]:
    """
    Executes Voo Follow-up pipeline (v2.0) with static prompt caching, full thread context,
    actionable `{retry_note}`, security/paraphrase guards, and single backup failover.
    """
    system_prompt = get_voo_followup_system_prompt()
    if not system_prompt:
        logger.error("[voo-bot] Follow-up system prompt is empty: cannot generate follow-up")
        return None, None

    prompt_path = os.path.join(os.path.dirname(__file__), "voo_followup_user_prompt.txt")
    try:
        with open(prompt_path, "r", encoding="utf-8") as f:
            user_template = f.read()
    except Exception as e:
        logger.error(f"[voo-bot] Failed to read voo_followup_user_prompt.txt: {e}")
        return None, None

    base_values = {
        "author_handle": author_handle or "@builder",
        "author_role": author_role or "member",
        "author_context": author_context or "None",
        "post_type": post_type or "Question",
        "post_title": question_title or "",
        "post_content": question_content or "",
        "question_title": question_title or "",
        "question_content": question_content or "",
        "voo_angle": voo_angle or "None",
        "voo_test": voo_test or "None",
        "earlier_voo_questions": earlier_voo_questions or "None",
        "thread_replies": thread_replies or "None",
        "conversation": conversation or "None",
        "asker_handle": asker_handle or "@builder",
        "asker_is_author": asker_is_author or "yes",
        "asker_context": asker_context or "None",
        "question": latest_reply_text or "",
        "latest_reply_from": latest_reply_from or "Asker",
        "latest_reply_text": latest_reply_text or "",
    }

    raw_latest_body = latest_reply_text or ""
    for marker in ("[DIRECT QUESTION / FOLLOW-UP TO VOO]\n", "[EXPLICIT @voo MENTION IN COMMENT]\n"):
        if marker in raw_latest_body:
            raw_latest_body = raw_latest_body.split(marker, 1)[1]
    non_tag_words = [w for w in re.sub(r"@voo\b", "", raw_latest_body, flags=re.IGNORECASE).split() if w.strip()]
    is_explicit_voo_question = bool(
        re.search(r"@voo\b", raw_latest_body, re.IGNORECASE)
        and ("?" in raw_latest_body or len(non_tag_words) >= 4)
    )

    require_pidgin = _is_pidgin_text(raw_latest_body)
    retry_note = (
        "Language requirement: This follow-up question is in Nigerian Pidgin. "
        "Write \"answer\" in clear, simple Nigerian Pidgin, not standard English, "
        "even if it mixes in English business words."
        if require_pidgin
        else ""
    )
    last_soft_candidate: Optional[Tuple[dict, Optional[str]]] = None
    attempts_plan = [("primary", None), ("primary_retry", None), ("backup", "nvidia")]

    for attempt_idx, (stage_name, provider_override) in enumerate(attempts_plan, start=1):
        user_prompt = _render_voo_template(
            user_template,
            {**base_values, "retry_note": retry_note},
        )
        raw_content, model_name = _call_voo_llm(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            mode="followup",
            temperature=0.5 if attempt_idx == 1 else 0.35,
            max_tokens=1200,
            primary_provider=provider_override,
        )
        if not raw_content:
            logger.warning(f"[voo-bot] Followup LLM returned empty response on {stage_name}")
            _log_voo_call(
                db=db,
                post_id=post_id,
                mode="followup",
                prompt_version=FOLLOWUP_PROMPT_VERSION,
                assembled_user_prompt=user_prompt,
                system_prompt_hash=VOO_FOLLOWUP_SYSTEM_PROMPT_HASH or "",
                raw_response="",
                validation_result="empty_llm_response",
                retry_count=attempt_idx - 1,
            )
            retry_note = "Your last response was empty. Return the complete JSON object."
            continue

        parsed = _parse_json_response(raw_content)
        if not parsed:
            logger.warning(f"[voo-bot] Failed to parse JSON on {stage_name}: {raw_content[:200]}")
            _log_voo_call(
                db=db,
                post_id=post_id,
                mode="followup",
                prompt_version=FOLLOWUP_PROMPT_VERSION,
                assembled_user_prompt=user_prompt,
                system_prompt_hash=VOO_FOLLOWUP_SYSTEM_PROMPT_HASH or "",
                raw_response=raw_content,
                validation_result="json_parse_error",
                retry_count=attempt_idx - 1,
            )
            retry_note = "Return ONLY valid JSON with no markdown or extra prose."
            continue

        check_res = _run_followup_checks(
            parsed,
            input_text=user_prompt,
            original_angle_text=voo_angle,
            conversation_str=conversation,
            post_type=post_type,
            post_title=question_title,
            post_content=question_content,
            latest_reply_text=latest_reply_text,
            is_explicit_voo_question=is_explicit_voo_question,
            author_role=author_role,
        )

        _log_voo_call(
            db=db,
            post_id=post_id,
            mode="followup",
            prompt_version=FOLLOWUP_PROMPT_VERSION,
            assembled_user_prompt=user_prompt,
            system_prompt_hash=VOO_FOLLOWUP_SYSTEM_PROMPT_HASH or "",
            raw_response=raw_content,
            validation_result="passed" if check_res.ok else check_res.summary_reason(),
            retry_count=attempt_idx - 1,
        )

        if check_res.ok:
            return check_res.cleaned, model_name

        if not check_res.hard_failed and check_res.cleaned:
            last_soft_candidate = (check_res.cleaned, model_name)
            if attempt_idx >= 2:
                return last_soft_candidate

        logger.warning(f"[voo-bot] Followup validation failed on {stage_name}: {check_res.summary_reason()}")
        retry_note = check_res.format_retry_note()

    if last_soft_candidate is not None:
        return last_soft_candidate

    return None, None


def _generate_voo_answer_message(author_handle: str, question_title: str, question_content: str, contributors: List[str], replies_text: str) -> str:
    """
    Backwards-compatible wrapper. Generates Voo's Angle for the given question.
    """
    clean_h = author_handle.strip().lstrip("@")
    return f"Hey @{clean_h}.\n\nWhat is the single constraint you are avoiding that settles this decision?\n\nTHE VOO TEST\nIf you could only build one thing this month, what survives?"


def _get_user_voo_tier(user: Optional[User], db: Optional[Session] = None) -> Dict[str, Any]:
    """
    Resolve Voo entitlement tier aligned with pricing page & `voo_code_spec.md` Section 3:
    - team (`is_admin` / `is_staff`): unlimited
    - premium / lifetime / partner / active 3-day free trial (`free_trial_active`): Summary=Yes, Angle=10/day, Follow-ups/thread=3
    - pro: Summary=Yes, Angle=5/day, Follow-ups/thread=1
    - starter (expired trial, non-paying): Summary=No, Angle=0, Follow-ups=0 (distress `care` always bypasses)
    """
    if not user:
        return {"tier": "none", "summary": False, "angle_per_day": 0, "followups_per_thread": 0, "is_paid": False}

    # Staff previewing a plan (Settings > Preview a plan) get that plan's limits.
    from api.routes.user.plan_preview import preview_rules_of
    previewed = preview_rules_of(user)
    if previewed:
        return previewed

    if bool(getattr(user, "is_admin", False)) or bool(getattr(user, "is_staff", False)):
        return {"tier": "team", "summary": True, "angle_per_day": None, "followups_per_thread": None, "is_paid": True}

    from subscriptions.free_trial import free_trial_active
    from subscriptions.lifetime_premium import lifetime_premium_active
    from subscriptions.partner_service import partner_premium_active

    if lifetime_premium_active(user) or partner_premium_active(user):
        return {"tier": "premium", "summary": True, "angle_per_day": 10, "followups_per_thread": 3, "is_paid": True}

    sub_status = (getattr(user, "subscription_status", "") or "").strip().lower()
    sub_plan = (getattr(user, "subscription_plan", "") or "").strip().lower()
    if sub_status in ("active", "trialing", "pro", "premium", "lifetime", "paid") or (
        sub_plan and sub_plan not in ("free", "none", "")
    ):
        plan_tier = "pro"
        if "premium" in sub_status or "lifetime" in sub_status or "premium" in sub_plan:
            plan_tier = "premium"
        elif db is not None:
            try:
                from decision_engine.checkup_limits import user_plan_tier
                plan_tier = user_plan_tier(db, user)
            except Exception:
                plan_tier = "pro"
        if plan_tier == "premium":
            return {"tier": "premium", "summary": True, "angle_per_day": 10, "followups_per_thread": 3, "is_paid": True}
        return {"tier": "pro", "summary": True, "angle_per_day": 5, "followups_per_thread": 1, "is_paid": True}

    if free_trial_active(user):
        return {"tier": "trial", "summary": True, "angle_per_day": 10, "followups_per_thread": 3, "is_paid": True}

    return {"tier": "starter", "summary": False, "angle_per_day": 0, "followups_per_thread": 0, "is_paid": False}


def check_voo_angle_eligibility(
    author: User,
    db: Session,
    voo_user: Optional[User] = None,
    allow_distress: bool = False,
) -> Tuple[bool, str]:
    """
    Determines whether a user is eligible for Voo's Angle:
    - Team (admin/staff): unlimited
    - Premium & 3-day trial: 10/day
    - Pro: 5/day
    - Starter (post-trial free): 0/day unless `allow_distress` (care reply bypasses all limits)
    """
    if not author:
        return False, "author_not_found"

    if allow_distress:
        return True, "care_distress_bypass"

    ent = _get_user_voo_tier(author, db=db)
    limit = ent["angle_per_day"]
    if limit is None:
        return True, "team_unlimited"
    if limit <= 0:
        return False, "starter_plan_no_voo_angle"

    day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    used_today = (
        db.query(func.count(VooAngleLog.id))
        .join(CommunityDiscussion, VooAngleLog.post_id == CommunityDiscussion.id)
        .filter(
            CommunityDiscussion.user_id == author.id,
            VooAngleLog.created_at >= day_start,
            VooAngleLog.angle_type != "care",
        )
        .scalar()
        or 0
    )
    if used_today >= limit:
        return False, f"{ent['tier']}_daily_angle_limit_reached"

    return True, f"{ent['tier']}_eligible"


def check_voo_summary_eligibility(author: User, db: Session) -> Tuple[bool, str]:
    """
    Determines whether an author's Build Room post is eligible for Voo's Summary:
    Pro, Premium, 3-day trial, and Lavoo team receive Summaries; post-trial Starter does not.
    """
    if not author:
        return False, "author_not_found"
    ent = _get_user_voo_tier(author, db=db)
    if ent["summary"]:
        return True, f"{ent['tier']}_summary_eligible"
    return False, "starter_plan_no_voo_summary"


def _notify_team_of_distress(db: Session, d: CommunityDiscussion, author_handle: str, label: str = "post") -> None:
    """Alert active Lavoo team members privately when Voo detects member distress/safety risk."""
    try:
        team_users = (
            db.query(User)
            .filter(or_(User.is_admin == True, User.is_staff == True))
            .limit(8)
            .all()
        )
        for member in team_users:
            _notify_community(
                db,
                member.id,
                "safety_alert",
                "Care alert in The Build Room",
                f"Voo posted a care reply on a {label} by @{author_handle.lstrip('@')}: '{(d.title or '')[:60]}'",
                f"/dashboard/community?discussionId={d.id}",
            )
    except Exception as e:
        logger.warning(f"[voo-bot] Failed to alert team of distress post {d.id}: {e}")


_VOO_INFLIGHT_LOCK = threading.Lock()
_VOO_INFLIGHT_POSTS: set[int] = set()
_VOO_FAILURE_COUNTS: Dict[int, int] = {}
_VOO_ANGLE_LOG_SCHEMA_CHECKED = False


def _is_sqlite_session(db: Optional[Session]) -> bool:
    try:
        bind = db.get_bind() if db is not None else None
        return bool(bind is not None and bind.dialect.name == "sqlite")
    except Exception:
        return False


def _ensure_voo_angle_log_columns(db: Session) -> None:
    """Idempotently verify new `voo_angle_log` columns on Postgres before INSERT."""
    global _VOO_ANGLE_LOG_SCHEMA_CHECKED
    if _VOO_ANGLE_LOG_SCHEMA_CHECKED or _is_sqlite_session(db):
        _VOO_ANGLE_LOG_SCHEMA_CHECKED = True
        return
    try:
        bind = db.get_bind()
        cols = {c["name"] for c in sa_inspect(bind).get_columns("voo_angle_log")}
        needed = {
            "direct_answer": "TEXT",
            "obvious_answer": "TEXT",
            "warnings": "JSON",
        }
        missing = [(col, col_type) for col, col_type in needed.items() if col not in cols]
        for col, col_type in missing:
            with db.begin_nested():
                db.execute(text(f"ALTER TABLE voo_angle_log ADD COLUMN IF NOT EXISTS {col} {col_type}"))
        if missing:
            db.commit()
        _VOO_ANGLE_LOG_SCHEMA_CHECKED = True
    except Exception as exc:
        logger.warning(f"[voo-bot] Could not verify voo_angle_log columns cleanly: {exc}")


def _mark_stale_scheduled_skipped(db: Session, discussion_id: int, reason: str) -> None:
    """Retry transient failures briefly, then mark permanently skipped if stuck >= 15m or >= 3 failures."""
    try:
        with _VOO_INFLIGHT_LOCK:
            fail_count = _VOO_FAILURE_COUNTS.get(discussion_id, 0) + 1
            _VOO_FAILURE_COUNTS[discussion_id] = fail_count
        d_stale = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
        if not d_stale or d_stale.voo_status != "scheduled":
            return
        now_utc = datetime.now(timezone.utc)
        ref_ts = d_stale.voo_scheduled_for or d_stale.created_at
        if ref_ts and ref_ts.tzinfo is None:
            ref_ts = ref_ts.replace(tzinfo=timezone.utc)
        stale_by_age = bool(ref_ts and (now_utc - ref_ts) >= timedelta(minutes=15))
        if fail_count >= 3 or stale_by_age:
            d_stale.voo_status = "skipped"
            d_stale.voo_scheduled_for = None
            db.commit()
            with _VOO_INFLIGHT_LOCK:
                _VOO_FAILURE_COUNTS.pop(discussion_id, None)
            logger.warning(
                f"[voo-bot] Marked stuck discussion {discussion_id} as skipped "
                f"(failures={fail_count}, stale_by_age={stale_by_age}, reason={reason})"
            )
        else:
            d_stale.voo_scheduled_for = now_utc + timedelta(seconds=90)
            db.commit()
            logger.info(
                f"[voo-bot] Rescheduled discussion {discussion_id} for retry in 90s "
                f"(failure={fail_count}/3, reason={reason})"
            )
    except Exception as exc:
        logger.warning(f"[voo-bot] Failed marking stale discussion {discussion_id} skipped: {exc}")
        try:
            db.rollback()
        except Exception:
            pass


def _process_single_voo_reply_sync(discussion_id: int, db: Session, voo_user: Optional[User] = None) -> bool:
    """
    Synchronous core for Voo's Angle on a single discussion.
    Runs LLM Question + Distress classifier, bypasses plan/daily caps for distress (`care`),
    retrieves topic-matched resolved context + per-author/global memory, generates Voo's Angle
    with retry/failover, and safely records VooAngleLog without risking reply rollback.
    """
    with _VOO_INFLIGHT_LOCK:
        if discussion_id in _VOO_INFLIGHT_POSTS:
            return False
        _VOO_INFLIGHT_POSTS.add(discussion_id)

    try:
        _ensure_voo_angle_log_columns(db)
        d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
        if not d:
            return False
        if d.is_resolved:
            if d.voo_status == "scheduled":
                d.voo_status = "skipped"
                d.voo_scheduled_for = None
                db.commit()
            return False

        if not voo_user:
            voo_user = ensure_voo_bot_user(db)

        # Check if discussion already has a Voo reply
        existing_voo_reply = db.query(DiscussionReply).filter_by(
            discussion_id=d.id,
            user_id=voo_user.id
        ).first()

        if existing_voo_reply:
            d.voo_status = "completed"
            d.voo_reply_id = existing_voo_reply.id
            db.commit()
            return True

        author_user = db.query(User).filter_by(id=d.user_id).first()
        if not author_user:
            d.voo_status = "skipped"
            db.commit()
            return False

        content_words = (d.content or "").strip().split()
        is_tagged_voo = (voo_user.id in (d.tagged_user_ids or [])) or bool(
            re.search(r"@voo\b", f"{d.title} {d.content}", re.IGNORECASE)
        )
        is_poll = bool(d.post_type == "poll" or d.poll_data)

        # Run v2 Question + Distress classifier
        intent = _classify_post_intent(
            post_type=d.post_type or "",
            title=d.title or "",
            content=d.content or "",
            is_voo_tagged=is_tagged_voo,
        )
        is_distress = bool(intent.get("distress"))
        is_question_or_ask = bool(intent.get("asks") or is_tagged_voo or is_poll)

        if not is_distress and not is_question_or_ask:
            d.voo_status = "skipped"
            d.voo_scheduled_for = None
            db.commit()
            logger.info(f"[voo-bot] Skipping discussion {d.id}: question_check reported asks=False and distress=False.")
            return False

        # Plan & daily quota check (care/distress ALWAYS bypasses plan and limits)
        is_eligible, reason = check_voo_angle_eligibility(
            author_user, db, voo_user=voo_user, allow_distress=is_distress
        )
        if not is_eligible:
            d.voo_status = "skipped"
            d.voo_scheduled_for = None
            db.commit()
            logger.info(f"[voo-bot] Skipping Voo answer for discussion {d.id}: author {author_user.id} not eligible ({reason}).")
            return False

        # Public profile context (excludes venture stage & private telemetry)
        member_details = _get_member_details(author_user)

        # Clean post_type vs author_role separation (`Poll` vs `Question`, `lavoo_team` vs `member`)
        raw_pt = (d.post_type or "").strip().lower()
        canonical_pt_map = {
            "shared-wins": "Shared win",
            "reflections": "Reflection",
            "reflection": "Reflection",
            "what-worked": "What worked",
            "questions": "Question",
            "question": "Question",
            "tool-recommendations": "Tool recommendation",
            "collaboration-offers": "Collaboration",
            "resources": "Resource",
            "poll": "Poll",
            "polls": "Poll",
        }
        if is_poll:
            post_type_label = "Poll"
        elif raw_pt in canonical_pt_map:
            post_type_label = canonical_pt_map[raw_pt]
        elif is_question_or_ask:
            post_type_label = "Question"
        else:
            post_type_label = "General"

        poll_options_str = "None"
        if isinstance(d.poll_data, dict) and isinstance(d.poll_data.get("options"), list):
            opts = [str(o).strip() for o in d.poll_data["options"] if str(o).strip()]
            if opts:
                poll_options_str = " / ".join(opts)

        # Trim question content to ~1,500 words
        trimmed_content = " ".join(content_words[:1500])

        # Fetch human thread replies (up to 10, oldest first, trimmed to ~80 words)
        replies = db.query(DiscussionReply).filter(
            DiscussionReply.discussion_id == d.id,
            DiscussionReply.user_id != voo_user.id
        ).order_by(DiscussionReply.created_at.asc()).limit(10).all()

        reply_lines = []
        for r in replies:
            u = db.query(User).filter_by(id=r.user_id).first()
            u_handle = (u.username if u and u.username else (u.name if u and u.name else "builder")).strip().lstrip("@")
            r_words = (r.content or "").split()
            r_trimmed = " ".join(r_words[:80])
            reply_lines.append(f"@{u_handle}: {r_trimmed}")
        thread_replies_str = "\n".join(reply_lines) if reply_lines else "None"

        # Topic-filtered community context: up to 3 relevant public resolved questions
        resolved_candidates = (
            db.query(CommunityDiscussion)
            .filter(
                CommunityDiscussion.id != d.id,
                CommunityDiscussion.is_resolved == True,
                CommunityDiscussion.visibility == "public",
            )
            .order_by(CommunityDiscussion.created_at.desc())
            .limit(30)
            .all()
        )
        matched_resolved = []
        cur_query_text = f"{d.title or ''} {trimmed_content[:250]}"
        for cand in resolved_candidates:
            cand_text = f"{cand.title or ''} {getattr(cand, 'decision_note', '') or ''}"
            if _shares_topic(cur_query_text, cand_text):
                note_part = (getattr(cand, "decision_note", "") or "").strip()
                if note_part:
                    matched_resolved.append(f"- {cand.title} (Decision: {note_part[:140]})")
                else:
                    matched_resolved.append(f"- {cand.title}")
                if len(matched_resolved) >= 3:
                    break
        community_context_str = (
            "Similar resolved questions:\n" + "\n".join(matched_resolved)
            if matched_resolved else "None"
        )

        # Global + per-author memory from voo_angle_log
        recent_openings, recent_tests, recent_angle_types, recent_raw_openings, recent_raw_tests = _get_voo_memory(
            db, author_user_id=d.user_id
        )

        author_handle = (
            f"@{author_user.username}" if getattr(author_user, "username", None)
            else (f"@{author_user.name}" if getattr(author_user, "name", None) else "@builder")
        ).strip()
        is_staff = bool(getattr(author_user, "is_admin", False) or getattr(author_user, "is_staff", False))
        author_role = "lavoo_team" if is_staff else "member"
        post_topic = "General"
        if d.channel_id:
            ch = db.query(CommunityChannel).filter_by(id=d.channel_id).first()
            if ch and ch.name:
                post_topic = ch.name

        # Generate Voo Angle
        angle_data, used_model = _generate_voo_angle_reply(
            db=db,
            post_id=d.id,
            post_type=post_type_label,
            question_title=d.title,
            question_content=trimmed_content,
            member_details=member_details,
            thread_replies=thread_replies_str,
            community_context=community_context_str,
            recent_openings=recent_openings,
            recent_tests=recent_tests,
            recent_angle_types=recent_angle_types,
            recent_raw_openings=recent_raw_openings,
            author_handle=author_handle,
            author_role=author_role,
            post_topic=post_topic,
            poll_options=poll_options_str,
            recent_raw_tests=recent_raw_tests,
        )

        if not angle_data:
            logger.warning(f"[voo-bot] Voo angle generation failed or timed out for discussion {d.id}")
            _mark_stale_scheduled_skipped(db, d.id, reason="empty_or_invalid_angle_data")
            return False

        if not angle_data.get("respond"):
            decline_reason = str(angle_data.get("decline_reason") or "").strip().lower()
            if decline_reason in ("scam", "abuse", "harmful") or (decline_reason == "spam" and not is_question_or_ask):
                logger.info(f"[voo-bot] Voo angle skipped for discussion {d.id}. Reasoning: {angle_data.get('reasoning')}")
                d.voo_status = "skipped"
                d.voo_scheduled_for = None
                db.commit()
                return False
            logger.warning(f"[voo-bot] Question {d.id} declined with reason='{decline_reason}'; keeping scheduled for retry")
            _mark_stale_scheduled_skipped(db, d.id, reason=f"declined:{decline_reason}")
            return False

        angle_body = angle_data.get("angle", "").strip()
        angle_type = str(angle_data.get("angle_type") or "reframe").strip().lower()
        is_care_reply = bool(is_distress or angle_type == "care")
        test_line = "" if is_care_reply else angle_data.get("test", "").strip()

        # Resolve author handle fresh by user ID at posting time
        fresh_author = db.query(User).filter_by(id=d.user_id).first()
        author_handle = (
            fresh_author.username if fresh_author and fresh_author.username
            else (fresh_author.name if fresh_author and fresh_author.name else "builder")
        ).strip().lstrip("@")

        if test_line:
            full_reply_text = f"Hey @{author_handle}.\n\n{angle_body}\n\nTHE VOO TEST\n{test_line}"
        else:
            full_reply_text = f"Hey @{author_handle}.\n\n{angle_body}"

        voo_reply = DiscussionReply(
            discussion_id=d.id,
            user_id=voo_user.id,
            content=full_reply_text,
            parent_reply_id=None,
            tagged_user_ids=[d.user_id] if d.user_id else []
        )
        db.add(voo_reply)
        db.flush()

        # Record in voo_angle_log (do NOT store care crisis replies in anti-repetition memory or quotas)
        if is_care_reply:
            _notify_team_of_distress(db, d, author_handle, label="post")
            _log_voo_call(
                db=db,
                post_id=d.id,
                mode="angle_care",
                prompt_version=ANGLE_PROMPT_VERSION,
                assembled_user_prompt=f"distress=True post_id={d.id}",
                system_prompt_hash=VOO_ANGLE_SYSTEM_PROMPT_HASH or "",
                raw_response=angle_body,
                validation_result="care_reply_posted",
                retry_count=0,
            )
            # Clear summary if one wasn't supposed to run
            d.ai_takeaways = None
        else:
            opening_snippet = _extract_opening(angle_body)
            try:
                log_entry = VooAngleLog(
                    post_id=d.id,
                    prompt_version=ANGLE_PROMPT_VERSION,
                    question_type=angle_data.get("question_type", "decision"),
                    opening=opening_snippet,
                    test=test_line,
                    angle=angle_body,
                    angle_type=angle_type,
                    reasoning=angle_data.get("reasoning", ""),
                    direct_answer=angle_data.get("direct_answer", ""),
                    obvious_answer=angle_data.get("obvious_answer", ""),
                    warnings=angle_data.get("_warnings") or None,
                    model=used_model,
                )
                with db.begin_nested():
                    db.add(log_entry)
                    db.flush()
            except Exception as log_err:
                logger.warning(f"[voo-bot] VooAngleLog write skipped for discussion {d.id}: {log_err}")

        d.reply_count = (d.reply_count or 0) + 1
        d.voo_status = "completed"
        d.voo_reply_id = voo_reply.id
        db.commit()
        db.refresh(voo_reply)

        with _VOO_INFLIGHT_LOCK:
            _VOO_FAILURE_COUNTS.pop(d.id, None)

        if d.user_id:
            try:
                notif_title = "Voo replied to your post" if is_care_reply else (
                    "🤖 Voo answered your question" if post_type_label == "Question" else "🤖 Voo shared an angle on your post"
                )
                _notify_community(
                    db, d.user_id, "voo_checkin", notif_title,
                    f"Voo replied on: '{d.title[:50]}'",
                    f"/dashboard/community?discussionId={d.id}",
                )
            except Exception as ne:
                logger.warning(f"[voo-bot] Notification creation failed: {ne}")

        logger.info(f"[voo-bot] Successfully posted Voo Angle on discussion {d.id} (care={is_care_reply})")
        return True

    except Exception as e:
        logger.error(f"[voo-bot] Failed processing discussion {discussion_id}: {e}", exc_info=True)
        try:
            db.rollback()
        except Exception:
            pass
        _mark_stale_scheduled_skipped(db, discussion_id, reason=str(e))
        return False
    finally:
        with _VOO_INFLIGHT_LOCK:
            _VOO_INFLIGHT_POSTS.discard(discussion_id)


def _process_single_voo_reply_with_fresh_session(discussion_id: int) -> bool:
    """Thread-safe worker entrypoint opening its own DB session for async offloading."""
    with SessionLocal() as thread_db:
        return _process_single_voo_reply_sync(discussion_id=discussion_id, db=thread_db)


async def _process_single_voo_reply(discussion_id: int, db: Session, voo_user: Optional[User] = None) -> bool:
    """
    Processes Voo's Angle for a single discussion without blocking the FastAPI event loop.
    Runs inline on in-memory SQLite tests, and offloads to a worker thread on Postgres.
    """
    if _is_sqlite_session(db):
        posted = _process_single_voo_reply_sync(discussion_id=discussion_id, db=db, voo_user=voo_user)
    else:
        posted = await asyncio.to_thread(_process_single_voo_reply_with_fresh_session, discussion_id)

    if posted:
        await delete_cached("community:discussions:*")
        await delete_cached(f"community:public_post:{discussion_id}")
    else:
        await delete_cached(f"community:public_post:{discussion_id}")
    return posted


def _voo_background_screen_sync(discussion_id: int) -> bool:
    """Synchronous background screening executed in worker thread."""
    with SessionLocal() as db:
        d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
        if not d or d.is_resolved or d.voo_status in ("completed", "scheduled", "skipped"):
            return False
        voo_user = ensure_voo_bot_user(db)
        is_tagged = (voo_user.id in (d.tagged_user_ids or [])) or bool(
            re.search(r"@voo\b", f"{d.title} {d.content}", re.IGNORECASE)
        )
        intent = _classify_post_intent(
            post_type=d.post_type or "",
            title=d.title or "",
            content=d.content or "",
            is_voo_tagged=is_tagged,
        )
        if not intent.get("distress") and not intent.get("asks"):
            return False
        author_user = db.query(User).filter_by(id=d.user_id).first()
        if not author_user:
            return False
        is_eligible, _ = check_voo_angle_eligibility(
            author_user, db, voo_user=voo_user, allow_distress=bool(intent.get("distress"))
        )
        if not is_eligible:
            return False
        d.voo_status = "scheduled"
        db.commit()
        return _process_single_voo_reply_sync(discussion_id=d.id, db=db, voo_user=voo_user)


async def _async_voo_background_screen(discussion_id: int):
    """
    Runs lightweight Question + Distress screening on posts that were not eagerly marked `scheduled`.
    Handles two cases without showing a premature spinner on ordinary posts:
    1) Member is in real pain (`distress=True`) -> triggers `care` reply regardless of plan.
    2) Subtle phrasing asked a real question without '?' or standard prefixes -> upgrades to `scheduled` & answers if eligible.
    """
    try:
        posted = await asyncio.to_thread(_voo_background_screen_sync, discussion_id)
        if posted:
            await delete_cached("community:discussions:*")
            await delete_cached(f"community:public_post:{discussion_id}")
    except Exception as e:
        logger.warning(f"[voo-bot] Background screen failed for discussion {discussion_id}: {e}")


async def cron_process_pending_voo_replies(db: Session):
    """
    Checks for discussions where voo_status == 'scheduled' AND voo_scheduled_for <= now.
    Generates Voo's Angle off the asyncio event loop so slow LLM responses never stall API routes.
    """
    now = datetime.now(timezone.utc)
    eligible = db.query(CommunityDiscussion).filter(
        CommunityDiscussion.voo_status == "scheduled",
        CommunityDiscussion.voo_scheduled_for <= now,
        or_(CommunityDiscussion.is_resolved == False, CommunityDiscussion.is_resolved == None)
    ).all()

    if not eligible:
        return

    logger.info(f"[voo-bot] Found {len(eligible)} discussions eligible for Voo answer in cron loop")
    voo_user = ensure_voo_bot_user(db)
    is_sqlite = _is_sqlite_session(db)

    for d in eligible:
        try:
            if is_sqlite:
                await _process_single_voo_reply(discussion_id=d.id, db=db, voo_user=voo_user)
            else:
                posted = await asyncio.to_thread(_process_single_voo_reply_with_fresh_session, d.id)
                if posted:
                    await delete_cached("community:discussions:*")
                await delete_cached(f"community:public_post:{d.id}")
        except Exception as e:
            logger.error(f"[voo-bot] Failed processing discussion {d.id} in cron: {e}", exc_info=True)
            db.rollback()


async def recover_skipped_voo_posts(db: Session, post_ids: Sequence[int]) -> List[int]:
    """
    Idempotently generate Voo's Angle for specific unanswered/skipped discussions
    (no-op whenever a Voo reply already exists or the thread is resolved).
    """
    recovered: List[int] = []
    if not post_ids:
        return recovered
    try:
        voo_user = ensure_voo_bot_user(db)
    except Exception as exc:
        logger.warning(f"[voo-recovery] Failed ensuring voo bot user: {exc}")
        return recovered

    for pid in post_ids:
        try:
            d = db.query(CommunityDiscussion).filter_by(id=int(pid)).first()
            if not d or d.is_resolved:
                continue
            existing = (
                db.query(DiscussionReply.id)
                .filter_by(discussion_id=d.id, user_id=voo_user.id)
                .first()
            )
            if existing or d.voo_reply_id is not None:
                if existing and d.voo_reply_id is None:
                    d.voo_reply_id = existing[0]
                    d.voo_status = "completed"
                    db.commit()
                continue

            with _VOO_INFLIGHT_LOCK:
                _VOO_FAILURE_COUNTS.pop(d.id, None)
            d.voo_status = "scheduled"
            d.voo_scheduled_for = datetime.now(timezone.utc)
            db.commit()

            posted = await _process_single_voo_reply(discussion_id=d.id, db=db, voo_user=voo_user)
            if posted:
                recovered.append(d.id)
        except Exception as exc:
            logger.warning(f"[voo-recovery] Recovery failed for discussion {pid}: {exc}")
            try:
                db.rollback()
            except Exception:
                pass
    return recovered


async def recover_missing_voo_summaries(db: Session, post_ids: Sequence[int]) -> List[int]:
    """
    Idempotently generate Voo's Summary (`ai_takeaways`) for eligible non-question posts
    whose summary was skipped by an earlier classifier false-positive.
    """
    recovered: List[int] = []
    if not post_ids:
        return recovered

    for pid in post_ids:
        try:
            d = db.query(CommunityDiscussion).filter_by(id=int(pid)).first()
            if not d:
                continue
            if isinstance(d.ai_takeaways, list) and len(d.ai_takeaways) > 0:
                if d.voo_status == "skipped" and d.voo_reply_id is None:
                    d.voo_status = "untracked"
                    db.commit()
                    await delete_cached(f"community:public_post:{d.id}")
                    await delete_cached("community:discussions:*")
                continue

            post_type_val = getattr(d, "post_type", None) or getattr(d, "type", "") or ""
            if _is_question_discussion(post_type=post_type_val, title=d.title or "", content=d.content or ""):
                continue

            author_user = db.query(User).filter_by(id=d.user_id).first() if d.user_id else None
            if not author_user:
                continue
            is_eligible, _ = check_voo_summary_eligibility(author_user, db)
            if not is_eligible:
                continue

            takeaways = await asyncio.to_thread(_generate_takeaways_sync, d.id, True)
            if takeaways:
                recovered.append(d.id)
                await delete_cached(f"community:public_post:{d.id}")
                await delete_cached("community:discussions:*")
        except Exception as exc:
            logger.warning(f"[voo-summary-recovery] Failed for discussion {pid}: {exc}")
            try:
                db.rollback()
            except Exception:
                pass
    return recovered


def _fast_voo_angle_worker_sync(discussion_id: int) -> bool:
    with SessionLocal() as db:
        d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
        if not d or d.voo_status != "scheduled":
            return False
        if d.is_resolved:
            d.voo_status = "skipped"
            d.voo_scheduled_for = None
            db.commit()
            return False
        voo_user = ensure_voo_bot_user(db)
        return _process_single_voo_reply_sync(discussion_id=discussion_id, db=db, voo_user=voo_user)


async def _async_fast_voo_angle_worker(discussion_id: int, delay_seconds: int = 5):
    """
    Fast-track async worker to answer questions or tagged posts within ~1 minute.
    Waits delay_seconds (~5s), then generates and posts Voo's Angle off the event loop.
    """
    try:
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        posted = await asyncio.to_thread(_fast_voo_angle_worker_sync, discussion_id)
        if posted:
            await delete_cached("community:discussions:*")
        await delete_cached(f"community:public_post:{discussion_id}")
    except Exception as e:
        logger.error(f"[voo-bot] Fast-track worker failed for discussion {discussion_id}: {e}", exc_info=True)


def _process_voo_followup_sync(discussion_id: int, trigger_reply_id: int, replier_user_id: int) -> bool:
    """
    Synchronous core for Voo Follow-up mode executed inside a worker thread.
    Returns True if a Voo reply was committed and caches should be purged.
    """
    db: Session = SessionLocal()
    try:
        voo_user = ensure_voo_bot_user(db)
        if replier_user_id == voo_user.id:
            return False

        d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
        if not d:
            return False

        # Fetch Voo's Angle log for this discussion if it exists
        angle_log = db.query(VooAngleLog).filter_by(post_id=discussion_id).order_by(VooAngleLog.created_at.desc()).first()
        voo_angle_text = (angle_log.angle or angle_log.opening) if angle_log else "None (Voo has not posted an Angle in this thread yet. Answer directly without mentioning any earlier Angle or Voo Test.)"
        voo_test_text = (angle_log.test or "None") if angle_log else "None"

        replier_user = db.query(User).filter_by(id=replier_user_id).first()
        if not replier_user:
            return False

        # Sync user subscription to ensure latest status
        try:
            from api.utils.sub_utils import sync_user_subscription
            sync_user_subscription(db, replier_user)
        except Exception as se:
            logger.warning(f"[voo-followup] Failed to sync subscription for user {replier_user_id}: {se}")

        trigger_reply = db.query(DiscussionReply).filter_by(id=trigger_reply_id).first()
        if not trigger_reply:
            return False

        replier_handle = (
            replier_user.username if replier_user and replier_user.username
            else (replier_user.name if replier_user and replier_user.name else "builder")
        ).strip().lstrip("@")

        reply_intent = _classify_post_intent(
            post_type="reply",
            title="",
            content=trigger_reply.content or "",
            is_voo_tagged=True,
        )
        is_distress_reply = bool(reply_intent.get("distress"))

        # Resolve tier limits: Starter=0, Pro=1/thread, Premium & 3-day trial=3/thread, Team=unlimited.
        # Crisis/distress (`care`) bypasses all plan limits and thread caps.
        ent = _get_user_voo_tier(replier_user, db=db)
        allowed_per_thread = ent["followups_per_thread"]

        if not is_distress_reply and allowed_per_thread == 0:
            logger.info(f"[voo-followup] Starter user {replier_user_id} hit follow-up gate; posting upgrade teaser.")
            upgrade_msg = (
                f"@{replier_handle} Your 3-day free trial for Voo follow-ups has wrapped up. "
                f"You can keep posting and sharing with builders here anytime, or switch to Pro or Premium whenever you would like ongoing Voo follow-ups."
            )
            teaser_reply = DiscussionReply(
                discussion_id=discussion_id,
                user_id=voo_user.id,
                content=upgrade_msg,
                parent_reply_id=trigger_reply_id,
                tagged_user_ids=[replier_user_id],
            )
            db.add(teaser_reply)
            db.flush()
            db.add(VooFollowupLog(
                post_id=discussion_id,
                parent_message_id=trigger_reply_id,
                replier_user_id=replier_user_id,
                prompt_version=FOLLOWUP_PROMPT_VERSION,
                reply_type="upgrade_teaser",
                changes_original=False,
                reply=upgrade_msg,
                reasoning="Starter plan follow-up gated; prompted upgrade",
                model="static",
            ))
            d.reply_count = (d.reply_count or 0) + 1
            db.commit()
            return True

        user_thread_count = db.query(VooFollowupLog).filter(
            VooFollowupLog.post_id == discussion_id,
            VooFollowupLog.replier_user_id == replier_user_id,
            VooFollowupLog.reply_type.notin_(["upgrade_teaser", "cap_reached", "care"]),
        ).count()

        total_thread_count = db.query(VooFollowupLog).filter(
            VooFollowupLog.post_id == discussion_id,
            VooFollowupLog.reply_type != "care",
        ).count()

        if not is_distress_reply and (
            (allowed_per_thread is not None and user_thread_count >= allowed_per_thread)
            or total_thread_count >= 15
        ):
            logger.info(
                f"[voo-followup] Cap reached for discussion {discussion_id} "
                f"(user_thread_count={user_thread_count}, allowed={allowed_per_thread}, total={total_thread_count})"
            )
            if allowed_per_thread is not None and user_thread_count == allowed_per_thread:
                cap_msg = (
                    f"@{replier_handle} I have shared what I can in this thread for now. "
                    f"Take the next step in the real world this week and share what happens in your reflection."
                )
                cap_reply = DiscussionReply(
                    discussion_id=discussion_id,
                    user_id=voo_user.id,
                    content=cap_msg,
                    parent_reply_id=trigger_reply_id,
                    tagged_user_ids=[replier_user_id],
                )
                db.add(cap_reply)
                db.flush()
                db.add(VooFollowupLog(
                    post_id=discussion_id,
                    parent_message_id=trigger_reply_id,
                    replier_user_id=replier_user_id,
                    prompt_version=FOLLOWUP_PROMPT_VERSION,
                    reply_type="cap_reached",
                    changes_original=False,
                    reply=cap_msg,
                    reasoning=f"Thread per-user cap reached ({allowed_per_thread})",
                    model="static",
                ))
                d.reply_count = (d.reply_count or 0) + 1
                db.commit()
                return True
            return False

        # Debounce join for rapid consecutive replies in the same branch within 2 minutes
        last_voo_reply = db.query(DiscussionReply).filter(
            DiscussionReply.discussion_id == discussion_id,
            DiscussionReply.user_id == voo_user.id
        ).order_by(DiscussionReply.created_at.desc()).first()

        short_window_start = trigger_reply.created_at - timedelta(seconds=120)
        if last_voo_reply and last_voo_reply.created_at and last_voo_reply.created_at > short_window_start:
            debounce_cutoff = last_voo_reply.created_at
        else:
            debounce_cutoff = short_window_start

        recent_user_replies = db.query(DiscussionReply).filter(
            DiscussionReply.discussion_id == discussion_id,
            DiscussionReply.user_id == replier_user_id,
            DiscussionReply.parent_reply_id == trigger_reply.parent_reply_id,
            DiscussionReply.created_at >= debounce_cutoff,
            DiscussionReply.created_at <= trigger_reply.created_at
        ).order_by(DiscussionReply.created_at.asc()).all()

        if recent_user_replies:
            latest_reply_text = "\n\n".join([r.content.strip() for r in recent_user_replies if r.content])
        else:
            latest_reply_text = trigger_reply.content.strip()

        latest_reply_words = latest_reply_text.split()
        latest_reply_trimmed = " ".join(latest_reply_words[:300])

        # Hierarchical context lineage: If replying to a parent comment, extract parent context
        parent_comment_context = ""
        if trigger_reply.parent_reply_id:
            parent_rep = db.query(DiscussionReply).filter_by(id=trigger_reply.parent_reply_id).first()
            if parent_rep:
                pu = db.query(User).filter_by(id=parent_rep.user_id).first()
                ph = (pu.username if pu and pu.username else (pu.name if pu and pu.name else "member")).strip().lstrip("@")
                parent_comment_context = f"[PARENT COMMENT BEING REPLIED TO]\nFrom: @{ph}\n{parent_rep.content.strip()}\n\n"

        if parent_comment_context:
            latest_reply_trimmed = f"{parent_comment_context}[DIRECT QUESTION / FOLLOW-UP TO VOO]\n{latest_reply_trimmed}"
        elif re.search(r"@voo\b", latest_reply_trimmed, re.IGNORECASE):
            latest_reply_trimmed = f"[EXPLICIT @voo MENTION IN COMMENT]\n{latest_reply_trimmed}"

        latest_reply_from = "Asker" if replier_user_id == d.user_id else f"@{replier_handle}"

        # Conversation chain involving Voo (last 12 messages before trigger, oldest first)
        past_replies = db.query(DiscussionReply).filter(
            DiscussionReply.discussion_id == discussion_id,
            DiscussionReply.id != trigger_reply_id,
            DiscussionReply.created_at <= trigger_reply.created_at
        ).order_by(DiscussionReply.created_at.desc()).limit(12).all()
        past_replies.reverse()

        conv_lines = []
        human_reply_lines = []
        reply_by_id = {pr.id: pr for pr in past_replies}
        voo_qa_lines = []
        for pr in past_replies:
            pr_words = (pr.content or "").split()
            pr_trimmed = " ".join(pr_words[:100])
            if pr.user_id == voo_user.id:
                speaker = "Voo"
                parent = reply_by_id.get(pr.parent_reply_id) if pr.parent_reply_id else None
                if parent and parent.id != angle_log_reply_id_fallback(d):
                    p_txt = " ".join((parent.content or "").split()[:60])
                    voo_qa_lines.append(f"Q: {p_txt}\nVoo: {pr_trimmed}")
            elif pr.user_id == d.user_id:
                speaker = "Asker"
                human_reply_lines.append(f"{speaker}: {' '.join(pr_words[:80])}")
            else:
                pu = db.query(User).filter_by(id=pr.user_id).first()
                ph = (pu.username if pu and pu.username else (pu.name if pu and pu.name else "builder")).strip().lstrip("@")
                speaker = f"@{ph}"
                human_reply_lines.append(f"{speaker}: {' '.join(pr_words[:80])}")
            conv_lines.append(f"{speaker}: {pr_trimmed}")

        conversation_str = "\n".join(conv_lines) if conv_lines else "None"
        thread_replies_str = "\n".join(human_reply_lines[-6:]) if human_reply_lines else "None"
        earlier_voo_questions_str = "\n\n".join(voo_qa_lines[-4:]) if voo_qa_lines else "None"

        post_author = db.query(User).filter_by(id=d.user_id).first() if d.user_id else None
        author_handle = (
            f"@{post_author.username}" if post_author and post_author.username
            else (f"@{post_author.name}" if post_author and post_author.name else "@builder")
        ).strip()
        is_author_staff = bool(post_author and (getattr(post_author, "is_admin", False) or getattr(post_author, "is_staff", False)))
        author_role = "lavoo_team" if is_author_staff else "member"
        author_context = _get_member_details(post_author)
        asker_is_author = "yes" if replier_user_id == d.user_id else "no"
        asker_context = _get_member_details(replier_user)
        post_type_label = "Poll" if (d.post_type == "poll" or d.poll_data) else "Question"
        content_words = (d.content or "").strip().split()
        trimmed_content = " ".join(content_words[:1500])

        followup_data, used_model = _generate_voo_followup_reply(
            db=db,
            post_id=discussion_id,
            post_type=post_type_label,
            question_title=d.title,
            question_content=trimmed_content,
            voo_angle=voo_angle_text,
            voo_test=voo_test_text,
            conversation=conversation_str,
            latest_reply_from=latest_reply_from,
            latest_reply_text=latest_reply_trimmed,
            author_handle=author_handle,
            author_role=author_role,
            author_context=author_context,
            earlier_voo_questions=earlier_voo_questions_str,
            thread_replies=thread_replies_str,
            asker_handle=f"@{replier_handle}",
            asker_is_author=asker_is_author,
            asker_context=asker_context,
        )

        if not followup_data or not followup_data.get("respond"):
            logger.info(f"[voo-followup] Follow-up skipped or declined to respond for discussion {discussion_id}")
            return False

        reply_body = (followup_data.get("answer") or followup_data.get("reply") or "").strip()
        if not reply_body:
            return False

        fresh_replier = db.query(User).filter_by(id=replier_user_id).first()
        fresh_handle = (fresh_replier.username if fresh_replier and fresh_replier.username else (fresh_replier.name if fresh_replier and fresh_replier.name else "builder")).strip().lstrip("@")

        full_followup_text = f"@{fresh_handle} {reply_body}"

        voo_reply = DiscussionReply(
            discussion_id=discussion_id,
            user_id=voo_user.id,
            content=full_followup_text,
            parent_reply_id=trigger_reply_id,
            tagged_user_ids=[replier_user_id]
        )
        db.add(voo_reply)
        db.flush()

        is_care = bool(is_distress_reply or followup_data.get("care"))
        logged_reply_type = "care" if is_care else followup_data.get("reply_type", "clarifying")
        if is_care:
            _notify_team_of_distress(db, d, fresh_handle, label="reply")

        try:
            log_entry = VooFollowupLog(
                post_id=discussion_id,
                parent_message_id=trigger_reply_id,
                replier_user_id=replier_user_id,
                prompt_version=FOLLOWUP_PROMPT_VERSION,
                reply_type=logged_reply_type,
                changes_original=bool(followup_data.get("changes_original", False)),
                reply=reply_body,
                reasoning=followup_data.get("reasoning", ""),
                model=used_model
            )
            with db.begin_nested():
                db.add(log_entry)
                db.flush()
        except Exception as log_err:
            logger.warning(f"[voo-followup] VooFollowupLog write skipped for discussion {discussion_id}: {log_err}")

        d.reply_count = (d.reply_count or 0) + 1
        db.commit()

        try:
            _notify_community(
                db, replier_user_id, "voo_followup", "🤖 Voo replied to you",
                f"Voo followed up: \"{reply_body[:60]}...\"",
                f"/dashboard/community?discussionId={discussion_id}",
            )
        except Exception as ne:
            logger.warning(f"[voo-followup] Notification failed: {ne}")

        logger.info(f"[voo-followup] Successfully posted Voo follow-up for discussion {discussion_id}")
        return True

    except Exception as e:
        logger.error(f"[voo-followup] Failed processing follow-up for discussion {discussion_id}: {e}", exc_info=True)
        db.rollback()
        return False
    finally:
        db.close()


async def _process_voo_followup_task(discussion_id: int, trigger_reply_id: int, replier_user_id: int):
    """
    Background worker for Voo Follow-up mode.
    Debounces rapid replies then executes follow-up generation off the FastAPI event loop.
    """
    await asyncio.sleep(3)
    posted = await asyncio.to_thread(_process_voo_followup_sync, discussion_id, trigger_reply_id, replier_user_id)
    if posted:
        await delete_cached(f"community:public_post:{discussion_id}")
        await delete_cached("community:discussions:*")


def angle_log_reply_id_fallback(d: CommunityDiscussion) -> Optional[int]:
    return getattr(d, "voo_reply_id", None)


def _generate_grok_takeaways(
    title: str,
    content: str,
    author_name: str = "A builder",
    post_type: str = "General",
    poll_options: str = "None",
) -> Optional[List[str]]:
    """
    Calls configured LLM (`voo_core` + `voo_summary_system_prompt.txt`) with strict attribution,
    hallucinated-amount rejection (`voo_checks.check_summary`), `{retry_note}` retry, and
    backup failover (`use_web_search=False`). Returns clean 1-3 takeaways or [] on skip.
    """
    total_words = len(f"{title} {content}".split())
    if total_words < 25:
        logger.info(f"[voo-summary] Skipping summary: total words ({total_words}) < 25")
        return []

    system_prompt = get_voo_summary_system_prompt()
    if not system_prompt:
        logger.error("[voo-summary] Summary system prompt is empty")
        return None

    user_prompt_path = os.path.join(os.path.dirname(__file__), "voo_summary_user_prompt.txt")
    try:
        with open(user_prompt_path, "r", encoding="utf-8") as f:
            user_template = f.read()
    except Exception as e:
        logger.error(f"[voo-summary] Failed to read voo_summary_user_prompt.txt: {e}")
        return None

    clean_author = "A builder"
    if author_name and author_name.strip():
        stripped = author_name.strip()
        if stripped.lower() not in ("a builder", "builder", "anonymous", "someone", "unknown", "user"):
            parts = stripped.split()
            first_name = parts[0].lstrip("@")
            if first_name:
                clean_author = first_name

    trimmed_content = " ".join((content or "").split()[:1500])
    base_values = {
        "author_name": clean_author,
        "post_type": post_type or "General",
        "post_title": title or "",
        "post_content": trimmed_content,
        "poll_options": poll_options or "None",
    }

    retry_note = ""
    attempts_plan = [("primary", None), ("primary_retry", None), ("backup", "nvidia")]
    for stage_name, provider_override in attempts_plan:
        user_prompt = _render_voo_template(
            user_template,
            {**base_values, "retry_note": retry_note},
        )
        raw_text, _used_model = _call_voo_llm(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            mode="summary",
            temperature=0.2,
            max_tokens=450,
            use_web_search=False,
            primary_provider=provider_override,
        )
        if not raw_text:
            retry_note = "Return the complete JSON object for the summary."
            continue

        parsed = _parse_json_response(raw_text)
        check_res = _voo_check_summary(parsed, input_text=user_prompt)
        if check_res.ok:
            if check_res.cleaned.get("skip"):
                return []
            return list(check_res.cleaned.get("takeaways") or [])[:3]

        logger.warning(f"[voo-summary] Summary check failed on {stage_name}: {check_res.summary_reason()}")
        retry_note = check_res.format_retry_note()

    return None


def generate_ai_takeaways_for_discussion(discussion_id: int, db: Session, force: bool = False) -> Optional[List[str]]:
    """
    Synchronous / On-demand helper to generate and store takeaways for a discussion.
    Used for Strategy 2 (on-demand lazy generation for previous posts).
    """
    try:
        d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
        if not d:
            return None
        post_type_val = getattr(d, 'post_type', None) or getattr(d, 'type', '') or ''
        if _is_question_discussion(post_type=post_type_val, title=d.title or "", content=d.content or ""):
            logger.info(f"[takeaways] Skipping takeaway generation for discussion {d.id} because it is a question.")
            return None
        if _DISTRESS_HINT_RE.search(f"{d.title or ''} {d.content or ''}"):
            return None
        if not force and d.ai_takeaways is not None and isinstance(d.ai_takeaways, list) and len(d.ai_takeaways) > 0:
            return d.ai_takeaways

        author_user = db.query(User).filter_by(id=d.user_id).first() if d.user_id else None
        author_name = author_user.name if (author_user and author_user.name) else (
            author_user.username if (author_user and author_user.username) else "A builder"
        )
        poll_options_str = "None"
        if isinstance(d.poll_data, dict) and isinstance(d.poll_data.get("options"), list):
            opts = [str(o).strip() for o in d.poll_data["options"] if str(o).strip()]
            if opts:
                poll_options_str = " / ".join(opts)

        takeaways = _generate_grok_takeaways(
            d.title,
            d.content,
            author_name=author_name,
            post_type=post_type_val or "General",
            poll_options=poll_options_str,
        )
        if takeaways is not None:
            try:
                d.ai_takeaways = takeaways
                if len(takeaways) > 0 and d.voo_status == "skipped" and d.voo_reply_id is None:
                    d.voo_status = "untracked"
                db.add(d)
                db.commit()
                db.refresh(d)
                return takeaways
            except Exception as db_err:
                logger.warning(f"[takeaways] Session disconnected during LLM call; saving with fresh session: {db_err}")
                db.rollback()
                with SessionLocal() as fresh_db:
                    fresh_d = fresh_db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
                    if fresh_d:
                        fresh_d.ai_takeaways = takeaways
                        if len(takeaways) > 0 and fresh_d.voo_status == "skipped" and fresh_d.voo_reply_id is None:
                            fresh_d.voo_status = "untracked"
                        fresh_db.add(fresh_d)
                        fresh_db.commit()
                        return takeaways
    except Exception as e:
        logger.error(f"generate_ai_takeaways_for_discussion failed for post {discussion_id}: {e}")
        db.rollback()
    return None


def _generate_takeaways_sync(discussion_id: int, force: bool = False) -> Optional[List[str]]:
    db = SessionLocal()
    try:
        return generate_ai_takeaways_for_discussion(discussion_id, db, force=force)
    finally:
        db.close()


async def _async_generate_takeaways_worker(discussion_id: int, force: bool = False):
    """
    Background worker that runs after FastAPI HTTP response is sent.
    Offloads blocking LLM/DB work from the event loop and invalidates stale feed caches.
    """
    takeaways = await asyncio.to_thread(_generate_takeaways_sync, discussion_id, force)
    if takeaways is not None:
        await delete_cached(f"community:public_post:{discussion_id}")
        await delete_cached("community:discussions:*")


def _log_activity(db: Session, user_id: int, action_type: str, target_id: Optional[int] = None, target_type: Optional[str] = None, target_name: Optional[str] = None):
    try:
        db.add(CommunityActivity(user_id=user_id, action_type=action_type, target_id=target_id, target_type=target_type, target_name=target_name))
        db.commit()
    except Exception as e:
        logger.warning(f"Activity logging failed: {e}")
        db.rollback()


def _channel_dict(ch: CommunityChannel, joined_ids: Optional[set] = None) -> dict:
    is_member = ch.id in joined_ids if joined_ids is not None else False
    return {
        "id": ch.id, "name": ch.name, "slug": ch.slug, "description": ch.description,
        "category": ch.category, "member_count": ch.member_count,
        "members": ch.member_count,  # frontend alias
        "active": True,
        "isJoined": is_member, "is_member": is_member,
        "post_count": ch.post_count,
        "icon": ch.icon, "is_public": ch.is_public,
        "created_at": ch.created_at.isoformat() if ch.created_at else None,
    }


class GiftChopsRequest(BaseModel):
    amount: int


_AUTHOR_GRADIENTS = [
    "from-orange-400 to-rose-500",
    "from-amber-400 to-orange-500",
    "from-rose-400 to-pink-500",
    "from-yellow-400 to-amber-500",
]

# All valid topic slugs that can be stored as post_type
_TOPIC_SLUGS = {
    'what-worked', 'tool-recommendations', 'collaboration-offers',
    'questions', 'shared-wins', 'resources', 'reflections', 'poll',
    'general',
}

_CANONICAL_TOPICS = (
    'what-worked',
    'tool-recommendations',
    'collaboration-offers',
    'questions',
    'shared-wins',
    'resources',
    'reflections',
    'polls',
    'general',
)

_TOPIC_ALIAS_MAP = {
    'all': 'all',
    'what-worked': 'what-worked',
    'what_worked': 'what-worked',
    'whatworked': 'what-worked',
    'tool-recommendations': 'tool-recommendations',
    'tool_recommendations': 'tool-recommendations',
    'tools': 'tool-recommendations',
    'tool-recommendation': 'tool-recommendations',
    'collaboration-offers': 'collaboration-offers',
    'collaboration_offers': 'collaboration-offers',
    'collaboration': 'collaboration-offers',
    'collaborations': 'collaboration-offers',
    'questions': 'questions',
    'question': 'questions',
    'ask-the-community': 'questions',
    'decision-help': 'questions',
    'ask': 'questions',
    'help': 'questions',
    'inquiry': 'questions',
    'advice': 'questions',
    'shared-wins': 'shared-wins',
    'shared_wins': 'shared-wins',
    'wins': 'shared-wins',
    'win': 'shared-wins',
    'shared-win': 'shared-wins',
    'resources': 'resources',
    'resource': 'resources',
    'reflections': 'reflections',
    'reflection': 'reflections',
    'mission_reflection': 'reflections',
    'polls': 'polls',
    'poll': 'polls',
    'general': 'general',
    'discussion': 'general',
}

_STORAGE_POST_TYPE_MAP = {
    **_TOPIC_ALIAS_MAP,
    'reflections': 'reflection',
    'reflection': 'reflection',
    'polls': 'poll',
    'poll': 'poll',
}


def _normalize_canonical_topic(raw_topic: Optional[str]) -> str:
    """Map aliases/plurals onto one of the 9 canonical topic slugs (or 'all')."""
    cleaned = (raw_topic or "").strip().lower()
    if not cleaned:
        return "all"
    if cleaned in _TOPIC_ALIAS_MAP:
        return _TOPIC_ALIAS_MAP[cleaned]
    compact = cleaned.replace("-", "").replace("_", "")
    for key, canonical in _TOPIC_ALIAS_MAP.items():
        if key.replace("-", "").replace("_", "") == compact:
            return canonical
    return cleaned


def _classify_discussion_fields(
    post_type: Optional[str],
    title: Optional[str],
    content: Optional[str],
    poll_data: Any = None,
    analysis_id: Any = None,
    mission_task: Any = None,
    channel_slug: Optional[str] = None,
) -> str:
    """Assign each discussion deterministically to one canonical Build Room topic."""
    pt = (post_type or "").strip().lower()
    ch = (channel_slug or "").strip().lower()

    if poll_data or pt in ("poll", "polls") or ch in ("poll", "polls"):
        return "polls"
    if pt in ("reflection", "reflections", "mission_reflection") or analysis_id or mission_task or ch in ("reflection", "reflections"):
        return "reflections"

    mapped = _TOPIC_ALIAS_MAP.get(pt)
    if mapped and mapped != "general":
        return mapped

    ch_mapped = _TOPIC_ALIAS_MAP.get(ch)
    if pt in ("", "discussion", "general") and ch_mapped and ch_mapped != "general":
        return ch_mapped

    if pt in ("", "discussion", "general") and _is_question_discussion(
        post_type=pt, title=title or "", content=content or ""
    ):
        return "questions"

    return "general"


def _classify_discussion_topic(d: CommunityDiscussion) -> str:
    """Classify a CommunityDiscussion ORM row into its canonical Build Room topic."""
    ch_slug = d.channel.slug if getattr(d, "channel", None) else None
    return _classify_discussion_fields(
        post_type=getattr(d, "post_type", None),
        title=getattr(d, "title", None),
        content=getattr(d, "content", None),
        poll_data=getattr(d, "poll_data", None),
        analysis_id=getattr(d, "analysis_id", None),
        mission_task=getattr(d, "mission_task", None),
        channel_slug=ch_slug,
    )


def _apply_discussion_visibility_filter(query, current_user: Optional[User]):
    """Enforce consistent public vs. tagged_only discussion visibility across endpoints."""
    is_mod_or_admin = bool(
        current_user
        and (getattr(current_user, "is_admin", False) or (getattr(current_user, "role", "") in ("moderator", "admin")))
    )
    if is_mod_or_admin:
        return query
    if current_user:
        return query.filter(
            or_(
                CommunityDiscussion.visibility == "public",
                CommunityDiscussion.visibility == None,
                CommunityDiscussion.user_id == current_user.id,
                func.cast(CommunityDiscussion.tagged_user_ids, String).contains(str(current_user.id)),
            )
        )
    return query.filter(
        or_(
            CommunityDiscussion.visibility == "public",
            CommunityDiscussion.visibility == None,
        )
    )


async def _invalidate_respect_cache():
    """Clear cached Build Room Most Respected and Momentum leaderboards."""
    await delete_cached("community:most_respected:*")
    await delete_cached("community:momentum_leaderboard:*")


async def _invalidate_feed_caches():
    """Clear feed, topic-count, and Most Respected caches whenever discussions change."""
    await delete_cached("community:discussions:*")
    await delete_cached("community:topic_counts:*")
    await _invalidate_respect_cache()


def _compute_topic_counts(db: Session, current_user: Optional[User]) -> Dict[str, int]:
    """Compute real database-backed counts per canonical Build Room topic."""
    counts: Dict[str, int] = {slug: 0 for slug in _CANONICAL_TOPICS}
    channel_slug_map = {
        cid: slug
        for cid, slug in db.query(CommunityChannel.id, CommunityChannel.slug).all()
    }

    rows = _apply_discussion_visibility_filter(
        db.query(
            CommunityDiscussion.post_type,
            CommunityDiscussion.title,
            CommunityDiscussion.content,
            CommunityDiscussion.poll_data,
            CommunityDiscussion.analysis_id,
            CommunityDiscussion.mission_task,
            CommunityDiscussion.channel_id,
        ),
        current_user,
    ).all()

    for p_type, title, content, poll_data, analysis_id, mission_task, channel_id in rows:
        slug = _classify_discussion_fields(
            post_type=p_type,
            title=title,
            content=content,
            poll_data=poll_data,
            analysis_id=analysis_id,
            mission_task=mission_task,
            channel_slug=channel_slug_map.get(channel_id),
        )
        counts[slug] = counts.get(slug, 0) + 1

    mission_refs = _get_cached_mission_reflections(db)
    if mission_refs:
        counts["reflections"] = counts.get("reflections", 0) + len(mission_refs)

    counts["all"] = sum(counts[slug] for slug in _CANONICAL_TOPICS)
    return counts


def _ensure_general_channel(db: Session) -> CommunityChannel:
    """Ensure a General channel exists in community_channels table."""
    ch = db.query(CommunityChannel).filter_by(slug="general").first()
    if not ch:
        ch = CommunityChannel(
            name="General",
            slug="general",
            description="General discussions, founder introductions, and open thoughts.",
            category="General",
            member_count=0,
            post_count=0,
            is_public=True
        )
        db.add(ch)
        try:
            db.commit()
            db.refresh(ch)
        except Exception:
            db.rollback()
            ch = db.query(CommunityChannel).filter_by(slug="general").first()
    return ch


def _slugify(text: str) -> str:
    if not text:
        return "post"
    clean = re.sub(r'[^a-zA-Z0-9\s\-]', '', text).lower().strip()
    slug = re.sub(r'[\s\-]+', '-', clean)
    return slug or "post"


def _get_poll_payload(d: CommunityDiscussion, current_user: Optional[User] = None, db: Optional[Session] = None) -> Optional[dict]:
    poll_data = getattr(d, 'poll_data', None)
    if not poll_data or not isinstance(poll_data, dict):
        return None
    raw_options = poll_data.get("options", [])
    if not raw_options or not isinstance(raw_options, list):
        return None

    votes = getattr(d, 'poll_votes', None)
    if votes is None or not isinstance(votes, list) or len(votes) == 0:
        if db:
            votes = db.query(DiscussionPollVote).filter_by(discussion_id=d.id).all()
        else:
            try:
                from database.pg_connections import SessionLocal
                with SessionLocal() as s:
                    votes = s.query(DiscussionPollVote).filter_by(discussion_id=d.id).all()
            except Exception:
                votes = []

    total_votes = len(votes)
    counts = {}
    user_voted_idx = None

    for v in votes:
        opt_idx = getattr(v, 'option_index', 0)
        counts[opt_idx] = counts.get(opt_idx, 0) + 1
        if current_user and getattr(v, 'user_id', None) == current_user.id:
            user_voted_idx = opt_idx

    formatted_options = []
    for idx, opt in enumerate(raw_options):
        text = opt if isinstance(opt, str) else (opt.get("text", "") if isinstance(opt, dict) else str(opt))
        cnt = counts.get(idx, 0)
        pct = round((cnt / total_votes * 100), 1) if total_votes > 0 else 0.0
        formatted_options.append({
            "id": idx,
            "text": text,
            "votes": cnt,
            "count": cnt,
            "percentage": pct,
        })

    # Calculate expiration status
    expires_at_raw = poll_data.get("expires_at")
    duration_val = poll_data.get("duration", "none")
    is_closed = False
    time_remaining_str = None

    if expires_at_raw:
        try:
            clean_iso = str(expires_at_raw).replace('Z', '+00:00')
            expires_dt = datetime.fromisoformat(clean_iso)
            now = datetime.now(timezone.utc)
            if expires_dt.tzinfo is None:
                expires_dt = expires_dt.replace(tzinfo=timezone.utc)
            
            diff = expires_dt - now
            if diff.total_seconds() <= 0:
                is_closed = True
                time_remaining_str = "Final results · Poll closed"
            else:
                secs = int(diff.total_seconds())
                days = secs // 86400
                hours = (secs % 86400) // 3600
                mins = (secs % 3600) // 60
                if days > 0:
                    time_remaining_str = f"{days}d {hours}h left" if hours > 0 else f"{days}d left"
                elif hours > 0:
                    time_remaining_str = f"{hours}h {mins}m left"
                else:
                    time_remaining_str = f"{max(1, mins)}m left"
        except Exception:
            is_closed = False
            time_remaining_str = None

    return {
        "options": formatted_options,
        "total_votes": total_votes,
        "user_voted_option": user_voted_idx,
        "is_closed": is_closed,
        "expires_at": expires_at_raw,
        "duration": duration_val,
        "time_remaining": time_remaining_str,
    }


def _bg_increment_view_count(discussion_id: int):
    """Increment discussion view count asynchronously in the background."""
    try:
        with SessionLocal() as session:
            session.query(CommunityDiscussion).filter(CommunityDiscussion.id == discussion_id).update(
                {CommunityDiscussion.view_count: func.coalesce(CommunityDiscussion.view_count, 0) + 1}
            )
            session.commit()
    except Exception as e:
        logger.warning(f"[community] Background view count increment error for {discussion_id}: {e}")


def _extract_voo_preview_parts(text: str) -> Tuple[str, Optional[str]]:
    """Extract a punchy <=88-char summary line and optional THE VOO TEST line from a Voo reply."""
    if not text:
        return "", None
    sanitized = text.replace("\\n", "\n").replace("/n", "\n").strip()
    test_line: Optional[str] = None
    main_text = sanitized
    match = re.search(r"(?:^|\n+)THE VOO TEST\s*[:\n]\s*([\s\S]+)$", sanitized, re.IGNORECASE)
    if match:
        main_text = sanitized[:match.start()].strip()
        raw_test = re.sub(r"\s+", " ", match.group(1)).strip()
        test_line = raw_test or None

    # Strip leading greeting ("Hey @handle.", "@handle") so feed preview surfaces Voo's claim first
    headline_src = re.sub(
        r"^(?:(?:hey|hello|hi)\s+)?(?:@[A-Za-z0-9_.-]+|builder|founder)[.,!:]*\s+",
        "",
        main_text,
        flags=re.IGNORECASE,
    ).strip() or main_text
    paragraphs = [p.strip() for p in re.split(r"\n+", headline_src) if p.strip()]
    first_para = re.sub(r"\s+", " ", paragraphs[0]).strip() if paragraphs else ""
    if len(first_para) > 88:
        truncated = first_para[:87].rsplit(" ", 1)[0].rstrip(" ,;:-")
        first_line = f"{truncated or first_para[:87]}…"
    else:
        first_line = first_para
    return first_line, test_line


def _build_voo_preview_map(
    db: Optional[Session],
    discussions: Sequence[CommunityDiscussion],
) -> Dict[int, dict]:
    """Batch-load Voo's folded feed preview (answer summary, test line, followup count) without N+1."""
    if not db or not discussions:
        return {}
    disc_ids = [d.id for d in discussions if getattr(d, "id", None) is not None]
    if not disc_ids:
        return {}

    try:
        voo_user = ensure_voo_bot_user(db)
    except Exception:
        return {}
    if not voo_user:
        return {}

    explicit_reply_ids = [
        d.voo_reply_id for d in discussions if getattr(d, "voo_reply_id", None) is not None
    ]
    explicit_id_by_disc = {
        d.id: d.voo_reply_id
        for d in discussions
        if getattr(d, "id", None) is not None and getattr(d, "voo_reply_id", None) is not None
    }

    filters = [
        (
            (DiscussionReply.discussion_id.in_(disc_ids))
            & (DiscussionReply.user_id == voo_user.id)
            & (DiscussionReply.parent_reply_id.is_(None))
        )
    ]
    if explicit_reply_ids:
        filters.append(DiscussionReply.id.in_(explicit_reply_ids))

    voo_replies = (
        db.query(DiscussionReply)
        .filter(or_(*filters))
        .order_by(DiscussionReply.created_at.asc(), DiscussionReply.id.asc())
        .all()
    )
    if not voo_replies:
        return {}

    reply_by_disc: Dict[int, DiscussionReply] = {}
    for rep in voo_replies:
        did = rep.discussion_id
        if did not in reply_by_disc:
            reply_by_disc[did] = rep
        elif explicit_id_by_disc.get(did) == rep.id:
            reply_by_disc[did] = rep

    matched_disc_ids = list(reply_by_disc.keys())

    angle_log_map: Dict[int, dict] = {}
    try:
        log_rows = (
            db.query(
                VooAngleLog.post_id,
                VooAngleLog.angle_type,
                VooAngleLog.test,
            )
            .filter(VooAngleLog.post_id.in_(matched_disc_ids))
            .order_by(VooAngleLog.created_at.desc(), VooAngleLog.id.desc())
            .all()
        )
        for post_id, angle_type, test_val in log_rows:
            if post_id not in angle_log_map:
                angle_log_map[post_id] = {
                    "angle_type": angle_type,
                    "test": test_val,
                }
    except Exception as e:
        logger.warning(f"[voo-preview] VooAngleLog batch load skipped: {e}")

    followup_counts: Dict[int, int] = {}
    try:
        root_voo_ids = {rep.id for rep in reply_by_disc.values()}
        followup_rows = (
            db.query(DiscussionReply.discussion_id, DiscussionReply.id)
            .filter(
                DiscussionReply.discussion_id.in_(matched_disc_ids),
                DiscussionReply.user_id == voo_user.id,
            )
            .all()
        )
        for disc_id, rep_id in followup_rows:
            if rep_id not in root_voo_ids:
                followup_counts[disc_id] = followup_counts.get(disc_id, 0) + 1
    except Exception as e:
        logger.warning(f"[voo-preview] Followup count batch load skipped: {e}")

    preview_map: Dict[int, dict] = {}
    for did, rep in reply_by_disc.items():
        first_line, test_line = _extract_voo_preview_parts(rep.content or "")
        angle_info = angle_log_map.get(did) or {}
        if not test_line and angle_info.get("test"):
            test_line = re.sub(r"\s+", " ", str(angle_info["test"])).strip() or None
        angle_type = angle_info.get("angle_type")
        preview_map[did] = {
            "reply_id": rep.id,
            "content": rep.content or "",
            "first_line": first_line,
            "test_line": test_line,
            "angle_type": angle_type,
            "is_care": angle_type == "care",
            "followup_count": int(followup_counts.get(did, 0)),
            "created_at": rep.created_at.isoformat() if rep.created_at else None,
        }
    return preview_map


def _discussion_dict(
    d: CommunityDiscussion,
    liked_ids: Optional[set] = None,
    saved_ids: Optional[set] = None,
    include_quoted: bool = True,
    current_user: Optional[User] = None,
    db: Optional[Session] = None,
    recent_likers_map: Optional[Dict[int, List[dict]]] = None,
    voo_preview_map: Optional[Dict[int, dict]] = None,
) -> dict:
    has_liked = d.id in liked_ids if liked_ids is not None else False
    has_saved = d.id in saved_ids if saved_ids is not None else False
    post_type_val = getattr(d, 'post_type', None) or 'discussion'
    resolved_topic = _classify_discussion_topic(d)
    channel_display: Any = resolved_topic

    author_obj = None
    author_is_paid = False
    author_tier = "starter"
    if d.user:
        name = d.user.name or "Member"
        tier_info = _get_user_voo_tier(d.user, db=db)
        author_is_paid = bool(tier_info.get("is_paid"))
        author_tier = str(tier_info.get("tier") or ("pro" if author_is_paid else "starter"))
        role_val = getattr(d.user, 'role', '') or ''
        is_staff = bool(
            getattr(d.user, 'is_staff', False)
            or getattr(d.user, 'is_admin', False)
            or role_val in ('admin', 'moderator', 'lavoo_team')
        )
        author_obj = {
            "id": d.user.id,
            "name": name,
            "username": getattr(d.user, 'username', '') or '',
            "initials": name[:2].upper(),
            "gradient": _AUTHOR_GRADIENTS[d.user.id % len(_AUTHOR_GRADIENTS)],
            "role": role_val,
            "is_staff": is_staff,
            "total_chops": d.user.total_chops or 0,
            "is_paid": author_is_paid,
            "tier": author_tier,
        }

    quoted_dict = None
    if include_quoted and getattr(d, 'quoted_discussion', None) is not None:
        try:
            quoted_dict = _discussion_dict(d.quoted_discussion, liked_ids=liked_ids, saved_ids=saved_ids, include_quoted=False, current_user=current_user, db=db)
        except Exception:
            quoted_dict = None

    spice_cnt = getattr(d, 'spice_count', 0) or 0
    raw_takeaways = getattr(d, 'ai_takeaways', None)

    tagged_ids = getattr(d, 'tagged_user_ids', None) or []
    visibility_val = getattr(d, 'visibility', 'public') or 'public'

    slug_val = _slugify(d.title or "")

    is_q_post = _is_question_discussion(post_type=post_type_val, title=d.title or "", content=d.content or "")
    has_valid_takeaways = bool(raw_takeaways and not is_q_post)
    takeaways_val = raw_takeaways if has_valid_takeaways else None

    recent_likers = []
    if recent_likers_map is not None:
        recent_likers = recent_likers_map.get(d.id, [])
    elif db and (d.like_count or 0) > 0:
        try:
            recent_likes_rows = (
                db.query(User.id, User.name, User.username)
                .join(DiscussionLike, DiscussionLike.user_id == User.id)
                .filter(DiscussionLike.discussion_id == d.id)
                .order_by(DiscussionLike.created_at.desc())
                .limit(3)
                .all()
            )
            recent_likers = [
                {"id": r[0], "name": r[1] or "Member", "username": r[2] or ""}
                for r in recent_likes_rows
            ]
        except Exception:
            recent_likers = []

    return {
        "id": d.id, "channel_id": d.channel_id, "title": d.title, "content": d.content,
        "slug": slug_val,
        "canonical_url": f"https://lavoo.io/l/thebuildroom/posts/{d.id}/{slug_val}",
        "tags": d.tags or [], "like_count": d.like_count, "reply_count": d.reply_count,
        "likes": d.like_count, "replies": d.reply_count,
        "pinned": d.is_pinned, "is_pinned": d.is_pinned,
        "hot": d.like_count >= 10,
        "view_count": d.view_count, "has_liked": has_liked, "liked_by_user": has_liked,
        "isBookmarked": has_saved, "is_saved": has_saved, "saved_by_user": has_saved, "bookmarked": has_saved,
        "chops_gifted": d.chops_gifted or 0,
        "spice_count": spice_cnt, "spiced": spice_cnt, "spices": spice_cnt,
        "quoted_discussion_id": getattr(d, 'quoted_discussion_id', None),
        "quoted_discussion": quoted_dict,
        "takeaways": takeaways_val,
        "has_takeaways": has_valid_takeaways,
        "is_question": is_q_post,
        "author_is_paid": author_is_paid,
        "author_tier": author_tier,
        "type": post_type_val,
        "analysis_id": getattr(d, 'analysis_id', None),
        "analysis_goal": getattr(d, 'analysis_goal', None),
        "mission_task": getattr(d, 'mission_task', None),
        "tagged_user_ids": tagged_ids,
        "visibility": visibility_val,
        "poll": _get_poll_payload(d, current_user=current_user, db=db),
        "voo_status": getattr(d, 'voo_status', 'untracked') or 'untracked',
        "voo_reply_id": getattr(d, 'voo_reply_id', None),
        "voo_preview": voo_preview_map.get(d.id) if voo_preview_map is not None else None,
        "is_resolved": getattr(d, 'is_resolved', False) or False,
        "decision_note": getattr(d, 'decision_note', None),
        "chosen_reply_id": getattr(d, 'chosen_reply_id', None),
        "author": author_obj,
        "channel": channel_display,
        "topic": resolved_topic,
        "recent_likers": recent_likers,
        "created_at": d.created_at.isoformat() if d.created_at else None,
        "updated_at": d.updated_at.isoformat() if d.updated_at else None,
    }


EVENT_TYPE_MAP = {"live": "Live", "workshop": "Workshop", "webinar": "Webinar"}

def _event_dict(ev: CommunityEvent, registered_ids: Optional[set] = None) -> dict:
    is_registered = ev.id in registered_ids if registered_ids is not None else False
    formatted_date = ev.scheduled_at.strftime("%b %d, %Y") if ev.scheduled_at else None
    formatted_time = ev.scheduled_at.strftime("%I:%M %p") if ev.scheduled_at else None
    frontend_type = EVENT_TYPE_MAP.get((ev.event_type or "").lower(), ev.event_type or "Live")
    return {
        "id": ev.id, "title": ev.title, "description": ev.description,
        "event_type": ev.event_type, "type": frontend_type,
        "date": formatted_date, "time": formatted_time,
        "attendees": ev.attendee_count, "attendee_count": ev.attendee_count,
        "registered": is_registered, "is_registered": is_registered,
        "scheduled_at": ev.scheduled_at.isoformat() if ev.scheduled_at else None,
        "duration_minutes": ev.duration_minutes, "max_attendees": ev.max_attendees,
        "host_name": ev.host_name, "meeting_link": ev.meeting_link,
        "created_at": ev.created_at.isoformat() if ev.created_at else None,
    }


# ─── Content moderation ─────────────────────────────────────────────────────

_DEROGATORY_TERMS = {
    "nigger", "nigga", "faggot", "fag", "retard", "retarded", "cunt",
    "kike", "spic", "chink", "gook", "wetback", "tranny", "dyke",
    "whore", "slut", "bitch", "bastard", "asshole", "motherfucker",
    "fuck you", "go fuck", "piece of shit", "piece of crap",
}

def _contains_derogatory_content(text: str) -> bool:
    lowered = text.lower()
    for term in _DEROGATORY_TERMS:
        pattern = r'\b' + re.escape(term) + r'\b'
        if re.search(pattern, lowered):
            return True
    return False


# ─── Pydantic Models ────────────────────────────────────────────────────────

# The same post sent again within this many seconds is a double tap, not a new post.
DUPLICATE_POST_SECONDS = 30


class CreateDiscussionRequest(BaseModel):
    title: str
    content: str
    channel_id: int
    tags: Optional[List[str]] = None
    type: Optional[str] = "discussion"  # "discussion" | "reflection" | "spiced" | "poll"
    tagged_user_ids: Optional[List[int]] = None
    visibility: Optional[str] = "public"  # "public" | "tagged_only"
    poll_options: Optional[List[str]] = None
    poll_duration: Optional[str] = "none"  # "none" | "24h" | "3d" | "7d"


class UpdateDiscussionRequest(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    tags: Optional[List[str]] = None
    type: Optional[str] = None
    channel_id: Optional[int] = None
    visibility: Optional[str] = None
    analysis_id: Optional[int] = None
    step_id: Optional[str] = None
    task_id: Optional[str] = None
    tagged_user_ids: Optional[List[int]] = None


class VotePollRequest(BaseModel):
    option_index: int


class SpiceDiscussionRequest(BaseModel):
    content: str
    title: Optional[str] = None


class CreateReplyRequest(BaseModel):
    content: str
    parent_reply_id: Optional[int] = None
    tagged_user_ids: Optional[List[int]] = None


class ResolveDiscussionRequest(BaseModel):
    decision_note: Optional[str] = None
    chosen_reply_id: Optional[int] = None


class LikeReplyRequest(BaseModel):
    action: str  # "like" | "unlike"


class SaveItemRequest(BaseModel):
    item_id: int
    item_type: str


# ─── Stats ──────────────────────────────────────────────────────────────────

@router.get("/stats")
def get_community_stats(
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db)
):
    try:
        total_channels = db.query(CommunityChannel).count()
        total_discussions = db.query(CommunityDiscussion).count()
        total_events = db.query(CommunityEvent).filter_by(is_published=True).count()
        total_members = db.query(User).count()
        user_channels = db.query(ChannelMember).filter_by(user_id=current_user.id).count() if current_user else 0

        return {"success": True, "data": {
            "total_channels": total_channels,
            "total_discussions": total_discussions,
            "total_events": total_events,
            "total_members": total_members,
            "my_channels": user_channels,
        }}
    except Exception as e:
        logger.error(f"Community stats error: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch community stats")


@router.get("/topic-counts")
async def get_community_topic_counts(
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    """Return real database-backed Build Room post counts per canonical topic."""
    try:
        is_mod = bool(
            current_user
            and (getattr(current_user, "is_admin", False) or getattr(current_user, "role", "") in ("moderator", "admin"))
        )
        scope_key = "mod" if is_mod else (f"user:{current_user.id}" if current_user else "public")
        cache_key = f"community:topic_counts:{scope_key}"
        cached = await get_cached(cache_key)
        if isinstance(cached, dict) and isinstance(cached.get("data"), dict):
            return cached

        counts = _compute_topic_counts(db, current_user)
        response = {"success": True, "data": counts}
        await set_cached(cache_key, response, ttl_seconds=60)
        return response
    except Exception as exc:
        logger.error(f"Topic counts error: {exc}")
        raise HTTPException(status_code=500, detail="Failed to fetch topic counts")


@router.get("/weekly-insight")
async def get_weekly_buildroom_insight(
    background_tasks: BackgroundTasks = None,
    _current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    """Return this week's NVIDIA-synthesized Build Room sidebar insight."""
    try:
        data = get_cached_weekly_insight(db=db, background_tasks=background_tasks)
        return {"success": True, "data": data}
    except Exception as exc:
        logger.error("Weekly Build Room insight fetch error: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch weekly Build Room insight")


@router.post("/weekly-insight/refresh")
async def refresh_weekly_buildroom_insight(
    _admin: User = Depends(admin_required),
    db: Session = Depends(get_db),
):
    """Admin-only: regenerate the current week's Build Room insight via NVIDIA NIM."""
    try:
        data = get_or_generate_weekly_insight(
            db=db,
            force_refresh=True,
            background_tasks=None,
            read_only_if_missing=False,
        )
        return {"success": True, "data": data}
    except Exception as exc:
        logger.error("Weekly Build Room insight refresh error: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to refresh weekly Build Room insight")


# ─── Channels ───────────────────────────────────────────────────────────────

@router.get("/channels/my")
def get_my_channels(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    try:
        memberships = db.query(ChannelMember).filter_by(user_id=current_user.id).all()
        joined = {m.channel_id for m in memberships}
        channels = [_channel_dict(m.channel, joined) for m in memberships if m.channel]
        return {"success": True, "data": channels}
    except Exception as e:
        logger.error(f"Get my channels error: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch your channels")


@router.get("/channels/{channel_name}")
def get_channel_by_name(
    channel_name: str,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db)
):
    ch = db.query(CommunityChannel).filter_by(slug=channel_name).first()
    if not ch:
        raise HTTPException(status_code=404, detail="Channel not found")
    joined = {m.channel_id for m in db.query(ChannelMember.channel_id).filter_by(user_id=current_user.id).all()} if current_user else set()
    return {"success": True, "data": _channel_dict(ch, joined)}


@router.get("/channels")
def get_channels(
    category: Optional[str] = Query(None),
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db)
):
    try:
        _ensure_general_channel(db)
        valid_slugs = list(_TOPIC_SLUGS)
        q = db.query(CommunityChannel).filter(CommunityChannel.slug.in_(valid_slugs))
        if category and category.lower() != "all":
            q = q.filter(CommunityChannel.category == category)
        channels = q.order_by(CommunityChannel.member_count.desc()).all()
        # Batch-fetch memberships to avoid N+1
        joined = {m.channel_id for m in db.query(ChannelMember.channel_id).filter_by(user_id=current_user.id).all()} if current_user else set()
        return {"success": True, "data": [_channel_dict(ch, joined) for ch in channels]}
    except Exception as e:
        logger.error(f"Get channels error: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch channels")


@router.post("/channels/{channel_id}/join")
def join_channel(
    channel_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    ch = db.query(CommunityChannel).filter_by(id=channel_id).first()
    if not ch:
        raise HTTPException(status_code=404, detail="Channel not found")

    existing = db.query(ChannelMember).filter_by(user_id=current_user.id, channel_id=channel_id).first()
    if existing:
        return {"success": True, "message": "Already a member"}

    db.add(ChannelMember(user_id=current_user.id, channel_id=channel_id))
    ch.member_count = (ch.member_count or 0) + 1
    db.commit()
    _log_activity(db, current_user.id, "joined_channel", channel_id, "channel", ch.name)
    return {"success": True, "message": f"Joined {ch.name}"}


@router.post("/channels/{channel_id}/leave")
def leave_channel(
    channel_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    membership = db.query(ChannelMember).filter_by(user_id=current_user.id, channel_id=channel_id).first()
    if not membership:
        raise HTTPException(status_code=404, detail="Not a member")

    ch = db.query(CommunityChannel).filter_by(id=channel_id).first()
    db.delete(membership)
    if ch and ch.member_count > 0:
        ch.member_count -= 1
    db.commit()
    return {"success": True, "message": "Left channel"}


# ─── Discussions ─────────────────────────────────────────────────────────────

def _summarize_mission_title(text: str, max_chars: int = 80) -> str:
    """Word-bounded summary of a mission's full task text for the reflection
    post card's title slot — caps length like the old `[:80]` slice did, but
    never cuts a word in half."""
    text = text.strip()
    if len(text) <= max_chars:
        return text
    words = text.split()
    out, length = [], 0
    for w in words:
        add = len(w) + (1 if out else 0)
        if length + add > max_chars - 1:  # leave room for the ellipsis
            break
        out.append(w)
        length += add
    return (' '.join(out) + '…') if out else text[:max_chars - 1] + '…'


def _resolve_geo_bucket(country_code: Optional[str]) -> str:
    """
    Normalizes a country code into one of four geo buckets:
    - 'NG' -> 'nigeria'
    - 'US' -> 'us'
    - 'GB' / 'UK' -> 'uk'
    - other -> 'row' (Rest of World)
    """
    if not country_code:
        return "row"
    code = country_code.strip().upper()
    if code == "NG":
        return "nigeria"
    if code == "US":
        return "us"
    if code in ("GB", "UK"):
        return "uk"
    return "row"


_BACKEND_IP_GEO_CACHE: dict = {}  # {ip: (country_code, expire_timestamp)}

def _lookup_ip_country(ip: str) -> Optional[str]:
    """
    Fast server-side fallback IP lookup with in-memory caching and short timeout.
    """
    if not ip or ip in ("127.0.0.1", "localhost", "::1") or ip.startswith("192.168.") or ip.startswith("10.") or ip.startswith("172.16."):
        return None
    import time
    now = time.time()
    cached = _BACKEND_IP_GEO_CACHE.get(ip)
    if cached and cached[1] > now:
        return cached[0]

    # Try geojs.io
    try:
        import httpx
        with httpx.Client(timeout=2.0) as client:
            resp = client.get(f"https://get.geojs.io/v1/ip/country/{ip}.json")
            if resp.status_code == 200:
                data = resp.json()
                code = data.get("country")
                if code and len(str(code).strip()) == 2:
                    clean_code = str(code).strip().upper()
                    _BACKEND_IP_GEO_CACHE[ip] = (clean_code, now + 3600)
                    return clean_code
    except Exception:
        pass

    # Fallback to ipwho.is
    try:
        import httpx
        with httpx.Client(timeout=2.0) as client:
            resp = client.get(f"https://ipwho.is/{ip}")
            if resp.status_code == 200:
                data = resp.json()
                code = data.get("country_code")
                if code and len(str(code).strip()) == 2:
                    clean_code = str(code).strip().upper()
                    _BACKEND_IP_GEO_CACHE[ip] = (clean_code, now + 3600)
                    return clean_code
    except Exception:
        pass

    return None


def _extract_country_code(
    request: Optional[Request] = None,
    explicit_country: Optional[str] = None,
    current_user: Optional[User] = None
) -> str:
    """
    Resolves client country from:
    1. Explicit query parameter or query override (e.g., country=NG or country=US)
    2. Cloudflare edge header (cf-ipcountry)
    3. Client forwarded country headers (x-user-country, x-country-code, x-country)
    4. Server-side IP lookup fallback (cached)
    5. User profile country (if available on User model)
    6. Defaults to 'ROW'
    """
    if explicit_country and len(explicit_country.strip()) == 2:
        return explicit_country.strip().upper()

    if request:
        # 1. Check Cloudflare edge header
        cf_country = request.headers.get("cf-ipcountry")
        if cf_country and len(cf_country.strip()) == 2 and cf_country.strip().upper() not in ("XX", "T1"):
            return cf_country.strip().upper()

        # 2. Client forwarded header (sent with 0ms by frontend geo.ts)
        user_country = (
            request.headers.get("x-user-country")
            or request.headers.get("x-country-code")
            or request.headers.get("x-country")
        )
        if user_country and len(user_country.strip()) == 2 and user_country.strip().upper() not in ("XX", "T1"):
            return user_country.strip().upper()

        # 3. Server-side IP geo-lookup fallback (only if headers absent)
        forwarded_for = request.headers.get("x-forwarded-for")
        client_ip = ""
        if forwarded_for and isinstance(forwarded_for, str):
            client_ip = forwarded_for.split(",")[0].strip()
        if not client_ip:
            x_real = request.headers.get("x-real-ip")
            if x_real and isinstance(x_real, str):
                client_ip = x_real.strip()
            elif getattr(request, 'client', None) and hasattr(request.client, 'host') and isinstance(request.client.host, str):
                client_ip = request.client.host.strip()
        if client_ip:
            ip_country = _lookup_ip_country(client_ip)
            if ip_country:
                return ip_country

    if current_user and getattr(current_user, "country", None):
        c = str(current_user.country).strip().upper()
        if len(c) == 2:
            return c

    return "ROW"


_INSIGHT_CARDS_CACHE: dict = {"data": None, "expires_at": 0}

def _get_geo_weighted_insights(db: Session, geo_bucket: str) -> List[dict]:
    """
    Fetches active FounderInsightCard records with 120s in-memory caching:
    - 'us': 60% US : 40% Global
    - 'uk': 60% UK : 40% Global
    - 'nigeria': 60% Nigeria/African Tech : 40% Global
    - 'row': 70% Global : 30% US
    """
    import time
    now = time.time()
    insights_raw = None
    if _INSIGHT_CARDS_CACHE["data"] is not None and _INSIGHT_CARDS_CACHE["expires_at"] > now:
        insights_raw = _INSIGHT_CARDS_CACHE["data"]
    else:
        insights_raw = db.query(FounderInsightCard).filter(FounderInsightCard.is_active == True).order_by(FounderInsightCard.created_at.desc()).all()
        _INSIGHT_CARDS_CACHE["data"] = insights_raw
        _INSIGHT_CARDS_CACHE["expires_at"] = now + 120.0

    if not insights_raw:
        return []

    def _to_dict(card: FounderInsightCard) -> dict:
        return {
            "id": f"insight_{card.id}",
            "type": "founder_insight",
            "isStat": True,
            "big": card.highlight_stat or "",
            "highlight_stat": card.highlight_stat or "",
            "headline": card.insight_text,
            "insight_text": card.insight_text,
            "source": card.source,
            "category": card.category or "global",
            "accent": card.accent_color or "#e87a02",
            "accent_color": card.accent_color or "#e87a02",
            "created_at": card.created_at.isoformat() if card.created_at else None
        }

    # Partition by category
    by_cat: dict = {
        "us": [],
        "uk": [],
        "nigeria": [],
        "global": []
    }

    for card in insights_raw:
        cat = (card.category or "global").lower().strip()
        if cat in ("us", "united_states", "usa", "us_tech"):
            by_cat["us"].append(_to_dict(card))
        elif cat in ("uk", "united_kingdom", "gb", "britain", "uk_tech", "europe"):
            by_cat["uk"].append(_to_dict(card))
        elif cat in ("nigeria", "ng", "african_tech", "africa", "west_africa"):
            by_cat["nigeria"].append(_to_dict(card))
        else:
            by_cat["global"].append(_to_dict(card))

    all_available = [_to_dict(c) for c in insights_raw]

    # Select primary and secondary pools and ratios
    if geo_bucket == "us":
        pool_primary = by_cat["us"]
        pool_secondary = by_cat["global"] or by_cat["nigeria"] or by_cat["uk"]
        ratio_primary, ratio_secondary = 3, 2  # 60% : 40%
    elif geo_bucket == "uk":
        pool_primary = by_cat["uk"]
        pool_secondary = by_cat["global"] or by_cat["us"] or by_cat["nigeria"]
        ratio_primary, ratio_secondary = 3, 2  # 60% : 40%
    elif geo_bucket == "nigeria":
        pool_primary = by_cat["nigeria"]
        pool_secondary = by_cat["global"] or by_cat["us"] or by_cat["uk"]
        ratio_primary, ratio_secondary = 3, 2  # 60% : 40%
    else:  # 'row'
        pool_primary = by_cat["global"] or by_cat["us"]
        pool_secondary = by_cat["us"] or by_cat["uk"] or by_cat["nigeria"]
        ratio_primary, ratio_secondary = 7, 3  # 70% : 30%

    if not pool_primary and not pool_secondary:
        return all_available
    if not pool_primary:
        pool_primary = pool_secondary or all_available
    if not pool_secondary:
        pool_secondary = pool_primary or all_available

    # Generate blended sequence
    blended = []
    total_slots = max(len(pool_primary) + len(pool_secondary), 10)
    p_idx = 0
    s_idx = 0

    while len(blended) < total_slots:
        for _ in range(ratio_primary):
            if pool_primary:
                blended.append(pool_primary[p_idx % len(pool_primary)])
                p_idx += 1
        for _ in range(ratio_secondary):
            if pool_secondary:
                blended.append(pool_secondary[s_idx % len(pool_secondary)])
                s_idx += 1
        if len(blended) >= 30:
            break

    return blended


_PLACEHOLDER_REFLECTION_WORDS = frozenset({
    "test", "testing", "tes", "tesst", "text", "test2", "tessssst", "reesss", "done", "testtt"
})


def _is_valid_reflection_text(text: Any) -> bool:
    """Return True when text is non-empty, >= 3 chars, and not placeholder test copy."""
    if not isinstance(text, str):
        return False
    clean = text.strip()
    return len(clean) >= 3 and clean.lower().strip(".!") not in _PLACEHOLDER_REFLECTION_WORDS


def _parse_user_progress(raw_progress: Any) -> dict:
    """Safely normalize BusinessAnalysis.user_progress JSON string or dict into a dict."""
    if isinstance(raw_progress, dict):
        return raw_progress
    if isinstance(raw_progress, str):
        try:
            parsed = json.loads(raw_progress)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


_MISSION_REFLECTIONS_CACHE: dict = {"data": [], "expires_at": 0}

def _get_cached_mission_reflections(db: Session) -> List[dict]:
    """
    Fetches and caches completed mission roadmap reflection items for 60 seconds
    to prevent querying and parsing multi-MB BusinessAnalysis JSON trees on every feed request.
    """
    import time
    now = time.time()
    if _MISSION_REFLECTIONS_CACHE["data"] and _MISSION_REFLECTIONS_CACHE["expires_at"] > now:
        return _MISSION_REFLECTIONS_CACHE["data"]

    reflections = []
    try:
        # Exclude only users who have explicitly opted out of sharing reflections
        opted_out_user_ids = {
            row[0] for row in db.query(UserSettings.user_id).filter(
                UserSettings.show_mission_comments_in_community == False
            ).all()
        }
        explicit_user_opt_outs = {
            row[0] for row in db.query(User.id).filter(
                User.share_reflections == False
            ).all()
        }
        excluded_ids = opted_out_user_ids.union(explicit_user_opt_outs)

        query = db.query(BusinessAnalysis, User).join(User, BusinessAnalysis.user_id == User.id)
        if excluded_ids:
            query = query.filter(~BusinessAnalysis.user_id.in_(excluded_ids))

        analyses = (
            query
            .filter(BusinessAnalysis.user_progress != None)
            .order_by(BusinessAnalysis.updated_at.desc())
            .limit(30)
            .all()
        )

        seen_reflection_keys = set()

        for analysis, author in analyses:
            up = _parse_user_progress(analysis.user_progress)
            if not up:
                continue

            roadmap_tasks = _flatten_roadmap_tasks(analysis)
            task_by_frontend_id = {t.get('frontend_id'): t.get('text') for t in roadmap_tasks if isinstance(t, dict)}
            task_by_index = {idx + 1: t.get('text') for idx, t in enumerate(roadmap_tasks) if isinstance(t, dict)}

            completion_dates = up.get('completion_dates', {}) if isinstance(up.get('completion_dates'), dict) else {}
            reflections_dict = up.get('reflections', {}) if isinstance(up.get('reflections'), dict) else {}
            # Reflections the owner kept private ("Share to The Build Room" off) never show here.
            private_ids = set(up.get('private_reflections') or []) if isinstance(up.get('private_reflections'), list) else set()
            roadmap_comments = up.get('roadmap_comments', {}) if isinstance(up.get('roadmap_comments'), dict) else {}

            # 1. Primary: Step reflections created on mission step completion
            for step_id, text in reflections_dict.items():
                if step_id in private_ids:
                    continue
                if not _is_valid_reflection_text(text):
                    continue
                clean_text = text.strip()

                ref_key = f"{analysis.id}_{step_id}"
                if ref_key in seen_reflection_keys:
                    continue
                seen_reflection_keys.add(ref_key)

                # Determine task title
                full_title = ""
                if '_action_' in str(step_id):
                    try:
                        step_num = int(str(step_id).split('_action_')[-1])
                        full_title = task_by_index.get(step_num) or ""
                    except Exception:
                        full_title = ""
                if not full_title:
                    full_title = task_by_frontend_id.get(str(step_id)) or ""

                created_at = completion_dates.get(step_id) or (analysis.updated_at.isoformat() if analysis.updated_at else None)

                reflections.append({
                    "id": f"mr_{analysis.id}_{step_id}",
                    "type": "mission_reflection",
                    "title": full_title if full_title else clean_text[:80],
                    "mission_task": full_title if full_title else clean_text[:80],
                    "analysis_goal": analysis.business_goal,
                    "analysis_id": analysis.id,
                    "step_id": str(step_id),
                    "content": clean_text,
                    "excerpt": clean_text[:160],
                    "tags": [],
                    "like_count": 0, "reply_count": 0,
                    "likes": 0, "replies": 0,
                    "pinned": False, "is_pinned": False,
                    "hot": False,
                    "view_count": 0,
                    "has_liked": False, "liked_by_user": False,
                    "chops_gifted": 0,
                    "author": {
                        "id": author.id,
                        "name": author.name or "Member",
                        "initials": (author.name or "M")[:2].upper(),
                        "gradient": _AUTHOR_GRADIENTS[author.id % len(_AUTHOR_GRADIENTS)],
                        "role": getattr(author, 'role', '') or 'Founder',
                        "total_chops": author.total_chops or 0,
                    },
                    "channel": "reflections",
                    "created_at": created_at,
                    "timeAgo": created_at,
                    "updated_at": None,
                })

            # 2. Secondary: Roadmap comments (if user added legacy or extra task comments)
            for task_id, comments in roadmap_comments.items():
                if not isinstance(comments, list):
                    continue
                for comment in comments:
                    if not isinstance(comment, dict) or comment.get('private'):
                        continue
                    text = (comment.get('text') or '').strip()
                    if not _is_valid_reflection_text(text):
                        continue
                    raw_cid = str(comment.get('id') or f"{analysis.id}_{task_id}")
                    if raw_cid.startswith('rc_'):
                        raw_cid = raw_cid[3:]
                    if not raw_cid.startswith(f"{analysis.id}_"):
                        comment_id = f"{analysis.id}_{raw_cid}"
                    else:
                        comment_id = raw_cid

                    ref_key = f"{analysis.id}_{comment_id}"
                    if ref_key in seen_reflection_keys:
                        continue
                    seen_reflection_keys.add(ref_key)

                    created_at = comment.get('createdAt') or (analysis.updated_at.isoformat() if analysis.updated_at else None)
                    full_title = task_by_frontend_id.get(task_id) or ""

                    reflections.append({
                        "id": f"rc_{comment_id}",
                        "type": "mission_reflection",
                        "title": full_title if full_title else text[:80],
                        "mission_task": full_title if full_title else text[:80],
                        "analysis_goal": analysis.business_goal,
                        "analysis_id": analysis.id,
                        "step_id": str(task_id),
                        "task_id": str(task_id),
                        "comment_id": str(comment.get('id') or ''),
                        "content": text,
                        "excerpt": text[:160],
                        "tags": [],
                        "like_count": 0, "reply_count": 0,
                        "likes": 0, "replies": 0,
                        "pinned": False, "is_pinned": False,
                        "hot": False,
                        "view_count": 0,
                        "has_liked": False, "liked_by_user": False,
                        "chops_gifted": 0,
                        "author": {
                            "id": author.id,
                            "name": author.name or "Member",
                            "initials": (author.name or "M")[:2].upper(),
                            "gradient": _AUTHOR_GRADIENTS[author.id % len(_AUTHOR_GRADIENTS)],
                            "role": getattr(author, 'role', '') or 'Founder',
                            "total_chops": author.total_chops or 0,
                        },
                        "channel": "reflections",
                        "created_at": created_at,
                        "timeAgo": created_at,
                        "updated_at": None,
                    })

        # Sort all reflections by creation date descending
        reflections.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        _MISSION_REFLECTIONS_CACHE["data"] = reflections[:30]
        _MISSION_REFLECTIONS_CACHE["expires_at"] = now + 60.0
    except Exception as reflection_err:
        logger.warning(f"Mission reflections fetch error: {reflection_err}")
    return _MISSION_REFLECTIONS_CACHE["data"]


@router.get("/discussions")
async def get_discussions(
    request: Request,
    country: Optional[str] = Query(None),
    channel_id: Optional[int] = Query(None),
    topic: Optional[str] = Query(None),
    limit: int = Query(20, le=100),
    offset: int = Query(0),
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
    q: Optional[str] = Query(None),
    saved_only: bool = Query(False),
):
    try:
        detected_country = _extract_country_code(request, explicit_country=country, current_user=current_user)
        geo_bucket = _resolve_geo_bucket(detected_country)
        normalized_topic = _normalize_canonical_topic(topic)
        topic_filter = normalized_topic if (normalized_topic != "all" and normalized_topic in _CANONICAL_TOPICS) else None
        search_q = (q or "").strip() if isinstance(q, str) else ""
        search_q_lower = search_q.lower()
        use_saved_only = isinstance(saved_only, bool) and saved_only

        is_mod = bool(
            current_user
            and (getattr(current_user, "is_admin", False) or getattr(current_user, "role", "") in ("moderator", "admin"))
        )
        vis_scope = "mod" if is_mod else (f"user:{current_user.id}" if current_user else "public")
        search_tag = hashlib.md5(search_q_lower.encode("utf-8")).hexdigest()[:10] if search_q_lower else "none"
        saved_tag = f"u{current_user.id}" if (use_saved_only and current_user) else ("anon" if use_saved_only else "0")
        cache_key = (
            f"community:discussions:vp2:geo:{geo_bucket}:vis:{vis_scope}:ch:{channel_id}"
            f":top:{topic_filter or 'all'}:q:{search_tag}:sav:{saved_tag}:lim:{limit}:off:{offset}"
        )
        cached = await get_cached(cache_key)
        if cached is not None:
            items = cached.get("data") if isinstance(cached, dict) else (cached if isinstance(cached, list) else None)
            if items and isinstance(items, list):
                # Bypass stale cache if any reflection item is missing mission_task
                # or any DB discussion predates voo_preview / author.is_staff enrichment
                has_stale_item = False
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "mission_reflection" and not item.get("mission_task"):
                        has_stale_item = True
                        break
                    if isinstance(item.get("id"), int) and (
                        "voo_preview" not in item
                        or (isinstance(item.get("author"), dict) and "is_staff" not in item["author"])
                    ):
                        has_stale_item = True
                        break
                if not has_stale_item:
                    post_ids = [i.get("id") for i in items if isinstance(i, dict) and isinstance(i.get("id"), int)]
                    if post_ids:
                        if current_user:
                            user_likes = {row[0] for row in db.query(DiscussionLike.discussion_id).filter(
                                DiscussionLike.user_id == current_user.id,
                                DiscussionLike.discussion_id.in_(post_ids)
                            ).all()}
                            bm_saves = {row[0] for row in db.query(DiscussionBookmark.discussion_id).filter(
                                DiscussionBookmark.user_id == current_user.id,
                                DiscussionBookmark.discussion_id.in_(post_ids)
                            ).all()}
                            tbl_saves = {row[0] for row in db.query(SavedItem.item_id).filter(
                                SavedItem.user_id == current_user.id,
                                SavedItem.item_id.in_(post_ids)
                            ).all()}
                            user_saves = bm_saves.union(tbl_saves)
                            for item in items:
                                if isinstance(item, dict) and isinstance(item.get("id"), int):
                                    pid = item["id"]
                                    item["has_liked"] = pid in user_likes
                                    item["liked_by_user"] = pid in user_likes
                                    item["isBookmarked"] = pid in user_saves
                                    item["is_saved"] = pid in user_saves
                                    item["saved_by_user"] = pid in user_saves
                                    item["bookmarked"] = pid in user_saves
                        else:
                            for item in items:
                                if isinstance(item, dict):
                                    item["has_liked"] = False
                                    item["liked_by_user"] = False
                                    item["isBookmarked"] = False
                                    item["is_saved"] = False
                                    item["saved_by_user"] = False
                                    item["bookmarked"] = False

                        # Rehydrate poll state in real-time for all cached items
                        poll_pids = [
                            i["id"] for i in items
                            if isinstance(i, dict) and isinstance(i.get("id"), int) and (i.get("type") == "poll" or i.get("poll") is not None)
                        ]
                        if poll_pids:
                            poll_discussions = db.query(CommunityDiscussion).filter(CommunityDiscussion.id.in_(poll_pids)).all()
                            poll_map = {p.id: _get_poll_payload(p, current_user=current_user, db=db) for p in poll_discussions}
                            for item in items:
                                if isinstance(item, dict) and item.get("id") in poll_map:
                                    item["poll"] = poll_map[item["id"]]

                        # Rehydrate recent_likers in real-time for all cached items
                        posts_needing_likers = [
                            i.get("id") for i in items
                            if isinstance(i, dict)
                            and isinstance(i.get("id"), int)
                            and ((i.get("like_count") or i.get("likes") or 0) > 0 or not i.get("recent_likers"))
                        ]
                        if posts_needing_likers:
                            try:
                                rl_rows = (
                                    db.query(DiscussionLike.discussion_id, User.id, User.name, User.username)
                                    .join(User, DiscussionLike.user_id == User.id)
                                    .filter(DiscussionLike.discussion_id.in_(posts_needing_likers))
                                    .order_by(DiscussionLike.discussion_id, DiscussionLike.created_at.desc())
                                    .all()
                                )
                                rl_map: Dict[int, List[dict]] = {}
                                for disc_id, u_id, u_name, u_uname in rl_rows:
                                    if disc_id not in rl_map:
                                        rl_map[disc_id] = []
                                    if len(rl_map[disc_id]) < 3:
                                        rl_map[disc_id].append({
                                            "id": u_id,
                                            "name": u_name or "Member",
                                            "username": u_uname or ""
                                        })
                                for item in items:
                                    if isinstance(item, dict) and isinstance(item.get("id"), int):
                                        pid = item["id"]
                                        if pid in rl_map:
                                            item["recent_likers"] = rl_map[pid]
                                        elif "recent_likers" not in item:
                                            item["recent_likers"] = []
                            except Exception as e:
                                logger.warning(f"[community] Cache rehydrate recent_likers error: {e}")

                    return cached

        # Eager load user and channel relationships to eliminate N+1 queries
        saved_id_filter: Optional[set] = None
        if use_saved_only:
            if not current_user:
                empty_resp = {"success": True, "data": [], "total": 0}
                return empty_resp
            bm_all = {row[0] for row in db.query(DiscussionBookmark.discussion_id).filter(
                DiscussionBookmark.user_id == current_user.id
            ).all()}
            tbl_all = {row[0] for row in db.query(SavedItem.item_id).filter(
                SavedItem.user_id == current_user.id,
                or_(SavedItem.item_type.in_(("discussion", "post")), SavedItem.item_type.is_(None)),
            ).all()}
            saved_id_filter = bm_all.union(tbl_all)
            if not saved_id_filter:
                empty_resp = {"success": True, "data": [], "total": 0}
                await set_cached(cache_key, empty_resp, ttl_seconds=60)
                return empty_resp

        q_stmt = _apply_discussion_visibility_filter(
            db.query(CommunityDiscussion).options(
                joinedload(CommunityDiscussion.user),
                joinedload(CommunityDiscussion.channel),
            ),
            current_user,
        )
        if channel_id:
            q_stmt = q_stmt.filter(CommunityDiscussion.channel_id == channel_id)
        if saved_id_filter is not None:
            q_stmt = q_stmt.filter(CommunityDiscussion.id.in_(saved_id_filter))

        search_author_ids: Optional[List[int]] = None
        search_like: Optional[str] = None
        if search_q_lower:
            search_like = f"%{search_q_lower}%"
            search_author_ids = [
                row[0]
                for row in db.query(User.id).filter(
                    or_(
                        func.lower(func.coalesce(User.name, "")).like(search_like),
                        func.lower(func.coalesce(User.username, "")).like(search_like),
                    )
                ).all()
            ]
            search_clauses = [
                func.lower(func.coalesce(CommunityDiscussion.title, "")).like(search_like),
                func.lower(func.coalesce(CommunityDiscussion.content, "")).like(search_like),
                func.lower(func.coalesce(CommunityDiscussion.mission_task, "")).like(search_like),
            ]
            if search_author_ids:
                search_clauses.append(CommunityDiscussion.user_id.in_(search_author_ids))
            q_stmt = q_stmt.filter(or_(*search_clauses))

        total_matching = None
        if topic_filter:
            channel_slug_map = {
                cid: slug for cid, slug in db.query(CommunityChannel.id, CommunityChannel.slug).all()
            }
            candidate_q = _apply_discussion_visibility_filter(
                db.query(
                    CommunityDiscussion.id,
                    CommunityDiscussion.post_type,
                    CommunityDiscussion.title,
                    CommunityDiscussion.content,
                    CommunityDiscussion.poll_data,
                    CommunityDiscussion.analysis_id,
                    CommunityDiscussion.mission_task,
                    CommunityDiscussion.channel_id,
                ),
                current_user,
            )
            if channel_id:
                candidate_q = candidate_q.filter(CommunityDiscussion.channel_id == channel_id)
            if saved_id_filter is not None:
                candidate_q = candidate_q.filter(CommunityDiscussion.id.in_(saved_id_filter))
            if search_like:
                cand_search_clauses = [
                    func.lower(func.coalesce(CommunityDiscussion.title, "")).like(search_like),
                    func.lower(func.coalesce(CommunityDiscussion.content, "")).like(search_like),
                    func.lower(func.coalesce(CommunityDiscussion.mission_task, "")).like(search_like),
                ]
                if search_author_ids:
                    cand_search_clauses.append(CommunityDiscussion.user_id.in_(search_author_ids))
                candidate_q = candidate_q.filter(or_(*cand_search_clauses))
            candidate_rows = candidate_q.order_by(
                CommunityDiscussion.is_pinned.desc(),
                CommunityDiscussion.created_at.desc(),
            ).all()
            matched_ids = [
                rid
                for rid, p_type, title, content, poll_data, analysis_id, mission_task, ch_id in candidate_rows
                if _classify_discussion_fields(
                    post_type=p_type,
                    title=title,
                    content=content,
                    poll_data=poll_data,
                    analysis_id=analysis_id,
                    mission_task=mission_task,
                    channel_slug=channel_slug_map.get(ch_id),
                ) == topic_filter
            ]
            total_matching = len(matched_ids)
            target_ids = matched_ids if topic_filter == "reflections" else matched_ids[offset:offset + limit]
            if target_ids:
                loaded_rows = q_stmt.filter(CommunityDiscussion.id.in_(target_ids)).all()
                by_id = {row.id: row for row in loaded_rows}
                discussions = [by_id[rid] for rid in target_ids if rid in by_id]
            else:
                discussions = []
        else:
            if use_saved_only or search_like:
                total_matching = q_stmt.count()
            discussions = q_stmt.order_by(CommunityDiscussion.is_pinned.desc(), CommunityDiscussion.created_at.desc()).offset(offset).limit(limit).all()

        # Batch-fetch likes and bookmarks to avoid N+1
        discussion_ids = [d.id for d in discussions]
        liked = {row[0] for row in db.query(DiscussionLike.discussion_id).filter(
            DiscussionLike.user_id == current_user.id,
            DiscussionLike.discussion_id.in_(discussion_ids)
        ).all()} if (current_user and discussion_ids) else set()

        bm_saved = {row[0] for row in db.query(DiscussionBookmark.discussion_id).filter(
            DiscussionBookmark.user_id == current_user.id,
            DiscussionBookmark.discussion_id.in_(discussion_ids)
        ).all()} if (current_user and discussion_ids) else set()

        tbl_saved = {row[0] for row in db.query(SavedItem.item_id).filter(
            SavedItem.user_id == current_user.id,
            SavedItem.item_id.in_(discussion_ids)
        ).all()} if (current_user and discussion_ids) else set()

        saved = bm_saved.union(tbl_saved)

        recent_likers_map: Dict[int, List[dict]] = {}
        if discussion_ids:
            try:
                recent_likes_rows = (
                    db.query(DiscussionLike.discussion_id, User.id, User.name, User.username)
                    .join(User, DiscussionLike.user_id == User.id)
                    .filter(DiscussionLike.discussion_id.in_(discussion_ids))
                    .order_by(DiscussionLike.discussion_id, DiscussionLike.created_at.desc())
                    .all()
                )
                for disc_id, u_id, u_name, u_uname in recent_likes_rows:
                    if disc_id not in recent_likers_map:
                        recent_likers_map[disc_id] = []
                    if len(recent_likers_map[disc_id]) < 3:
                        recent_likers_map[disc_id].append({
                            "id": u_id,
                            "name": u_name or "Member",
                            "username": u_uname or ""
                        })
            except Exception as e:
                logger.warning(f"[community] Batch-fetch recent likers failed: {e}")

        voo_preview_map = _build_voo_preview_map(db, discussions)

        result = [
            _discussion_dict(
                d,
                liked_ids=liked,
                saved_ids=saved,
                current_user=current_user,
                db=db,
                recent_likers_map=recent_likers_map,
                voo_preview_map=voo_preview_map,
            )
            for d in discussions
        ]

        if topic_filter == "reflections" and not use_saved_only:
            if not channel_id:
                cached_reflections = _get_cached_mission_reflections(db)
                if cached_reflections:
                    if search_q_lower:
                        cached_reflections = [
                            ref for ref in cached_reflections
                            if search_q_lower in f"{ref.get('title', '')} {ref.get('content', '')} {ref.get('mission_task', '')} {(ref.get('author') or {}).get('name', '')}".lower()
                        ]
                    result.extend(cached_reflections)
                    total_matching = (total_matching or 0) + len(cached_reflections)
            result.sort(
                key=lambda item: (bool(item.get("pinned")), _coerce_utc_datetime(item.get("created_at"))),
                reverse=True,
            )
            result = result[offset:offset + limit]
        elif topic_filter is None and not search_q_lower and not use_saved_only:
            # The insight and reflection cards go on the first page only, so a
            # later page never repeats them (restored: the topic-filter rewrite
            # had dropped this and every page carried every card again).
            first_page = offset == 0
            # Fast cached mission roadmap reflections
            cached_reflections = _get_cached_mission_reflections(db) if first_page else []
            if cached_reflections:
                result.extend(cached_reflections)

            # Interleave Geo-Weighted Builder Insights & Decision Engine Reflections into the discussion stream (4 Standard : 1 Insight : 4 Standard : 1 Reflection)
            try:
                insight_cards = _get_geo_weighted_insights(db, geo_bucket) if first_page else []

                std_posts = [p for p in result if p.get("type") != "mission_reflection"]
                ref_posts = sorted(
                    [p for p in result if p.get("type") == "mission_reflection"],
                    key=lambda x: str(x.get("created_at") or ""),
                    reverse=True
                )

                if (insight_cards or ref_posts) and std_posts:
                    interleaved = []
                    std_i, ins_i, ref_i = 0, 0, 0
                    cycle = 0

                    while std_i < len(std_posts) or ins_i < len(insight_cards) or ref_i < len(ref_posts):
                        # 1. Add up to 4 standard posts
                        for _ in range(4):
                            if std_i < len(std_posts):
                                interleaved.append(std_posts[std_i])
                                std_i += 1

                        # 2. Alternating cadence: Even cycle = Insight, Odd cycle = Decision Engine Reflection
                        if cycle % 2 == 0:
                            if ins_i < len(insight_cards):
                                interleaved.append(insight_cards[ins_i % len(insight_cards)])
                                ins_i += 1
                            elif ref_i < len(ref_posts):
                                interleaved.append(ref_posts[ref_i])
                                ref_i += 1
                        else:
                            if ref_i < len(ref_posts):
                                interleaved.append(ref_posts[ref_i])
                                ref_i += 1
                            elif ins_i < len(insight_cards):
                                interleaved.append(insight_cards[ins_i % len(insight_cards)])
                                ins_i += 1

                        cycle += 1
                        if std_i >= len(std_posts) and ins_i >= len(insight_cards) and ref_i >= len(ref_posts):
                            break

                    result = interleaved
            except Exception as interleave_err:
                logger.warning(f"Feed interleaving error: {interleave_err}")

        matching_members: List[Dict[str, Any]] = []
        if search_q_lower and len(search_q_lower) >= 2 and offset == 0 and not use_saved_only:
            try:
                from api.routes.user.stats import _resolve_level
                search_like_u = f"%{search_q_lower}%"
                matched_users = (
                    db.query(User)
                    .filter(
                        *non_bot_active_user_filters(),
                        or_(
                            func.lower(func.coalesce(User.name, "")).like(search_like_u),
                            func.lower(func.coalesce(User.username, "")).like(search_like_u),
                        ),
                    )
                    .order_by(User.total_chops.desc().nullslast(), User.id.asc())
                    .limit(8)
                    .all()
                )
                if matched_users:
                    mu_ids = [u.id for u in matched_users]
                    post_stats: Dict[int, Dict[str, Any]] = {}
                    post_rows = (
                        db.query(
                            CommunityDiscussion.id,
                            CommunityDiscussion.user_id,
                            CommunityDiscussion.title,
                        )
                        .filter(
                            CommunityDiscussion.user_id.in_(mu_ids),
                            or_(
                                CommunityDiscussion.visibility.is_(None),
                                CommunityDiscussion.visibility != "tagged_only",
                            ),
                        )
                        .order_by(CommunityDiscussion.created_at.desc())
                        .all()
                    )
                    for p_id, uid, p_title in post_rows:
                        entry = post_stats.setdefault(uid, {"count": 0, "latest_id": None, "latest_title": None})
                        entry["count"] += 1
                        if entry["latest_id"] is None:
                            entry["latest_id"] = p_id
                            entry["latest_title"] = p_title
                    for u in matched_users:
                        pinfo = post_stats.get(u.id, {})
                        lvl_info = _resolve_level(int(getattr(u, "total_chops", 0) or 0))
                        matching_members.append({
                            "id": u.id,
                            "name": (u.name or u.username or "Member").strip(),
                            "username": getattr(u, "username", "") or "",
                            "avatar_url": getattr(u, "avatar_url", None),
                            "company_name": getattr(u, "company_name", "") or "",
                            "level_title": lvl_info.get("level_title", "Builder"),
                            "post_count": pinfo.get("count", 0),
                            "latest_post_id": pinfo.get("latest_id"),
                            "latest_post_slug": _slugify(pinfo["latest_title"]) if pinfo.get("latest_title") else None,
                        })
            except Exception as mem_err:
                logger.warning(f"[community] matching_members search error: {mem_err}")

        response: Dict[str, Any] = {"success": True, "data": result}
        if matching_members:
            response["matching_members"] = matching_members
        if total_matching is not None:
            response["total"] = total_matching
        await set_cached(cache_key, response, ttl_seconds=60)
        return response
    except Exception as e:
        logger.error(f"Get discussions error: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch discussions")

@router.post("/cron/process-reflections")
async def cron_process_pending_reflections(db: Session = Depends(get_db)):
    """
    Background Cron Service: Runs every 5 minutes to process completed mission reflections,
    respecting the user's 'show_mission_comments_in_community' preference setting.
    """
    try:
        opted_in_user_ids = {
            row[0] for row in db.query(UserSettings.user_id).filter(
                UserSettings.show_mission_comments_in_community == True
            ).all()
        }

        completed_analyses = db.query(BusinessAnalysis).filter(
            BusinessAnalysis.status == "completed"
        ).order_by(BusinessAnalysis.updated_at.desc()).limit(20).all()

        published_count = 0
        for analysis in completed_analyses:
            if analysis.user_id not in opted_in_user_ids:
                continue

            up = analysis.user_progress or {}
            roadmap_comments = up.get("roadmap_comments", {}) if isinstance(up, dict) else {}
            if not isinstance(roadmap_comments, dict) or not roadmap_comments:
                continue

            for task_id, comments in roadmap_comments.items():
                if not isinstance(comments, list):
                    continue
                for comment in comments:
                    text = comment.get("text", "").strip()
                    if not text:
                        continue
                    user = db.query(User).filter_by(id=analysis.user_id).first()
                    if user:
                        user.total_chops = (user.total_chops or 0) + 50
                        published_count += 1

        db.commit()
        return {"success": True, "published_count": published_count}
    except Exception as e:
        logger.error(f"Cron process reflections error: {e}")
        return {"success": False, "error": str(e)}


@router.get("/discussions/{discussion_id}")
def get_discussion(
    discussion_id: int,
    background_tasks: BackgroundTasks,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db)
):
    d = (
        db.query(CommunityDiscussion)
        .options(
            joinedload(CommunityDiscussion.user),
            joinedload(CommunityDiscussion.channel),
            selectinload(CommunityDiscussion.replies).joinedload(DiscussionReply.user),
            selectinload(CommunityDiscussion.replies).selectinload(DiscussionReply.sub_replies).joinedload(DiscussionReply.user),
        )
        .filter(CommunityDiscussion.id == discussion_id)
        .first()
    )
    if not d:
        raise HTTPException(status_code=404, detail="Discussion not found")

    # Increment view count in background without blocking response or holding DB commit
    background_tasks.add_task(_bg_increment_view_count, d.id)

    # Strategy 2: On-Demand "Lazy" Generation in background if ai_takeaways is NULL (Paid authors only, non-questions)
    author_user = d.user
    post_type_val = getattr(d, 'post_type', None) or getattr(d, 'type', '') or ''
    is_q = _is_question_discussion(post_type=post_type_val, title=d.title or "", content=d.content or "")
    if author_user and d.ai_takeaways is None and not is_q:
        is_eligible_for_takeaways, _ = check_voo_summary_eligibility(author_user, db)
        if is_eligible_for_takeaways:
            background_tasks.add_task(_async_generate_takeaways_worker, d.id)

    def _serialise_reply_node(r) -> dict:
        is_bot = bool(
            (r.user and getattr(r.user, 'is_bot', False))
            or (r.user and getattr(r.user, 'role', '') == 'ai_bot')
            or (r.user and (getattr(r.user, 'username', '') or '').lower() in ('voo', 'vooangle'))
            or (r.user and (getattr(r.user, 'name', '') or '').lower() in ('voo', 'voo angle', "voo's angle"))
        )
        author_name = "Voo's Angle" if is_bot else (r.user.name if r.user else "Member")
        return {
            "id": r.id,
            "content": r.content,
            "like_count": r.like_count,
            "parent_reply_id": r.parent_reply_id,
            "author": {
                "id": r.user.id,
                "name": author_name,
                "username": getattr(r.user, 'username', '') or '',
                "role": getattr(r.user, 'role', '') or '',
                "is_bot": is_bot,
                "is_staff": bool(
                    not is_bot
                    and (
                        getattr(r.user, 'is_staff', False)
                        or getattr(r.user, 'is_admin', False)
                        or (getattr(r.user, 'role', '') or '').lower() in ('admin', 'moderator', 'lavoo_team')
                    )
                ),
                "total_chops": r.user.total_chops or 0,
                "is_paid": bool(
                    (getattr(r.user, 'subscription_status', '') or '').strip().lower()
                    in ("active", "trialing", "pro", "premium", "lifetime")
                ) or bool(getattr(r.user, 'is_admin', False)),
            } if r.user else None,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "sub_replies": [],
        }

    all_replies = (
        db.query(DiscussionReply)
        .options(joinedload(DiscussionReply.user))
        .filter_by(discussion_id=discussion_id)
        .order_by(DiscussionReply.created_at.asc())
        .all()
    )
    reply_map = {r.id: _serialise_reply_node(r) for r in all_replies}
    top_level = []
    for r in all_replies:
        item = reply_map[r.id]
        if r.parent_reply_id and r.parent_reply_id in reply_map:
            reply_map[r.parent_reply_id]["sub_replies"].append(item)
        elif r.parent_reply_id is None:
            top_level.append(item)
    replies = top_level

    liked = {d.id} if (current_user and db.query(DiscussionLike.id).filter_by(user_id=current_user.id, discussion_id=d.id).first()) else set()
    saved = {d.id} if (current_user and db.query(SavedItem.id).filter_by(user_id=current_user.id, item_id=d.id).first()) else set()
    voo_preview_map = _build_voo_preview_map(db, [d])
    data = _discussion_dict(
        d,
        liked_ids=liked,
        saved_ids=saved,
        current_user=current_user,
        db=db,
        recent_likers_map=None,
        voo_preview_map=voo_preview_map,
    )
    data["replies"] = replies
    return {"success": True, "data": data}


@router.get("/discussions/{discussion_id}/takeaways")
def get_discussion_takeaways(
    discussion_id: int,
    background_tasks: BackgroundTasks,
    force: bool = False,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db)
):
    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Discussion not found")

    post_type_val = getattr(d, 'post_type', None) or getattr(d, 'type', '') or ''
    if _is_question_discussion(post_type=post_type_val, title=d.title or "", content=d.content or ""):
        return {"status": "none", "has_takeaways": False, "takeaways": None}

    if not force and d.ai_takeaways is not None and isinstance(d.ai_takeaways, list):
        if len(d.ai_takeaways) == 0:
            return {"status": "none", "has_takeaways": False, "takeaways": None}
        return {"status": "ready", "takeaways": d.ai_takeaways}

    author_user = db.query(User).filter_by(id=d.user_id).first() if d.user_id else None
    if not author_user:
        return {"status": "none", "has_takeaways": False, "takeaways": None}

    is_eligible, _ = check_voo_summary_eligibility(author_user, db)
    if not is_eligible:
        return {"status": "none", "has_takeaways": False, "takeaways": None}

    # Strategy 2: On-Demand Lazy Generation for eligible authors (schedule in background and return status)
    background_tasks.add_task(_async_generate_takeaways_worker, d.id, force=force)
    return {"status": "generating", "takeaways": None}


@router.post("/discussions")
async def create_discussion(
    body: CreateDiscussionRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if _contains_derogatory_content(body.title) or _contains_derogatory_content(body.content):
        raise HTTPException(
            status_code=422,
            detail="Your post contains language that isn't allowed in the Lavoo Build Room. Please review your content and try again."
        )

    # A second identical post from the same person within a few seconds is a
    # double tap on Post (SEO tickets 2, ticket 2: posts 168/170 and 129/130).
    # Hand back the first post instead of making a copy.
    just_posted = (
        db.query(CommunityDiscussion)
        .filter(
            CommunityDiscussion.user_id == current_user.id,
            CommunityDiscussion.title == body.title,
            CommunityDiscussion.content == body.content,
            CommunityDiscussion.created_at >= datetime.now(timezone.utc) - timedelta(seconds=DUPLICATE_POST_SECONDS),
        )
        .order_by(CommunityDiscussion.id.desc())
        .first()
    )
    if just_posted:
        return {
            "success": True,
            "data": _discussion_dict(just_posted, set(), current_user=current_user),
            "total_chops": current_user.total_chops or 0,
            "chops_awarded": 0,
            "duplicate": True,
        }

    ch = None
    if body.channel_id:
        ch = db.query(CommunityChannel).filter_by(id=body.channel_id).first()

    _all_valid_types = {'discussion', 'reflection'} | _TOPIC_SLUGS
    raw_type = (body.type or 'discussion').strip().lower()
    mapped_storage_type = _STORAGE_POST_TYPE_MAP.get(raw_type, raw_type)
    post_type = mapped_storage_type if mapped_storage_type in _all_valid_types else 'discussion'

    if post_type == 'general' or not ch:
        general_ch = _ensure_general_channel(db)
        if post_type == 'general' or not ch:
            ch = general_ch

    tagged_ids = body.tagged_user_ids or []
    if not tagged_ids:
        found_usernames = re.findall(r'@([a-zA-Z0-9_]+)', f"{body.title} {body.content}")
        if found_usernames:
            matching = db.query(User.id).filter(func.lower(User.username).in_([u.lower() for u in found_usernames])).all()
            tagged_ids = [m[0] for m in matching]

    visibility_val = "tagged_only" if body.visibility == "tagged_only" else "public"

    poll_payload = None
    clean_options = [o.strip() for o in (body.poll_options or []) if isinstance(o, str) and o.strip()]
    if post_type == 'poll' or len(clean_options) >= 2:
        if len(clean_options) >= 2:
            post_type = 'poll'
            duration_str = (body.poll_duration or "none").strip().lower()
            expires_at_iso = None
            
            now = datetime.now(timezone.utc)
            if duration_str == "24h" or duration_str == "1d":
                expires_at_iso = (now + timedelta(days=1)).isoformat()
            elif duration_str == "3d":
                expires_at_iso = (now + timedelta(days=3)).isoformat()
            elif duration_str == "7d":
                expires_at_iso = (now + timedelta(days=7)).isoformat()
            else:
                duration_str = "none"

            poll_payload = {
                "options": clean_options,
                "duration": duration_str,
                "expires_at": expires_at_iso
            }

    # Detect if post is an inquiry / question or tags @voo
    is_question = _is_question_discussion(post_type=post_type, title=body.title, content=body.content)
    if post_type in ('discussion', 'general') and is_question:
        post_type = 'questions'
    voo_user = ensure_voo_bot_user(db)
    is_voo_tagged = (voo_user.id in tagged_ids) or bool(re.search(r"@voo\b", f"{body.title} {body.content}", re.IGNORECASE))
    if is_voo_tagged and voo_user.id not in tagged_ids:
        tagged_ids.append(voo_user.id)

    # Entitlement check (distress hint bypasses plan limits immediately)
    has_distress_hint = bool(_DISTRESS_HINT_RE.search(f"{body.title} {body.content}"))
    is_eligible_for_angle, _ = check_voo_angle_eligibility(
        current_user, db, voo_user=voo_user, allow_distress=has_distress_hint
    )
    should_schedule_voo = (is_question or is_voo_tagged or has_distress_hint) and is_eligible_for_angle

    # Fast response time: 60 seconds (~1 minute)
    interval_seconds = int(os.getenv("VOO_BOT_INTERVAL_SECONDS", "60"))
    voo_init_status = "scheduled" if should_schedule_voo else "untracked"
    voo_init_scheduled_for = (datetime.now(timezone.utc) + timedelta(seconds=interval_seconds)) if should_schedule_voo else None

    target_channel_id = ch.id if ch else body.channel_id
    d = CommunityDiscussion(
        channel_id=target_channel_id, user_id=current_user.id,
        title=body.title.strip(), content=body.content.strip(),
        tags=body.tags or [], post_type=post_type,
        tagged_user_ids=tagged_ids, visibility=visibility_val,
        poll_data=poll_payload,
        voo_status=voo_init_status,
        voo_scheduled_for=voo_init_scheduled_for
    )
    db.add(d)
    if ch:
        ch.post_count = (ch.post_count or 0) + 1
    current_user.total_chops = (current_user.total_chops or 0) + 5
    db.commit()
    db.refresh(d)
    await _invalidate_feed_caches()
    
    _log_activity(db, current_user.id, "posted", d.id, "discussion", d.title)

    # Trigger notifications for tagged users
    if tagged_ids:
        for tagged_id in set(tagged_ids):
            if tagged_id != current_user.id:
                try:
                    _notify_community(
                        db, tagged_id, "user_tagged", "You were tagged in a Build Room post!",
                        f'{current_user.name} tagged you in: "{d.title[:60]}"',
                        f"/dashboard/community?discussionId={d.id}",
                    )
                except Exception:
                    pass
        db.commit()

    # Trigger background Voo Angle for questions/polls/@voo, or non-blocking screening for subtle asks/distress
    if should_schedule_voo:
        background_tasks.add_task(_async_fast_voo_angle_worker, d.id, delay_seconds=5)
    elif len((body.content or "").strip().split()) >= 4 or _DISTRESS_HINT_RE.search(f"{body.title} {body.content}"):
        background_tasks.add_task(_async_voo_background_screen, d.id)

    # Automatically schedule background AI Summary for eligible Pro/Premium/3-day-trial posts (not questions or distress)
    is_eligible_for_summary, _ = check_voo_summary_eligibility(current_user, db)
    if is_eligible_for_summary and not is_question and not _DISTRESS_HINT_RE.search(f"{body.title} {body.content}"):
        background_tasks.add_task(_async_generate_takeaways_worker, d.id)

    return {
        "success": True,
        "data": _discussion_dict(d, set(), current_user=current_user),
        "total_chops": current_user.total_chops or 0,
        "chops_awarded": 5
    }


@router.post("/discussions/{discussion_id}/poll/vote")
async def vote_poll(
    discussion_id: int,
    body: VotePollRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Discussion not found")
    if not d.poll_data or not isinstance(d.poll_data, dict):
        raise HTTPException(status_code=400, detail="This discussion is not a poll")

    raw_options = d.poll_data.get("options", [])
    if body.option_index < 0 or body.option_index >= len(raw_options):
        raise HTTPException(status_code=422, detail="Invalid poll option index")

    poll_payload = _get_poll_payload(d, current_user=current_user, db=db)
    if poll_payload and poll_payload.get("is_closed"):
        raise HTTPException(status_code=400, detail="This poll has closed and is no longer accepting votes.")

    # Strictly enforce ONE VOTE per user: if user already voted, return status already_voted with canonical poll
    existing_vote = db.query(DiscussionPollVote).filter_by(
        discussion_id=discussion_id, user_id=current_user.id
    ).first()
    if existing_vote:
        return {
            "status": "already_voted",
            "message": "You have already voted in this poll.",
            "poll": _get_poll_payload(d, current_user=current_user, db=db)
        }

    vote = DiscussionPollVote(
        discussion_id=discussion_id,
        user_id=current_user.id,
        option_index=body.option_index
    )
    db.add(vote)
    db.commit()
    db.expire_all()
    await delete_cached("community:discussions:*")
    await _invalidate_respect_cache()

    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    return {
        "status": "success",
        "poll": _get_poll_payload(d, current_user=current_user, db=db)
    }


@router.get("/public/posts/{discussion_id}")
async def get_public_discussion(
    discussion_id: int,
    db: Session = Depends(get_db)
):
    cache_key = f"community:public_post:{discussion_id}"
    cached = await get_cached(cache_key)
    if cached is not None:
        return cached

    d = (
        db.query(CommunityDiscussion)
        .options(
            joinedload(CommunityDiscussion.user),
            joinedload(CommunityDiscussion.channel),
        )
        .filter(CommunityDiscussion.id == discussion_id)
        .first()
    )
    if not d:
        raise HTTPException(status_code=404, detail="Post not found")
    
    if getattr(d, 'visibility', 'public') == 'tagged_only':
        raise HTTPException(status_code=403, detail="This post is private to tagged members")
        
    discussion_data = _discussion_dict(d, liked_ids=set(), saved_ids=set(), current_user=None, db=db, recent_likers_map=None)
    
    replies_raw = (
        db.query(DiscussionReply)
        .options(joinedload(DiscussionReply.user))
        .filter_by(discussion_id=discussion_id)
        .order_by(DiscussionReply.created_at.asc())
        .all()
    )
    author_ids = list(set([r.user_id for r in replies_raw] + [d.user_id]))
    authors = {u.id: u for u in db.query(User).filter(User.id.in_(author_ids)).all()} if author_ids else {}
    
    reply_map = {}
    for r in replies_raw:
        r_author = authors.get(r.user_id) or r.user
        is_bot = bool(
            getattr(r_author, 'is_bot', False)
            or (r_author and getattr(r_author, 'role', '') == 'ai_bot')
            or (r_author and (getattr(r_author, 'username', '') or '').lower() in ('voo', 'vooangle'))
            or (r_author and (getattr(r_author, 'name', '') or '').lower() in ('voo', 'voo angle', "voo's angle"))
        )
        author_name = "Voo's Angle" if is_bot else (r_author.name if r_author else "Member")
        reply_map[r.id] = {
            "id": r.id,
            "user_id": r.user_id,
            "content": r.content,
            "like_count": r.like_count or 0,
            "chops_gifted": getattr(r, 'chops_gifted', 0) or 0,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "parent_reply_id": r.parent_reply_id,
            "author": {
                "id": r.user_id,
                "name": author_name,
                "username": getattr(r_author, 'username', '') if r_author else '',
                "initials": (author_name or "M")[:2].upper(),
                "role": getattr(r_author, 'role', '') if r_author else '',
                "is_bot": is_bot,
                "is_paid": bool(
                    (getattr(r_author, 'subscription_status', '') or '').strip().lower()
                    in ("active", "trialing", "pro", "premium", "lifetime")
                ) or bool(getattr(r_author, 'is_admin', False) if r_author else False),
            },
            "sub_replies": []
        }

    top_level = []
    for r in replies_raw:
        item = reply_map[r.id]
        if r.parent_reply_id and r.parent_reply_id in reply_map:
            reply_map[r.parent_reply_id]["sub_replies"].append(item)
        elif r.parent_reply_id is None:
            top_level.append(item)

    resp = {
        "success": True,
        "data": {
            **discussion_data,
            "replies": top_level,
            "replies_list": list(reply_map.values()),
            # Whether Google may index this post (api/services/buildroom_seo.py):
            # the page sets "noindex, follow" when it is False.
            "indexable": is_indexable(d, [r.content or "" for r in replies_raw]),
            "off_topic": bool(d.off_topic),
        }
    }
    await set_cached(cache_key, resp, ttl_seconds=60)
    return resp


@router.get("/public/indexable-posts")
async def get_indexable_posts(db: Session = Depends(get_db)):
    """The Build Room posts Google may index, for the sitemap (app/sitemap.ts).
    Same rule as each post's "indexable" (api/services/buildroom_seo.py)."""
    # 1. Cached for 10 minutes: the sitemap is read rarely and the rule is slow-moving.
    cache_key = "community:indexable_posts"
    cached = await get_cached(cache_key)
    if cached is not None:
        return cached
    # 2. Work it out and keep it.
    resp = {"success": True, "data": indexable_posts(db)}
    await set_cached(cache_key, resp, ttl_seconds=600)
    return resp


class OffTopicRequest(BaseModel):
    """Mark a post off-topic (never indexed) or back on-topic."""
    off_topic: bool


@router.post("/discussions/{discussion_id}/off-topic")
async def set_discussion_off_topic(
    discussion_id: int,
    body: OffTopicRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Admins only: mark a Build Room post off-topic for Lavoo, so it is
    always "noindex, follow" and left out of the sitemap (SEO tickets 2,
    ticket 1). Members still see the post."""
    # 1. Admins and moderators only.
    is_mod_or_admin = bool(current_user.is_admin or getattr(current_user, "role", "") in ("moderator", "admin"))
    if not is_mod_or_admin:
        raise HTTPException(status_code=403, detail="Only admins can mark posts off-topic.")
    # 2. Find the post and set the flag.
    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Post not found")
    d.off_topic = body.off_topic
    db.commit()
    # 3. The public post and the sitemap list show the change straight away.
    await delete_cached(f"community:public_post:{discussion_id}")
    await delete_cached("community:indexable_posts")
    return {"success": True, "off_topic": d.off_topic}


def _resolve_reflection_target(
    str_id: str,
    body: Optional[UpdateDiscussionRequest] = None,
    current_user: Optional[User] = None,
    db: Optional[Session] = None
) -> Tuple[Optional[BusinessAnalysis], bool, str, str]:
    """
    Robust resolver for mission reflections and roadmap comments.
    Supports formats:
      - mr_{analysis_id}_{step_id}
      - rc_{comment_id}
      - rc_{analysis_id}_{comment_id}
      - rc_{analysis_id}_{task_id}_{comment_id}
      - comment-... or comment_...
      - Resolves by body.analysis_id and body.step_id/task_id
      - Resolves by searching current_user's analyses and all analyses
    Returns: (analysis, is_rc, clean_id, step_id)
    """
    if not db:
        return None, False, str_id, ""

    is_rc = str_id.startswith("rc_")
    clean_id = str_id
    while clean_id.startswith("mr_") or clean_id.startswith("rc_"):
        if clean_id.startswith("rc_"):
            is_rc = True
        clean_id = clean_id[3:]

    analysis = None
    step_id = ""

    # Strategy 1: clean_id starts with numeric analysis_id
    parts = clean_id.split("_", 1)
    if parts and parts[0].isdigit():
        cand_id = int(parts[0])
        analysis = db.query(BusinessAnalysis).filter_by(id=cand_id).first()
        if analysis:
            step_id = parts[1] if len(parts) > 1 else ""

    # Strategy 2: Explicit analysis_id in request body
    if not analysis and body and getattr(body, "analysis_id", None):
        try:
            cand_id = int(body.analysis_id)
            analysis = db.query(BusinessAnalysis).filter_by(id=cand_id).first()
            if analysis:
                step_id = getattr(body, "step_id", None) or getattr(body, "task_id", None) or clean_id
        except Exception:
            pass

    # Search helper for user_progress
    def search_in_analyses(analyses_list):
        nonlocal analysis, is_rc, step_id, clean_id
        for a in analyses_list:
            up = a.user_progress
            if isinstance(up, str):
                try:
                    up = json.loads(up)
                except Exception:
                    up = {}
            if not isinstance(up, dict):
                continue

            # Check roadmap_comments
            rcs = up.get("roadmap_comments", {})
            if isinstance(rcs, dict):
                for tid, comms in rcs.items():
                    if isinstance(comms, list):
                        for c in comms:
                            if isinstance(c, dict):
                                cid = str(c.get("id") or "")
                                ctext = (c.get("text") or "").strip()
                                if cid and (
                                    cid == clean_id
                                    or cid == str_id
                                    or str_id.endswith(cid)
                                    or cid in str_id
                                    or clean_id in cid
                                    or (parts and len(parts) > 1 and parts[1] == cid)
                                ):
                                    analysis = a
                                    is_rc = True
                                    step_id = tid
                                    clean_id = cid
                                    return True
                                if body and getattr(body, "content", None) and ctext and ctext == body.content.strip():
                                    analysis = a
                                    is_rc = True
                                    step_id = tid
                                    clean_id = cid
                                    return True

            # Check reflections dictionary
            refs = up.get("reflections", {})
            if isinstance(refs, dict):
                for rid, rtext in refs.items():
                    s_rid = str(rid)
                    r_content = (rtext or "").strip() if isinstance(rtext, str) else ""
                    if (
                        s_rid == clean_id
                        or s_rid == str_id
                        or clean_id.endswith(s_rid)
                        or (clean_id.startswith(f"{a.id}_") and s_rid == clean_id[len(f"{a.id}_"):])
                    ):
                        analysis = a
                        is_rc = False
                        step_id = s_rid
                        return True
                    if body and getattr(body, "content", None) and r_content and r_content == body.content.strip():
                        analysis = a
                        is_rc = False
                        step_id = s_rid
                        return True
        return False

    # Strategy 3: Search within current user's analyses
    if not analysis and current_user:
        user_analyses = db.query(BusinessAnalysis).filter_by(user_id=current_user.id).all()
        search_in_analyses(user_analyses)

    # Strategy 4: Fallback search across recent analyses in system
    if not analysis:
        all_analyses = db.query(BusinessAnalysis).order_by(BusinessAnalysis.id.desc()).limit(250).all()
        search_in_analyses(all_analyses)

    return analysis, is_rc, clean_id, step_id


@router.put("/discussions/{discussion_id}")
async def update_discussion(
    discussion_id: str,
    body: UpdateDiscussionRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    str_id = str(discussion_id).strip()
    is_reflection_candidate = (
        str_id.startswith("mr_")
        or str_id.startswith("rc_")
        or str_id.startswith("comment")
        or (body and getattr(body, "type", None) in ("reflection", "reflections", "mission_reflection"))
        or (body and getattr(body, "analysis_id", None) is not None)
    )

    if is_reflection_candidate:
        analysis, is_rc, raw_id, step_id = _resolve_reflection_target(
            str_id=str_id,
            body=body,
            current_user=current_user,
            db=db
        )

        if not analysis:
            raise HTTPException(status_code=404, detail="Analysis or reflection not found")

        # 1. Author / Admin Ownership check
        if analysis.user_id != current_user.id and not getattr(current_user, 'is_admin', False):
            raise HTTPException(status_code=403, detail="You can only edit your own reflections")

        # 2. Paid / Pro Account Requirement check
        sub_status = getattr(current_user, 'subscription_status', '') or ''
        is_subscribed = bool(sub_status.lower() in ("active", "trialing", "pro", "premium", "lifetime")) or bool(getattr(current_user, 'is_admin', False))
        if not is_subscribed:
            raise HTTPException(
                status_code=403,
                detail="Editing reflections is exclusive to Lavoo Pro members. Please upgrade your account to edit reflections."
            )

        # 3. Content moderation check
        if body.content and _contains_derogatory_content(body.content):
            raise HTTPException(
                status_code=422,
                detail="Your reflection content contains language that isn't allowed in the Lavoo Build Room."
            )

        # 4. Apply update to user_progress
        up_raw = analysis.user_progress
        if isinstance(up_raw, str):
            try:
                user_progress = json.loads(up_raw)
            except Exception:
                user_progress = {}
        elif isinstance(up_raw, dict):
            user_progress = up_raw
        else:
            user_progress = {}

        new_content = (body.content or "").strip()

        if is_rc:
            updated_comment = False
            if "roadmap_comments" in user_progress and isinstance(user_progress["roadmap_comments"], dict):
                for t_id, comments in user_progress["roadmap_comments"].items():
                    if isinstance(comments, list):
                        for c in comments:
                            if isinstance(c, dict) and (
                                c.get("id") == raw_id
                                or c.get("id") == str_id
                                or str_id.endswith(str(c.get("id") or ""))
                                or (raw_id and str(c.get("id") or "") in raw_id)
                                or (t_id == step_id and len(comments) == 1)
                            ):
                                c["text"] = new_content
                                updated_comment = True
            if not updated_comment:
                if step_id and "roadmap_comments" in user_progress and isinstance(user_progress["roadmap_comments"], dict):
                    comms = user_progress["roadmap_comments"].get(step_id, [])
                    if isinstance(comms, list) and comms:
                        comms[0]["text"] = new_content
        else:
            if "reflections" not in user_progress or not isinstance(user_progress["reflections"], dict):
                user_progress["reflections"] = {}
            if step_id:
                user_progress["reflections"][step_id] = new_content
                if "_action_" in step_id:
                    try:
                        action_num = step_id.split("_action_")[-1]
                        user_progress["reflections"][action_num] = new_content
                        user_progress["reflections"][int(action_num)] = new_content
                    except Exception:
                        pass
                elif step_id.isdigit():
                    user_progress["reflections"][f"{analysis.id}_action_{step_id}"] = new_content

        analysis.user_progress = user_progress
        flag_modified(analysis, "user_progress")
        analysis.updated_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(analysis)

        # 5. Invalidate caches so reflection updates instantly
        global _MISSION_REFLECTIONS_CACHE
        _MISSION_REFLECTIONS_CACHE["data"] = []
        _MISSION_REFLECTIONS_CACHE["expires_at"] = 0
        await delete_cached("community:discussions:*")
        await delete_cached(f"community:public_post:{str_id}")

        full_title = (body.title or "").strip() or (new_content[:80] if new_content else "Reflection")
        return {
            "success": True,
            "data": {
                "id": str_id,
                "type": "mission_reflection",
                "title": full_title,
                "mission_task": full_title,
                "analysis_goal": analysis.business_goal,
                "analysis_id": analysis.id,
                "step_id": step_id,
                "content": new_content,
                "excerpt": new_content[:160],
                "tags": [],
                "like_count": 0,
                "reply_count": 0,
                "likes": 0,
                "replies": 0,
                "pinned": False,
                "is_pinned": False,
                "hot": False,
                "view_count": 0,
                "has_liked": False,
                "liked_by_user": False,
                "chops_gifted": 0,
                "author": {
                    "id": current_user.id,
                    "name": current_user.name or "Member",
                    "initials": (current_user.name or "M")[:2].upper(),
                    "gradient": _AUTHOR_GRADIENTS[current_user.id % len(_AUTHOR_GRADIENTS)],
                    "role": getattr(current_user, 'role', '') or 'Founder',
                    "total_chops": current_user.total_chops or 0,
                },
                "channel": "reflections",
                "created_at": analysis.updated_at.isoformat() if analysis.updated_at else None,
                "timeAgo": analysis.updated_at.isoformat() if analysis.updated_at else None,
                "updated_at": analysis.updated_at.isoformat() if analysis.updated_at else None,
            }
        }

    try:
        disc_id = int(str_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid post ID")

    d = db.query(CommunityDiscussion).filter_by(id=disc_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Post not found")
    
    # 1. Author / Admin Ownership check
    if d.user_id != current_user.id and not getattr(current_user, 'is_admin', False):
        raise HTTPException(status_code=403, detail="You can only edit your own posts")
    
    # 2. Paid / Pro Account Requirement check
    sub_status = getattr(current_user, 'subscription_status', '') or ''
    is_subscribed = bool(sub_status.lower() in ("active", "trialing", "pro", "premium", "lifetime")) or bool(getattr(current_user, 'is_admin', False))
    if not is_subscribed:
        raise HTTPException(
            status_code=403,
            detail="Editing posts is exclusive to Lavoo Pro members. Please upgrade your account to edit discussions."
        )

    # 3. Content moderation check
    if body.title and _contains_derogatory_content(body.title):
        raise HTTPException(
            status_code=422,
            detail="Your post title contains language that isn't allowed in the Lavoo Build Room."
        )
    if body.content and _contains_derogatory_content(body.content):
        raise HTTPException(
            status_code=422,
            detail="Your post content contains language that isn't allowed in the Lavoo Build Room."
        )

    # 4. Apply updates
    if body.title is not None:
        d.title = body.title.strip()
    if body.content is not None:
        d.content = body.content.strip()
    if body.tags is not None:
        d.tags = body.tags
    if body.visibility in ("public", "tagged_only"):
        d.visibility = body.visibility
    if body.tagged_user_ids is not None:
        old_tagged = set(d.tagged_user_ids or [])
        d.tagged_user_ids = body.tagged_user_ids
        newly_tagged = set(body.tagged_user_ids) - old_tagged
        for tagged_id in newly_tagged:
            if tagged_id != current_user.id:
                try:
                    _notify_community(
                        db, tagged_id, "user_tagged", "You were tagged in a Build Room post!",
                        f'{current_user.name} tagged you in: "{d.title[:60]}"',
                        f"/dashboard/community?discussionId={d.id}",
                    )
                except Exception:
                    pass

    if body.type is not None:
        _all_valid_types = {'discussion', 'reflection'} | _TOPIC_SLUGS
        raw_type = body.type.strip().lower()
        mapped_storage_type = _STORAGE_POST_TYPE_MAP.get(raw_type, raw_type)
        if mapped_storage_type in _all_valid_types:
            d.post_type = mapped_storage_type
            if mapped_storage_type == 'general':
                general_ch = _ensure_general_channel(db)
                if general_ch and d.channel_id != general_ch.id:
                    old_ch = db.query(CommunityChannel).filter_by(id=d.channel_id).first()
                    if old_ch and old_ch.post_count > 0:
                        old_ch.post_count -= 1
                    general_ch.post_count = (general_ch.post_count or 0) + 1
                    d.channel_id = general_ch.id

    if body.channel_id is not None and body.channel_id != d.channel_id and body.type != 'general':
        new_ch = db.query(CommunityChannel).filter_by(id=body.channel_id).first()
        if new_ch:
            old_ch = db.query(CommunityChannel).filter_by(id=d.channel_id).first()
            if old_ch and old_ch.post_count > 0:
                old_ch.post_count -= 1
            new_ch.post_count = (new_ch.post_count or 0) + 1
            d.channel_id = new_ch.id

    # Check if @voo was tagged in updated post
    voo_user = ensure_voo_bot_user(db)
    is_voo_tagged = (voo_user.id in (d.tagged_user_ids or [])) or bool(re.search(r"@voo\b", f"{d.title} {d.content}", re.IGNORECASE))
    if is_voo_tagged and voo_user.id not in (d.tagged_user_ids or []):
        current_tags = list(d.tagged_user_ids or [])
        current_tags.append(voo_user.id)
        d.tagged_user_ids = current_tags

    should_trigger_voo = False
    if is_voo_tagged and d.voo_status not in ("completed", "scheduled"):
        has_voo_reply = db.query(DiscussionReply.id).filter_by(discussion_id=d.id, user_id=voo_user.id).first() is not None
        if not has_voo_reply:
            author_user = db.query(User).filter_by(id=d.user_id).first()
            if author_user:
                is_eligible, _ = check_voo_angle_eligibility(author_user, db, voo_user=voo_user)
                if is_eligible:
                    interval_seconds = int(os.getenv("VOO_BOT_INTERVAL_SECONDS", "60"))
                    d.voo_status = "scheduled"
                    d.voo_scheduled_for = datetime.now(timezone.utc) + timedelta(seconds=interval_seconds)
                    should_trigger_voo = True

    d.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(d)

    if should_trigger_voo and background_tasks:
        background_tasks.add_task(_async_fast_voo_angle_worker, d.id, delay_seconds=5)
    await _invalidate_feed_caches()
    await delete_cached(f"community:public_post:{disc_id}")

    liked = {l.discussion_id for l in db.query(DiscussionLike).filter_by(user_id=current_user.id).all()} if current_user else set()
    saved = {b.discussion_id for b in db.query(DiscussionBookmark).filter_by(user_id=current_user.id).all()} if current_user else set()

    return {
        "success": True,
        "data": _discussion_dict(d, liked_ids=liked, saved_ids=saved, current_user=current_user)
    }


@router.put("/reflections/{reflection_id}")
async def update_reflection_endpoint(
    reflection_id: str,
    body: UpdateDiscussionRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Direct alias for editing a mission reflection"""
    return await update_discussion(discussion_id=reflection_id, body=body, background_tasks=background_tasks, current_user=current_user, db=db)


@router.delete("/discussions/{discussion_id}")
async def delete_discussion(
    discussion_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    str_id = str(discussion_id).strip()
    is_reflection_candidate = (
        str_id.startswith("mr_")
        or str_id.startswith("rc_")
        or str_id.startswith("comment")
    )
    if is_reflection_candidate:
        analysis, is_rc, raw_id, step_id = _resolve_reflection_target(
            str_id=str_id,
            current_user=current_user,
            db=db
        )
        if not analysis:
            raise HTTPException(status_code=404, detail="Analysis or reflection not found")
        if analysis.user_id != current_user.id and not getattr(current_user, 'is_admin', False):
            raise HTTPException(status_code=403, detail="You can only delete your own reflections")

        up_raw = analysis.user_progress
        if isinstance(up_raw, str):
            try:
                user_progress = json.loads(up_raw)
            except Exception:
                user_progress = {}
        elif isinstance(up_raw, dict):
            user_progress = up_raw
        else:
            user_progress = {}

        if is_rc:
            if "roadmap_comments" in user_progress and isinstance(user_progress["roadmap_comments"], dict):
                for t_id, comments in list(user_progress["roadmap_comments"].items()):
                    if isinstance(comments, list):
                        user_progress["roadmap_comments"][t_id] = [
                            c for c in comments
                            if isinstance(c, dict)
                            and c.get("id") != raw_id
                            and c.get("id") != str_id
                            and not str_id.endswith(str(c.get("id") or ""))
                        ]
        else:
            if "reflections" in user_progress and isinstance(user_progress["reflections"], dict):
                if step_id:
                    user_progress["reflections"].pop(step_id, None)
                    if "_action_" in step_id:
                        try:
                            action_num = step_id.split("_action_")[-1]
                            user_progress["reflections"].pop(action_num, None)
                        except Exception:
                            pass
                    elif step_id.isdigit():
                        user_progress["reflections"].pop(f"{analysis.id}_action_{step_id}", None)

        analysis.user_progress = user_progress
        flag_modified(analysis, "user_progress")
        analysis.updated_at = datetime.now(timezone.utc)
        db.commit()

        global _MISSION_REFLECTIONS_CACHE
        _MISSION_REFLECTIONS_CACHE["data"] = []
        _MISSION_REFLECTIONS_CACHE["expires_at"] = 0
        await _invalidate_feed_caches()
        return {"success": True, "message": "Reflection deleted successfully"}

    try:
        disc_id = int(str_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid post ID")

    d = db.query(CommunityDiscussion).filter_by(id=disc_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Post not found")
    if d.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="You can only delete your own posts")
    ch = db.query(CommunityChannel).filter_by(id=d.channel_id).first()
    if ch and ch.post_count > 0:
        ch.post_count -= 1
    db.delete(d)
    db.commit()
    await _invalidate_feed_caches()
    await delete_cached(f"community:discussions:user:{current_user.id}:ch:{d.channel_id}:lim:20:off:0")
    await delete_cached(f"community:discussions:user:{current_user.id}:ch:None:lim:20:off:0")
    return {"success": True}


@router.delete("/reflections/{reflection_id}")
async def delete_reflection_endpoint(
    reflection_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Direct alias for deleting a mission reflection"""
    return await delete_discussion(discussion_id=reflection_id, current_user=current_user, db=db)


@router.post("/discussions/{discussion_id}/pin")
def pin_discussion(
    discussion_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Post not found")
    # Anyone can pin/unpin any post
    d.is_pinned = not d.is_pinned
    db.commit()
    return {"success": True, "pinned": d.is_pinned}


@router.post("/discussions/{discussion_id}/like")
async def like_discussion(
    discussion_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Discussion not found")

    existing = db.query(DiscussionLike).filter_by(user_id=current_user.id, discussion_id=discussion_id).first()
    if existing:
        # Unlike
        db.delete(existing)
        d.like_count = max(0, (d.like_count or 0) - 1)
        db.commit()
        await delete_cached("community:discussions:*")
        await delete_cached(f"community:public_post:{discussion_id}")
        await _invalidate_respect_cache()
        recent_likes_rows = (
            db.query(User.id, User.name, User.username)
            .join(DiscussionLike, DiscussionLike.user_id == User.id)
            .filter(DiscussionLike.discussion_id == discussion_id)
            .order_by(DiscussionLike.created_at.desc())
            .limit(3)
            .all()
        )
        recent_likers = [
            {"id": r[0], "name": r[1] or "Member", "username": r[2] or ""}
            for r in recent_likes_rows
        ]
        return {"success": True, "liked": False, "like_count": d.like_count, "recent_likers": recent_likers}

    db.add(DiscussionLike(user_id=current_user.id, discussion_id=discussion_id))
    d.like_count = (d.like_count or 0) + 1
    db.flush()

    # One-time milestone: award +5 Chops once a post reaches at least 5 peer "cooked" reactions.
    cooked_chops_awarded = 0
    cooked_milestone_author_id: Optional[int] = None
    if d.user_id and (d.like_count or 0) >= 5 and not getattr(d, "cooked_milestone_awarded", False):
        peer_cook_count = (
            db.query(func.count(DiscussionLike.id))
            .filter(
                DiscussionLike.discussion_id == discussion_id,
                DiscussionLike.user_id != d.user_id,
            )
            .scalar()
            or 0
        )
        if peer_cook_count >= 5:
            milestone_updated = (
                db.query(CommunityDiscussion)
                .filter(
                    CommunityDiscussion.id == discussion_id,
                    or_(
                        CommunityDiscussion.cooked_milestone_awarded == False,
                        CommunityDiscussion.cooked_milestone_awarded.is_(None),
                    ),
                )
                .update({"cooked_milestone_awarded": True}, synchronize_session=False)
            )
            if milestone_updated == 1:
                d.cooked_milestone_awarded = True
                post_author = db.query(User).filter_by(id=d.user_id).first()
                if post_author:
                    post_author.total_chops = (post_author.total_chops or 0) + 5
                    cooked_chops_awarded = 5
                    cooked_milestone_author_id = post_author.id
                    try:
                        with db.begin_nested():
                            db.add(
                                ChopsAward(
                                    user_id=post_author.id,
                                    amount=5,
                                    reason="cooked_milestone",
                                    note=f"5 cooked on '{(d.title or '')[:50]}'",
                                )
                            )
                            db.flush()
                    except Exception as ca_err:
                        logger.warning(f"[cooked-milestone] ChopsAward log skipped: {ca_err}")

    db.commit()
    await delete_cached("community:discussions:*")
    await delete_cached(f"community:public_post:{discussion_id}")
    await _invalidate_respect_cache()

    if cooked_milestone_author_id:
        try:
            _notify_community(
                db,
                cooked_milestone_author_id,
                "chops_received",
                "Respected + 5 Chops / 5 cooked",
                f"Your post '{(d.title or '')[:60]}' reached 5 cooked reactions.",
                f"/l/thebuildroom/posts/{discussion_id}",
            )
        except Exception as notif_err:
            logger.warning(f"[cooked-milestone] Notification creation failed: {notif_err}")
        _log_activity(db, cooked_milestone_author_id, "cooked_milestone", discussion_id, "discussion", d.title)

    # Notify post owner (skip when liking own post)
    try:
        if d.user_id and d.user_id != current_user.id:
            actor_name = current_user.name or 'Someone'
            _notify_community(
                db, d.user_id, "community_cooked", f"{actor_name} thinks you cooked.",
                f"{actor_name} thinks you cooked with your post '{d.title[:60]}'",
                f"/dashboard/community/post/{discussion_id}",
            )
    except Exception as notif_err:
        logger.warning(f"Cooked notification creation failed: {notif_err}")

    _log_activity(db, current_user.id, "cooked", discussion_id, "discussion", d.title)

    recent_likes_rows = (
        db.query(User.id, User.name, User.username)
        .join(DiscussionLike, DiscussionLike.user_id == User.id)
        .filter(DiscussionLike.discussion_id == discussion_id)
        .order_by(DiscussionLike.created_at.desc())
        .limit(3)
        .all()
    )
    recent_likers = [
        {"id": r[0], "name": r[1] or "Member", "username": r[2] or ""}
        for r in recent_likes_rows
    ]
    return {
        "success": True,
        "liked": True,
        "like_count": d.like_count,
        "recent_likers": recent_likers,
        "cooked_chops_awarded": cooked_chops_awarded,
    }


@router.post("/discussions/{discussion_id}/gift_chops")
def gift_chops_to_discussion(
    discussion_id: int,
    body: GiftChopsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Discussion not found")
    if body.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    if (current_user.total_chops or 0) < body.amount:
        raise HTTPException(status_code=400, detail="Insufficient chops")

    current_user.total_chops = (current_user.total_chops or 0) - body.amount

    if d.user_id and d.user_id != current_user.id:
        author = db.query(User).filter_by(id=d.user_id).first()
        if author:
            author.total_chops = (author.total_chops or 0) + body.amount

    d.chops_gifted = (d.chops_gifted or 0) + body.amount
    db.commit()

    # Notify post owner (skip when gifting self)
    try:
        if d.user_id and d.user_id != current_user.id:
            _notify_community(
                db, d.user_id, "community_chops",
                f"{current_user.name or 'Someone'} gifted you {body.amount} Chops!",
                f"You received {body.amount} Chops for your post '{d.title[:60]}'",
                f"/dashboard/community/post/{discussion_id}",
            )
    except Exception as notif_err:
        logger.warning(f"Gift chops notification creation failed: {notif_err}")

    _log_activity(db, current_user.id, "gifted_chops", discussion_id, "discussion", d.title)
    return {"success": True, "chops_gifted": d.chops_gifted, "remaining_chops": current_user.total_chops}


@router.post("/discussions/{discussion_id}/spice")
async def spice_discussion(
    discussion_id: int,
    body: SpiceDiscussionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Discussion not found")

    content_text = (body.content or "").strip()
    if not content_text:
        raise HTTPException(status_code=400, detail="Spice insight content cannot be empty")

    title_text = (body.title or "").strip()[:120]
    if _contains_derogatory_content(content_text) or (title_text and _contains_derogatory_content(title_text)):
        raise HTTPException(
            status_code=422,
            detail="Your spice contains language that isn't allowed in the Lavoo Build Room. Please review your content and try again."
        )

    # Increment spice count on original discussion
    d.spice_count = (d.spice_count or 0) + 1

    # Create new discussion referencing original post as a quoted post
    spiced_post = CommunityDiscussion(
        channel_id=d.channel_id,
        user_id=current_user.id,
        title=title_text or d.title[:80],
        content=content_text,
        tags=d.tags or [],
        post_type="spiced",
        quoted_discussion_id=d.id,
    )
    db.add(spiced_post)

    # Award user chops for spicing / contributing insight
    current_user.total_chops = (current_user.total_chops or 0) + 10
    db.commit()
    db.refresh(spiced_post)

    # Notify original post owner (unless spicing own post)
    try:
        if d.user_id and d.user_id != current_user.id:
            _notify_community(
                db, d.user_id, "community_spice", f"{current_user.name or 'Someone'} spiced your post",
                content_text[:120], f"/dashboard/community/post/{d.id}",
            )
    except Exception as notif_err:
        logger.warning(f"Spice notification creation failed: {notif_err}")

    _log_activity(db, current_user.id, "spiced", d.id, "discussion", d.title)
    await _invalidate_feed_caches()
    await delete_cached(f"community:public_post:{d.id}")
    await delete_cached(f"community:discussions:user:{current_user.id}:ch:{d.channel_id}:lim:20:off:0")
    await delete_cached(f"community:discussions:user:{current_user.id}:ch:None:lim:20:off:0")

    liked = {spiced_post.id} if db.query(DiscussionLike).filter_by(user_id=current_user.id, discussion_id=spiced_post.id).first() else set()
    return {
        "success": True,
        "data": _discussion_dict(spiced_post, liked),
        "original_spice_count": d.spice_count,
    }


@router.post("/discussions/{discussion_id}/replies")
async def reply_to_discussion(
    discussion_id: int,
    body: CreateReplyRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Discussion not found")

    # Validate parent_reply_id belongs to the same discussion
    parent_reply_id = body.parent_reply_id
    if parent_reply_id is not None:
        parent = db.query(DiscussionReply).filter_by(id=parent_reply_id, discussion_id=discussion_id).first()
        if not parent:
            raise HTTPException(status_code=404, detail="Parent reply not found")

    tagged_ids = body.tagged_user_ids or []
    if not tagged_ids:
        found_usernames = re.findall(r'@([a-zA-Z0-9_]+)', body.content)
        if found_usernames:
            matching = db.query(User.id).filter(func.lower(User.username).in_([u.lower() for u in found_usernames])).all()
            tagged_ids = [m[0] for m in matching]

    reply = DiscussionReply(
        discussion_id=discussion_id,
        user_id=current_user.id,
        content=body.content.strip(),
        parent_reply_id=parent_reply_id,
        tagged_user_ids=tagged_ids
    )
    db.add(reply)
    # Count all replies (including nested) so comment badge is accurate
    d.reply_count = (d.reply_count or 0) + 1
    current_user.total_chops = (current_user.total_chops or 0) + 5

    # Trigger Voo bot 1-minute answer timer for questions if author is eligible
    author_user = db.query(User).filter_by(id=d.user_id).first() if d.user_id else None
    if author_user:
        is_eligible_for_angle, _ = check_voo_angle_eligibility(author_user, db)
    else:
        is_eligible_for_angle = False

    is_pending_question = getattr(d, "voo_status", "untracked") == "pending_replies"
    is_untracked_question = (
        getattr(d, "voo_status", "untracked") == "untracked"
        and _is_question_discussion(getattr(d, "post_type", "") or "", d.title or "", d.content or "")
    )
    if (
        (is_pending_question or is_untracked_question)
        and is_eligible_for_angle
        and current_user.id != d.user_id
        and not getattr(current_user, "is_bot", False)
        and not getattr(d, "is_resolved", False)
        and getattr(d, "voo_status", "untracked") not in ("completed", "skipped")
    ):
        interval_seconds = int(os.getenv("VOO_BOT_INTERVAL_SECONDS", "60"))
        d.voo_status = "scheduled"
        d.voo_scheduled_for = datetime.now(timezone.utc) + timedelta(seconds=interval_seconds)
        logger.info(f"[voo-bot] Scheduled Voo answer for discussion {discussion_id} in {interval_seconds}s (at {d.voo_scheduled_for})")
        background_tasks.add_task(_async_fast_voo_angle_worker, d.id, delay_seconds=5)

    db.commit()
    db.refresh(reply)
    await delete_cached(f"community:public_post:{discussion_id}")
    await delete_cached("community:discussions:*")
    await _invalidate_respect_cache()

    # Notify post owner (skip when replying to own post)
    try:
        if d.user_id and d.user_id != current_user.id:
            _notify_community(
                db, d.user_id, "community_reply", f"{current_user.name or 'Someone'} replied to your post",
                body.content.strip()[:120], f"/dashboard/community?discussionId={discussion_id}",
            )

        # Notify tagged users in reply
        if tagged_ids:
            for tagged_id in set(tagged_ids):
                if tagged_id != current_user.id and tagged_id != d.user_id:
                    _notify_community(
                        db, tagged_id, "user_tagged", "You were tagged in a reply!",
                        f"{current_user.name} tagged you in a reply on: \"{d.title[:60]}\"",
                        f"/dashboard/community?discussionId={discussion_id}",
                    )

        db.commit()
    except Exception as notif_err:
        logger.warning(f"Notification creation failed: {notif_err}")

    # Voo Follow-up trigger check (Spec Section 5)
    voo_user = ensure_voo_bot_user(db)
    if current_user.id != voo_user.id:
        is_replying_to_voo = False
        if parent_reply_id is not None:
            parent_rep = db.query(DiscussionReply).filter_by(id=parent_reply_id).first()
            if parent_rep and parent_rep.user_id == voo_user.id:
                is_replying_to_voo = True

        tags_voo = bool(re.search(r"@voo\b", body.content, re.IGNORECASE))
        if is_replying_to_voo or tags_voo:
            logger.info(f"[voo-followup] Queuing follow-up task for discussion {discussion_id}, reply {reply.id} by user {current_user.id}")
            background_tasks.add_task(_process_voo_followup_task, discussion_id, reply.id, current_user.id)

    _log_activity(db, current_user.id, "replied", discussion_id, "discussion", d.title)
    return {"success": True, "data": {
        "id": reply.id, "content": reply.content, "like_count": 0,
        "parent_reply_id": reply.parent_reply_id,
        "author": {
            "id": current_user.id,
            "name": current_user.name,
            "username": getattr(current_user, 'username', '') or '',
            "role": getattr(current_user, 'role', '') or '',
            "is_bot": getattr(current_user, 'is_bot', False) or False,
            "total_chops": current_user.total_chops or 0,
        },
        "created_at": reply.created_at.isoformat() if reply.created_at else None,
        "sub_replies": [],
    }}


@router.post("/discussions/{discussion_id}/retrigger-voo")
async def retrigger_voo_for_discussion(
    discussion_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Team or eligible post-author trigger to generate Voo's Angle for an unanswered or skipped discussion."""
    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Discussion not found")

    is_team = bool(getattr(current_user, "is_admin", False) or getattr(current_user, "is_staff", False))
    is_author = d.user_id == current_user.id
    if not is_team:
        if not is_author:
            raise HTTPException(status_code=403, detail="Only the post author or Lavoo team can retrigger Voo")
        is_eligible, limit_reason = check_voo_angle_eligibility(current_user, db)
        if not is_eligible:
            raise HTTPException(status_code=403, detail=limit_reason or "Daily Voo limit reached")

    recovered = await recover_skipped_voo_posts(db=db, post_ids=[discussion_id])
    db.expire_all()
    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    return {
        "success": bool(recovered or d.voo_reply_id),
        "discussion_id": discussion_id,
        "voo_status": d.voo_status,
        "voo_reply_id": d.voo_reply_id,
    }


@router.patch("/discussions/{discussion_id}/resolve")
async def resolve_discussion(
    discussion_id: int,
    body: Optional[ResolveDiscussionRequest] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Marks a question discussion as resolved.
    Preserves decision note & chosen reply highlight without awarding Chops
    (Chops for value come from community `cooked` milestones and gifts).
    Resolving does NOT lock the thread; members and Voo can continue replying.
    """
    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Discussion not found")
    
    if d.user_id != current_user.id and not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Only the author can mark this discussion as resolved")
    
    d.is_resolved = True
    d.voo_status = "completed"

    author_chops_awarded = 0
    if body and body.decision_note:
        d.decision_note = body.decision_note.strip()

    chosen_reply_awarded = 0
    if body and body.chosen_reply_id:
        d.chosen_reply_id = body.chosen_reply_id
        chosen_rep = db.query(DiscussionReply).filter_by(id=body.chosen_reply_id, discussion_id=discussion_id).first()
        if chosen_rep:
            voo_user = ensure_voo_bot_user(db)
            if chosen_rep.user_id != voo_user.id:
                rep_author = db.query(User).filter_by(id=chosen_rep.user_id).first()
                if rep_author:
                    try:
                        _notify_community(
                            db, rep_author.id, "community_resolved", "Chosen solution",
                            f"Your reply on '{d.title[:40]}' was marked as the helpful answer.",
                            f"/l/thebuildroom/posts/{discussion_id}"
                        )
                    except Exception as ne:
                        logger.warning(f"[resolve] Notification failed: {ne}")

    db.commit()
    await delete_cached(f"community:public_post:{discussion_id}")
    await delete_cached("community:discussions:*")
    logger.info(f"[voo-bot] Discussion {discussion_id} marked as resolved by user {current_user.id} (decision_note={bool(body and body.decision_note)}, chosen_reply={bool(body and body.chosen_reply_id)})")
    return {
        "success": True,
        "message": "Discussion marked as resolved",
        "is_resolved": True,
        "chops_awarded": author_chops_awarded,
        "chosen_reply_chops_awarded": chosen_reply_awarded
    }


@router.post("/discussions/{discussion_id}/replies/{reply_id}/like")
def like_reply(
    discussion_id: int,
    reply_id: int,
    body: LikeReplyRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    reply = db.query(DiscussionReply).filter_by(id=reply_id, discussion_id=discussion_id).first()
    if not reply:
        raise HTTPException(status_code=404, detail="Reply not found")
    if body.action == "like":
        reply.like_count = (reply.like_count or 0) + 1
    else:
        reply.like_count = max(0, (reply.like_count or 0) - 1)
    db.commit()
    return {"success": True, "like_count": reply.like_count}


@router.post("/discussions/{discussion_id}/replies/{reply_id}/gift_chops")
def gift_chops_to_reply(
    discussion_id: int,
    reply_id: int,
    body: GiftChopsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    reply = db.query(DiscussionReply).filter_by(id=reply_id, discussion_id=discussion_id).first()
    if not reply:
        raise HTTPException(status_code=404, detail="Reply not found")
    if reply.user_id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot gift chops to yourself")
    if body.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    if (current_user.total_chops or 0) < body.amount:
        raise HTTPException(status_code=400, detail="Insufficient chops")
    current_user.total_chops = (current_user.total_chops or 0) - body.amount
    author = db.query(User).filter_by(id=reply.user_id).first()
    if author:
        author.total_chops = (author.total_chops or 0) + body.amount
    db.commit()

    # Notify reply owner (skip when gifting self)
    try:
        if reply.user_id and reply.user_id != current_user.id:
            _notify_community(
                db, reply.user_id, "community_chops",
                f"{current_user.name or 'Someone'} gifted you {body.amount} Chops!",
                f"You received {body.amount} Chops for your reply",
                f"/dashboard/community/post/{discussion_id}",
            )
    except Exception as notif_err:
        logger.warning(f"Reply gift chops notification creation failed: {notif_err}")

    _log_activity(db, current_user.id, "gifted_chops", discussion_id, "discussion", f"reply #{reply_id}")
    return {"success": True, "remaining_chops": current_user.total_chops}


@router.delete("/discussions/{discussion_id}/replies/{reply_id}")
async def delete_reply(
    discussion_id: int,
    reply_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    r = db.query(DiscussionReply).filter_by(id=reply_id, discussion_id=discussion_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Reply not found")
    is_mod = bool(
        getattr(current_user, "is_admin", False)
        or getattr(current_user, "is_staff", False)
        or (getattr(current_user, "role", "") or "").lower() in ("admin", "moderator")
    )
    if r.user_id != current_user.id and not is_mod:
        raise HTTPException(status_code=403, detail="You can only delete your own replies")

    d = db.query(CommunityDiscussion).filter_by(id=discussion_id).first()
    all_replies = db.query(DiscussionReply.id, DiscussionReply.parent_reply_id).filter_by(discussion_id=discussion_id).all()
    children_map: Dict[Optional[int], List[int]] = {}
    for rid, pid in all_replies:
        children_map.setdefault(pid, []).append(rid)
    to_remove = set()
    stack = [reply_id]
    while stack:
        cur = stack.pop()
        if cur not in to_remove:
            to_remove.add(cur)
            stack.extend(children_map.get(cur, []))

    removed_count = len(to_remove)
    if d:
        if d.voo_reply_id in to_remove:
            d.voo_reply_id = None
            if d.voo_status == "completed":
                d.voo_status = "skipped"
        if d.chosen_reply_id in to_remove:
            d.chosen_reply_id = None
        if (d.reply_count or 0) > 0:
            d.reply_count = max(0, (d.reply_count or 0) - removed_count)

    db.delete(r)
    db.commit()
    await delete_cached(f"community:public_post:{discussion_id}")
    await delete_cached("community:discussions:*")
    await _invalidate_respect_cache()
    return {"success": True, "deleted_count": removed_count}


# ─── Events ──────────────────────────────────────────────────────────────────

@router.get("/events/my")
def get_my_events(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    regs = db.query(EventRegistration).filter_by(user_id=current_user.id).all()
    registered = {r.event_id for r in regs}
    events = [_event_dict(r.event, registered) for r in regs if r.event]
    return {"success": True, "data": events}


@router.get("/events")
def get_events(
    type: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    try:
        q = db.query(CommunityEvent).filter_by(is_published=True)
        if type and type.lower() != "all":
            q = q.filter(CommunityEvent.event_type == type)
        events = q.order_by(CommunityEvent.scheduled_at.asc()).all()
        # Batch-fetch registrations to avoid N+1
        event_ids = [ev.id for ev in events]
        registered = {r.event_id for r in db.query(EventRegistration.event_id).filter(
            EventRegistration.user_id == current_user.id,
            EventRegistration.event_id.in_(event_ids)
        ).all()} if event_ids else set()
        return {"success": True, "data": [_event_dict(ev, registered) for ev in events]}
    except Exception as e:
        logger.error(f"Get events error: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch events")


@router.post("/events/{event_id}/register")
def register_event(
    event_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    ev = db.query(CommunityEvent).filter_by(id=event_id, is_published=True).first()
    if not ev:
        raise HTTPException(status_code=404, detail="Event not found")

    if ev.max_attendees and ev.attendee_count >= ev.max_attendees:
        raise HTTPException(status_code=400, detail="Event is fully booked")

    existing = db.query(EventRegistration).filter_by(user_id=current_user.id, event_id=event_id).first()
    if existing:
        return {"success": True, "message": "Already registered"}

    db.add(EventRegistration(user_id=current_user.id, event_id=event_id))
    ev.attendee_count = (ev.attendee_count or 0) + 1
    db.commit()
    _log_activity(db, current_user.id, "registered_event", event_id, "event", ev.title)
    return {"success": True, "message": f"Registered for {ev.title}"}


@router.post("/events/{event_id}/unregister")
def unregister_event(
    event_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    reg = db.query(EventRegistration).filter_by(user_id=current_user.id, event_id=event_id).first()
    if not reg:
        raise HTTPException(status_code=404, detail="Not registered")

    ev = db.query(CommunityEvent).filter_by(id=event_id).first()
    db.delete(reg)
    if ev and ev.attendee_count > 0:
        ev.attendee_count -= 1
    db.commit()
    return {"success": True, "message": "Unregistered from event"}


# ─── User Activity, Profile, Leaderboard ────────────────────────────────────


def _non_bot_active_user_filters() -> tuple:
    """Shared SQLAlchemy filter clauses excluding inactive, bot, and Voo accounts."""
    return non_bot_active_user_filters()


def _coerce_utc_datetime(val: Any, fallback: Optional[datetime] = None) -> datetime:
    """Normalize datetime or ISO string values to timezone-aware UTC for safe comparisons."""
    if isinstance(val, datetime):
        return val.astimezone(timezone.utc) if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str) and val.strip():
        try:
            parsed = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except Exception:
            pass
    if isinstance(fallback, datetime):
        return fallback.astimezone(timezone.utc) if fallback.tzinfo else fallback.replace(tzinfo=timezone.utc)
    return datetime.min.replace(tzinfo=timezone.utc)


def _extract_user_mission_reflections(
    db: Session,
    user: User,
    excluded_pairs: Optional[set] = None,
) -> List[dict]:
    """Collect a user's unique shared mission reflections, deduplicated cleanly."""
    if getattr(user, "share_reflections", True) is False:
        return []
    try:
        settings_row = db.query(UserSettings).filter(UserSettings.user_id == user.id).first()
        if settings_row and settings_row.show_mission_comments_in_community is False:
            return []
    except Exception:
        pass

    if excluded_pairs is None:
        comm_refs = db.query(CommunityDiscussion.analysis_id, CommunityDiscussion.content).filter(
            CommunityDiscussion.user_id == user.id,
            CommunityDiscussion.post_type == "reflection",
        ).all()
        excluded_pairs = {(aid, (content or "").strip().lower()) for aid, content in comm_refs}

    analyses = (
        db.query(BusinessAnalysis)
        .filter(BusinessAnalysis.user_id == user.id, BusinessAnalysis.user_progress != None)
        .order_by(BusinessAnalysis.updated_at.desc())
        .all()
    )

    items: List[dict] = []
    seen_step_keys = set()
    seen_text_keys = set(excluded_pairs)

    for analysis in analyses:
        up = _parse_user_progress(analysis.user_progress)
        if not up:
            continue

        roadmap_tasks = _flatten_roadmap_tasks(analysis)
        task_by_frontend_id = {t.get("frontend_id"): t.get("text") for t in roadmap_tasks if isinstance(t, dict)}
        task_by_index = {idx + 1: t.get("text") for idx, t in enumerate(roadmap_tasks) if isinstance(t, dict)}

        completion_dates = up.get("completion_dates") if isinstance(up.get("completion_dates"), dict) else {}
        reflections_dict = up.get("reflections") if isinstance(up.get("reflections"), dict) else {}
        # Reflections the owner kept private ("Share to The Build Room" off) never show here.
        private_ids = set(up.get("private_reflections") or []) if isinstance(up.get("private_reflections"), list) else set()
        roadmap_comments = up.get("roadmap_comments") if isinstance(up.get("roadmap_comments"), dict) else {}

        for step_id, text in reflections_dict.items():
            if step_id in private_ids:
                continue
            if not _is_valid_reflection_text(text):
                continue
            clean_text = text.strip()
            step_str = str(step_id)
            norm_step = step_str.split("_action_")[-1] if "_action_" in step_str else step_str
            step_key = (analysis.id, norm_step)
            text_key = (analysis.id, clean_text.lower())
            if step_key in seen_step_keys or text_key in seen_text_keys:
                continue
            seen_step_keys.add(step_key)
            seen_text_keys.add(text_key)

            full_title = ""
            if "_action_" in step_str:
                try:
                    step_num = int(step_str.split("_action_")[-1])
                    full_title = task_by_index.get(step_num) or ""
                except Exception:
                    full_title = ""
            if not full_title:
                full_title = task_by_frontend_id.get(step_str) or ""

            created_raw = completion_dates.get(step_id) or (
                analysis.updated_at.isoformat() if analysis.updated_at else None
            )
            dt_val = _coerce_utc_datetime(created_raw, fallback=analysis.updated_at)
            items.append({
                "id": f"mr_{analysis.id}_{step_str}",
                "analysis_id": analysis.id,
                "title": full_title or clean_text[:80],
                "content": clean_text,
                "created_at": created_raw or (dt_val.isoformat() if dt_val != datetime.min.replace(tzinfo=timezone.utc) else None),
                "dt": dt_val,
            })

        for task_id, comments in roadmap_comments.items():
            if not isinstance(comments, list):
                continue
            for comment in comments:
                if not isinstance(comment, dict) or comment.get("private"):
                    continue
                text = (comment.get("text") or "").strip()
                if not _is_valid_reflection_text(text):
                    continue
                text_key = (analysis.id, text.lower())
                if text_key in seen_text_keys:
                    continue
                seen_text_keys.add(text_key)
                created_raw = comment.get("createdAt") or (
                    analysis.updated_at.isoformat() if analysis.updated_at else None
                )
                dt_val = _coerce_utc_datetime(created_raw, fallback=analysis.updated_at)
                items.append({
                    "id": f"rc_{analysis.id}_{comment.get('id') or task_id}",
                    "analysis_id": analysis.id,
                    "title": task_by_frontend_id.get(task_id) or text[:80],
                    "content": text,
                    "created_at": created_raw or (dt_val.isoformat() if dt_val != datetime.min.replace(tzinfo=timezone.utc) else None),
                    "dt": dt_val,
                })

    return items


def _compute_user_active_streak(db: Session, user: User) -> int:
    """Count consecutive UTC days of platform/Build Room activity up to today/yesterday."""
    today = datetime.now(timezone.utc).date()
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=365)
    active_days = set()

    for model in (
        CommunityDiscussion,
        DiscussionReply,
        DiscussionLike,
        DiscussionPollVote,
        BusinessAnalysis,
    ):
        try:
            rows = db.query(model.created_at).filter(
                model.user_id == user.id,
                model.created_at >= cutoff_dt,
            ).all()
        except Exception:
            rows = []
        for (ts,) in rows:
            if isinstance(ts, datetime):
                dt_utc = ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
                active_days.add(dt_utc.date())

    check_date = today if today in active_days else (today - timedelta(days=1))
    cutoff_date = cutoff_dt.date()
    streak = 0
    while check_date >= cutoff_date and check_date in active_days:
        streak += 1
        check_date -= timedelta(days=1)

    return max(streak, int(getattr(user, "login_streak", 0) or 0))


@router.get("/activity")
def get_my_activity(
    limit: int = Query(12, le=100),
    type_filter: Optional[str] = Query(None, alias="type"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    tf = type_filter.lower().strip() if type_filter else "all"
    all_events = []

    def clean_t(txt: Optional[str]) -> str:
        if not txt:
            return "a post"
        cleaned = re.sub(r"['\"]+", "", txt).strip()
        return cleaned if cleaned else "a post"

    # 1. Fetch User's Discussions (Posts & Reflections)
    excluded_reflection_pairs = set()
    if tf in ("all", "post", "discussions", "reflection", "reflections"):
        discs = db.query(CommunityDiscussion).filter_by(user_id=current_user.id).all()
        for d in discs:
            post_type_val = getattr(d, 'post_type', None) or 'discussion'
            title_text = clean_t(d.title or d.content[:80])
            
            if post_type_val == 'reflection':
                excluded_reflection_pairs.add((d.analysis_id, (d.content or "").strip().lower()))
                if tf not in ("all", "reflection", "reflections"):
                    continue
                action_title = f"Shared a reflection: {title_text}"
                type_str = "reflection"
                points = 50
            else:
                if tf not in ("all", "post", "discussions"):
                    continue
                action_title = f"Started a discussion: {title_text}"
                type_str = "post"
                points = 15

            all_events.append({
                "id": f"disc_{d.id}",
                "title": action_title,
                "type": type_str,
                "points": points,
                "created_at": d.created_at.isoformat() if d.created_at else None,
                "dt": _coerce_utc_datetime(d.created_at),
                "target_id": d.id,
                "target_type": "discussion",
                "target_name": title_text,
            })

    # 1b. Fetch User's Shared Mission Reflections
    if tf in ("all", "reflection", "reflections"):
        mission_refs = _extract_user_mission_reflections(db, current_user, excluded_pairs=excluded_reflection_pairs)
        for mref in mission_refs:
            title_text = clean_t(mref["title"])
            all_events.append({
                "id": mref["id"],
                "title": f"Shared a mission reflection: {title_text}",
                "type": "reflection",
                "points": 20,
                "created_at": mref["created_at"],
                "dt": mref["dt"],
                "target_id": None,
                "analysis_id": mref["analysis_id"],
                "target_type": "mission_reflection",
                "target_name": title_text,
            })

    # 2. Fetch User's Replies
    if tf in ("all", "reply", "replies"):
        replies = db.query(DiscussionReply, CommunityDiscussion)\
            .join(CommunityDiscussion, DiscussionReply.discussion_id == CommunityDiscussion.id)\
            .filter(DiscussionReply.user_id == current_user.id).all()
        
        for reply, d in replies:
            title_text = clean_t(d.title)
            all_events.append({
                "id": f"reply_{reply.id}",
                "title": f"Replied to a post: {title_text}",
                "type": "reply",
                "points": 5,
                "created_at": reply.created_at.isoformat() if reply.created_at else None,
                "dt": _coerce_utc_datetime(reply.created_at),
                "target_id": d.id,
                "target_type": "discussion",
                "target_name": title_text,
            })

    # 3. Fetch User's Cooked Posts (Likes)
    if tf in ("all", "like", "cooked", "cook"):
        likes = db.query(DiscussionLike, CommunityDiscussion)\
            .join(CommunityDiscussion, DiscussionLike.discussion_id == CommunityDiscussion.id)\
            .filter(DiscussionLike.user_id == current_user.id).all()

        for like, d in likes:
            title_text = clean_t(d.title)
            all_events.append({
                "id": f"like_{like.id}",
                "title": f"You cooked a post: {title_text}",
                "type": "like",
                "points": 2,
                "created_at": like.created_at.isoformat() if like.created_at else None,
                "dt": _coerce_utc_datetime(like.created_at),
                "target_id": d.id,
                "target_type": "discussion",
                "target_name": title_text,
            })

    # 4. Fetch User's Bookmarks (DiscussionBookmark & SavedItem)
    if tf in ("all", "bookmark", "bookmarks", "save", "saved"):
        direct_bms = db.query(DiscussionBookmark, CommunityDiscussion)\
            .join(CommunityDiscussion, DiscussionBookmark.discussion_id == CommunityDiscussion.id)\
            .filter(DiscussionBookmark.user_id == current_user.id).all()

        for bm, d in direct_bms:
            title_text = clean_t(d.title)
            all_events.append({
                "id": f"bm_{bm.id}",
                "title": f"Saved a post: {title_text}",
                "type": "bookmark",
                "points": 3,
                "created_at": bm.created_at.isoformat() if bm.created_at else None,
                "dt": _coerce_utc_datetime(bm.created_at),
                "target_id": d.id,
                "target_type": "discussion",
                "target_name": title_text,
            })

        saved_items = db.query(SavedItem).filter_by(user_id=current_user.id).all()
        for item in saved_items:
            title_text = f"Saved item #{item.item_id}"
            target_id = item.item_id
            if item.item_type in ("discussion", "post"):
                d = db.query(CommunityDiscussion).filter_by(id=item.item_id).first()
                if d and d.title:
                    title_text = clean_t(d.title)
                    target_id = d.id

            all_events.append({
                "id": f"saved_{item.id}",
                "title": f"Saved a post: {title_text}",
                "type": "bookmark",
                "points": 3,
                "created_at": item.created_at.isoformat() if item.created_at else None,
                "dt": _coerce_utc_datetime(item.created_at),
                "target_id": target_id,
                "target_type": item.item_type,
                "target_name": title_text,
            })

    # 5. Fetch CommunityActivities for additional events (e.g. spiced, gifted chops)
    if tf in ("all", "post", "discussions"):
        activities = db.query(CommunityActivity).filter(
            CommunityActivity.user_id == current_user.id,
            CommunityActivity.action_type.in_(["spiced", "spice", "gifted_chops", "chops"])
        ).all()

        for a in activities:
            title_text = clean_t(a.target_name)
            act_type = (a.action_type or "post").lower()

            if act_type in ("spiced", "spice"):
                act_title = f"You spiced a post: {title_text}"
                pts = 10
            else:
                act_title = f"Gifted Chops to a post: {title_text}"
                pts = 5

            all_events.append({
                "id": f"act_{a.id}",
                "title": act_title,
                "type": "post",
                "points": pts,
                "created_at": a.created_at.isoformat() if a.created_at else None,
                "dt": _coerce_utc_datetime(a.created_at),
                "target_id": a.target_id,
                "target_type": a.target_type or "discussion",
                "target_name": title_text,
            })

    seen = set()
    unique_events = []
    for ev in all_events:
        key = (ev["type"], ev["target_id"], ev["title"])
        if key not in seen:
            seen.add(key)
            unique_events.append(ev)

    unique_events.sort(key=lambda x: x["dt"], reverse=True)

    for ev in unique_events:
        ev.pop("dt", None)

    return {"success": True, "data": unique_events[:limit]}


@router.get("/profile")
def get_my_community_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    uid = current_user.id
    channels_joined = db.query(ChannelMember).filter_by(user_id=uid).count()
    events_count = db.query(EventRegistration).filter_by(user_id=uid).count()

    user_discussions = db.query(
        CommunityDiscussion.post_type,
        CommunityDiscussion.analysis_id,
        CommunityDiscussion.content,
    ).filter(CommunityDiscussion.user_id == uid).all()

    discussion_posts_count = 0
    community_reflections_count = 0
    excluded_reflection_pairs = set()
    for p_type, analysis_id, content in user_discussions:
        if (p_type or "discussion") == "reflection":
            community_reflections_count += 1
            excluded_reflection_pairs.add((analysis_id, (content or "").strip().lower()))
        else:
            discussion_posts_count += 1

    mission_reflections = _extract_user_mission_reflections(
        db, current_user, excluded_pairs=excluded_reflection_pairs
    )
    reflections_shared = community_reflections_count + len(mission_reflections)
    posts_count = discussion_posts_count + community_reflections_count

    replies_count = db.query(func.count(DiscussionReply.id)).filter(
        DiscussionReply.user_id == uid
    ).scalar() or 0
    posts_replied_to = db.query(func.count(func.distinct(DiscussionReply.discussion_id))).filter(
        DiscussionReply.user_id == uid
    ).scalar() or 0

    cooked_given = db.query(func.count(DiscussionLike.id)).filter(
        DiscussionLike.user_id == uid
    ).scalar() or 0
    poll_votes_count = db.query(func.count(DiscussionPollVote.id)).filter(
        DiscussionPollVote.user_id == uid
    ).scalar() or 0
    spiced_count = db.query(func.count(CommunityActivity.id)).filter(
        CommunityActivity.user_id == uid,
        CommunityActivity.action_type.in_(["spiced", "spice"]),
    ).scalar() or 0
    chops_gift_actions = db.query(func.count(CommunityActivity.id)).filter(
        CommunityActivity.user_id == uid,
        CommunityActivity.action_type == "gifted_chops",
    ).scalar() or 0
    chops_received = int(db.query(func.coalesce(func.sum(CommunityDiscussion.chops_gifted), 0)).filter(
        CommunityDiscussion.user_id == uid
    ).scalar() or 0)

    build_room_engagement = (
        discussion_posts_count
        + community_reflections_count
        + len(mission_reflections)
        + replies_count
        + cooked_given
        + poll_votes_count
        + spiced_count
        + chops_gift_actions
    )

    user_chops = current_user.total_chops or 0
    higher_users = db.query(User).filter(
        *_non_bot_active_user_filters(),
        func.coalesce(User.total_chops, 0) > user_chops,
    ).count()
    rank = higher_users + 1
    streak = _compute_user_active_streak(db, current_user)

    badges = []
    if posts_count > 0 or reflections_shared > 0:
        badges.append({"name": "First Post", "icon": "MessageSquare", "color": "bg-blue-100 text-blue-600"})
    if replies_count >= 1:
        badges.append({"name": "Contributor", "icon": "ThumbsUp", "color": "bg-green-100 text-green-600"})
    if user_chops >= 20:
        badges.append({"name": "Active Builder", "icon": "Calendar", "color": "bg-orange-100 text-orange-600"})
    if user_chops >= 100:
        badges.append({"name": "Top Builder", "icon": "Award", "color": "bg-purple-100 text-purple-600"})

    return {"success": True, "data": {
        "user_id": uid,
        "name": current_user.name,
        "email": current_user.email,
        "total_chops": user_chops,
        "totalPoints": user_chops,
        "rank": rank,
        "streak": streak,
        "channels_joined": channels_joined,
        "posts": posts_count,
        "posts_shared": discussion_posts_count,
        "reflections_shared": reflections_shared,
        "replies": replies_count,
        "posts_replied_to": posts_replied_to,
        "chops_received": chops_received,
        "posts_cooked": cooked_given,
        "build_room_engagement": build_room_engagement,
        "events_registered": events_count,
        "badges": badges,
    }}


@router.get("/leaderboard")
async def get_leaderboard(
    limit: int = Query(100, ge=1, le=500),
    q: Optional[str] = Query(None),
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db)
):
    """Global Momentum leaderboard across all active human builders (cached snapshot + live user overlay)."""
    from api.services.rewards_service import compute_momentum_leaderboard

    cache_key = "community:momentum_leaderboard:v1"
    snapshot = await get_cached(cache_key)
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("data"), list):
        snapshot = compute_momentum_leaderboard(db, limit=10000, search=None, current_user=None)
        await set_cached(cache_key, snapshot, ttl_seconds=60)

    all_rows = snapshot.get("data") or []
    me_id = current_user.id if current_user and hasattr(current_user, "id") else None
    me_entry = None
    above_entry = None

    overlay_rows = []
    for idx, row in enumerate(all_rows):
        is_me = bool(me_id is not None and row.get("user_id") == me_id)
        if row.get("is_current_user") != is_me:
            item = {**row, "is_current_user": is_me}
        else:
            item = row
        overlay_rows.append(item)
        if is_me:
            me_entry = item
            if idx > 0:
                above_entry = overlay_rows[idx - 1]

    if isinstance(q, str) and q.strip():
        needle = q.strip().lower()
        filtered = [
            r for r in overlay_rows
            if needle in (r.get("name") or "").lower() or needle in (r.get("username") or "").lower()
        ]
    else:
        filtered = overlay_rows

    return {
        "success": True,
        "total_builders": snapshot.get("total_builders", len(overlay_rows)),
        "weights": snapshot.get("weights"),
        "data": filtered[:limit],
        "me": me_entry,
        "above": above_entry,
    }


@router.get("/most-respected")
async def get_most_respected_members(
    limit: int = Query(10, ge=1, le=50),
    window: str = Query("all_time", pattern="^(all_time|30d|7d)$"),
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    """Rank active Build Room members by weighted peer engagement on public posts."""
    cache_key = f"community:most_respected:win:{window}:lim:{limit}"
    cached = await get_cached(cache_key)
    if cached is not None:
        return cached

    data = compute_most_respected(db, limit=limit, window=window)
    response = {
        "success": True,
        "window": window,
        "data": data,
    }
    await set_cached(cache_key, response, ttl_seconds=120)
    return response


# ─── Saved Items ─────────────────────────────────────────────────────────────

@router.get("/saved")
def get_saved_items(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    bms = db.query(DiscussionBookmark, CommunityDiscussion)\
        .join(CommunityDiscussion, DiscussionBookmark.discussion_id == CommunityDiscussion.id)\
        .filter(DiscussionBookmark.user_id == current_user.id)\
        .order_by(DiscussionBookmark.created_at.desc()).all()

    formatted = []
    seen_ids = set()

    for bm, d in bms:
        seen_ids.add(d.id)
        clean_t = re.sub(r"['\"]+", "", d.title).strip() if d.title else "a post"
        ch_name = d.channel.name or d.channel.slug if d.channel else "community"
        formatted.append({
            "id": f"bm_{bm.id}",
            "item_id": d.id,
            "item_type": "discussion",
            "title": clean_t,
            "channel": ch_name,
            "created_at": bm.created_at.isoformat() if bm.created_at else None,
        })

    items = db.query(SavedItem).filter_by(user_id=current_user.id)\
        .order_by(SavedItem.created_at.desc()).all()
    
    for item in items:
        if item.item_id in seen_ids:
            continue
        title = f"Saved item #{item.item_id}"
        channel = "community"
        if item.item_type in ("discussion", "post"):
            d = db.query(CommunityDiscussion).filter_by(id=item.item_id).first()
            if d and d.title:
                clean_t = re.sub(r"['\"]+", "", d.title).strip()
                title = clean_t if clean_t else "a post"
                if d.channel:
                    channel = d.channel.name or d.channel.slug
        formatted.append({
            "id": item.id,
            "item_id": item.item_id,
            "item_type": item.item_type,
            "title": title,
            "channel": channel,
            "created_at": item.created_at.isoformat() if item.created_at else None,
        })

    return {"success": True, "data": formatted}


@router.post("/saved")
async def save_item(
    body: SaveItemRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    is_subscribed = bool(current_user and getattr(current_user, 'subscription_status', None) in ("active", "trialing"))
    if not is_subscribed:
        raise HTTPException(
            status_code=403,
            detail="Bookmarking posts is a premium feature. Upgrade to Lavoo Pro to save posts to your personal library."
        )

    existing = db.query(SavedItem).filter_by(user_id=current_user.id, item_id=body.item_id, item_type=body.item_type).first()
    if existing:
        return {"success": True, "message": "Already saved", "id": existing.id}

    saved = SavedItem(user_id=current_user.id, item_id=body.item_id, item_type=body.item_type)
    db.add(saved)
    
    bm_existing = db.query(DiscussionBookmark).filter_by(user_id=current_user.id, discussion_id=body.item_id).first()
    if not bm_existing and body.item_type in ("discussion", "post"):
        db.add(DiscussionBookmark(user_id=current_user.id, discussion_id=body.item_id))

    db.commit()
    db.refresh(saved)

    target_title = "a post"
    if body.item_type in ("discussion", "post"):
        d = db.query(CommunityDiscussion).filter_by(id=body.item_id).first()
        if d and d.title:
            target_title = d.title

    _log_activity(db, current_user.id, "saved", body.item_id, body.item_type, target_title)
    await delete_cached(f"community:discussions:*:vis:user:{current_user.id}:*")
    await delete_cached("community:discussions:*:vis:mod:*")
    await _invalidate_respect_cache()
    return {"success": True, "data": {"id": saved.id, "item_id": saved.item_id, "item_type": saved.item_type}}


@router.delete("/saved/{item_id}")
async def unsave_item(
    item_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    saved = db.query(SavedItem).filter(
        SavedItem.user_id == current_user.id,
        or_(SavedItem.id == item_id, SavedItem.item_id == item_id)
    ).first()

    bm = db.query(DiscussionBookmark).filter(
        DiscussionBookmark.user_id == current_user.id,
        DiscussionBookmark.discussion_id == item_id
    ).first()
    if bm:
        db.delete(bm)

    if saved:
        db.delete(saved)

    db.commit()
    await delete_cached(f"community:discussions:*:vis:user:{current_user.id}:*")
    await delete_cached("community:discussions:*:vis:mod:*")
    await _invalidate_respect_cache()
    return {"success": True, "message": "Item unsaved"}


@router.get("/users/{user_identifier}/profile")
def get_user_profile(
    user_identifier: str,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db)
):
    if user_identifier.isdigit():
        user = db.query(User).filter_by(id=int(user_identifier)).first()
    else:
        user = db.query(User).filter(func.lower(User.username) == user_identifier.lower()).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user_id = user.id
    is_owner = (current_user.id == user.id) if current_user else False
    hide_metrics = getattr(user, 'hide_public_metrics', False) and not is_owner

    posts_count = db.query(func.count(CommunityDiscussion.id)).filter(CommunityDiscussion.user_id == user_id).scalar() or 0
    replies_count = db.query(func.count(DiscussionReply.id)).filter(DiscussionReply.user_id == user_id).scalar() or 0
    build_room_contributions = posts_count + replies_count

    pots_earned = db.query(func.count(DiscussionLike.id)).join(
        CommunityDiscussion, DiscussionLike.discussion_id == CommunityDiscussion.id
    ).filter(CommunityDiscussion.user_id == user_id).scalar() or 0

    chops_gifted_sum = db.query(func.coalesce(func.sum(CommunityDiscussion.chops_gifted), 0)).filter(
        CommunityDiscussion.user_id == user_id
    ).scalar() or 0

    # Import badge & metric computers
    from api.routes.user.stats import (
        _compute_badges,
        _resolve_level,
        compute_user_execution_score,
        compute_user_mission_pulse,
    )
    from api.routes.user.profile import resolve_user_plan_tier

    user_chops = user.total_chops or 0
    level_info = _resolve_level(user_chops)
    public_exec_score = compute_user_execution_score(db, user_id)
    public_pulse = compute_user_mission_pulse(db, user_id, include_private_details=False)
    public_plan_tier = resolve_user_plan_tier(db, user)
    badges = _compute_badges(
        analyses_count=0,
        streak=user.login_streak or 0,
        missions_done=public_pulse["completed_steps_total"],
        chops=user_chops,
        build_room_contributions=build_room_contributions,
        chops_gifted=chops_gifted_sum,
        signal_contributions=0,
        execution_score=public_exec_score,
    )

    # Pinned posts
    pinned_posts = []
    pinned_ids = getattr(user, 'pinned_profile_post_ids', None) or []
    if pinned_ids:
        pin_query = db.query(CommunityDiscussion).filter(
            CommunityDiscussion.id.in_(pinned_ids),
            CommunityDiscussion.user_id == user_id
        )
        pin_query = _apply_discussion_visibility_filter(pin_query, current_user)
        for d in pin_query.all():
            pinned_posts.append({
                "id": d.id,
                "title": d.title,
                "content": d.content[:140] if d.content else "",
                "post_type": getattr(d, "post_type", None) or "discussion",
                "channel": d.channel.name if d.channel else "general",
                "like_count": d.like_count or 0,
                "reply_count": d.reply_count or 0,
                "created_at": d.created_at.isoformat() if d.created_at else None
            })

    # Public Build Room posts & replies for public profile (never exposes private missions)
    recent_posts = []
    lately_events = []
    recent_post_query = _apply_discussion_visibility_filter(
        db.query(CommunityDiscussion).filter(CommunityDiscussion.user_id == user_id),
        current_user,
    )
    for d in recent_post_query.order_by(CommunityDiscussion.created_at.desc()).limit(6).all():
        item = {
            "id": d.id,
            "title": d.title,
            "content": d.content[:160] if d.content else "",
            "post_type": getattr(d, "post_type", None) or "discussion",
            "channel": d.channel.name if d.channel else "general",
            "like_count": d.like_count or 0,
            "reply_count": d.reply_count or 0,
            "created_at": d.created_at.isoformat() if d.created_at else None,
        }
        recent_posts.append(item)
        lately_events.append({
            "kind": "Reflection" if item["post_type"] == "reflection" else "Post",
            "title": d.title or "",
            "target_id": d.id,
            "created_at": item["created_at"],
            "dt": _coerce_utc_datetime(d.created_at),
        })

    recent_replies_q = (
        db.query(DiscussionReply, CommunityDiscussion)
        .join(CommunityDiscussion, DiscussionReply.discussion_id == CommunityDiscussion.id)
        .filter(DiscussionReply.user_id == user_id)
    )
    recent_replies_q = _apply_discussion_visibility_filter(recent_replies_q, current_user)
    for rep, disc in recent_replies_q.order_by(DiscussionReply.created_at.desc()).limit(6).all():
        lately_events.append({
            "kind": "Reply",
            "title": disc.title or "",
            "target_id": disc.id,
            "created_at": rep.created_at.isoformat() if rep.created_at else None,
            "dt": _coerce_utc_datetime(rep.created_at),
        })

    lately_events.sort(key=lambda x: x["dt"], reverse=True)
    lately_public = [
        {k: v for k, v in ev.items() if k != "dt"}
        for ev in lately_events[:6]
    ]

    # Enforce expertise 5-item limit without fabricating placeholder profile fields
    raw_expertise = getattr(user, "expertise", None) or []
    expertise_limited = [str(x).strip() for x in raw_expertise[:5] if isinstance(x, str) and str(x).strip()] if isinstance(raw_expertise, list) else []
    raw_open_to = getattr(user, "open_to", None) or []
    open_to_clean = [str(x).strip() for x in raw_open_to if isinstance(x, str) and str(x).strip()] if isinstance(raw_open_to, list) else []
    raw_wins = getattr(user, "recent_wins", None) or []
    wins_clean = [str(x).strip() for x in raw_wins if isinstance(x, str) and str(x).strip()] if isinstance(raw_wins, list) else []

    active_days_count = _compute_user_active_streak(db, user)

    return {"success": True, "data": {
        "id": user.id,
        "name": user.name or "Member",
        "username": getattr(user, "username", None) or re.sub(r'[^a-zA-Z0-9]', '', (user.name or 'user').lower()),
        "email": user.email if is_owner else None,
        "company_name": user.company_name or "",
        "industry": user.industry or "",
        "location": getattr(user, "location", None) or "",
        "venture_stage": getattr(user, "venture_stage", None) or "",
        "bio": getattr(user, "bio", None) or "",
        "avatar_url": getattr(user, "avatar_url", None),
        "total_chops": user_chops,
        **level_info,
        "plan_tier": public_plan_tier,
        "post_count": posts_count,
        "reply_count": replies_count,
        "pots_earned": pots_earned,
        "active_days": active_days_count,
        "subscription_status": user.subscription_status or "Free",
        "role": getattr(user, "role", "normal_user") or "normal_user",
        "is_admin": bool(getattr(user, "is_admin", False)),
        "is_staff": bool(getattr(user, "is_staff", False) or getattr(user, "is_partner", False) or getattr(user, "role", None) in ("staff", "admin")),
        "hide_public_metrics": getattr(user, "hide_public_metrics", False),
        "metrics_hidden": hide_metrics,
        "metrics": {
            "is_hidden": hide_metrics,
            "decision_score": public_exec_score if not hide_metrics else None,
            "execution_score": public_exec_score if not hide_metrics else None,
            "contribution_count": build_room_contributions if not hide_metrics else None,
            "contribution_chops": user_chops if not hide_metrics else None,
            "chops_earned": user_chops if not hide_metrics else None,
            "day_streak": user.login_streak or 0 if not hide_metrics else None,
            "missions_done": public_pulse["completed_steps_total"] if not hide_metrics else None,
            "pots_earned": pots_earned if not hide_metrics else None,
        },
        "badges": badges[:5],
        "all_badges": badges,
        "expertise": expertise_limited,
        "open_to": open_to_clean,
        "recent_wins": wins_clean,
        "pinned_posts": pinned_posts,
        "recent_posts": recent_posts,
        "lately_public": lately_public,
        "joined_at": user.created_at.isoformat() if getattr(user, "created_at", None) else None,
    }}


@router.get("/users/search")
def search_community_users(
    q: str = Query("", min_length=1),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    try:
        voo_bot = ensure_voo_bot_user(db)
        search_term = q.strip().lower()
        search_str = f"%{search_term}%"
        users = db.query(User).filter(
            or_(
                func.lower(User.name).like(search_str),
                func.lower(User.username).like(search_str),
                func.lower(User.email).like(search_str)
            )
        ).limit(15).all()

        results = []
        voo_included = False
        for u in users:
            name_val = (u.name or "").strip()
            username_val = u.username or re.sub(r'[^a-zA-Z0-9]', '', name_val.lower() if name_val else "user")
            
            # Filter out legacy/test handles like NAV AI or test bots
            u_name_low = name_val.lower()
            u_user_low = username_val.lower()
            if any(bad in u_name_low or bad in u_user_low for bad in ["nav ai", "nav engine", "nav_bot", "test_bot"]):
                continue

            is_voo = (u.id == voo_bot.id) or (u_user_low == "voo") or ("voo's angle" in u_name_low)
            if is_voo:
                voo_included = True
                results.append({
                    "id": u.id,
                    "name": "Voo's Angle",
                    "username": "voo",
                    "avatar_url": "/assets/img/lavoo-logo.png",
                    "company_name": "Lavoo AI",
                    "is_bot": True,
                    "is_verified": True
                })
            else:
                # Omit other automated/test bots from member autocomplete
                if getattr(u, "is_bot", False):
                    continue
                results.append({
                    "id": u.id,
                    "name": name_val or "Member",
                    "username": username_val,
                    "avatar_url": u.avatar_url,
                    "company_name": u.company_name or "",
                    "is_bot": False,
                    "is_verified": bool(getattr(u, "is_admin", False) or getattr(u, "is_staff", False))
                })

        # If user typed 'v', 'vo', 'voo', 'angle', 'ai', ensure Voo's Angle is included
        if not voo_included and any(term in "voo's angle".lower() or term in "voo" for term in [search_term]):
            results.insert(0, {
                "id": voo_bot.id,
                "name": "Voo's Angle",
                "username": "voo",
                "avatar_url": "/assets/img/lavoo-logo.png",
                "company_name": "Lavoo AI",
                "is_bot": True,
                "is_verified": True
            })
        elif voo_included:
            # Ensure Voo is placed at the very top of suggestion list
            voo_entry = next((r for r in results if r.get("username") == "voo"), None)
            if voo_entry:
                results.remove(voo_entry)
                results.insert(0, voo_entry)

        return {"success": True, "users": results[:10]}
    except Exception as e:
        logger.error(f"Error searching community users: {e}")
        return {"success": True, "users": []}
