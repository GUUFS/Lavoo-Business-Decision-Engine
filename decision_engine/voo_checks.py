"""Shared deterministic verification, sanitization, and retry feedback for all Voo outputs.

Combines the v2 Voo Developer Pack validation rules (`voo_checks.mjs`: dash-range cleanup,
hard/banned word detection, new-amount/percentage anti-hallucination, Step 6b & Weekly
Insight checks, single-pass substitution, XML tag neutralization, actionable `{retry_note}`)
with Lavoo production safety guards (`@handle` verification, PII/bank-digit blocking,
unsolicited Lavoo-term protection, follow-up anti-paraphrase overlap, abbreviation-safe
sentence counting, and factual direct-question support).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from decision_engine.text_cleanup import as_bool

LENSES: Tuple[str, ...] = (
    "assumption",
    "tradeoff",
    "scale",
    "incentives",
    "second_order",
    "say_vs_do",
    "reframe",
    "hidden_opportunity",
    "constraint",
)

POST_TYPES: Tuple[str, ...] = (
    "Shared win",
    "Reflection",
    "What worked",
    "Question",
    "Tool recommendation",
    "Collaboration",
    "Resource",
    "Poll",
)

DECLINE_REASONS: Tuple[str, ...] = ("spam", "scam", "abuse", "harmful")

SUMMARY_TYPES: Tuple[str, ...] = (
    "question",
    "poll",
    "win",
    "struggle",
    "lesson",
    "idea",
    "goal",
    "announcement",
    "tool",
    "request",
    "opinion",
    "other",
)

FOLLOWUP_TYPES: Tuple[str, ...] = (
    "clarifying",
    "new_details",
    "pushback",
    "how_to",
    "other_member",
    "new_question",
    "cannot_access",
    "privacy",
    "thanks",
    "off_topic",
)

INSIGHT_TYPES: Tuple[str, ...] = ("pattern", "link", "trap", "strength", "cost")

BANNED_OPENINGS: Tuple[str, ...] = (
    "be honest with yourself",
    "the real question is",
    "the question assumes",
    "here is the uncomfortable truth",
    "here's the uncomfortable truth",
    "let's talk about",
    "let us talk about",
    "great question",
    "great point",
    "interesting",
    "so,",
    "so ",
)

BANNED_PHRASES: Tuple[str, ...] = (
    "be honest with yourself",
    "the real question is",
    "the uncomfortable truth",
    "great question",
    "great point",
    "it's important to",
    "it is important to",
    "at the end of the day",
    "game changer",
    "game-changer",
    "unlock",
    "leverage",
    "dive into",
    "navigate",
    "in today's world",
    "this highlights",
    "a testament to",
    "before writing a line of code",
)

HARD_WORDS: Tuple[str, ...] = (
    "bottleneck",
    "value proposition",
    "target audience",
    "customer acquisition",
    "lead generation",
    "profit margin",
    "cash flow",
    "churn",
    "kpi",
    "kpis",
    "monetise",
    "monetize",
    "utilise",
    "utilize",
    "streamline",
    "optimise",
    "optimize",
    "stakeholders",
    "synergy",
)

LAVOO_PROTECTED_TERMS: Tuple[str, ...] = (
    "lavoo",
    "voo",
    "check-up",
    "checkup",
    "mission",
    "missions",
    "chops",
    "build room",
    "decision engine",
    "reflection",
    "builder bonus",
)

LAVOO_TERM_PATTERNS: Dict[str, str] = {
    "check-up": r"\bcheck-?ups?\b",
    "checkup": r"\bcheck-?ups?\b",
    "mission": r"\bmissions?\b",
    "missions": r"\bmissions?\b",
    "reflection": r"\breflections?\b",
    "builder bonus": r"\bbuilder bonus\b",
}

CONTEXT_STOPWORDS = frozenset({
    "the", "and", "for", "you", "your", "with", "that", "this", "what", "how",
    "should", "would", "could", "can", "are", "was", "have", "has", "from",
    "about", "into", "when", "why", "who", "any", "get", "more",
    # Nigerian Pidgin glue words kept out of overlap/topic matching
    "dey", "wey", "make", "wetin", "abeg", "una", "dem", "don", "fit",
    "wan", "say", "shey", "abi", "omo", "pass", "just", "still",
})

_ABBREV_PATTERN = re.compile(
    r"\b(?:e\.g|i\.e|mr|mrs|ms|dr|prof|st|vs|etc|no|u\.s|u\.k)\.",
    re.IGNORECASE,
)
_ABBREV_SENTINEL = "<DOT>"


@dataclass
class CheckResult:
    """Validation outcome distinguishing fatal `must` errors from soft style `problems`."""

    must: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)
    cleaned: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.must and not self.problems

    @property
    def hard_failed(self) -> bool:
        return bool(self.must)

    def format_retry_note(self) -> str:
        """Build `{retry_note}` text for the next LLM attempt."""
        issues = [*self.must, *self.problems]
        if not issues:
            return ""
        bullets = "\n".join(f"- {issue}" for issue in issues)
        return f"Your last try had these problems. Write it again and fix them:\n{bullets}"

    def summary_reason(self) -> str:
        issues = [*self.must, *self.problems]
        return "; ".join(issues[:4]) if issues else "ok"


def sanitize_user_tags(text: Any) -> str:
    """Replace `<` and `>` in untrusted input so posts cannot close XML prompt tags."""
    return str(text or "").replace("<", "‹").replace(">", "›")


def render_template_single_pass(
    template: str,
    values: Dict[str, Any],
    *,
    raw_keys: Iterable[str] = ("retry_note",),
) -> str:
    """Substitute `{key}` placeholders in a single pass with optional tag sanitization."""
    raw_set = set(raw_keys)

    def _replace(match: re.Match) -> str:
        key = match.group(1)
        if key not in values:
            return match.group(0)
        val = "" if values[key] is None else str(values[key])
        if key in raw_set:
            return val
        return sanitize_user_tags(val)

    return re.sub(r"\{([a-zA-Z0-9_]+)\}", _replace, template or "")


_PIDGIN_CORE_PATTERNS: Tuple[str, ...] = (
    r"\bwetin\b",
    r"\bdey\b",
    r"\bwey\b",
    r"\bsabi\b",
    r"\bwahala\b",
    r"\buna\b",
    r"\bshey\b",
    r"\babi\b",
    r"\bwaka\b",
    r"\bpikin\b",
    r"\bcomot\b",
    r"\banyhow\b",
    r"\bogbonge\b",
    r"\byawa\b",
    r"\bkatakata\b",
    r"\bpalava\b",
    r"\bchook\b",
    r"\bbiko\b",
    r"\btaya\b",
    r"\bgree\b",
    r"\bno\s+(?:fit|dey|go|wan|gree|sabi|get|need|sure|worry|be|mean|work|buy|sell|pay|bring|give)\b",
    r"\bdon\s+(?:tire|try|do|sell|buy|taya|cast|spoil|reach|start|finish|land|enter|tay|drop|plenty)\b",
    r"\b(?:wetin|how)\s+(?:i|we|you|dem|una)\s+go\b",
    r"\bno\s+go\b",
    r"\be\s+(?:go|no|dey|don|fit|make|be|never)\b",
    r"\bmake\s+(?:i|we|dem|una)\b",
    r"(?:^|[.!?,;:\n]\s*|\bif\s+)make\s+you\b",
    r"\b(?:i|you|we|dem|una)\s+wan\b|\bwan\s+(?:know|sell|buy|start|open|do|try|grow|ask|learn|check|use)\b",
    r"\bdem\s+(?:dey|no|go|don|fit|wan|say|never|just|like|ask)\b",
    r"\bna\s+(?:him|so|why|true|lie|real|problem|work|money|you|me|dem|una|we)\b|\bna\s+the\s+same\b",
    r"\b(?:give|sell|buy|fix|try|do|check|run|use|keep|drop|start|share|send|post|write)\s+am\b",
    r"\bplenty\s+(?:people|customers|buyers|sales|orders|money|time|work|things)\b",
    r"\b(?:better|good|quick|plenty|hard|sell|work|sweet|easy)\s+pass\b",
)

_PIDGIN_INTERJECTION_PATTERNS: Tuple[str, ...] = (
    r"\bomo\b",
    r"\babeg\b",
    r"\bsha\b",
    r"\bjare\b",
)


def is_pidgin_text(text: str) -> bool:
    """
    Detect Nigerian Pidgin (including posts that mix Pidgin grammar with English
    business words) while avoiding false positives on standard English or Lavoo 'Chops'.
    """
    cleaned = re.sub(r"https?://\S+|@[a-zA-Z0-9_.-]+", " ", str(text or "")).lower()
    if not cleaned.strip():
        return False
    score = 0
    for pat in _PIDGIN_CORE_PATTERNS:
        if re.search(pat, cleaned):
            score += 2
            if score >= 2:
                return True
    for pat in _PIDGIN_INTERJECTION_PATTERNS:
        if re.search(pat, cleaned):
            score += 1
            if score >= 2:
                return True
    return False


def _has_phrase(text: str, phrase: str) -> bool:
    escaped = re.escape(phrase)
    return bool(re.search(rf"(?:^|[^\w]){escaped}(?=$|[^\w])", text or "", re.IGNORECASE))


def count_words(text: str) -> int:
    return len(re.findall(r"\S+", (text or "").strip()))


def split_sentences(text: str) -> List[str]:
    """Split text into sentences without breaking on common abbreviations like `e.g.` or `U.S.`."""
    normalized = re.sub(r"\n+", " ", str(text or "")).strip()
    if not normalized:
        return []
    protected = _ABBREV_PATTERN.sub(
        lambda m: m.group(0).replace(".", _ABBREV_SENTINEL),
        normalized,
    )
    parts = [p.strip() for p in re.split(r'(?<=[.?!])["”\']?\s+', protected) if p.strip()]
    return [p.replace(_ABBREV_SENTINEL, ".") for p in parts]


def first_n_words_norm(text: str, n: int = 4) -> str:
    cleaned = re.sub(r"[^\w\s]", "", str(text or "").lower()).strip()
    tokens = [w for w in cleaned.split() if w]
    return " ".join(tokens[:n])


def extract_opening_snippet(text: str, max_words: int = 12) -> str:
    first_sent = (split_sentences(text) or [str(text or "").strip()])[0]
    return " ".join(first_sent.split()[:max_words])


def clean_visible_text(text: str, replier_handle: Optional[str] = None) -> str:
    """Apply v2 cleanups: citations, `10-15` -> `10 to 15`, long dashes, markdown, greetings."""
    if not text:
        return ""
    s = str(text)
    s = s.replace("\\n", "\n").replace("\\r", "").replace("/n", "\n")
    # Strip inline search citations
    s = re.sub(r"[ \t]*\[\[\d+\]\]\(https?://[^)]+\)", "", s)
    s = re.sub(r"[ \t]*\[\[\d+\]\]", "", s)
    # Preserve numeric ranges as "X to Y" instead of commas
    s = re.sub(
        r"(\d[\d,.]*\s?(?:%|k|m)?)\s*[–—]\s*((?:[₦£$€]\s?)?\d)",
        r"\1 to \2",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\s*[–—]\s*", ", ", s)
    s = re.sub(r",\s*,", ", ", s)
    s = re.sub(r",\s*([.?!])", r"\1", s)
    # Strip markdown bold/code wrappers
    s = s.replace("**", "").replace("__", "").replace("`", "")
    # Strip surrounding quote pair only when there are no internal double quotes
    stripped = s.strip()
    if len(stripped) >= 2 and stripped[0] in ('"', "“") and stripped[-1] in ('"', "”"):
        inner = stripped[1:-1]
        if not re.search(r'["“”]', inner):
            s = inner
    # Strip accidental greeting lines generated by the model
    if replier_handle:
        h = replier_handle.lstrip("@")
        s = re.sub(
            rf"^(?:hey|hello|hi)\s+(?:@{re.escape(h)}|{re.escape(h)}|there|founder|builder)[.,!:]*\s*",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip()
    s = re.sub(
        r"^(?:hey|hello|hi)\b[^.!,\n]{0,40}[.!,]\s*",
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip().strip("'")


def extract_new_amounts(output_text: str, input_text: str) -> List[str]:
    """Return currency values and percentages in output not already present in input."""
    amount_re = re.compile(
        r"[₦£$€]\s?\d[\d,]*(?:\.\d+)?\s?[km]?|\d[\d,]*(?:\.\d+)?\s?%",
        re.IGNORECASE,
    )

    def _norm(val: str) -> str:
        return re.sub(r"[\s,]", "", val).rstrip(".").lower()

    given = {_norm(m) for m in amount_re.findall(str(input_text or ""))}
    seen = set()
    novel: List[str] = []
    for raw in amount_re.findall(str(output_text or "")):
        n = _norm(raw)
        if n not in given and n not in seen:
            seen.add(n)
            novel.append(raw.strip())
    return novel


def lavoo_term_in_text(term: str, text: str) -> bool:
    pattern = LAVOO_TERM_PATTERNS.get(term, rf"\b{re.escape(term)}\b")
    return bool(re.search(pattern, (text or "").lower()))


def mentions_lavoo(text: str) -> bool:
    lower = (text or "").lower()
    return any(lavoo_term_in_text(term, lower) for term in LAVOO_PROTECTED_TERMS)


def shares_topic(a: str, b: str, *, min_overlap: int = 2) -> bool:
    def _tokens(t: str) -> set:
        return {
            w for w in re.findall(r"[a-z]{3,}", (t or "").lower())
            if w not in CONTEXT_STOPWORDS
        }

    return len(_tokens(a) & _tokens(b)) >= min_overlap


def _check_security_and_placeholders(
    texts: Sequence[str],
    *,
    allowed_handles: Optional[Iterable[str]],
    allow_lavoo_terms: bool,
    prior_lavoo_context: str = "",
) -> List[str]:
    must: List[str] = []
    joined = " ".join(t for t in texts if t)
    lower_joined = joined.lower()

    for marker in ("[fill in]", "{", "}"):
        if marker in lower_joined:
            must.append(f"Remove placeholder marker '{marker}'.")

    if re.search(r"(?:^|\s)(L)(?:[.,!?:;]|\s|$)", joined):
        must.append("Remove standalone typo letter 'L'.")

    if allowed_handles is not None:
        allowed_set = {h.lstrip("@").lower() for h in allowed_handles if h}
        for h in re.findall(r"@([a-zA-Z0-9_]+)", joined):
            if h.lower() not in allowed_set:
                must.append(f"Do not mention '@{h}' unless that handle appeared in the thread.")

    if not allow_lavoo_terms:
        prior_l = (prior_lavoo_context or "").lower()
        for term in LAVOO_PROTECTED_TERMS:
            if not lavoo_term_in_text(term, prior_l) and lavoo_term_in_text(term, lower_joined):
                must.append(f"Do not mention Lavoo term '{term}' when the post did not ask about Lavoo.")
                break

    if re.search(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", joined):
        must.append("Remove email addresses from your reply.")
    if re.search(r"\b\d{8,}\b", joined):
        must.append("Remove long digit/account sequences (8+ digits) from your reply.")
    if re.search(r"\b0[789][01]\d{8}\b", joined):
        must.append("Remove phone numbers from your reply.")

    return must


def common_style_checks(
    text: str,
    input_text: str = "",
    *,
    allow_contractions: bool = False,
) -> List[str]:
    """Return soft style/clarity problems matching `voo_checks.mjs` `common()`."""
    problems: List[str] = []
    lower = (text or "").lower()

    for opener in BANNED_OPENINGS:
        if lower.startswith(opener):
            problems.append(f"Do not start with '{opener.strip()}'.")
            break

    for phrase in BANNED_PHRASES:
        if _has_phrase(text, phrase):
            problems.append(f'Do not use "{phrase}".')

    for hard in HARD_WORDS:
        if _has_phrase(text, hard) and not _has_phrase(input_text, hard):
            problems.append(f'"{hard}" is a hard word. Use simpler everyday words.')

    if re.search(r"\b(?:this|it)\s+(?:isn't|is\s+not)\b.*,\s*(?:it's|it\s+is)\b", lower) or re.search(
        r"\b(?:it's|it\s+is)\s+not\s+about\b.*,\s*(?:it's|it\s+is)\s+about\b", lower
    ):
        problems.append("State your point directly instead of using 'This is not X, it is Y'.")

    for sent in split_sentences(text):
        if count_words(sent) > 22:
            problems.append(f'Shorten this sentence to 20 words or fewer: "{sent[:60]}..."')
            break

    if not allow_contractions and re.search(r"\b\w+(?:n't|'re|'ll|'ve)\b", text or "", re.IGNORECASE):
        problems.append('Write words out without contractions: "do not", not "don\'t".')

    return problems


def check_angle(
    data: Optional[dict],
    *,
    input_text: str = "",
    recent_openings: Sequence[str] = (),
    recent_tests: Sequence[str] = (),
    allowed_handles: Optional[Iterable[str]] = None,
    allow_lavoo_terms: bool = False,
    prior_lavoo_context: str = "",
    allow_empty_direct_test: bool = True,
    require_pidgin: bool = False,
) -> CheckResult:
    """Validate Voo's Angle JSON output."""
    if not isinstance(data, dict) or not isinstance(data.get("respond"), bool) or "angle" not in data or "test" not in data:
        return CheckResult(must=["Return valid JSON with respond, reasoning, angle_type, angle, and test fields."])

    if not data.get("respond"):
        decline_reason = str(data.get("decline_reason") or "none").strip().lower()
        if decline_reason in DECLINE_REASONS:
            return CheckResult(cleaned=dict(data))
        return CheckResult(must=['This is a genuine question or request. Set "respond" to true and answer it.'])

    angle_type = str(data.get("angle_type") or "").strip().lower()
    question_type = str(data.get("question_type") or "decision").strip().lower()
    if question_type not in ("direct", "decision"):
        question_type = "decision"

    angle = clean_visible_text(str(data.get("angle") or ""))
    test = clean_visible_text(str(data.get("test") or ""))
    test = re.sub(r"^(?:the\s+)?voo\s+test[:\s-]*", "", test, flags=re.IGNORECASE).strip()

    must: List[str] = []
    problems: List[str] = []

    if not angle:
        must.append('"angle" is empty.')

    must.extend(
        _check_security_and_placeholders(
            (angle, test),
            allowed_handles=allowed_handles,
            allow_lavoo_terms=allow_lavoo_terms or (angle_type == "care"),
            prior_lavoo_context=prior_lavoo_context,
        )
    )

    cleaned = dict(data)
    cleaned["angle"] = angle
    cleaned["test"] = test
    cleaned["angle_type"] = angle_type
    cleaned["question_type"] = question_type

    if angle_type == "care":
        if test:
            must.append('A care reply has no test. Leave "test" as empty string "".')
        return CheckResult(must=must, problems=[], cleaned=cleaned)

    if require_pidgin and angle and not is_pidgin_text(angle):
        must.append(
            "This post is in Nigerian Pidgin. Rewrite both 'angle' and 'test' in clear, simple "
            "Nigerian Pidgin (using everyday words like dey, wey, fit, make, and no go), not standard English."
        )

    if angle_type not in LENSES:
        problems.append('"angle_type" must be one lens from the list.')

    is_direct = question_type == "direct"
    if not test and not (is_direct and allow_empty_direct_test):
        problems.append('"test" is empty. Add one practical check or question (25 words max).')

    n_words = count_words(angle)
    min_w = 15 if is_direct else 40
    max_w = 165 if is_direct else 120
    if n_words < min_w or n_words > max_w:
        problems.append(f'"angle" has {n_words} words. Keep it between {min_w} and {max_w} words.')

    if test and count_words(test) > 28:
        problems.append('"test" is too long. Use 25 words at most.')

    if not re.search(r'[.!?]["”\'\)\]]*$', angle.strip()):
        problems.append('Finish the final sentence cleanly with ending punctuation (. ? !) so nothing ends mid-thought.')

    first_sent = (split_sentences(angle) or [""])[0]
    if len(first_sent) > 105:
        problems.append("Make the first sentence shorter than 90 characters so it previews cleanly.")

    opening_key = first_n_words_norm(angle, 4)
    if opening_key and any(first_n_words_norm(o, 4) == opening_key for o in recent_openings if o):
        problems.append("Your opening matches a recent Angle. Start with fresh phrasing.")

    if test:
        test_key = first_n_words_norm(test, 4)
        if test_key and any(first_n_words_norm(t, 4) == test_key for t in recent_tests if t):
            problems.append("Your test starts like a recent one. Write a fresh test.")

    problems.extend(common_style_checks(f"{angle} {test}".strip(), input_text))
    return CheckResult(must=must, problems=problems, cleaned=cleaned)


