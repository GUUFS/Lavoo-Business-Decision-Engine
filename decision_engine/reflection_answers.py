"""
The quick tapped questions on every Reflection (prototype v36 and v37).

Every Mission asks "Did you get what you set out to do?" (Yes / Partly / No).
A Mission with a "Write it for me" draft also asks "Did you use what Lavoo
wrote?". Mission 7 also asks whether the main problem is smaller, what
changed, and an optional number with what it counts.

The answers are private: sharing a reflection shares only the words. They
are saved so they can be counted (user_progress["answers"], by step). Every
answer earns the same 20 Chops, so nobody is pushed towards "Yes".

clean_answers() keeps only answers the form can give, so what is saved can
always be counted. Anything else is dropped, not guessed.
"""
from typing import Any, Dict, Optional

# ── The questions and their options (prototype REFLECT, word for word) ─────
REFLECT: Dict[str, Any] = {
    "got": {"q": "Did you get what you set out to do?", "opts": ["Yes", "Partly", "No"]},
    "smaller": {"q": "Is the main problem smaller than when you started?",
                "opts": ["Yes", "A little", "No", "Too early to tell"]},
    "changed": {"q": "What changed?",
                "opts": ["More enquiries", "More sales", "Kept more money", "Saved time",
                         "Made a clear decision", "Learned what does not work", "Nothing yet"],
                "none": "Nothing yet"},
    "sent": {"q": "Did you use what Lavoo wrote?", "opts": ["Yes, as it was", "Yes, after changes", "No"]},
    "units": ["Enquiries", "Sales", "New customers", "Money in", "Hours saved", "Something else"],
}


def _one_of(value: Any, key: str) -> Optional[str]:
    """The answer if it is one of the question's options, otherwise None."""
    return value if isinstance(value, str) and value in REFLECT[key]["opts"] else None


def clean_answers(raw: Any) -> Dict[str, Any]:
    """Only the answers the Reflection form can give (an empty dict if none)."""
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}
    # 1. The single-choice questions.
    for key in ("got", "sent", "smaller"):
        picked = _one_of(raw.get(key), key)
        if picked:
            out[key] = picked
    # 2. "What changed?": any of the options; "Nothing yet" stands alone.
    changed = raw.get("changed")
    if isinstance(changed, list):
        picks = [c for c in REFLECT["changed"]["opts"] if c in changed]
        if REFLECT["changed"]["none"] in picks:
            picks = [REFLECT["changed"]["none"]]
        if picks:
            out["changed"] = picks
    # 3. The number: digits only, never negative, with what it counts.
    number = raw.get("number")
    if isinstance(number, dict) and number.get("unit") in REFLECT["units"]:
        try:
            value = float(number.get("value"))
        except (TypeError, ValueError):
            value = -1
        if 0 <= value < 1e12:
            out["number"] = {"value": int(value) if value.is_integer() else value, "unit": number["unit"]}
    return out
