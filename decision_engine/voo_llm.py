"""Shared Voo LLM client (Grok 4.3 Responses API + NVIDIA NIM fallback) and text utilities."""

import json
import logging
import os
import re
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)


def clean_dashes(text: str) -> str:
    """Replace em dashes and en dashes with commas while preserving normal hyphens."""
    if not text:
        return ""
    cleaned = text.replace("\u2014", ", ").replace("\u2013", ", ")
    cleaned = re.sub(r"[ ]{2,}", " ", cleaned)
    cleaned = re.sub(r",\s*,", ", ", cleaned)
    return cleaned.strip()


def strip_web_citations(text: str) -> str:
    """Remove inline markdown web citations like [[1]](https://...) emitted by web search."""
    if not text:
        return ""
    cleaned = re.sub(r"[ \t]*\[\[\d+\]\]\(https?://[^)]+\)", "", text)
    cleaned = re.sub(r"[ \t]*\[\[\d+\]\]", "", cleaned)
    cleaned = re.sub(r"[ ]{2,}", " ", cleaned)
    return cleaned.strip()


def parse_json_object(raw_text: str) -> Optional[dict]:
    """Parse a JSON object from model output, tolerating think tags, fenced blocks, or outer prose."""
    if not raw_text:
        return None
    cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL).strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        match = re.search(r"(\{.*\})", cleaned, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(1))
                return parsed if isinstance(parsed, dict) else None
            except Exception:
                pass
    return None


def extract_responses_text(response: Any) -> str:
    """Extract trimmed assistant text from an xAI/OpenAI Responses API result."""
    if not response:
        return ""
    output_text = getattr(response, "output_text", None)
    if isinstance(output_text, str) and output_text.strip():
        return output_text.strip()
    parts = []
    for item in getattr(response, "output", None) or []:
        item_type = item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
        if item_type != "message":
            continue
        contents = item.get("content") if isinstance(item, dict) else getattr(item, "content", None)
        for block in contents or []:
            text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
    return "\n".join(parts).strip()


def call_voo_llm(
    system_prompt: str,
    user_prompt: str,
    mode: str = "angle",
    temperature: float = 0.6,
    max_tokens: int = 1000,
    use_web_search: Optional[bool] = None,
    primary_provider: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Call xAI Grok (Responses API with JSON mode) or NVIDIA NIM.

    Uses `primary_provider` override when supplied (e.g. 'nvidia'), otherwise falls
    back to VOO_PRIMARY_PROVIDER (default 'grok').
    """
    nvidia_key = os.getenv("NVIDIA_API_KEY")
    xai_key = os.getenv("XAI_API_KEY")
    resolved_provider = (primary_provider or os.getenv("VOO_PRIMARY_PROVIDER", "grok")).strip().lower()

    from openai import OpenAI

    if use_web_search is None:
        use_web_search = os.getenv("VOO_GROK_WEB_SEARCH", "true").strip().lower() not in (
            "0", "false", "no", "off"
        )

    def _call_grok() -> Tuple[Optional[str], Optional[str]]:
        if not xai_key:
            return None, None
        model_name = os.getenv("VOO_GROK_MODEL", "grok-4.3").strip() or "grok-4.3"
        client = OpenAI(
            api_key=xai_key,
            base_url="https://api.x.ai/v1",
            timeout=45.0,
            max_retries=2,
        )
        request_kwargs: Dict[str, Any] = {
            "model": model_name,
            "instructions": system_prompt,
            "input": user_prompt,
            "temperature": temperature,
            # Reasoning models spend part of the budget before emitting JSON.
            "max_output_tokens": max(max_tokens * 3, 2500),
            "text": {"format": {"type": "json_object"}},
            "store": False,
        }
        if use_web_search:
            request_kwargs["tools"] = [{"type": "web_search"}]

        response = client.responses.create(**request_kwargs)
        content = extract_responses_text(response)
        if content:
            resolved_model = getattr(response, "model", None) or model_name
            return content, resolved_model
        return None, None

    def _call_nvidia() -> Tuple[Optional[str], Optional[str]]:
        if not nvidia_key:
            return None, None
        model_name = (
            os.getenv("VOO_NVIDIA_MODEL", "nvidia/nemotron-3-ultra-550b-a55b").strip()
            or "nvidia/nemotron-3-ultra-550b-a55b"
        )
        client = OpenAI(
            api_key=nvidia_key,
            base_url="https://integrate.api.nvidia.com/v1",
            timeout=45.0,
            max_retries=2,
        )
        completion = client.chat.completions.create(
            model=model_name,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=temperature,
            max_tokens=max(max_tokens * 2, 1500),
        )
        if completion and completion.choices:
            content = (completion.choices[0].message.content or "").strip()
            if content:
                return content, model_name
        return None, None

    order = [_call_nvidia, _call_grok] if resolved_provider == "nvidia" else [_call_grok, _call_nvidia]

    for call_fn in order:
        try:
            content, model_name = call_fn()
            if content:
                return content, model_name
        except Exception as exc:
            provider_name = "NVIDIA" if call_fn == _call_nvidia else "Grok"
            logger.warning("[voo-bot] %s %s call failed: %s", provider_name, mode, exc)

    return None, None
