"""
Decision Engine health check, shown on the admin Engine Health page.

Checks every part a checkup depends on and reports each one as
'ok', 'warn' or 'fail' with a plain explanation:

  1. Database and pgvector     - can we query, is the vector extension on
  2. AI tools catalog          - tools exist and have embeddings (tool picks)
  3. Embedding model           - the local SentenceTransformer gives 384 numbers
  4. Clarity micromodel        - runs a full clarifying-questions decision on
                                 a sample prompt (nothing is saved)
  5. Trusted examples          - the micromodel has LLM-checked examples to copy
  6. Micromodel teacher job    - ran in the last ~6 hours, without failing
  7. LLM (xAI Grok)            - API key set; with live=True, a tiny real call
  8. File and image reading    - the document/image parsers load
  9. Cache                     - a value can be saved and read back
 10. Account check-ups      - how many ran in the last 24 hours and 7 days
 11. Ad check-ups           - and how each one went (finished, failed, left
                              early, still running, stuck), how long they
                              took, and the last 10 with the reason any
                              failed. "Not working" needs at least 5 in a
                              day with over 25% failing, or the last 3 all
                              failing (one failure in three is "needs
                              attention", not "not working")
 12. Server errors          - requests that failed (500+) and errors logged
                              in the last hour, grouped by page and message
 13. Background jobs        - every scheduled job is still running
 14. Email                  - an email service is set up; email errors
 15. Meta tracking          - the Pixel and Conversions API are set up;
                              errors sending events

Data integrity (the records agree with each other):
 16. Chops                  - every plan month that started was given, a
                              refund took its chops back, no balance below 0
 17. Plans match payments   - every member shown as paid has a payment
                              covering today (or free Premium, staff, admin)
 18. Payments and payouts   - the Revenue page's payout check, summed up

Each check gives a plain sentence, and may add facts (a small table), the
recent runs, and what to do to fix it.

The overall status is the worst of all checks. Nothing here changes data.
"""
import os
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from database.pg_models import CheckupUsage

OK, WARN, FAIL = "ok", "warn", "fail"
_RANK = {OK: 0, WARN: 1, FAIL: 2}
SAMPLE_PROMPT = "I run a small bakery in Lagos and sales dropped 30% in the last two months. What should I fix first?"


async def _check(key: str, name: str, fn, db: Session | None = None, group: str = "engine") -> dict:
    """Run one check. `fn` returns (status, detail) or (status, detail, extra),
    or a coroutine giving it; extra may hold "facts" ([label, value] pairs
    shown as a small table), "runs" (recent rows, e.g. each check-up and how
    it went) and "fix" (what to do, in plain words). An exception is a
    'fail' with the error as the detail. Adds how long the check took and
    its group ("engine" or "integrity"). A failed database check is rolled
    back so the checks after it still get a working session."""
    started = time.monotonic()
    try:
        result = fn()
        if hasattr(result, "__await__"):
            result = await result
        status, detail, extra = (*result, {})[:3]
    except Exception as e:  # a broken part must show as failed, not crash the page
        status, detail, extra = FAIL, f"This check itself crashed: {type(e).__name__}: {e}"[:500], {}
        if db is not None:
            db.rollback()
    return {"key": key, "name": name, "group": group, "status": status, "detail": detail,
            "facts": extra.get("facts", []), "runs": extra.get("runs", []), "fix": extra.get("fix"),
            "ms": int((time.monotonic() - started) * 1000)}


def _database(db: Session):
    """Database answers and the pgvector extension is installed."""
    db.execute(text("SELECT 1"))
    has_vector = db.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")).first()
    if not has_vector:
        return FAIL, "Database is reachable, but the pgvector extension is missing (tool search and the micromodel need it)."
    return OK, "Database is reachable and pgvector is installed."


def _tools_catalog(db: Session):
    """There are AI tools to recommend, and they have embeddings for search."""
    total, embedded = db.execute(text(
        "SELECT count(*), count(embedding) FROM ai_tools"
    )).first()
    if not total:
        return FAIL, "The AI tools catalog is empty, so checkups can't recommend tools."
    if not embedded:
        return FAIL, f"{total} tools, but none have embeddings, so tool search returns nothing."
    if embedded < total:
        return WARN, f"{embedded} of {total} tools have embeddings; the rest can't be found by search."
    return OK, f"{total} tools, all searchable."