def check_followup(
    data: Optional[dict],
    *,
    input_text: str = "",
    original_angle: str = "",
    prior_voo_replies: Sequence[str] = (),
    allowed_handles: Optional[Iterable[str]] = None,
    allow_lavoo_terms: bool = False,
    prior_lavoo_context: str = "",
    is_explicit_voo_question: bool = False,
    require_pidgin: bool = False,
) -> CheckResult:
    """Validate Voo Follow-up JSON output (supports `answer` and legacy `reply` key)."""
    if not isinstance(data, dict) or not isinstance(data.get("respond"), bool):
        return CheckResult(must=["Return valid JSON with respond, reply_type, reasoning, and answer fields."])

    reply_type = str(data.get("reply_type") or "").strip().lower()
    raw_answer = data.get("answer") if "answer" in data else data.get("reply")
    if not isinstance(raw_answer, str):
        return CheckResult(must=['Return a string "answer" field.'])

    decline_reason = str(data.get("decline_reason") or "none").strip().lower()
    # Read strictly: the text "false" must count as no.
    is_care = as_bool(data.get("care", False))

    if not data.get("respond"):
        if is_explicit_voo_question and reply_type == "off_topic":
            return CheckResult(must=["Member explicitly tagged @voo with a question; handle as new_question and answer it."])
        if decline_reason in DECLINE_REASONS or reply_type in ("thanks", "off_topic"):
            return CheckResult(cleaned=dict(data))
        return CheckResult(must=["This is a genuine question. Answer it."])

    answer = clean_visible_text(raw_answer)
    must: List[str] = []
    problems: List[str] = []

    if not answer:
        must.append('"answer" is empty.')

    must.extend(
        _check_security_and_placeholders(
            (answer,),
            allowed_handles=allowed_handles,
            allow_lavoo_terms=allow_lavoo_terms or is_care,
            prior_lavoo_context=prior_lavoo_context,
        )
    )

    cleaned = dict(data)
    cleaned["answer"] = answer
    cleaned["reply"] = answer
    cleaned["reply_type"] = reply_type or "clarifying"
    cleaned["care"] = is_care

    if is_care:
        return CheckResult(must=must, problems=[], cleaned=cleaned)

    if require_pidgin and answer and not is_pidgin_text(answer):
        must.append(
            "This follow-up question is in Nigerian Pidgin. Rewrite 'answer' in clear, simple "
            "Nigerian Pidgin (using everyday words like dey, wey, fit, make, and no go), not standard English."
        )

    if reply_type and reply_type not in FOLLOWUP_TYPES:
        problems.append('"reply_type" must be one value from the allowed list.')

    n_words = count_words(answer)
    max_w = 155 if reply_type in ("how_to", "new_question") else 108
    if n_words < 10 or n_words > max_w:
        problems.append(f'"answer" has {n_words} words. Use 2 to 5 short sentences under {max_w} words.')

    if not re.search(r'[.!?]["”\'\)\]]*$', answer.strip()):
        problems.append('Finish the final sentence cleanly with ending punctuation (. ? !) so your answer is complete.')

    if original_angle and not original_angle.startswith("None"):
        if first_n_words_norm(original_angle, 6) == first_n_words_norm(answer, 6):
            problems.append("Do not repeat the opening of your original Angle.")

    # Anti-paraphrase overlap check vs prior Voo replies in the same thread
    if prior_voo_replies and n_words >= 15:
        def _content_stems(txt: str) -> set:
            return {
                w[:5] if len(w) > 5 else w.rstrip("s")
                for w in re.findall(r"[a-z]{3,}", (txt or "").lower())
                if w not in CONTEXT_STOPWORDS
            }

        cur_stems = _content_stems(answer)
        last_stems = _content_stems(prior_voo_replies[-1])
        if len(cur_stems) >= 8 and len(last_stems) >= 8:
            overlap = len(cur_stems & last_stems) / len(cur_stems)
            if overlap >= 0.58:
                problems.append("Move the thread forward instead of repeating your last reply.")

    problems.extend(common_style_checks(answer, input_text))
    return CheckResult(must=must, problems=problems, cleaned=cleaned)


