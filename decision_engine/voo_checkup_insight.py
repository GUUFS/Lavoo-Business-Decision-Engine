"""Step 6b: Voo's Insight on the Check-up Result Page (NVIDIA NIM primary, Grok 4.3 backup).

Provides a second-opinion perspective (`vooInsight`: 2 sentences <=40w; `vooInsightLine`:
1 sentence <=18w aligned with Mission 1) without repeating the Check-up or inventing money/names.
Fails gracefully (`None`) so Check-up completion is never blocked.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy.orm import Session

from database.pg_models import BusinessAnalysis
from decision_engine.voo_checks import (
    check_checkup_insight,
    mentions_lavoo,
    render_template_single_pass,
)
from decision_engine.voo_llm import call_voo_llm, parse_json_object

logger = logging.getLogger(__name__)

_COMMUNITY_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "api", "routes", "community")
)

_COUNTRY_SHEETS: Dict[str, str] = {
    "Nigeria": (
        "NIGERIA: Money in naira (₦). How people buy: WhatsApp, Instagram, markets, shops, POS/bank transfers. "
        "Buyer worries: trust, delivery, is it real. Practical realities: delivery across town and supplier prices."
    ),
    "United Kingdom": (
        "UNITED KINGDOM: Money in pounds (£). British English. Cards, online checkout, bookings, local search. "
        "Tax/registrations: check HMRC or Companies House."
    ),
    "United States": (
        "UNITED STATES: Money in dollars ($). Card, ACH/Zelle/Venmo, online booking, local reviews. "
        "Tax/registrations: state rules or CPA."
    ),
    "General": (
        "GENERAL: Keep examples market-neutral unless the owner specified a country or currency."
    ),
}


def infer_market_from_text(owner_text: str) -> str:
    """Infer market from explicit currency/city/country clues in owner input (never from name/grammar)."""
    text = owner_text or ""
    lower = text.lower()
    if "₦" in text or re.search(r"\b(?:naira|ngn|lagos|abuja|ibadan|aba|onitsha|kano|port harcourt|lekki|ikeja|nigeria)\b", lower):
        return "Nigeria"
    if "£" in text or re.search(r"\b(?:gbp|pounds?|london|manchester|birmingham|leeds|glasgow|bristol|hmrc|united kingdom|\buk\b)\b", lower):
        return "United Kingdom"
    if "$" in text or re.search(r"\b(?:usd|dollars?|new york|austin|phoenix|houston|atlanta|chicago|texas|california|irs|united states|\busa\b)\b", lower):
        return "United States"
    return "General"


def _load_checkup_insight_prompts(*, include_lavoo_facts: bool = False) -> Tuple[str, str]:
    core_path = os.path.join(_COMMUNITY_DIR, "voo_core.txt")
    facts_path = os.path.join(_COMMUNITY_DIR, "voo_lavoo_facts.txt")
    sys_path = os.path.join(_COMMUNITY_DIR, "voo_checkup_insight_system_prompt.txt")
    usr_path = os.path.join(_COMMUNITY_DIR, "voo_checkup_insight_user_prompt.txt")

    parts: List[str] = []
    files = [core_path] + ([facts_path] if include_lavoo_facts else []) + [sys_path]
    for p in files:
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                txt = f.read().strip()
                if txt:
                    parts.append(txt)
    usr_tpl = ""
    if os.path.exists(usr_path):
        with open(usr_path, "r", encoding="utf-8") as f:
            usr_tpl = f.read()
    return "\n\n".join(parts), usr_tpl


def fetch_recent_checkup_insights(db: Optional[Session], user_id: Optional[int], limit: int = 3) -> List[str]:
    """Read this founder's last 3 stored Check-up insights so Step 6b avoids repeating itself."""
    if not db or not user_id:
        return []
    try:
        rows = (
            db.query(BusinessAnalysis.voo_insight)
            .filter(
                BusinessAnalysis.user_id == user_id,
                BusinessAnalysis.voo_insight.isnot(None),
            )
            .order_by(BusinessAnalysis.created_at.desc())
            .limit(limit)
            .all()
        )
        return [r[0].strip() for r in rows if r and r[0] and str(r[0]).strip()]
    except Exception as exc:
        logger.debug("[CheckupInsight] Past insights lookup skipped: %s", exc)
        return []