def _embedding_model():
    """The local embedding model is loaded and returns a 384-number vector."""
    from decision_engine.clarity_engine import _generate_embedding
    vector = _generate_embedding("health check")
    if len(vector) != 384:
        return FAIL, f"Embedding model returned {len(vector)} numbers instead of 384."
    return OK, "Embedding model is loaded (384 dimensions)."


def _micromodel(db: Session):
    """The clarifying-questions micromodel makes a decision end to end:
    reasoning, embedding, nearest trusted example, final decision. Uses the
    same steps as clarity_engine.get_clarifying_questions but saves nothing."""
    from decision_engine.clarity_engine import _decide, _find_trusted_neighbors, _generate_embedding
    from decision_engine.clarity_reasoner import reason

    reasoning = reason(SAMPLE_PROMPT)
    neighbors = _find_trusted_neighbors(db, _generate_embedding(SAMPLE_PROMPT), k=1)
    similarity = float(neighbors[0]["similarity_score"]) if neighbors else 0.0
    path, asks, questions = _decide(SAMPLE_PROMPT, reasoning, neighbors[0] if neighbors else None, similarity)
    verdict = f"would ask {len(questions)} question(s)" if asks and questions else "would not ask questions"
    return OK, f"Sample prompt decided by '{path}' (closest example {similarity:.2f}); {verdict}."


def _trusted_examples(db: Session):
    """The micromodel has LLM-checked examples it can copy from."""
    count = db.execute(text(
        "SELECT count(*) FROM clarity_corpus WHERE source IN ('llm_seed', 'llm_teacher') AND embedding IS NOT NULL"
    )).scalar() or 0
    if count == 0:
        return FAIL, "No trusted examples. The micromodel can only use its own rules."
    if count < 20:
        return WARN, f"Only {count} trusted examples; answers improve as the teacher adds more."
    return OK, f"{count} trusted examples."


def _teacher_job(db: Session):
    """The teacher job ran recently and its last run didn't fail."""
    from decision_engine import clarity_teacher
    last = db.execute(text(
        "SELECT started_at, error, errors, reviewed FROM clarity_teacher_runs ORDER BY started_at DESC LIMIT 1"
    )).mappings().first()
    if not last:
        return WARN, "The teacher job hasn't run yet (it runs every 6 hours after the server starts)."
    age = datetime.now(UTC) - last["started_at"]
    hours = age.total_seconds() / 3600
    every = clarity_teacher.RUN_EVERY_SECONDS / 3600
    if last["error"]:
        return FAIL, f"Last run ({hours:.1f} h ago) failed: {last['error'][:200]}"
    if hours > every * 2 + 1:
        return WARN, f"Last run was {hours:.1f} h ago; it should run every {every:.0f} h. Is the server's job running?"
    if last["errors"]:
        return WARN, f"Last run {hours:.1f} h ago had {last['errors']} failed check(s)."
    return OK, f"Last run {hours:.1f} h ago checked {last['reviewed']} decision(s) without errors."


async def _llm(live: bool):
    """The xAI key is set; with live=True also make a tiny real call."""
    if not os.getenv("XAI_API_KEY"):
        return FAIL, "XAI_API_KEY is not set. Every checkup will fail."
    if not live:
        return OK, "API key is set. Run the full check to test a live call."
    from openai import AsyncOpenAI
    client = AsyncOpenAI(api_key=os.getenv("XAI_API_KEY"), base_url="https://api.x.ai/v1", timeout=30.0, max_retries=0)
    started = time.monotonic()
    reply = await client.chat.completions.create(
        model="grok-4-1-fast-non-reasoning",
        messages=[{"role": "user", "content": "Reply with the single word: ok"}],
        max_tokens=3, temperature=0,
    )
    seconds = time.monotonic() - started
    answer = (reply.choices[0].message.content or "").strip()
    status = OK if seconds < 15 else WARN
    return status, f"Live call answered {answer!r} in {seconds:.1f}s."


def _file_readers():
    """The document and image parsers used for uploaded files load."""
    from decision_engine.multimodal.handler import MultimodalHandler
    MultimodalHandler(use_vision_for_images=False)
    return OK, "Document and image readers load."


async def _cache():
    """A value can be written to the cache and read back."""
    from api.cache import delete_cached, get_cached, set_cached

    key = f"health:{time.time_ns()}"
    await set_cached(key, {"ok": True}, 30)
    value = await get_cached(key)
    await delete_cached(key)
    if value != {"ok": True}:
        return WARN, "Cache didn't return the value just saved; lists may load slowly."
    return OK, "Cache saves and returns values."


