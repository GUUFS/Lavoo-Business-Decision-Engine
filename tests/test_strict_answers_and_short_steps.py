"""
Tests for two fixes from 21 December 2026:

  - The AI's yes/no answers are read strictly. "false" written as text used
    to count as yes (Python's bool("false") is True), which made the
    micromodel grader look as if it said "should ask" on every prompt.
  - Plan steps stay short: a long step goes back to the fast model once to
    be rewritten, and is cut at a natural break if that fails. A step is
    never cut in the middle of a phrase.
"""
import asyncio
from types import SimpleNamespace

from decision_engine.question_grader import parse_grade
from decision_engine.text_cleanup import STEP_MAX_WORDS, as_bool, tighten_step

LONG_STEP = ("Open a blank Google Doc titled 'Agri Product List A' and spend exactly 45 minutes listing every "
             "agri product you have ever considered selling or heard about, writing one product per line with "
             "no filtering or ranking yet; the completion signal is when you reach the bottom of a full page.")


# ── Strict yes/no ───────────────────────────────────────────────────────────

def test_text_false_is_no():
    assert as_bool("false") is False
    assert as_bool("False") is False
    assert as_bool("no") is False
    assert as_bool(None) is False


def test_real_yes_values_are_yes():
    assert as_bool(True) is True
    assert as_bool("true") is True
    assert as_bool("yes") is True
    assert as_bool(1) is True


def test_grader_reads_false_written_as_text_as_do_not_ask():
    grade = parse_grade('{"should_have_asked": "false", "questions": [], "missing": [{"question": "x?"}]}', [])
    assert grade["should_have_asked"] is False
    assert grade["missing"] == []  # nothing can be missing when no question was needed


def test_grader_reads_the_v35_teacher_answer():
    # The 3.5 teacher answers "start" or "ask" as text: only "ask" means ask.
    grade = parse_grade('{"right_decision": "ask", "missing": "what they need", "why": "x"}', [])
    assert grade["should_have_asked"] is True
    assert parse_grade('{"right_decision": "start", "missing": "", "why": "x"}', [])["should_have_asked"] is False


# ── Short steps ─────────────────────────────────────────────────────────────

def test_a_short_step_is_left_alone():
    assert tighten_step("List 10 products you could sell this month.") == "List 10 products you could sell this month."


def test_a_long_step_is_cut_at_a_natural_break():
    step = ("Send a 3-question Typeform survey to your last 20 buyers, then review the first answers together "
            "with your team to find the top two unmet expectations and decide what to change first.")
    assert tighten_step(step) == "Send a 3-question Typeform survey to your last 20 buyers."


def test_a_step_is_never_cut_in_the_middle_of_a_phrase():
    # No break within the limit: left whole (the page shows two lines and a "More" link).
    out = tighten_step(LONG_STEP)
    assert out == " ".join(LONG_STEP.split())


def _fake_analyzer(reply: str | None, fail: bool = False):
    """An analyzer whose only AI call returns `reply` (or raises)."""
    from decision_engine.agentic_analyzer import AgenticAnalyzer

    async def llm(**kwargs):
        if fail:
            raise RuntimeError("no network")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])

    analyzer = AgenticAnalyzer.__new__(AgenticAnalyzer)
    analyzer.fast_model = "fake-fast"
    analyzer._llm = llm
    return analyzer


def test_a_long_step_is_rewritten_by_the_repair_call():
    analyzer = _fake_analyzer('{"steps": ["List every agri product you could sell in one Google Doc."]}')
    out = asyncio.run(analyzer._shorten_steps([LONG_STEP, "Visit one market today."]))
    assert out == ["List every agri product you could sell in one Google Doc.", "Visit one market today."]
    assert all(len(s.split()) <= STEP_MAX_WORDS for s in out)


def test_short_steps_never_call_the_ai():
    analyzer = _fake_analyzer(None, fail=True)  # would raise if called
    out = asyncio.run(analyzer._shorten_steps(["Visit one market today.", "Write the top 3 answers down."]))
    assert out == ["Visit one market today.", "Write the top 3 answers down."]


def test_a_failed_repair_keeps_the_plan():
    analyzer = _fake_analyzer(None, fail=True)
    out = asyncio.run(analyzer._shorten_steps([LONG_STEP]))
    assert len(out) == 1 and out[0].startswith("Open a blank Google Doc")


def test_a_rewrite_that_is_not_shorter_is_ignored():
    analyzer = _fake_analyzer('{"steps": ["' + LONG_STEP.replace('"', "") + ' And more words here too."]}')
    out = asyncio.run(analyzer._shorten_steps([LONG_STEP]))
    assert out[0] == " ".join(LONG_STEP.split())