def generate_checkup_voo_insight(
    *,
    owner_text: str,
    primary_result: Dict[str, Any],
    secondary_result: Dict[str, Any],
    action_plans_result: Dict[str, Any],
    past_insights: Sequence[str] = (),
    tap_answers: str = "None",
    link_and_file_notes: str = "None",
    kind: str = "problem",
    about: str = "own business",
    market: Optional[str] = None,
) -> Optional[Dict[str, str]]:
    """
    Generate Step 6b Voo's Insight (`vooInsight`, `vooInsightLine`, `insight_type`)
    using NVIDIA NIM primary with one `{retry_note}` retry and Grok 4.3 failover.
    Returns None cleanly if system prompts are missing or both models fail validation.
    """
    system_prompt, user_template = _load_checkup_insight_prompts(
        include_lavoo_facts=mentions_lavoo(owner_text)
    )
    if not system_prompt or not user_template:
        return None

    resolved_market = market or infer_market_from_text(owner_text)
    country_sheet = _COUNTRY_SHEETS.get(resolved_market, _COUNTRY_SHEETS["General"])

    pb = primary_result.get("primary_bottleneck") or {}
    if isinstance(pb, str):
        pb = {"title": pb, "description": ""}
    primary_title = str(pb.get("title") or "").strip()
    primary_body = str(pb.get("description") or "").strip()

    sc_list = secondary_result.get("secondary_constraints") or []
    secondary_titles: List[str] = []
    secondary_bodies: List[str] = []
    for item in sc_list[:2]:
        if isinstance(item, dict):
            if item.get("title"):
                secondary_titles.append(str(item["title"]).strip())
            if item.get("description"):
                secondary_bodies.append(str(item["description"]).strip())
        elif isinstance(item, str):
            secondary_titles.append(item.strip())

    plans = action_plans_result.get("action_plans") or []
    plan_titles = "; ".join(str(p.get("title") or "").strip() for p in plans if isinstance(p, dict) and p.get("title")) or "None"
    mission_1_title = "None"
    if plans and isinstance(plans[0], dict):
        first_steps = plans[0].get("what_to_do") or []
        if isinstance(first_steps, list) and first_steps:
            mission_1_title = str(first_steps[0]).strip()
        elif plans[0].get("title"):
            mission_1_title = str(plans[0]["title"]).strip()

    stop_titles = str(primary_result.get("what_to_stop") or "None").strip()
    business_desc = primary_title[:80] if primary_title else "Founder's business"

    base_values = {
        "owner_text": " ".join((owner_text or "").split()[:900]),
        "tap_answers": tap_answers or "None",
        "link_and_file_notes": link_and_file_notes or "None",
        "about": about or "own business",
        "market": resolved_market,
        "country_sheet": country_sheet,
        "kind": kind or "problem",
        "business": business_desc,
        "primary_title": primary_title,
        "primary_body": primary_body,
        "secondary_title": "; ".join(secondary_titles) or "None",
        "secondary_body": " ".join(secondary_bodies) or "None",
        "stop_titles": stop_titles,
        "plan_titles": plan_titles,
        "mission_1_title": mission_1_title,
        "past_insights": "\n".join(f"- {p}" for p in past_insights if p) or "None",
    }

    retry_note = ""
    last_soft_candidate: Optional[Dict[str, str]] = None
    attempts_plan = [
        ("nvidia_primary", "nvidia"),
        ("nvidia_retry", "nvidia"),
        ("grok_backup", "grok"),
    ]

    for idx, (stage_name, provider) in enumerate(attempts_plan, start=1):
        user_prompt = render_template_single_pass(
            user_template,
            {**base_values, "retry_note": retry_note},
        )
        raw_text, _model = call_voo_llm(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            mode="checkup_insight",
            temperature=0.45 if idx == 1 else 0.25,
            max_tokens=1100,
            use_web_search=False,
            primary_provider=provider,
        )
        if not raw_text:
            retry_note = "Return valid JSON with vooInsight, vooInsightLine, and insight_type."
            continue

        parsed = parse_json_object(raw_text)
        res = check_checkup_insight(parsed, input_text=user_prompt)
        if res.ok:
            return res.cleaned
        if not res.hard_failed and res.cleaned:
            last_soft_candidate = res.cleaned
            if idx >= 2:
                return last_soft_candidate
        logger.warning("[CheckupInsight] %s check failed: %s", stage_name, res.summary_reason())
        retry_note = res.format_retry_note()

    return last_soft_candidate