# A check-up still "running" after this long has stopped without saying so.
STUCK_MINUTES = 30
# "Not working" needs enough check-ups to judge: at least this many in 24 h
# with more than FAIL_SHARE failing, or the last LAST_FEW all failing.
MIN_TO_JUDGE, FAIL_SHARE, LAST_FEW = 5, 0.25, 3
# How many recent check-ups are listed, each with how it went.
RUNS_SHOWN = 10


def _seconds(started, finished) -> int | None:
    """Seconds between two moments, or None if either is missing."""
    if not started or not finished:
        return None
    return int((finished - started).total_seconds())


def _checkup_report(kind: str, rows_7d: list[dict], now: datetime):
    """The status, wording and facts for one kind of check-up, from its
    last 7 days of rows ({created_at, status, seconds, error}, newest first).
    The statuses are worded the same way for both kinds:
    finished, failed, left early (the person closed the page), still running,
    stuck (running for over 30 minutes)."""
    def tally(rows):
        """How many ran, and how many ended each way."""
        out = {"ran": len(rows), "finished": 0, "failed": 0, "left": 0, "running": 0, "stuck": 0}
        for r in rows:
            if r["status"] in ("completed", "claimed"):
                out["finished"] += 1
            elif r["status"] == "failed":
                out["failed"] += 1
            elif r["status"] == "cancelled":
                out["left"] += 1
            elif r["created_at"] < now - timedelta(minutes=STUCK_MINUTES):
                out["stuck"] += 1
            else:
                out["running"] += 1
        return out

    day = tally([r for r in rows_7d if r["created_at"] > now - timedelta(days=1)])
    week = tally(rows_7d)
    timed = [r["seconds"] for r in rows_7d if r["status"] in ("completed", "claimed") and r["seconds"] is not None]
    # 1. The sentence: how many ran and how each fared.
    if not day["ran"]:
        detail = f"No {kind} ran in the last 24 hours."
    else:
        parts = [f"{day['finished']} finished", f"{day['failed']} failed"]
        parts += [f"{day[k]} {label}" for k, label in (("left", "left early"), ("running", "still running"),
                                                       ("stuck", "stuck")) if day[k]]
        detail = f"In the last 24 hours {day['ran']} {kind} ran: " + ", ".join(parts) + "."
    if week["ran"]:
        judged = week["finished"] + week["failed"]
        share = f" ({round(100 * week['finished'] / judged)}% worked)" if judged else ""
        detail += f" Last 7 days: {week['ran']} ran, {week['finished']} finished, {week['failed']} failed{share}."
    # 2. The facts table.
    facts = [["Ran (24 h / 7 days)", f"{day['ran']} / {week['ran']}"],
             ["Finished", f"{day['finished']} / {week['finished']}"],
             ["Failed", f"{day['failed']} / {week['failed']}"],
             ["Left early", f"{day['left']} / {week['left']}"],
             ["Still running / stuck", f"{day['running']} / {week['stuck']}"]]
    if timed:
        timed.sort()
        facts.append(["Time to finish (typical / slowest, 7 days)", f"{timed[len(timed) // 2]} s / {timed[-1]} s"])
    # 3. Each recent check-up and how it went.
    words = {"completed": "Finished", "claimed": "Finished (signed up)", "failed": "Failed",
             "cancelled": "Left early", "started": "Running"}
    runs = [{"at": r["created_at"].isoformat(),
             "status": "Stuck" if r["status"] == "started" and r["created_at"] < now - timedelta(minutes=STUCK_MINUTES)
             else words.get(r["status"], r["status"]),
             "seconds": r["seconds"], "error": (r["error"] or "")[:300] or None}
            for r in rows_7d[:RUNS_SHOWN]]
    # 4. The status: judged on enough check-ups, not on one in three.
    ended = [r for r in rows_7d if r["status"] in ("completed", "claimed", "failed")]
    last_few_failed = len(ended) >= LAST_FEW and all(r["status"] == "failed" for r in ended[:LAST_FEW])
    judged_day = day["finished"] + day["failed"]
    if last_few_failed or (judged_day >= MIN_TO_JUDGE and day["failed"] / judged_day > FAIL_SHARE):
        status = FAIL
        fix = ("Several in a row are failing: open the errors in the list below. The same error each time "
               "is a bug to fix; timeouts usually mean the AI provider (xAI) is slow or down.")
    elif day["failed"] or week["stuck"]:
        status = WARN
        fix = ("Read why each one failed in the list below. A one-off timeout needs nothing; the same error "
               "twice is a bug to fix. A stuck one is closed by the 'Stuck checkups' job.")
    else:
        status, fix = OK, None
    return status, detail, {"facts": facts, "runs": runs, "fix": fix}