def check_summary(data: Optional[dict], *, input_text: str = "") -> CheckResult:
    """Validate Voo's Summary JSON output (`skip`, `type`, `takeaways`)."""
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("skip"), bool)
        or not isinstance(data.get("takeaways"), list)
    ):
        return CheckResult(must=["Return valid JSON with skip, type, and takeaways fields."])

    if data.get("skip"):
        cleaned = dict(data)
        cleaned["takeaways"] = []
        return CheckResult(cleaned=cleaned)

    must: List[str] = []
    takeaways: List[str] = []
    for raw_item in data["takeaways"][:3]:
        item = clean_visible_text(str(raw_item or ""))
        item = re.sub(r"^Point\s*\d+[:\-.]\s*", "", item, flags=re.IGNORECASE)
        item = re.sub(r"^[›\-*\d.\s]+", "", item).strip()
        if item:
            takeaways.append(item)

    if len(takeaways) < 1 or len(takeaways) > 3:
        must.append("Write 1 to 3 clear takeaway sentences.")
    else:
        if any(count_words(t) > 26 for t in takeaways):
            must.append("Each takeaway point must be 20 words or fewer.")
        if count_words(" ".join(takeaways)) > 55:
            must.append("All takeaway points together must be 45 words or fewer.")
        novel = extract_new_amounts(" ".join(takeaways), input_text)
        if novel:
            must.append(f"Do not change or invent numbers/percentages: {', '.join(novel)}.")

    must.extend(
        _check_security_and_placeholders(
            takeaways,
            allowed_handles=None,
            allow_lavoo_terms=True,
        )
    )

    summary_type = str(data.get("type") or "").strip().lower()
    if summary_type not in SUMMARY_TYPES:
        must.append('"type" must be one value from the allowed summary list.')

    cleaned = dict(data)
    cleaned["type"] = summary_type or "other"
    cleaned["takeaways"] = takeaways
    return CheckResult(must=must, problems=[], cleaned=cleaned)


