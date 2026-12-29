"""
Older check-ups (made before the v3.5 engine) in the new layout.

A v3.5 check-up is saved with a "checkup" object: the problem, what is also
holding them back, what to stop, three stages and the Missions with their
steps. Older check-ups were saved only in the earlier fields (primary
bottleneck, secondary constraints, what to stop, action plans, roadmap).

from_legacy() fits those earlier fields into the same shape, so every
check-up opens in the new design. It is worked out each time the result is
read and never saved: nothing in the old record changes, and no AI is used.

The Missions are the roadmap's tasks in order (flatten_roadmap_tasks), the
same list Mission progress is saved against ("{id}_action_{n}"), so any
Mission already completed stays completed.
"""
import re
from typing import Any, Dict, List, Optional


def _s(value: Any) -> str:
    """Plain, tidy text from any value."""
    return re.sub(r"\s+", " ", str(value or "")).strip()


# Common words that say nothing about the task (left out of the matching).
_COMMON = {"with", "every", "each", "your", "what", "they", "that", "this", "from", "them", "have", "more",
           "into", "then", "will", "about", "their", "there", "when", "where", "which", "than", "make", "sure",
           "just", "only", "also", "over", "some", "most", "much", "many", "like", "want", "need", "next",
           "first", "last", "today", "week", "days", "should", "could", "would", "been", "being", "does"}


def _words(text: str) -> set:
    """The meaningful words of a text, for matching a task to an action plan."""
    return {w for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in _COMMON}


def _tool(raw: Any) -> Optional[Dict[str, Any]]:
    """One tool from an older record (a dict or a name), or None."""
    if isinstance(raw, str) and raw.strip():
        return {"name": raw.strip(), "website": None, "for": ""}
    if isinstance(raw, dict):
        name = _s(raw.get("name") or raw.get("tool_name") or raw.get("tool"))
        if name:
            site = raw.get("website") or raw.get("url") or raw.get("link")
            return {"name": name, "website": site if isinstance(site, str) else None,
                    "for": _s(raw.get("for") or raw.get("purpose") or "").rstrip(".")}
    return None


def _split_task(text: str) -> Dict[str, str]:
    """"Day 2: Ask better questions: Find out why..." -> short and title."""
    # 1. Drop a leading "Day 2:" / "Step 2 -".
    t = re.sub(r"^\s*(?:day|step|mission)\s*\d+\s*[:.\-–]\s*", "", _s(text), flags=re.I)
    # 2. "Short: title" (how v3.5 writes roadmap tasks) splits on the first colon.
    if ":" in t:
        short, title = t.split(":", 1)
        if 1 <= len(short.split()) <= 6 and title.strip():
            return {"short": short.strip(), "title": title.strip()}
    # 3. Otherwise: the title is the task's first clause when the task is a
    #    long sentence (the whole task stays as the Mission's step), and the
    #    short name is its first few words, never ending on a small word.
    title = _first_clause(t) if len(t) > 80 else t
    return {"short": _short_name(title), "title": title}


# Words a short name should not end on ("Open Carrd and", "Post the exact").
_DANGLING = {"a", "an", "the", "and", "or", "to", "with", "for", "of", "in", "on", "at", "by", "from",
             "your", "their", "its", "this", "that", "each", "every", "new", "exact", "one", "two", "three",
             "after", "before", "into", "about", "same", "first", "last", "all", "any", "some"}


def _first_clause(text: str) -> str:
    """"Open Carrd and create a one-page site with a headline naming ..." ->
    "Open Carrd and create a one-page site." Cut before the first ", " / " with "
    / " that " / " so " / " using " that leaves at least four words."""
    words = text.split()
    # The earliest break that leaves at least four words before it.
    cuts = []
    for cut in (",", " with ", " that ", " so ", " using ", " by ", " which ", " where ", " — ", " - ", ";"):
        at = text.find(cut)
        while at > 0 and len(text[:at].split()) < 4:
            at = text.find(cut, at + 1)
        if at > 0:
            cuts.append(at)
    if cuts:
        return text[:min(cuts)].rstrip(" ,.;:") + "."
    # No natural break: the first twelve words.
    return " ".join(words[:12]).rstrip(" ,.;:") + ("…" if len(words) > 12 else "")


def _short_name(title: str) -> str:
    """Two to four words for the Mission line and the panel heading."""
    words = re.sub(r"[.…]+$", "", title).split()[:4]
    # A short name stops before "and" (one action, not two).
    if "and" in [w.lower() for w in words[1:]]:
        words = words[:[w.lower() for w in words].index("and", 1)]
    while len(words) > 2 and words[-1].lower().strip(",.;:") in _DANGLING:
        words.pop()
    return " ".join(words).rstrip(",.;:")


def _stop_list(raw: Any) -> List[Dict[str, str]]:
    """What to stop: a list of items, or one text split into sentences (2 or 3)."""
    items: List[str] = []
    if isinstance(raw, list):
        for x in raw:
            items.append(_s(x.get("title") or x.get("text") or x.get("description")) if isinstance(x, dict) else _s(x))
    elif raw:
        items = [p for p in re.split(r"(?<=[.!?])\s+", _s(raw)) if p]
    return [{"title": t, "body": ""} for t in items if t][:3]


