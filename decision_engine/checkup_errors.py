"""
Plain-words messages for a check-up that failed on our side.

When the AI provider (xAI) refuses a request, the OpenAI client raises an
error whose text looks like "Error code: 429 - {'code': ..., 'error': ...}".
That text used to go straight to the person's screen. This file turns any
failure into one short sentence the person can act on, and logs the real
cause loudly so it can be fixed.

This file holds:
  - friendly_checkup_error(): the sentence to show, from the exception.
  - provider_status(): the HTTP status the AI provider answered with, if any.
"""
import logging
import re

logger = logging.getLogger(__name__)

# What the person sees. Every one says the check-up was not used, because
# release_checkup() marks a failed check-up 'failed' and gives it back.
BUSY = "Lavoo is very busy right now. Your check-up was not used. Please try again in a few minutes."
SLOW = "The check-up took too long to finish. Your check-up was not used. Please run it again."
OTHER = "Something went wrong on our side. Your check-up was not used. Please run it again."

# "Error code: 429" at the start of the OpenAI client's error text.
_CODE = re.compile(r"Error code:\s*(\d{3})")


def _chain(exc: BaseException):
    """The exception, then whatever caused it, and so on (at most 10 deep)."""
    # 1. Walk __cause__ (raise ... from) first, then __context__ (raised while handling).
    seen = 0
    while exc is not None and seen < 10:
        yield exc
        exc = exc.__cause__ or exc.__context__
        seen += 1


def provider_status(exc: BaseException) -> int | None:
    """The HTTP status the AI provider answered with, or None if this was not a provider refusal."""
    for e in _chain(exc):
        # 1. The OpenAI client's own errors carry the status code.
        status = getattr(e, "status_code", None)
        if isinstance(status, int):
            return status
        # 2. Our code sometimes re-raises with the text only: read it from there.
        match = _CODE.search(str(e))
        if match:
            return int(match.group(1))
    return None


def friendly_checkup_error(exc: BaseException) -> str:
    """The sentence to show the person for this failure, logging the real cause."""
    text = " ".join(str(e) for e in _chain(exc)).lower()
    status = provider_status(exc)
    # 1. 429: the provider is rate limiting us, or the account is out of credits.
    if status == 429:
        if "credit" in text or "spending limit" in text:
            logger.critical("[checkup] xAI refused: out of credits or monthly spending limit reached. Top up the xAI account.")
        else:
            logger.error("[checkup] xAI rate limit (429) after retries.")
        return BUSY
    # 2. 401/403: the API key is wrong or blocked. Not the person's fault.
    if status in (401, 403):
        logger.critical(f"[checkup] xAI refused the API key (HTTP {status}). Check XAI_API_KEY on Railway.")
        return OTHER
    # 3. 5xx from the provider: their side is down for a moment.
    if status is not None and status >= 500:
        return BUSY
    # 4. Timeouts, from the client or from our own waits.
    if "timed out" in text or "timeout" in text:
        return SLOW
    # 5. Anything else: never show the raw text.
    return OTHER