def _account_checkups(db: Session):
    """Check-ups run by signed-in members: how many ran and how each went."""
    now = datetime.now(UTC)
    rows = db.query(CheckupUsage.created_at, CheckupUsage.finished_at, CheckupUsage.status, CheckupUsage.error).filter(
        CheckupUsage.created_at > now - timedelta(days=7)).order_by(CheckupUsage.created_at.desc()).all()
    return _checkup_report("account check-ups", [
        {"created_at": r.created_at, "status": r.status, "error": r.error,
         "seconds": _seconds(r.created_at, r.finished_at)} for r in rows], now)


def _ad_checkups(db: Session):
    """Check-ups run from the ad page (lavoo.io/checkup) before signing up."""
    from database.pg_models import GuestCheckup
    now = datetime.now(UTC)
    rows = db.query(GuestCheckup.created_at, GuestCheckup.finished_at, GuestCheckup.status, GuestCheckup.error).filter(
        GuestCheckup.created_at > now - timedelta(days=7)).order_by(GuestCheckup.created_at.desc()).all()
    return _checkup_report("ad check-ups", [
        {"created_at": r.created_at, "status": r.status, "error": r.error,
         "seconds": _seconds(r.created_at, r.finished_at)} for r in rows], now)


def _errors_line(errors: list[dict], limit: int = 2) -> str:
    """The latest few error messages, for a check's detail."""
    return " Latest: " + " | ".join(e["message"][:160] for e in errors[:limit]) if errors else ""


def _page_of(path: str) -> str:
    """A request path with its ids as {id}, so the same page groups together."""
    import re
    return re.sub(r"/\d+(?=/|$)", "/{id}", path)


def _server_errors():
    """Errors logged and requests that failed (500+) in the last hour,
    grouped by page and by message so the same problem shows once."""
    from api.services import monitoring
    errors = monitoring.recent_errors(3600)
    failed = monitoring.recent_failed_requests(3600)
    up = monitoring.uptime_seconds() // 60
    # 1. Nothing went wrong.
    if not errors and not failed:
        return OK, f"No errors in the last hour (the server has been up {up} min; this list starts empty after each restart)."
    # 2. Which pages failed, and how often.
    pages: dict[str, int] = {}
    for f in failed:
        page = f"{f['method']} {_page_of(f['path'])}"
        pages[page] = pages.get(page, 0) + 1
    # 3. The distinct error messages, most frequent first.
    messages: dict[str, int] = {}
    for e in errors:
        messages[e["message"][:200]] = messages.get(e["message"][:200], 0) + 1
    detail = (f"In the last hour {len(failed)} request(s) failed for users and {len(errors)} error(s) were logged"
              f" ({len(messages)} different problem(s)).")
    facts = [[f"Failed: {page}", f"{n} time(s)"] for page, n in sorted(pages.items(), key=lambda x: -x[1])[:5]]
    runs = [{"at": None, "status": f"{n}×", "seconds": None, "error": message}
            for message, n in sorted(messages.items(), key=lambda x: -x[1])[:5]]
    fix = ("Each problem below is listed once with how often it happened. A NameError, ImportError or "
           "AttributeError is a bug in the code (often a lost line after a merge) and needs a fix and a deploy.")
    # 4. Many failed requests means many users are hitting errors.
    return (FAIL if len(failed) >= 10 else WARN), detail, {"facts": facts, "runs": runs, "fix": fix}


# ── Data integrity: the records agree with each other ────────────────────────

