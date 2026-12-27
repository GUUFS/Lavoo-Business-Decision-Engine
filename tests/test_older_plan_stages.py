"""
An older check-up (no v3.5 `checkup`) gets its stages from its roadmap phases,
the way the result page groups them, so Progress counts the plan's real
Missions instead of a 3/2/2 split of seven. A v3.5 check-up keeps its own.
"""
from types import SimpleNamespace

from api.routes.user.missions import _plan_summary


def _older(roadmap):
    # Step 1: just the fields _plan_summary and the roadmap flattener read.
    return SimpleNamespace(checkup=None, primary_bottleneck={"title": "Prices too low"}, execution_roadmap=roadmap)


def test_older_check_up_stages_follow_the_roadmap_phases():
    # Two phases of two tasks: two stages, Missions 0-1 and 2-3, named by the phase titles.
    a = _older([
        {"phase": "Week 1", "title": "Get clear", "tasks": ["Day 1: Price list", "Day 2: Ask three customers"]},
        {"phase": "Week 2", "title": "Sell more", "tasks": ["Day 3: Post the offer", "Day 4: Follow up"]},
    ])
    stages = _plan_summary(a, {})["stages"]
    assert stages == [{"title": "Get clear", "missions": [0, 1]}, {"title": "Sell more", "missions": [2, 3]}]


def test_repeated_tasks_in_a_phase_count_once_like_the_result_page():
    # The same task twice in one phase is one Mission (the shared dedupe rule).
    a = _older([{"title": "Only phase", "tasks": ["Call ten customers", "Call ten customers", "Write the offer"]}])
    assert _plan_summary(a, {})["stages"] == [{"title": "Only phase", "missions": [0, 1]}]


def test_no_roadmap_means_no_stages_and_v35_keeps_its_own():
    # Step 1: nothing to group.
    assert _plan_summary(_older([]), {})["stages"] is None
    # Step 2: a v3.5 check-up's plans win over the roadmap.
    v35 = SimpleNamespace(
        checkup={"plans": [{"title": "Clarify", "missions": [0, 1, 2]}, {"title": "Sell", "missions": [3, 4, 5, 6]}]},
        primary_bottleneck=None,
        execution_roadmap=[{"title": "Ignored", "tasks": ["x"]}],
    )
    assert _plan_summary(v35, {})["stages"] == [{"title": "Clarify", "missions": [0, 1, 2]}, {"title": "Sell", "missions": [3, 4, 5, 6]}]
