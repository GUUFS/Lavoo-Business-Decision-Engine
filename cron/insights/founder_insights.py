"""
Daily Builder / Founder Insights Generator Cron Job.

Populates `founder_insight_cards` used for geo-weighted BUILDER INSIGHTS cards in
The Build Room (`api/routes/community/community.py`).

Uses `decision_engine.voo_llm.call_voo_llm`:
- Primary: xAI Grok (`grok-4.3`) via the Responses API (`/v1/responses`) with
  live `web_search` and structured JSON output.
- Secondary xAI fallback: `grok-4-1-fast-reasoning` via the Responses API if the
  primary call returns nothing and NVIDIA fallback also fails.
- Cross-provider fallback: NVIDIA NIM (`nvidia/nemotron-3-ultra-550b-a55b`).
"""

import hashlib
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from dotenv import load_dotenv
from sqlalchemy.orm import Session

# Ensure project root is importable whether invoked as
# `python cron/insights/founder_insights.py` or `python -m cron.insights.founder_insights`.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Load environment variables before importing database.pg_connections
load_dotenv(PROJECT_ROOT / ".env.local")
load_dotenv(PROJECT_ROOT / ".env.production")

from database.pg_connections import SessionLocal
from database.pg_models import FounderInsightCard
from decision_engine.voo_llm import (
    call_voo_llm,
    clean_dashes,
    extract_responses_text,
    parse_json_object,
    strip_web_citations,
)

logger = logging.getLogger("cron.founder_insights")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)

CATEGORY_ALIASES = {
    "us": "us",
    "usa": "us",
    "united_states": "us",
    "us_tech": "us",
    "uk": "uk",
    "united_kingdom": "uk",
    "gb": "uk",
    "britain": "uk",
    "uk_tech": "uk",
    "europe": "uk",
    "nigeria": "nigeria",
    "ng": "nigeria",
    "africa": "nigeria",
    "african_tech": "nigeria",
    "west_africa": "nigeria",
    "global": "global",
    "build_room": "global",
}

CATEGORY_ACCENTS = {
    "us": "#2563eb",
    "uk": "#7c3aed",
    "nigeria": "#e87a02",
    "global": "#10b981",
}

SYSTEM_PROMPT = (
    "You are Lavoo's Builder Intelligence Engine, specializing in discovering "
    "real, verifiable startup benchmarks, positive product-building metrics, and "
    "African/Nigerian, US, UK, and global founder research. "
    "Search the web for fresh, credible research and return only a valid JSON object."
)


def _normalize_category(raw_category: str) -> str:
    key = re.sub(r"[^a-z0-9]+", "_", (raw_category or "").strip().lower()).strip("_")
    return CATEGORY_ALIASES.get(key, "global")


def _clean_text(value: str) -> str:
    return clean_dashes(strip_web_citations(str(value or ""))).strip()


def _text_hash(value: str) -> str:
    normalized = " ".join((value or "").lower().split())
    return hashlib.md5(normalized.encode("utf-8")).hexdigest()


def parse_insights_payload(raw_content: str) -> Optional[List[Dict]]:
    """
    Parse a list of insight dicts from either `{"insights": [...]}` (Responses API
    `json_object` format) or a bare/fenced `[...]` JSON array.
    """
    if not raw_content:
        return None

    obj = parse_json_object(raw_content)
    if isinstance(obj, dict):
        for key in ("insights", "items", "cards", "data"):
            val = obj.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]

    cleaned = raw_content.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
    except Exception:
        match = re.search(r"(\[.*\])", cleaned, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(1))
                if isinstance(parsed, list):
                    return [item for item in parsed if isinstance(item, dict)]
            except Exception:
                pass

    return None


