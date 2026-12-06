"""Tests for Builder / Founder Insights cron generator and path/error handling."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

if "database.pg_connections" not in sys.modules and not os.getenv("TEST_DATABASE_URL"):
    os.environ.setdefault("SECRET_KEY", "test-only-secret")
    _sqlite_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _sqlite_session_local = sessionmaker(autocommit=False, autoflush=False, bind=_sqlite_engine)
    _pg_stub = ModuleType("database.pg_connections")
    _pg_stub.Base = declarative_base()
    _pg_stub.engine = _sqlite_engine
    _pg_stub.SessionLocal = _sqlite_session_local
    _pg_stub.init_db = lambda: None
    _pg_stub.get_db_info = lambda: {"type": "sqlite", "host": "memory"}

    def _stub_get_db():
        db = _sqlite_session_local()
        try:
            yield db
        finally:
            db.close()

    _pg_stub.get_db = _stub_get_db
    sys.modules["database.pg_connections"] = _pg_stub

from cron.insights import founder_insights
from database.pg_models import FounderInsightCard


def _make_memory_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    FounderInsightCard.__table__.create(bind=engine, checkfirst=True)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)()


def test_direct_script_invocation_imports_project_root_cleanly():
    repo_root = Path(__file__).resolve().parents[1]
    script_path = repo_root / "cron" / "insights" / "founder_insights.py"
    # Verify running as a script (python cron/insights/founder_insights.py) does NOT hit ModuleNotFoundError.
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import runpy, sys, types; "
                "from sqlalchemy.orm import declarative_base; "
                "pg = types.ModuleType('database.pg_connections'); "
                "pg.Base = declarative_base(); "
                "pg.SessionLocal = lambda: None; "
                "sys.modules['database.pg_connections'] = pg; "
                f"sys.argv = [{str(script_path)!r}]; "
                "g = runpy.run_path(sys.argv[0], run_name='test_only'); "
                "assert 'FounderInsightsGenerator' in g"
            ),
        ],
        cwd=str(repo_root / "cron" / "insights"),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}"


def test_generate_and_save_insights_uses_voo_llm_cleans_citations_and_dedupes(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "xai-test")
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("FOUNDER_INSIGHTS_WEB_SEARCH", raising=False)

    db = _make_memory_db()
    try:
        db.add(
            FounderInsightCard(
                highlight_stat="78%",
                insight_text="of successful solo builders in West Africa pre-sell before coding.",
                source="Disrupt Africa",
                category="nigeria",
                accent_color="#e87a02",
                is_active=True,
            )
        )
        db.commit()

        llm_payload = {
            "insights": [
                {
                    "highlight_stat": "68%",
                    "insight_text": "of US B2B builders focus on niche verticals — cutting waste [[1]](https://example.com).",
                    "source": "YC Research [[2]](https://example.com/yc)",
                    "category": "usa",
                    "accent_color": "#2563eb",
                },
                {
                    "highlight_stat": "78%",
                    "insight_text": "of successful solo builders in West Africa pre-sell before coding.",
                    "source": "Disrupt Africa",
                    "category": "nigeria",
                },
                {
                    "highlight_stat": "£2.4M",
                    "insight_text": "seed valuation lift is earned by UK teams showing clear unit economics.",
                    "source": "UK Tech Nation",
                    "category": "united_kingdom",
                },
            ]
        }

        with patch(
            "cron.insights.founder_insights.call_voo_llm",
            return_value=(json.dumps(llm_payload), "grok-4.3"),
        ) as mock_call:
            gen = founder_insights.FounderInsightsGenerator(db)
            items = gen.generate_insights(count=4)
            assert gen.last_error is None
            assert mock_call.call_args.kwargs["use_web_search"] is True
            assert len(items) == 2

            assert items[0]["category"] == "us"
            assert items[0]["accent_color"] == "#2563eb"
            assert "[[" not in items[0]["insight_text"]
            assert "\u2014" not in items[0]["insight_text"]
            assert items[0]["source"] == "YC Research"

            assert items[1]["category"] == "uk"
            assert items[1]["accent_color"] == "#7c3aed"

            saved, skipped = gen.save_insights(items)
            assert (saved, skipped) == (2, 0)
            assert db.query(FounderInsightCard).count() == 3
    finally:
        db.close()


def test_parse_insights_payload_handles_fenced_array_and_cron_exits_nonzero_on_failure(monkeypatch):
    fenced_array = """Here are the insights:
```json
[
  {"highlight_stat": "3.5x", "insight_text": "faster onboarding when guided.", "source": "Stears", "category": "nigeria"}
]
```"""
    parsed = founder_insights.parse_insights_payload(fenced_array)
    assert isinstance(parsed, list) and len(parsed) == 1
    assert parsed[0]["highlight_stat"] == "3.5x"

    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)

    mem_factory = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=_make_memory_db().get_bind(),
    )
    with patch("cron.insights.founder_insights.SessionLocal", mem_factory):
        exit_code = founder_insights.run_founder_insights_cron()
        assert exit_code == 1