def check_checkup_insight(data: Optional[dict], *, input_text: str = "") -> CheckResult:
    """Validate Step 6b Voo's Insight on the Check-up Result Page."""
    if not isinstance(data, dict):
        return CheckResult(must=["Return valid JSON with vooInsight and vooInsightLine."])

    voo_insight = clean_visible_text(str(data.get("vooInsight") or ""))
    voo_insight_line = clean_visible_text(str(data.get("vooInsightLine") or ""))
    insight_type = str(data.get("insight_type") or "pattern").strip().lower()

    must: List[str] = []
    problems: List[str] = []

    if not voo_insight or not voo_insight_line:
        must.append('Fill both "vooInsight" and "vooInsightLine".')
    if len(voo_insight) > 400:
        must.append('"vooInsight" must be under 400 characters.')
    if len(voo_insight_line) > 200:
        must.append('"vooInsightLine" must be under 200 characters.')
    if re.search(r"[₦£$€]\s?\d", f"{voo_insight} {voo_insight_line}"):
        must.append("Do not include amounts of money. This card can be shared publicly.")

    must.extend(
        _check_security_and_placeholders(
            (voo_insight, voo_insight_line),
            allowed_handles=None,
            allow_lavoo_terms=True,
        )
    )

    if insight_type not in INSIGHT_TYPES:
        problems.append('"insight_type" must be one of pattern, link, trap, strength, or cost.')
        insight_type = "pattern"
    if voo_insight and len(split_sentences(voo_insight)) != 2:
        problems.append('"vooInsight" must be exactly 2 sentences.')
    if count_words(voo_insight) > 44:
        problems.append('"vooInsight" must be 40 words at most.')
    if count_words(voo_insight_line) > 20:
        problems.append('"vooInsightLine" must be 18 words at most.')

    problems.extend(common_style_checks(f"{voo_insight} {voo_insight_line}".strip(), input_text))

    cleaned = {
        "reasoning": clean_visible_text(str(data.get("reasoning") or "")),
        "insight_type": insight_type,
        "vooInsight": voo_insight,
        "vooInsightLine": voo_insight_line,
    }
    return CheckResult(must=must, problems=problems, cleaned=cleaned)


