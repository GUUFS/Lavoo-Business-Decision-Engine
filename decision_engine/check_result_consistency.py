"""
Test saved check-ups for the two consistency problems
(decision_engine/result_consistency.py):
  - currency: the result uses a currency the founder didn't write in
  - tools: a step, card explanation or roadmap task names a tool the result
    doesn't recommend

Usage (from the project folder, with DATABASE_URL set):
    python -m decision_engine.check_result_consistency --recent 50
        Only counts: how many of the last 50 check-ups have each problem.
        No check-up text is printed.
    python -m decision_engine.check_result_consistency --id 1234
        Every problem in one check-up, with the words involved.

A new check-up made after this fix should show no problems.
"""
import argparse
import json

from database.pg_connections import SessionLocal
from database.pg_models import AITool, BusinessAnalysis
from decision_engine.recommender_db import compile_catalog_name_pattern
from decision_engine.result_consistency import check_result


def _json(value, default):
    """A JSON column, whether it was saved as JSON or as a JSON string."""
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def result_data(row: BusinessAnalysis) -> dict:
    """A saved check-up in the same shape as the result page's data."""
    return {
        "business_goal": row.business_goal or "",
        "primary_bottleneck": _json(row.primary_bottleneck, {}),
        "secondary_constraints": _json(row.secondary_constraints, []),
        "what_to_stop": row.what_to_stop,
        "strategic_priority": row.strategic_priority,
        "action_plans": _json(row.action_plans, []),
        "recommended_tool_stacks": _json(row.recommended_tool_stacks, []),
        "single_tool_recommendation": _json(row.single_tool_recommendation, None),
        "execution_roadmap": _json(row.execution_roadmap, []),
        "exclusions_note": row.exclusions_note,
    }


def main() -> None:
    # 1. What to check.
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--recent", type=int, help="count problems in the last N check-ups")
    group.add_argument("--id", type=int, help="list every problem in one check-up")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        # 2. The tool catalog, to recognise tool names in the text.
        compiled = compile_catalog_name_pattern([n for (n,) in db.query(AITool.name).all()])

        # 3a. One check-up: every problem, in words.
        if args.id:
            row = db.query(BusinessAnalysis).filter(BusinessAnalysis.id == args.id).first()
            if not row:
                print(f"No check-up with id {args.id}")
                return
            report = check_result(result_data(row), compiled)
            print("OK: no problems" if report["ok"] else "PROBLEMS:")
            for line in report["currency"]:
                print("  currency:", line)
            for line in report["tools"]:
                print("  tools:   ", line)
            return

        # 3b. The last N check-ups: counts only.
        rows = (db.query(BusinessAnalysis).order_by(BusinessAnalysis.id.desc()).limit(args.recent).all())
        counts = {"checked": 0, "ok": 0, "currency": 0, "tools": 0}
        bad_ids = []
        for row in rows:
            report = check_result(result_data(row), compiled)
            counts["checked"] += 1
            counts["ok"] += report["ok"]
            counts["currency"] += bool(report["currency"])
            counts["tools"] += bool(report["tools"])
            if not report["ok"]:
                bad_ids.append(row.id)
        print(f"Checked {counts['checked']} check-ups: {counts['ok']} fine, "
              f"{counts['currency']} with a currency problem, {counts['tools']} with a tool-name problem.")
        if bad_ids:
            print("Check-ups with a problem (use --id to see one):", ", ".join(map(str, bad_ids)))
    finally:
        db.close()


if __name__ == "__main__":
    main()
