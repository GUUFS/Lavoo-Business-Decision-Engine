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
    timeout_seconds: Optional[float] = None,
    json_mode: bool = True,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Call xAI Grok (Responses API with JSON mode) or NVIDIA NIM.

    Uses `primary_provider` override when supplied (e.g. 'nvidia'), otherwise falls
    back to VOO_PRIMARY_PROVIDER (default 'grok'). Uses fast timeout failover
    (default 20s per attempt, 0 SDK retries) so interactive requests switch to
    the backup provider quickly rather than blocking.
    """
    nvidia_key = os.getenv("NVIDIA_API_KEY")
    xai_key = os.getenv("XAI_API_KEY")
    resolved_provider = (primary_provider or os.getenv("VOO_PRIMARY_PROVIDER", "grok")).strip().lower()
    default_timeout = "32.0" if mode in ("angle", "followup") else "20.0"
    resolved_timeout = float(timeout_seconds if timeout_seconds is not None else os.getenv("VOO_LLM_TIMEOUT_SECONDS", default_timeout))
    resolved_retries = int(os.getenv("VOO_LLM_SDK_RETRIES", "0"))

    from openai import OpenAI

    if use_web_search is None:
        use_web_search = os.getenv("VOO_GROK_WEB_SEARCH", "true").strip().lower() not in (
            "0", "false", "no", "off"
        )

    def _call_grok() -> Tuple[Optional[str], Optional[str]]:
        if not xai_key:
            return None, None
        default_grok = os.getenv("VOO_GROK_MODEL", "grok-4.3").strip() or "grok-4.3"
        fast_grok = os.getenv("VOO_FAST_MODEL", "").strip()
        model_name = fast_grok if (fast_grok and mode in ("summary", "question_check")) else default_grok
        client = OpenAI(
            api_key=xai_key,
            base_url="https://api.x.ai/v1",
            timeout=resolved_timeout,
            max_retries=resolved_retries,
        )
        request_kwargs: Dict[str, Any] = {
            "model": model_name,
            "instructions": system_prompt,
            "input": user_prompt,
            "temperature": temperature,
            # Reasoning models spend part of the budget before emitting JSON.
            "max_output_tokens": max(max_tokens * 3, 2500) if json_mode else max_tokens,
            "store": False,
        }
        if json_mode:
            request_kwargs["text"] = {"format": {"type": "json_object"}}
        if use_web_search:
            request_kwargs["tools"] = [{"type": "web_search"}]

        try:
            response = client.responses.create(**request_kwargs)
        except Exception:
            if model_name == "grok-4.3" and not os.getenv("VOO_GROK_MODEL"):
                request_kwargs["model"] = "grok-4-1-fast-reasoning"
                model_name = "grok-4-1-fast-reasoning"
                response = client.responses.create(**request_kwargs)
            else:
                raise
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
            timeout=resolved_timeout,
            max_retries=resolved_retries,
        )
        call_kwargs: Dict[str, Any] = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max(max_tokens * 2, 1500),
        }
        try:
            completion = client.chat.completions.create(
                **call_kwargs,
                **({"response_format": {"type": "json_object"}} if json_mode else {}),
            )
        except Exception:
            # Graceful fallback if the hosted endpoint rejects response_format
            completion = client.chat.completions.create(**call_kwargs)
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