def _stages(tasks: List[Dict[str, Any]], roadmap: List[Any], count: int) -> List[Dict[str, Any]]:
    """Three stages over the Missions: the roadmap's phases when there are
    two or three, otherwise the usual split (3, 2, 2 for seven Missions)."""
    # 1. Group the Missions by the phase their task came from.
    groups: List[List[int]] = []
    titles: List[str] = []
    last = object()
    for i, t in enumerate(tasks):
        if t.get("phase") != last:
            groups.append([])
            last = t.get("phase")
            phase = next((p for p in roadmap if isinstance(p, dict) and (p.get("phase") == last or p.get("title") == last)), {})
            titles.append(_s(phase.get("title") if isinstance(phase, dict) else "") or "")
        groups[-1].append(i)
    # 2. Two or three phases: keep them as the stages.
    if 2 <= len(groups) <= 3:
        return [{"rank": k + 1, "title": titles[k] or f"Stage {k + 1}", "chapter": "", "why": "", "missions": g}
                for k, g in enumerate(groups)]
    # 3. Otherwise split evenly into three (the first stage takes any extra).
    size = [count // 3 + (1 if k < count % 3 else 0) for k in range(3)]
    out, start = [], 0
    for k, n in enumerate(size):
        if n:
            out.append({"rank": len(out) + 1, "title": f"Stage {len(out) + 1}", "chapter": "", "why": "",
                        "missions": list(range(start, start + n))})
        start += n
    return out


def from_legacy(record: Dict[str, Any], tasks: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The new-layout check-up for an older record (the formatted result),
    given its roadmap tasks. None when there is nothing to build from."""
    # 1. The Missions come from the roadmap tasks; no tasks, no new layout.
    if not tasks:
        return None
    primary = record.get("primary_bottleneck") or {}
    if isinstance(primary, str):
        primary = {"title": primary, "description": ""}
    secondary_list = record.get("secondary_constraints") or []
    secondary = secondary_list[0] if isinstance(secondary_list, list) and secondary_list and isinstance(secondary_list[0], dict) else {}
    plans = [p for p in (record.get("action_plans") or []) if isinstance(p, dict)]

    # 2. Each task finds the action plan it shares most words with. A plan
    #    that only one task matches gives that Mission its steps and tools.
    def best_plan(text: str) -> Optional[int]:
        words = _words(text)
        scored = [(len(words & _words(f"{_s(p.get('title'))} {' '.join(map(_s, p.get('what_to_do') or []))}")), k)
                  for k, p in enumerate(plans)]
        scored = [x for x in scored if x[0] >= 2]
        return max(scored)[1] if scored else None

    matches = [best_plan(t.get("text", "")) for t in tasks]
    missions: List[Dict[str, Any]] = []
    for i, task in enumerate(tasks):
        names = _split_task(task.get("text", ""))
        k = matches[i]
        plan = plans[k] if k is not None and matches.count(k) == 1 else None
        # 2a. The steps: the plan's "what to do" with its step tools, else the task itself.
        if plan and plan.get("what_to_do"):
            step_tools = plan.get("step_tools") or []
            bites = []
            for j, step in enumerate(plan.get("what_to_do") or []):
                raw = step_tools[j] if j < len(step_tools) else None
                tools = [t for t in (map(_tool, raw if isinstance(raw, list) else [raw])) if t] if raw else []
                bites.append({"t": _s(step), "how": "", "tools": tools[:2]})
        else:
            # The whole task is the one step (its title may be only the first clause).
            full = re.sub(r"^\s*(?:day|step|mission)\s*\d+\s*[:.\-–]\s*", "", _s(task.get("text", "")), flags=re.I)
            step = full.split(":", 1)[1].strip() if ":" in full and names["title"] in full.split(":", 1)[1] else full
            bites = [{"t": step if len(step) > len(names["title"]) else names["title"], "how": "", "tools": []}]
        why = plan.get("why_it_matters") if plan else None
        tools = [t for t in map(_tool, (plan or {}).get("tools") or []) if t][:4]
        missions.append({
            "n": i + 1, "short": names["short"], "title": names["title"],
            "done": _s((plan or {}).get("done") or ""),
            "why": _s(why[0] if isinstance(why, list) and why else why or ""),
            "bites": bites, "wait": "", "tools": tools, "auto": "", "write": None,
        })

    # 3. The whole check-up in the v3.5 shape, marked as built from an older one.
    return {
        "business": "",
        "title": _s(record.get("strategic_priority")),
        "primary": {"title": _s(primary.get("title")), "body": _s(primary.get("description"))},
        "secondary": {"title": _s(secondary.get("title")), "body": _s(secondary.get("description"))},
        "stop": _stop_list(record.get("what_to_stop")),
        "plans": _stages(tasks, record.get("execution_roadmap") or [], len(missions)),
        "missions": missions,
        "vooInsight": record.get("voo_insight"),
        "vooInsightLine": record.get("voo_insight_line"),
        "prompt_version": "legacy",
        "derived": True,
    }
