#!/usr/bin/env python3
"""
Cron Job: Generate Build Room Weekly Insight via NVIDIA NIM.

Idempotent per ISO week (e.g. "2026-W50"): generates once when a new week starts
(or upgrades an earlier fallback row), avoiding unnecessary LLM calls on repeat runs.
Run with `--force` to regenerate the current week's insight unconditionally.
"""

import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv

load_dotenv(PROJECT_ROOT / ".env.local")
load_dotenv(PROJECT_ROOT / ".env.production")

from decision_engine.build_room_weekly_insight import get_or_generate_weekly_insight

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("cron.weekly_buildroom_insight")


def run_weekly_buildroom_insight_cron(force: bool = False) -> int:
    """Ensure the active Build Room weekly insight is persisted for the current ISO week."""
    from database.pg_connections import SessionLocal

    db = SessionLocal()
    try:
        result = get_or_generate_weekly_insight(
            db=db,
            force_refresh=force,
            background_tasks=None,
            read_only_if_missing=False,
        )
        logger.info(
            "Build Room weekly insight [%s] source=%s model=%s angle=%s cta=%s cached=%s",
            result.get("week_key"),
            result.get("source"),
            result.get("model_used"),
            result.get("angle"),
            result.get("cta_topic"),
            result.get("cached"),
        )
        return 0
    except Exception as exc:
        logger.error("Weekly Build Room insight cron failed: %s", exc, exc_info=True)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    force_flag = "--force" in sys.argv[1:]
    sys.exit(run_weekly_buildroom_insight_cron(force=force_flag))
