"""
Bulk tool import: add the reviewed candidates in
decision_engine/data/tool_candidates.csv to the ai_tools catalog.

Three steps, each run by hand:

  1. fill    For every candidate whose website opened (check = ok), read the
             official home page and /pricing page and ask the LLM to fill our
             columns from that text only (the same prompt tool discovery uses,
             decision_engine/tool_discovery.py). Each result is checked:
               ready        the page names the tool, it is business software,
                            and it has a real description, 3+ features and
                            who it is for;
               needs_check  anything else, with the reason in words.
             Results go to decision_engine/data/tool_import_results.json. The
             step can be stopped and run again: tools already done are skipped.
             Needs XAI_API_KEY.
  2. report  Writes decision_engine/data/tool_import_report.html: one table of
             the ready tools with every column, one table of everything to check
             (needs_check, plus candidates whose website didn't open).
  3. insert  Adds the ready tools to ai_tools with source = "bulk_import" and
             their search embedding. A dry run unless --apply is given. Tools
             the catalog already has (same name, letters and digits only, or the
             same website) are skipped. Writes to DATABASE_URL.

Keys: put XAI_API_KEY and DATABASE_URL (Railway's public database address)
in .env.local; it is read instead of .env. Delete it afterwards, or the
local backend keeps using the live database.

  python -m decision_engine.bulk_tool_import fill [--limit N]
  python -m decision_engine.bulk_tool_import report
  python -m decision_engine.bulk_tool_import insert [--apply]

Undo a whole import: DELETE FROM ai_tools WHERE source = 'bulk_import';
"""
import argparse
import asyncio
import csv
import html
import json
import logging
import os
import re
import sys
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from decision_engine import tool_discovery as td

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).parent / "data"
CANDIDATES_CSV = DATA_DIR / "tool_candidates.csv"
RESULTS_JSON = DATA_DIR / "tool_import_results.json"
REPORT_HTML = DATA_DIR / "tool_import_report.html"
SOURCE = "bulk_import"
CONCURRENCY = 6          # websites read and LLM calls made at the same time
MIN_PAGE_CHARS = 500     # less website text than this: a person checks it
# Many vendor sites refuse unknown clients, so this reads them like a browser.
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124 Safari/537.36")


# =========================================================================
# Shared helpers
# =========================================================================

def name_key(name: str) -> str:
    """Letters and digits only, lower case ("Monday.com" == "monday com")."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def url_key(url: str) -> str:
    """Host without www plus path, lower case (Zoho products share a host)."""
    parsed = urlparse(url or "")
    return parsed.netloc.lower().removeprefix("www.") + parsed.path.rstrip("/").lower()


def load_candidates() -> list[dict]:
    """The rows of tool_candidates.csv."""
    with open(CANDIDATES_CSV, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load_results() -> dict:
    """Results so far, keyed by candidate name ({} before the first run)."""
    if not RESULTS_JSON.exists():
        return {}
    return json.loads(RESULTS_JSON.read_text(encoding="utf-8"))


def save_results(results: dict) -> None:
    """Write the results file (sorted, readable)."""
    RESULTS_JSON.write_text(json.dumps(results, indent=2, ensure_ascii=False, sort_keys=True), encoding="utf-8")


def _as_list(value) -> list[str]:
    """A clean list of non-empty strings."""
    return [str(v).strip() for v in (value if isinstance(value, list) else []) if str(v).strip()]


# =========================================================================
# 1. fill: read each website, LLM fills the columns, check the result
# =========================================================================

def quality_problems(page: dict, name: str, fields: dict) -> list[str]:
    """Why this result can't go straight into the catalog ([] = ready)."""
    problems = []
    # 1. The page must be about this tool.
    if not td._mentions(page, name):
        problems.append("the website text doesn't name the tool")
    # 1b. Too little text to fill the columns from (a sign-in or script-only page).
    if len(page.get("text") or "") < MIN_PAGE_CHARS:
        problems.append(f"the website gave only {len(page.get('text') or '')} characters of text")
    # 2. It must be a software product.
    if not fields.get("is_business_software", False):
        problems.append(f"not business software: {fields.get('reject_reason') or 'no reason given'}")
    # 3. Enough real information.
    if len((fields.get("description") or "").strip()) < 80:
        problems.append("description is missing or too short")
    if len(_as_list(fields.get("key_features"))) < 3:
        problems.append("fewer than 3 key features found")
    if not _as_list(fields.get("who_should_use")):
        problems.append("who it is for is missing")
    return problems