def _chops_integrity(db: Session):
    """Chops given as the rules say (api/services/chops_ledger.py): every
    plan month that has started is given, a refunded payment's chops are
    taken back, and nobody's balance is below zero."""
    from api.services import chops_ledger
    from database.pg_models import ChopsAward, Subscriptions, User
    now = datetime.now(UTC)
    problems, facts = [], []
    # 1. Plan months owed: a paid plan month started over 2 hours ago (the job runs hourly) and not given.
    owed = 0
    for payment in db.query(Subscriptions).filter(
            Subscriptions.status.in_(chops_ledger.PAID_STATUSES), Subscriptions.created_at >= chops_ledger.LEDGER_START):
        if not chops_ledger.is_paid(payment) or chops_ledger.plan_tier_of(payment) is None:
            continue
        given = db.query(ChopsAward).filter_by(subscription_id=payment.id, reason="plan_month").count()
        if chops_ledger.months_due(payment, now - timedelta(hours=2)) > given:
            owed += 1
    if owed:
        problems.append(f"{owed} paid plan(s) are owed a month of chops (the hourly job should have given it)")
    # 2. Refunded or disputed payments whose chops weren't taken back.
    kept = db.query(ChopsAward).join(Subscriptions, ChopsAward.subscription_id == Subscriptions.id).filter(
        Subscriptions.status.in_(("refunded", "disputed")), ChopsAward.reversed_at.is_(None)).count()
    if kept:
        problems.append(f"{kept} award(s) from refunded payments were not taken back")
    # 3. Balances below zero.
    negative = db.query(User).filter(User.total_chops < 0).count()
    if negative:
        problems.append(f"{negative} member(s) have fewer than 0 chops")
    # 4. What was given in the last 24 hours, by reason.
    given_today = dict(db.query(ChopsAward.reason, func.sum(ChopsAward.amount)).filter(
        ChopsAward.created_at > now - timedelta(days=1), ChopsAward.reversed_at.is_(None)).group_by(ChopsAward.reason).all())
    labels = {"signup": "Sign-up (50)", "referred_signup": "Sign-up with a code (80)", "referrer": "Referrer (80)",
              "plan_month": "Plan months", "referral_subscription": "Referral paid (20)"}
    facts = [[f"Given in 24 h: {labels.get(k, k)}", f"{int(v or 0):,}"] for k, v in given_today.items()]
    facts += [["Paid plans owed a month", str(owed)], ["Refunded awards not taken back", str(kept)],
              ["Members below 0 chops", str(negative)]]
    if problems:
        return (FAIL if kept or negative else WARN), "; ".join(problems) + ".", {
            "facts": facts, "fix": "Owed months: check the 'Plan chops each month' job under Background jobs. "
                                   "Refunds not taken back or balances below 0: a bug, tell the developer."}
    return OK, "Every plan month that has started was given, refunds took their chops back, no balance is below 0.", {"facts": facts}


def _plans_match_payments(db: Session):
    """Every member shown as paid (active) has a payment covering today,
    or a free Premium (partner, Premium forever) or is staff/admin."""
    from database.pg_models import Subscriptions, User
    from subscriptions.lifetime_premium import lifetime_premium_active
    from subscriptions.partner_service import partner_premium_active
    now = datetime.now(UTC)
    # 2 days' grace: a renewal can land a little after the old period ends.
    covered = db.query(Subscriptions.user_id).filter(
        Subscriptions.status.in_(("completed", "active", "paid", "successful", "succeeded")),
        Subscriptions.end_date > now - timedelta(days=2))
    shown_paid = db.query(User).filter(User.subscription_status.in_(("active", "canceling")),
                                       ~User.id.in_(covered)).all()
    unpaid = [u for u in shown_paid if not (u.is_admin or getattr(u, "is_staff", False)
                                            or lifetime_premium_active(u) or partner_premium_active(u, now))]
    total_paid = db.query(User).filter(User.subscription_status.in_(("active", "canceling"))).count()
    facts = [["Members shown as paid", str(total_paid)], ["Without a payment covering today", str(len(unpaid))]]
    if unpaid:
        ids = ", ".join(str(u.id) for u in unpaid[:5])
        return WARN, (f"{len(unpaid)} member(s) are shown as paid but have no payment covering today "
                      f"(user ids {ids}{'…' if len(unpaid) > 5 else ''})."), {
            "facts": facts, "fix": "The 'Subscription expiry' job moves them back to Free. If they stay, check "
                                   "their payments on the Revenue page (a renewal may not have been recorded)."}
    return OK, f"All {total_paid} members shown as paid have a payment covering today (or free Premium).", {"facts": facts}