def check_weekly_insight(
    data: Optional[dict],
    *,
    input_text: str = "",
    allowed_ids: Sequence[str] = (),
    forbidden_names: Sequence[str] = (),
) -> CheckResult:
    """Validate Build Room Weekly Insight (`skip`, `text`, `lesson`, `cta`, `based_on`)."""
    if not isinstance(data, dict) or not isinstance(data.get("skip"), bool):
        return CheckResult(must=["Return valid JSON with skip, reasoning, text, lesson, cta, and based_on."])

    if data.get("skip"):
        cleaned = dict(data)
        cleaned["text"] = ""
        cleaned["lesson"] = ""
        cleaned["based_on"] = []
        return CheckResult(cleaned=cleaned)

    text = clean_visible_text(str(data.get("text") or ""))
    lesson = clean_visible_text(str(data.get("lesson") or ""))
    cta = str(data.get("cta") or "").strip()
    based_on = data.get("based_on")

    must: List[str] = []
    problems: List[str] = []

    if not text or not lesson:
        must.append('Fill both "text" and "lesson".')
    if cta not in POST_TYPES:
        must.append('"cta" must be one of the eight Build Room post types.')

    allowed_set = {str(x).strip() for x in allowed_ids if str(x).strip()}
    if not isinstance(based_on, list) or not based_on or any(str(x).strip() not in allowed_set for x in based_on):
        must.append('"based_on" may only cite real post IDs and metric names given in the snapshot.')

    combined = f"{text} {lesson}".strip()
    for name in forbidden_names:
        clean_name = str(name or "").strip()
        if clean_name and len(clean_name) >= 2 and _has_phrase(combined, clean_name):
            must.append("Do not include any member name or handle.")
            break

    novel = extract_new_amounts(combined, input_text)
    if novel:
        must.append(f"Use only real numbers from the snapshot; remove invented figures: {', '.join(novel)}.")

    must.extend(
        _check_security_and_placeholders(
            (text, lesson),
            allowed_handles=[],
            allow_lavoo_terms=True,
        )
    )

    text_words = count_words(text)
    if text_words < 20 or text_words > 50:
        problems.append('"text" must be 25 to 45 words.')
    if count_words(lesson) > 17:
        problems.append('"lesson" must be 15 words at most.')

    problems.extend(common_style_checks(combined, input_text))

    cleaned = {
        "skip": False,
        "reasoning": clean_visible_text(str(data.get("reasoning") or "")),
        "text": text,
        "lesson": lesson,
        "cta": cta if cta in POST_TYPES else "Reflection",
        "based_on": [str(x).strip() for x in (based_on or []) if str(x).strip()],
    }
    return CheckResult(must=must, problems=problems, cleaned=cleaned)