async def fill_one(row: dict, analyzer, client: httpx.AsyncClient) -> dict:
    """Read one candidate's website and fill its columns. Never raises:
    a failure becomes a needs_check result with the error in words."""
    result = {"name": row["name"], "url": row["url"], "main_category": row["main_category"],
              "sub_category": row["sub_category"], "batch": row.get("batch", "")}
    try:
        # 1. Home page (must open).
        page = await td.fetch_page(row["url"], client)
        result["url"] = page["url"]
        # 2. Pricing page, when there is one.
        try:
            pricing_text = (await td.fetch_page(urljoin(page["url"], "/pricing"), client))["text"][:4000]
        except Exception:
            pricing_text = ""
        # 3. The LLM fills our columns from that text only (category is ours).
        fields = await td._ask_llm(analyzer, td._FILL_PROMPT.format(
            name=row["name"], website=page["url"],
            directory_note=f"Lavoo files it under {row['main_category']} / {row['sub_category']}",
            home_text=page["text"][:td.PAGE_TEXT_CHARS], pricing_text=pricing_text or "(none)",
            categories=row["main_category"],
        ))
        if not isinstance(fields, dict):
            raise ValueError("the LLM's reply wasn't valid JSON")
        # 4. Keep the fields in the catalog's shapes.
        result.update({
            "official_name": (fields.get("official_name") or row["name"]).strip()[:255],
            "summary": (fields.get("summary") or "").strip(),
            "description": (fields.get("description") or "").strip(),
            "pricing": (fields.get("pricing") or "Not stated on the website").strip(),
            "ai_categories": _as_list(fields.get("ai_categories")),
            "key_features": _as_list(fields.get("key_features")),
            "pros": _as_list(fields.get("pros")),
            "cons": _as_list(fields.get("cons")),
            "who_should_use": _as_list(fields.get("who_should_use")),
            "compatibility_integration": _as_list(fields.get("compatibility_integration")),
        })
        # 5. Ready, or what to check.
        problems = quality_problems(page, row["name"], fields)
        result["status"] = "needs_check" if problems else "ready"
        result["reason"] = "; ".join(problems)
    except Exception as e:
        result["status"] = "needs_check"
        result["reason"] = f"couldn't read or fill it: {type(e).__name__}: {e}"[:500]
    return result


async def fill(limit: int | None = None, batch: str | None = None) -> dict:
    """Step 1 for every candidate whose website opened and isn't done yet
    (only the given batch, e.g. "R2", when one is named)."""
    from decision_engine.agentic_analyzer import create_analyzer

    # 1. What is left to do.
    results = load_results()
    todo = [r for r in load_candidates() if r["check"] == "ok" and r["name"] not in results
            and (not batch or r.get("batch") == batch)]
    if limit:
        todo = todo[:limit]
    print(f"{len(results)} already done, {len(todo)} to fill now")
    # 2. One LLM client and one browser-like HTTP client.
    analyzer = create_analyzer(None)
    gate = asyncio.Semaphore(CONCURRENCY)
    async with httpx.AsyncClient(timeout=td.HTTP_TIMEOUT, follow_redirects=True,
                                 headers={"User-Agent": BROWSER_UA, "Accept-Language": "en"},
                                 event_hooks={"request": [td._only_public_requests]}) as client:
        async def run(row):
            async with gate:
                res = await fill_one(row, analyzer, client)
            # 3. Save after each tool, so a stop loses nothing.
            results[row["name"]] = res
            save_results(results)
            print(f"  {res['status']:<11} {row['name']}" + (f"  ({res['reason']})" if res["reason"] else ""))
        await asyncio.gather(*(run(r) for r in todo))
    counts = {}
    for res in results.values():
        counts[res["status"]] = counts.get(res["status"], 0) + 1
    print("totals:", counts)
    return counts


# =========================================================================
# 2. report: the two tables
# =========================================================================

def _cell(value) -> str:
    """One table cell: lists become bullet lines; everything is escaped."""
    if isinstance(value, list):
        return "<br>".join("• " + html.escape(v) for v in value)
    return html.escape(str(value or ""))


def report() -> Path:
    """Step 2: write the HTML report of ready tools and tools to check."""
    results = load_results()
    ready = sorted((r for r in results.values() if r["status"] == "ready"),
                   key=lambda r: (r["main_category"], r["name"]))
    # 1. To check: filled but not ready, plus candidates whose website didn't open.
    check = sorted((r for r in results.values() if r["status"] != "ready"),
                   key=lambda r: (r["main_category"], r["name"]))
    check += [{"name": c["name"], "url": c["url"], "main_category": c["main_category"],
               "sub_category": c["sub_category"], "reason": f"website check: {c['check']}"}
              for c in load_candidates() if c["check"] != "ok"]
    ready_cols = ["official_name", "url", "main_category", "sub_category", "summary", "description", "pricing",
                  "key_features", "pros", "cons", "who_should_use", "compatibility_integration", "ai_categories"]
    check_cols = ["name", "url", "main_category", "sub_category", "reason"]

    def table(rows, cols):
        head = "".join(f"<th>{c.replace('_', ' ')}</th>" for c in cols)
        body = "".join("<tr>" + "".join(
            f'<td><a href="{html.escape(r.get(c, ""))}">{_cell(r.get(c))}</a></td>' if c == "url"
            else f"<td>{_cell(r.get(c))}</td>" for c in cols) + "</tr>" for r in rows)
        return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"

    # 2. One page, two tables.
    page = f"""<!doctype html><html><head><meta charset="utf-8"><title>Tool import review</title>
<style>body{{font:13px system-ui;margin:16px}}table{{border-collapse:collapse;margin-bottom:32px}}
th,td{{border:1px solid #ccc;padding:4px 6px;vertical-align:top;max-width:320px}}th{{background:#f3f3f3;position:sticky;top:0}}</style>
</head><body><h1>Tool import review</h1>
<h2>Ready to add ({len(ready)})</h2>{table(ready, ready_cols)}
<h2>To check ({len(check)})</h2>{table(check, check_cols)}</body></html>"""
    REPORT_HTML.write_text(page, encoding="utf-8")
    print(f"{len(ready)} ready, {len(check)} to check -> {REPORT_HTML}")
    return REPORT_HTML