def _payments_integrity(db: Session):
    """The payments and payouts check from the Revenue page, summed up here."""
    from subscriptions.payout_service import PayoutService
    # 1. The latest result of the 'Payout integrity check' job (every 15
    #    minutes): running it here would call Stripe and Flutterwave each time.
    report = getattr(PayoutService, "_last_integrity_result", None)
    if not report:
        return OK, ("Not checked yet since the server started: the payout check runs every 15 minutes. "
                    "The Revenue page can run it now."), {}
    when = report.get("checked_at")
    when = f" (checked {when[:16].replace('T', ' ')} UTC)" if isinstance(when, str) else ""
    status = {"healthy": OK, "degraded": WARN, "broken": FAIL}.get(report.get("status"), WARN)
    bad = [c for c in report.get("checks", []) if c.get("status") not in ("ok", "healthy")]
    facts = [[c["name"], c["detail"]] for c in bad[:8]]
    if not bad:
        return OK, f"All {len(report.get('checks', []))} payment and payout checks pass{when}.", {"facts": facts}
    return status, f"{len(bad)} of {len(report.get('checks', []))} payment and payout checks need attention{when}.", {
        "facts": facts, "fix": "Open the Revenue page for the full payments health check."}


def _background_jobs():
    """Every watched background job is still running."""
    from api.services import monitoring
    jobs = monitoring.jobs()
    if not jobs:
        return OK, "No background jobs in this process (they run in the web server)."
    stopped = {name: info for name, info in jobs.items() if info["stopped"]}
    if stopped:
        names = "; ".join(f"{name} ({info['error']})" for name, info in stopped.items())
        return FAIL, f"{len(stopped)} of {len(jobs)} job(s) stopped: {names}. A restart starts them again."
    return OK, f"All {len(jobs)} background jobs are running."


def _missing(names: list[str]) -> list[str]:
    """The settings (environment variables) that aren't set."""
    return [n for n in names if not os.getenv(n)]


def _email():
    """An email service is set up; email errors in the last 24 hours."""
    from api.services import monitoring
    if not os.getenv("RESEND_API_KEY") and not os.getenv("SMTP_HOST"):
        return FAIL, "No email service set up (RESEND_API_KEY or SMTP_HOST). No emails are sent."
    errors = monitoring.recent_errors(24 * 3600, area="email")
    if errors:
        return WARN, f"{len(errors)} email error(s) in the last 24 hours." + _errors_line(errors)
    service = "Resend" if os.getenv("RESEND_API_KEY") else "SMTP"
    return OK, f"Sending with {service}. No email errors in the last 24 hours."


def _meta():
    """Meta Pixel and Conversions API set up; errors sending events."""
    from api.services import monitoring
    missing = _missing(["META_PIXEL_ID", "META_CAPI_TOKEN"])
    if missing:
        return WARN, f"Not set: {', '.join(missing)}. Ad events aren't sent from the server."
    errors = monitoring.recent_errors(24 * 3600, area="meta")
    if errors:
        return WARN, f"{len(errors)} error(s) sending events to Meta in the last 24 hours." + _errors_line(errors)
    return OK, "Pixel and Conversions API are set up. No errors in the last 24 hours."


async def run_health_checks(db: Session, live: bool = False) -> dict:
    """Run every check, one after another. live=True also makes one tiny
    real LLM call. Returns {status, checked_at, live, checks: [...]}."""
    checks = [
        await _check("database", "Database and pgvector", lambda: _database(db), db),
        await _check("tools", "AI tools catalog", lambda: _tools_catalog(db), db),
        await _check("embeddings", "Embedding model", _embedding_model),
        await _check("micromodel", "Clarity micromodel", lambda: _micromodel(db), db),
        await _check("examples", "Trusted examples", lambda: _trusted_examples(db), db),
        await _check("teacher", "Micromodel teacher job", lambda: _teacher_job(db), db),
        await _check("llm", "LLM (xAI Grok)", lambda: _llm(live)),
        await _check("files", "File and image reading", _file_readers),
        await _check("cache", "Cache", _cache),
        await _check("checkups", "Account check-ups", lambda: _account_checkups(db), db),
        await _check("ad_checkups", "Ad check-ups", lambda: _ad_checkups(db), db),
        await _check("errors", "Server errors", _server_errors),
        await _check("jobs", "Background jobs", _background_jobs),
        await _check("email", "Email", _email),
        await _check("meta", "Meta tracking", _meta),
        # Data integrity: the records agree with each other.
        await _check("chops", "Chops", lambda: _chops_integrity(db), db, group="integrity"),
        await _check("plans", "Plans match payments", lambda: _plans_match_payments(db), db, group="integrity"),
        await _check("payments", "Payments and payouts", lambda: _payments_integrity(db), db, group="integrity"),
    ]
    db.rollback()  # end the read-only transaction
    overall = max((c["status"] for c in checks), key=_RANK.__getitem__)
    return {"status": overall, "checked_at": datetime.now(UTC).isoformat(), "live": live, "checks": checks}
