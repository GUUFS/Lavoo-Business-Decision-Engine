"""
Tests for older check-ups shown in the new layout (decision_engine/legacy_checkup.py):
a roadmap task that is one long sentence gets a short title (its first
clause) and a short name that never ends on a small word, while the whole
task stays as the Mission's step.
"""
from decision_engine.legacy_checkup import _split_task, from_legacy

LONG = ("Open Carrd and create a one-page site with a headline naming the exact game niche you validated "
        "in Plan 1, a one-sentence description of the core loop, and a single CTA button labeled Pre-Order.")


def test_a_long_task_gets_a_short_title_and_name():
    names = _split_task(LONG)
    assert names["title"] == "Open Carrd and create a one-page site."
    assert names["short"] == "Open Carrd"


def test_short_tasks_and_named_tasks_are_unchanged():
    assert _split_task("Pick one traffic platform") == {"short": "Pick one traffic platform", "title": "Pick one traffic platform"}
    assert _split_task("Day 2: Ask better questions: Find out why customers bought") == {
        "short": "Ask better questions", "title": "Find out why customers bought"}


def test_the_whole_task_stays_as_the_step():
    c = from_legacy({"primary_bottleneck": {"title": "P", "description": "D"}}, [{"text": LONG, "phase": 1}])
    m = c["missions"][0]
    assert m["title"] == "Open Carrd and create a one-page site."
    assert m["bites"][0]["t"] == LONG
