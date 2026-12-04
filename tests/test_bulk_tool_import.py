"""
Tests for decision_engine/bulk_tool_import.py: a good website becomes a
"ready" tool, a weak one "needs_check" with the reason, and insert adds only
ready tools the catalog doesn't have (dry run writes nothing).
"""
import asyncio
import json

import pytest

from database.pg_models import AITool
from decision_engine import bulk_tool_import as bti

GOOD_FIELDS = {
    "is_business_software": True, "official_name": "Acme Books",
    "summary": "Simple accounting for small shops.",
    "description": "Acme Books is accounting software for small shops. It sends invoices, tracks expenses and "
                   "shows profit each month.",
    "pricing": "Free: 1 user", "ai_categories": ["accounting"],
    "key_features": ["Invoices: send them", "Expenses: track them", "Reports: profit each month"],
    "pros": ["Simple: easy to start"], "cons": [], "who_should_use": ["Shop owners: keep books"],
    "compatibility_integration": ["Paystack: payments"],
}


@pytest.fixture
def files(tmp_path, monkeypatch):
    """Point the module's files at a temporary folder with two candidates."""
    # 1. Temporary files.
    monkeypatch.setattr(bti, "CANDIDATES_CSV", tmp_path / "c.csv")
    monkeypatch.setattr(bti, "RESULTS_JSON", tmp_path / "r.json")
    monkeypatch.setattr(bti, "REPORT_HTML", tmp_path / "r.html")
    # 2. One good candidate, one whose site didn't open.
    (tmp_path / "c.csv").write_text(
        "batch,name,url,main_category,sub_category,category_is_new,check,http_status,final_url\n"
        "1,Acme Books,https://acme.example,Accounting & Bookkeeping,accounting,yes,ok,200,https://acme.example\n"
        "2,Gone Tool,https://gone.example,CRM & Sales Tools,crm,yes,unreachable: ConnectError,,\n",
        encoding="utf-8")
    # 3. No embedding model in tests: a fixed 384-number vector instead.
    monkeypatch.setattr(bti.td, "_embedding_for", lambda cols: "[" + ",".join(["0.1"] * 384) + "]")
    return tmp_path


def _fill_with(monkeypatch, page_text: str, fields: dict) -> dict:
    """Run fill_one on Acme with a fake website and a fake LLM reply."""
    async def fake_fetch(url, client):
        # The home page has the text; /pricing doesn't exist.
        if url.endswith("/pricing"):
            raise ValueError("404")
        # Padded past MIN_PAGE_CHARS so only the words matter.
        return {"url": url, "title": "Acme", "text": page_text + " ." * 300}

    async def fake_llm(analyzer, prompt, max_tokens=1400):
        return fields

    monkeypatch.setattr(bti.td, "fetch_page", fake_fetch)
    monkeypatch.setattr(bti.td, "_ask_llm", fake_llm)
    row = bti.load_candidates()[0]
    return asyncio.run(bti.fill_one(row, None, None))


def test_good_site_is_ready(files, monkeypatch):
    # 1. A page naming the tool and a full reply: ready.
    res = _fill_with(monkeypatch, "Acme Books helps shops", GOOD_FIELDS)
    assert res["status"] == "ready" and res["reason"] == ""
    # 2. Our category is kept, not the LLM's.
    assert res["main_category"] == "Accounting & Bookkeeping"


def test_weak_result_needs_check_with_reason(files, monkeypatch):
    # 1. Page doesn't name it and features are missing.
    res = _fill_with(monkeypatch, "Welcome to our site", {**GOOD_FIELDS, "key_features": []})
    assert res["status"] == "needs_check"
    assert "doesn't name the tool" in res["reason"] and "fewer than 3 key features" in res["reason"]


def test_insert_adds_only_new_ready_tools(db, files, monkeypatch):
    # 1. One ready result, one needing a check.
    ready = _fill_with(monkeypatch, "Acme Books helps shops", GOOD_FIELDS)
    bti.save_results({"Acme Books": ready,
                      "Weak": {**ready, "name": "Weak", "official_name": "Weak", "url": "https://weak.example",
                               "status": "needs_check"}})
    # 2. Dry run: counts it, writes nothing.
    out = bti.insert(db, apply=False)
    assert out["added"] == ["Acme Books"]
    assert db.query(AITool).filter(AITool.source == bti.SOURCE).count() == 0
    # 3. Apply: added once, marked bulk_import, ratings 0, lists as JSON.
    bti.insert(db, apply=True)
    tool = db.query(AITool).filter(AITool.name == "Acme Books").one()
    assert tool.source == "bulk_import" and tool.ratings == 0.0
    assert json.loads(tool.key_features)[0].startswith("Invoices")
    # The embedding was saved as a real vector.
    from sqlalchemy import text
    assert db.execute(text("SELECT vector_dims(embedding) FROM ai_tools WHERE id = :id"), {"id": tool.id}).scalar() == 384
    # 4. Running again skips it as a duplicate.
    again = bti.insert(db, apply=True)
    assert again["added"] == [] and again["skipped"][0][1] == "the catalog already has this name"


def test_report_lists_ready_and_to_check(files, monkeypatch):
    # 1. A ready tool plus the candidate whose site didn't open.
    bti.save_results({"Acme Books": _fill_with(monkeypatch, "Acme Books helps shops", GOOD_FIELDS)})
    text = bti.report().read_text(encoding="utf-8")
    # 2. Both tables are there.
    assert "Ready to add (1)" in text and "To check (1)" in text and "Gone Tool" in text
