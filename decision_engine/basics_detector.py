"""
The micromodel's check for the three basics (prompt pack v3.5, Step 1b):
how long the business has been running, who does the work, and where most
customers are.

Before, the check-up page always asked all three as tap questions, even
when the owner had already written them ("I have run my bakery in Lagos for
five years, just me"). Now the micromodel reads the description first and
asks only the ones it cannot find. Plain rules, no LLM: the questions come
from our own code, and the LLM is kept for the analysis and for grading.

The choices match TAP_CHOICES in api/routes/decision_engine/analyzer.py,
which accepts only these exact words.
"""
import re
from typing import Dict, List

# The three tap questions and their buttons (same words as the server accepts).
BASIC_QUESTIONS: Dict[str, Dict[str, object]] = {
    "running": {"question": "How long has the business been running?",
                "options": ["Not started yet", "Under 1 year", "1 to 3 years", "Over 3 years"]},
    "team": {"question": "Who does the work today?",
             "options": ["Just me", "Me and 1 to 3 people", "A team of 4 or more"]},
    "customers": {"question": "Where are most of your customers?",
                  "options": ["Nigeria", "United Kingdom", "United States", "Another country", "More than one country"]},
}

# Number words people write instead of digits.
_NUM = r"(?:\d+(?:\.\d+)?|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|several|few|many|couple of)"

# How long it has been running: a stated age, a start year, or not started.
_RUNNING = [
    rf"\b{_NUM}\s*(?:years?|yrs?|months?|weeks?)\b",          # "five years", "8 months"
    r"\b(?:since|in|from)\s+(?:19|20)\d\d\b",                  # "since 2019", "started in 2021"
    r"\b(?:last|this)\s+(?:year|month)\b",                     # "opened last year"
    r"\b(?:not (?:yet )?started|haven'?t started|have not started|yet to (?:start|launch)|"
    r"want(?:ing)? to start|plan(?:ning)? to (?:start|open|launch)|about to (?:start|launch|open)|"
    r"(?:just|recently|newly) (?:started|launched|opened)|new business|start-?up idea|business idea|"
    r"starting (?:a|my|soon)|pre-?launch)\b",
]

# Who does the work: alone, a partner, or staff.
_TEAM = [
    r"\b(?:just me|only me|by myself|on my own|myself alone|alone|solo|one[- ]man|one[- ]woman|"
    r"sole (?:owner|trader|proprietor)|i (?:do|run|handle) (?:it|everything|all)|i am the only|i'?m the only)\b",
    rf"\b{_NUM}\s+(?:staff|employees?|workers?|people|persons?|apprentices?|helpers?|team members?|hands)\b",
    r"\b(?:my|our) (?:team|staff|employees?|workers?|apprentices?|partner|co-?founder|manager|assistant)\b",
    r"\b(?:i|we) (?:have|employ|hired?|pay)\b[^.]{0,30}\b(?:staff|employees?|workers?|people|apprentices?|assistant)\b",
    r"\b(?:my|a) (?:wife|husband|brother|sister|son|daughter|cousin|friend) (?:and i|helps?|works?)\b",
]

# Where the customers are: countries and big cities (Nigeria first: most owners).
_PLACES = [
    "nigeria", "lagos", "abuja", "ibadan", "kano", "port harcourt", "enugu", "benin city", "kaduna", "onitsha",
    "aba", "abeokuta", "ilorin", "jos", "owerri", "uyo", "calabar", "warri", "akure", "osogbo",
    "united kingdom", "uk", "england", "london", "manchester", "birmingham", "scotland", "wales",
    "united states", "usa", "u.s.", "america", "new york", "texas", "california", "atlanta", "houston",
    "ghana", "accra", "kenya", "nairobi", "south africa", "johannesburg", "cape town", "canada", "toronto",
    "dubai", "uae", "india", "egypt", "cameroon", "rwanda", "uganda", "tanzania", "europe", "africa",
    "worldwide", "globally", "internationally", "across the world", "online across",
]
_CUSTOMERS = [r"\b(?:" + "|".join(re.escape(p) for p in _PLACES) + r")\b"]


def _found(patterns: List[str], text: str) -> bool:
    """True when any pattern matches the text."""
    return any(re.search(p, text, flags=re.I) for p in patterns)


def missing_basics(description: str) -> List[str]:
    """Which of the three basics the description does not answer, in the
    order the page asks them ("running", "team", "customers")."""
    # 1. Tidy the text once.
    text = re.sub(r"\s+", " ", description or "").strip()
    # 2. Each basic is missing unless a rule finds it.
    checks = {"running": _RUNNING, "team": _TEAM, "customers": _CUSTOMERS}
    return [key for key, patterns in checks.items() if not _found(patterns, text)]


def basic_questions(description: str) -> List[Dict[str, object]]:
    """The tap questions to show for this description: only the missing
    ones, each with its id, question and buttons."""
    return [{"id": key, **BASIC_QUESTIONS[key]} for key in missing_basics(description)]