class FounderInsightsGenerator:
    """
    AI-powered generator for high-impact positive Builder / Founder Insights.
    Uses Grok 4.3 (Responses API + live web_search) with NVIDIA NIM fallback.
    """

    def __init__(self, db_session: Session):
        self.db = db_session
        self.last_error: Optional[str] = None
        self.last_model_used: Optional[str] = None
        try:
            FounderInsightCard.__table__.create(bind=self.db.get_bind(), checkfirst=True)
        except Exception:
            pass

    def _get_existing_hashes(self) -> set:
        """Get MD5 hashes (raw lower + whitespace-normalized) to prevent duplicates."""
        existing = (
            self.db.query(FounderInsightCard.insight_text)
            .filter(FounderInsightCard.is_active == True)
            .all()
        )
        hashes = set()
        for (text_val,) in existing:
            if text_val:
                hashes.add(hashlib.md5(text_val.lower().encode("utf-8")).hexdigest())
                hashes.add(_text_hash(text_val))
        return hashes

    def _call_grok_secondary_fallback(self, prompt: str) -> Tuple[Optional[str], Optional[str]]:
        """
        Secondary xAI Responses API fallback if `call_voo_llm` returned nothing
        (e.g. primary `grok-4.3` unavailable and NVIDIA key missing/down).
        """
        xai_key = os.getenv("XAI_API_KEY")
        if not xai_key:
            return None, None
        fallback_model = (
            os.getenv("FOUNDER_INSIGHTS_FALLBACK_MODEL", "grok-4-1-fast-reasoning").strip()
            or "grok-4-1-fast-reasoning"
        )
        try:
            from openai import OpenAI

            client = OpenAI(
                api_key=xai_key,
                base_url="https://api.x.ai/v1",
                timeout=45.0,
                max_retries=2,
            )
            response = client.responses.create(
                model=fallback_model,
                instructions=SYSTEM_PROMPT,
                input=prompt,
                temperature=0.35,
                max_output_tokens=2500,
                tools=[{"type": "web_search"}],
                text={"format": {"type": "json_object"}},
                store=False,
            )
            content = extract_responses_text(response)
            if content:
                return content, getattr(response, "model", None) or fallback_model
        except Exception as exc:
            logger.warning("Secondary Grok Responses fallback (%s) failed: %s", fallback_model, exc)
        return None, None

    def generate_insights(self, count: int = 4) -> List[Dict]:
        """
        Queries Grok 4.3 (+ web_search) with NVIDIA fallback to research positive
        builder insights across us, uk, nigeria, and global buckets.
        """
        self.last_error = None
        self.last_model_used = None

        if not os.getenv("XAI_API_KEY") and not os.getenv("NVIDIA_API_KEY"):
            self.last_error = "Neither XAI_API_KEY nor NVIDIA_API_KEY is configured."
            logger.error(self.last_error)
            return []

        existing_hashes = self._get_existing_hashes()
        existing_insights = (
            self.db.query(FounderInsightCard.insight_text)
            .order_by(FounderInsightCard.created_at.desc())
            .limit(50)
            .all()
        )
        existing_list = [item[0] for item in existing_insights if item[0]]

        prompt = f"""Discover {count} fresh, verifiable positive startup benchmarks and builder insights.

CRITICAL REQUIREMENTS:
1. REGIONAL CATEGORY BALANCE:
   Include one strong insight from each of these exact 4 categories:
   - "us": US SaaS benchmarks, YC founder metrics, independent builder research (Y Combinator, MicroConf, SaaS Capital, Indie Hackers).
   - "uk": UK and European tech benchmarks, London founder data, enterprise fintech (UK Tech Nation, Dealroom, British Business Bank).
   - "nigeria": Nigerian and African tech milestones, builder surveys (TechCabal, Disrupt Africa, Stears, Paystack/Moniepoint research).
   - "global": Universal product validation rules, decision diagnostics, startup research (CB Insights, Harvard Business Review, First Round Review).

2. CONTENT STRUCTURE:
   - Each insight MUST be a short, punchy 1-sentence continuation (max 25 words) that reads naturally right after its `highlight_stat` (for example highlight_stat `"68%"` + insight_text `"of US B2B software builders..."`).
   - Must include a crisp `highlight_stat` (e.g., "68%", "3.5x", "£2.4M", "78%", "9 in 10", "60 days").
   - Must cite a real, authoritative source attribution.

3. HARD RULES:
   - NO fake or hallucinated stats. Use web search results to verify benchmarks when searching recent reports.
   - NO negative news or doom-and-gloom. Focus strictly on positive, actionable, encouraging insights for builders.
   - NO em dashes or en dashes. Use commas or periods instead.

Return ONLY one valid JSON object with an "insights" array matching this exact structure:
{{
  "insights": [
    {{
      "highlight_stat": "68%",
      "insight_text": "of US B2B software builders achieve faster profitability by focusing on niche vertical workflows over horizontal platforms.",
      "source": "YC Founder Research & US SaaS Benchmarks",
      "category": "us",
      "accent_color": "#2563eb"
    }},
    {{
      "highlight_stat": "£2.4M",
      "insight_text": "average seed valuation premium is secured by UK tech founders who demonstrate clear unit economics within 6 months.",
      "source": "UK Tech Nation Founder Index",
      "category": "uk",
      "accent_color": "#7c3aed"
    }},
    {{
      "highlight_stat": "78%",
      "insight_text": "of successful solo builders in West Africa pre-sell their service before writing their first line of backend code.",
      "source": "Disrupt Africa Founder Survey",
      "category": "nigeria",
      "accent_color": "#e87a02"
    }},
    {{
      "highlight_stat": "9 in 10",
      "insight_text": "startups succeed longer when they validate customer demand before scaling engineering work.",
      "source": "CB Insights Startup Research",
      "category": "global",
      "accent_color": "#10b981"
    }}
  ]
}}

DO NOT CREATE DUPLICATES. Exclude any stats or topics similar to these recent entries:
{chr(10).join('- ' + t for t in existing_list) if existing_list else '(No existing insights)'}

Return ONLY valid JSON object, with no markdown code fences and no commentary."""

        use_web_search = os.getenv("FOUNDER_INSIGHTS_WEB_SEARCH", "true").strip().lower() not in (
            "0",
            "false",
            "no",
            "off",
        )
        content, model_used = call_voo_llm(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=prompt,
            mode="founder_insights",
            temperature=0.35,
            max_tokens=1200,
            use_web_search=use_web_search,
        )
        if not content:
            content, model_used = self._call_grok_secondary_fallback(prompt)

        if not content:
            self.last_error = "All LLM providers failed to return content."
            logger.error(self.last_error)
            return []

        self.last_model_used = model_used
        logger.info("Generated builder insights response using model=%s", model_used)

        items = parse_insights_payload(content)
        if items is None:
            self.last_error = f"Failed to parse JSON from model {model_used}: {content[:240]}"
            logger.error(self.last_error)
            return []

        valid_items: List[Dict] = []
        seen_batch_hashes = set()
        for item in items[:count]:
            text_val = _clean_text(item.get("insight_text", ""))
            if not text_val:
                continue

            raw_hash = hashlib.md5(text_val.lower().encode("utf-8")).hexdigest()
            norm_hash = _text_hash(text_val)
            if raw_hash in existing_hashes or norm_hash in existing_hashes or norm_hash in seen_batch_hashes:
                logger.info("Skipping duplicate insight: %s...", text_val[:40])
                continue
            seen_batch_hashes.add(norm_hash)

            category = _normalize_category(item.get("category", "global"))
            raw_accent = str(item.get("accent_color") or "").strip()
            accent_color = (
                raw_accent
                if re.fullmatch(r"#[0-9a-fA-F]{6}", raw_accent)
                else CATEGORY_ACCENTS.get(category, "#e87a02")
            )

            valid_items.append(
                {
                    "highlight_stat": _clean_text(item.get("highlight_stat", ""))[:50],
                    "insight_text": text_val,
                    "source": (_clean_text(item.get("source", "")) or "Founder Intelligence")[:255],
                    "category": category,
                    "accent_color": accent_color,
                }
            )
        return valid_items

    def save_insights(self, insights: List[Dict]) -> Tuple[int, int]:
        """Saves valid insights to PostgreSQL database."""
        saved, skipped = 0, 0
        for item in insights:
            try:
                card = FounderInsightCard(
                    highlight_stat=item.get("highlight_stat"),
                    insight_text=item["insight_text"],
                    source=item["source"],
                    category=item.get("category", "global"),
                    accent_color=item.get("accent_color", "#e87a02"),
                    is_active=True,
                )
                self.db.add(card)
                self.db.commit()
                saved += 1
            except Exception as exc:
                self.db.rollback()
                logger.error("Failed to save insight: %s", exc)
                skipped += 1
        return saved, skipped


def run_founder_insights_cron(count: int = 4) -> int:
    """
    Main execution function for 24-hour cron run.
    Returns 0 on success (including duplicate-only runs) and 1 on fatal/LLM failure.
    """
    db: Optional[Session] = None
    try:
        logger.info("Starting Founder Insights 24-Hour Generator...")
        db = SessionLocal()
        generator = FounderInsightsGenerator(db)
        insights = generator.generate_insights(count=count)
        if generator.last_error:
            logger.error("Founder Insights Cron failed: %s", generator.last_error)
            return 1
        if insights:
            saved, skipped = generator.save_insights(insights)
            logger.info("Founder Insights Cron Complete: %d saved, %d skipped (model=%s).", saved, skipped, generator.last_model_used)
            if saved == 0 and skipped > 0:
                return 1
        else:
            logger.info("No new non-duplicate founder insights generated.")
        return 0
    except Exception as exc:
        logger.error("Founder Insights Cron crashed: %s", exc, exc_info=True)
        return 1
    finally:
        if db is not None:
            db.close()


if __name__ == "__main__":
    sys.exit(run_founder_insights_cron())
