"""
Tests for decision_engine/checkup_errors.py: a failed check-up shows plain
words, never the AI provider's raw error such as "Error code: 429".
"""
import httpx
import openai

from decision_engine.checkup_errors import BUSY, OTHER, SLOW, friendly_checkup_error, provider_status


def _openai_error(status: int, body: str) -> openai.APIStatusError:
    """A real OpenAI client error, as xAI's answer would raise it."""
    # 1. Build the request and response the client would have seen.
    request = httpx.Request("POST", "https://api.x.ai/v1/chat/completions")
    response = httpx.Response(status, request=request, text=body)
    # 2. The client picks the error class from the status (429 -> RateLimitError).
    cls = openai.RateLimitError if status == 429 else openai.APIStatusError
    return cls(f"Error code: {status} - {body}", response=response, body=None)


def test_rate_limit_shows_busy_not_raw_code():
    """A 429 from xAI becomes the 'very busy' sentence."""
    exc = _openai_error(429, "{'error': 'Too many requests'}")
    assert provider_status(exc) == 429
    message = friendly_checkup_error(exc)
    assert message == BUSY
    assert "Error code" not in message


def test_out_of_credits_is_busy_for_the_person():
    """Out of credits is also a 429: the person sees 'busy', the log says 'top up'."""
    exc = _openai_error(429, "{'error': 'Your team has used all available credits'}")
    assert friendly_checkup_error(exc) == BUSY


def test_wrapped_error_text_is_still_read():
    """Our code re-raises with only the text: the status is read from it."""
    try:
        try:
            raise _openai_error(429, "{}")
        except Exception as inner:
            raise RuntimeError("Stage 1 failed") from inner
    except RuntimeError as outer:
        assert friendly_checkup_error(outer) == BUSY
    assert friendly_checkup_error(RuntimeError("Error code: 429 - {}")) == BUSY


def test_bad_key_timeout_and_other():
    """A bad key, a timeout and anything else each get a plain sentence."""
    assert friendly_checkup_error(_openai_error(401, "{}")) == OTHER
    assert friendly_checkup_error(_openai_error(503, "{}")) == BUSY
    assert friendly_checkup_error(TimeoutError("Request timed out.")) == SLOW
    assert friendly_checkup_error(ValueError("list index out of range")) == OTHER