# =========================================================================
# 3. insert: add the ready tools to ai_tools
# =========================================================================

def insert(db, apply: bool = False) -> dict:
    """Step 3: add every ready tool the catalog doesn't have. Dry run unless
    apply is True. Returns {"added": [...], "skipped": [(name, why), ...]}."""
    from database.pg_models import AITool

    # 1. What the catalog already has (then end that read, so no
    #    connection sits idle while the embeddings are computed).
    existing = db.query(AITool.name, AITool.url).all()
    db.rollback()
    names = {name_key(n) for n, _ in existing}
    urls = {url_key(u) for _, u in existing if u}
    added, skipped = [], []
    rows = []   # (row values, its embedding), written together at the end
    for res in sorted(load_results().values(), key=lambda r: r["name"]):
        if res["status"] != "ready":
            continue
        name = res.get("official_name") or res["name"]
        # 2. Skip duplicates (also within this run).
        if name_key(name) in names or name_key(res["name"]) in names:
            skipped.append((name, "the catalog already has this name")); continue
        if url_key(res["url"]) in urls:
            skipped.append((name, "the catalog already has this website")); continue
        names.add(name_key(name)); urls.add(url_key(res["url"]))
        added.append(name)
        if not apply:
            continue
        # 3. The row in the catalog's own formats, and its embedding
        #    (computed now, before any write).
        columns = {"description": res["description"],
                   "key_features": json.dumps(res["key_features"]),
                   "who_should_use": json.dumps(res["who_should_use"])}
        values = dict(
            name=name, url=res["url"], description=res["description"], summary=res.get("summary", ""),
            main_category=res["main_category"], sub_category=res["sub_category"],
            ai_categories=json.dumps(res.get("ai_categories", [])), pricing=res.get("pricing"),
            ratings=0.0, key_features=columns["key_features"],
            pros=json.dumps(res.get("pros", [])), cons=json.dumps(res.get("cons", [])),
            who_should_use=columns["who_should_use"],
            compatibility_integration=json.dumps(res.get("compatibility_integration", [])),
            source=SOURCE,
        )
        rows.append((values, td._embedding_for(columns)))
    # 4. The writes, quickly, in one transaction (a failure adds nothing).
    #    Each row is saved on its own: a batched insert fails on the untyped
    #    embedding column ("Can't generate DDL for NullType"). The embedding
    #    goes in as the "[0.1,...]" text the column holds (live it is text;
    #    a vector column takes the same text).
    if apply:
        from sqlalchemy import text

        for values, vector in rows:
            tool = AITool(**values)
            db.add(tool)
            db.flush()
            if vector:
                db.execute(text("UPDATE ai_tools SET embedding = :v WHERE id = :id"), {"v": vector, "id": tool.id})
        db.commit()
    return {"added": added, "skipped": skipped}


def _insert_cli(apply: bool) -> None:
    """Run step 3 against DATABASE_URL."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    # 1. Which database.
    url = os.getenv("DATABASE_URL")
    if not url:
        sys.exit("Set DATABASE_URL in .env.local first.")
    # pool_pre_ping: reconnect if the proxy closed an idle connection.
    db = sessionmaker(bind=create_engine(url.replace("postgres://", "postgresql://", 1), pool_pre_ping=True))()
    try:
        # 2. Insert (or only count, on a dry run).
        out = insert(db, apply=apply)
    finally:
        db.close()
    print(("ADDED " if apply else "DRY RUN, would add ") + f"{len(out['added'])} tools; skipped {len(out['skipped'])}")
    for name, why in out["skipped"]:
        print(f"  skipped {name}: {why}")
    if not apply:
        print("Nothing was written. Run again with --apply to add them.")
    else:
        print("The recommender picks them up within an hour (its catalog refresh).")


def main() -> None:
    """Command line: fill | report | insert."""
    from dotenv import load_dotenv

    # .env.local first: load_dotenv never replaces a value already set.
    load_dotenv(".env.local")
    load_dotenv()
    logging.basicConfig(level=logging.WARNING)
    parser = argparse.ArgumentParser(description="Bulk-import the reviewed tool candidates.")
    sub = parser.add_subparsers(dest="step", required=True)
    fill_args = sub.add_parser("fill")
    fill_args.add_argument("--limit", type=int, default=None)
    fill_args.add_argument("--batch", default=None, help='only this batch of the candidates file, e.g. "R2"')
    sub.add_parser("report")
    sub.add_parser("insert").add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.step == "fill":
        asyncio.run(fill(args.limit, args.batch))
        report()
    elif args.step == "report":
        report()
    else:
        _insert_cli(args.apply)


if __name__ == "__main__":
    main()
