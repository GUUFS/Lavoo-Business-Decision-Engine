"""
Ad checkup addresses (logic in decision_engine/guest_checkup.py).

  POST /api/public/checkup/stream   no login: run a check-up, streamed like the
                                    normal one; starts with {token}, ends with
                                    {token, teaser}. Keeps running if the page
                                    disconnects.
  GET  /api/public/checkup/{token}  no login: where it is up to (running /
                                    completed / failed) and the teaser
  POST /api/public/checkup/claim    login: become the owner, get the analysis id
  POST /api/public/checkup/signed-up login: a new account was just made on the
                                    check-up page (counted on the admin funnel)
  POST /api/public/checkup/failure  no login: the page reports a check-up that
                                    failed in the browser (logged, may alert)
  POST /api/public/checkup/track    no login: the page's Meta Pixel events, sent
                                    on to Meta from the server too

The streamed result carries only the teaser, never the full plan, so the
full plan can't be read before signup.
"""
import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.orm import Session

from api.routes.auth.login import get_current_user
from database.pg_connections import get_db
from database.pg_models import BusinessAnalysis
from api.services.acquisition import record_event
from decision_engine import guest_checkup
from services import meta_capi

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/public/checkup", tags=["public-checkup"])


class GuestCheckupRequest(BaseModel):
    """What the checkup page sends."""
    business_goal: str = Field(..., max_length=4000)
    # The business's own page (website, Instagram, LinkedIn, TikTok Shop, Etsy...), optional.
    business_link: str | None = Field(None, max_length=500)
    visitor_id: str | None = Field(None, max_length=64)   # random id the browser keeps
    utm_source: str | None = Field(None, max_length=100)
    utm_campaign: str | None = Field(None, max_length=150)
    # The referral code from the link they came through (a creator's), if any.
    ref: str | None = Field(None, max_length=20)
    # For the Meta server event (the same ids the browser Pixel used).
    event_id: str | None = Field(None, max_length=100)
    fbp: str | None = Field(None, max_length=200)
    fbc: str | None = Field(None, max_length=300)
    page_url: str | None = Field(None, max_length=1000)


class EmailRequest(BaseModel):
    """"Email me my check-up": where to send it."""
    email: EmailStr


class ClaimRequest(BaseModel):
    """The secret code the browser kept through signup."""
    token: str = Field(..., min_length=10, max_length=64)
    event_id: str | None = Field(None, max_length=100)
    visitor_id: str | None = Field(None, max_length=64)
    fbp: str | None = Field(None, max_length=200)
    fbc: str | None = Field(None, max_length=300)


class FailureReport(BaseModel):
    """A check-up that failed in the browser (e.g. the connection dropped)."""
    reason: str = Field(..., min_length=1, max_length=500)
    visitor_id: str | None = Field(None, max_length=64)


class TrackRequest(BaseModel):
    """One Meta Pixel event the page fired, to send from the server too."""
    event: str = Field(..., max_length=40)
    event_id: str = Field(..., max_length=100)
    page_url: str | None = Field(None, max_length=1000)
    visitor_id: str | None = Field(None, max_length=64)
    campaign: str | None = Field(None, max_length=150)
    fbp: str | None = Field(None, max_length=200)
    fbc: str | None = Field(None, max_length=300)


def _client_ip(request: Request) -> str | None:
    """The visitor's address (behind Railway's proxy: the first X-Forwarded-For entry)."""
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else None)


def _sse(event: str, data: dict) -> str:
    """One server-sent event."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


# Sent first on every stream: an empty comment of 2 KB. Some mobile-network
# proxies hold back a reply until they have about 2 KB, so without it the
# page on mobile data could wait for the token while the page on wifi has it.
STREAM_PADDING = ":" + " " * 2048 + "\n\n"
# The stream's headers. "no-transform" asks mobile-network proxies not to
# compress or rewrite the reply (they hold it back to do that).
STREAM_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}

# Check-ups still running after their page disconnected. Kept here so Python
# doesn't throw the unfinished task away; each removes itself when done.
_running: set[asyncio.Task] = set()

# The page's retry of the same tap (same browser id and event id) -> the token
# of the check-up that tap started, so a retry after a dropped connection
# picks that check-up up again instead of starting (and paying for) a second one.
_started_by_request: dict[str, tuple[str, float]] = {}
# How long a retry can pick up the earlier check-up (seconds).
RESUME_FOR_SECONDS = 30 * 60


def _request_key(visitor_id: str | None, event_id: str | None) -> str | None:
    """The key for one tap of the button, or None when the page sent no ids."""
    if not visitor_id or not event_id:
        return None
    return f"{visitor_id}:{event_id}"


def _remember_start(key: str | None, token: str) -> None:
    """Note which check-up this tap started, and forget old taps."""
    if not key:
        return
    now = time.monotonic()
    # 1. Forget taps older than the resume window, so the list stays small.
    for old in [k for k, (_, at) in _started_by_request.items() if now - at > RESUME_FOR_SECONDS]:
        _started_by_request.pop(old, None)
    # 2. Remember this one.
    _started_by_request[key] = (token, now)


def _earlier_start(db: Session, key: str | None) -> str | None:
    """The token of the check-up this same tap already started, if it is
    still running or finished (a failed one is not picked up again)."""
    if not key or key not in _started_by_request:
        return None
    token, at = _started_by_request[key]
    if time.monotonic() - at > RESUME_FOR_SECONDS:
        return None
    row = guest_checkup.find(db, token)
    return token if row and row.status in ("started", "completed") else None


def _task_session() -> Session:
    """The analysis's own database session. The request's session closes when
    the page disconnects, but the analysis keeps going, so it needs its own.
    (Tests swap this for their session.)"""
    from database.pg_connections import SessionLocal
    return SessionLocal()


def _keep_running(coro) -> asyncio.Task:
    """Start a task that outlives the request, holding a reference until it ends."""
    task = asyncio.create_task(coro)
    _running.add(task)
    task.add_done_callback(_running.discard)
    return task


@router.post("/stream")
async def run_guest_checkup(body: GuestCheckupRequest, request: Request, background_tasks: BackgroundTasks,
                            db: Session = Depends(get_db)):
    """Run a check-up for a visitor with no account.

    Events: `started` {token} first, then `progress`, then `result`
    {token, teaser} (or `error` / `unsafe`).

    If the connection drops (common on mobile data), the analysis KEEPS
    RUNNING and is saved. The page already has the token from `started`, so
    it asks GET /{token} until the result is ready. Nothing is lost."""
    from api.routes.decision_engine.analyzer import _enrich_stacks_background
    from decision_engine.agentic_analyzer import create_analyzer
    from decision_engine.tool_discovery import discover_tools_for_analysis

    # 1. The page's automatic retry of a tap whose connection dropped: hand
    #    back the check-up that tap already started (the page then asks
    #    GET /{token} until it is ready). No second check-up, no second charge.
    key = _request_key(body.visitor_id, body.event_id)
    earlier = _earlier_start(db, key)
    if earlier:
        async def resume():
            """The filler, then the earlier check-up's token, then the end."""
            yield STREAM_PADDING
            yield _sse("started", {"token": earlier, "resumed": True})
        return StreamingResponse(resume(), media_type="text/event-stream", headers=STREAM_HEADERS)

    # 2. Check the text and the free limits, then record the check-up (429 = sign up instead).
    goal = guest_checkup.clean_goal(body.business_goal)
    from decision_engine.business_link import based_on_line, clean_link, link_notes, read_link
    try:
        link = clean_link(body.business_link)
    except ValueError as bad_link:
        raise HTTPException(status_code=400, detail=str(bad_link))
    row = guest_checkup.start(db, goal, body.visitor_id, guest_checkup.hash_ip(_client_ip(request)),
                              body.utm_source, body.utm_campaign, referral_code=body.ref)
    # Read these now, while the session still holds the row: once the answer
    # starts streaming, the row object can no longer be read or saved.
    checkup_id, token = row.id, row.token
    _remember_start(key, token)
    record_event(db, event_id=body.event_id, event_name="StartCheckup",
                 visitor_id=body.visitor_id, campaign=body.utm_campaign)
    # 3. Tell Meta from the server too that a check-up started (same id as the browser's).
    background_tasks.add_task(
        meta_capi.send_event, "StartCheckup", body.event_id, external_id=body.visitor_id,
        ip=_client_ip(request), user_agent=request.headers.get("user-agent"), fbp=body.fbp, fbc=body.fbc,
        source_url=body.page_url)
    # The page's events (progress, result, error), passed from the analysis to the stream.
    queue: asyncio.Queue = asyncio.Queue()

    async def progress(pct: int, msg: str):
        """Pass the analyzer's progress to the page (if it is still there)."""
        await queue.put(("progress", {"pct": pct, "msg": msg}))

    shown = {"teaser": False}

    async def preview(data: dict):
        """The teaser, as soon as the problems and plan titles are ready: the
        visitor doesn't wait for the roadmap, the tool matching or the save
        (claim() waits for those instead)."""
        early = guest_checkup.teaser_from_data(data)
        await queue.put(("result", {"token": token, "teaser": early}))
        shown["teaser"] = True
        # Kept on the row: emailing it and the resume link work from now on.
        guest_checkup.save_teaser(task_db_ref["db"], checkup_id, early)

    # The analysis's own session, also used to save the early result.
    task_db_ref: dict = {"db": None}

    async def run():
        """4. The normal analysis, saved with no owner, in its own session."""
        task_db = _task_session()
        task_db_ref["db"] = task_db
        try:
            # The business's page (12 s at most); its text goes in the notes.
            found_link = None
            if link:
                await progress(5, "Reading your page")
                found_link = await read_link(link)
            analyzer = create_analyzer(task_db)
            # Version 3.5: Step 2 reads the page into OWNER NOTES (the new
            # pipeline does not read the extra notes); the older one takes the
            # page's text in the extra notes.
            from decision_engine.step2_reader import quick_model_ask, step2_notes, use_v35
            read_text, could_not_read = ("", "")
            if use_v35() and found_link:
                read_text, could_not_read = await step2_notes(quick_model_ask(analyzer), goal, found_link, [])
            result = await analyzer.analyze(user_query=goal, user_id=None,
                                            progress_callback=progress,
                                            preview_callback=preview,
                                            founder_context=link_notes(found_link),
                                            based_on=based_on_line(found_link),
                                            link_text=read_text, could_not_read=could_not_read)
            analysis_id = result["data"].get("analysis_id")
            if not analysis_id:
                raise RuntimeError("Analysis completed without a saved analysis id")
            guest_checkup.finish(task_db, checkup_id, analysis_id=analysis_id)
            completion_event_id = f"{body.event_id}:complete" if body.event_id else str(uuid4())
            record_event(
                task_db, event_id=completion_event_id, event_name="CompleteAnalysis",
                visitor_id=body.visitor_id, campaign=body.utm_campaign,
            )
            # The stream may already be closed by the time a long analysis
            # completes, so this send must outlive the request's BackgroundTasks.
            _keep_running(asyncio.to_thread(
                meta_capi.send_event, "CompleteAnalysis", completion_event_id,
                external_id=body.visitor_id, ip=_client_ip(request),
                user_agent=request.headers.get("user-agent"), fbp=body.fbp, fbc=body.fbc,
                source_url=body.page_url, custom_data={"content_name": "check-up"},
            ))
            # 4a. Only the teaser goes back to the page (unless the early one already did).
            if not shown["teaser"]:
                analysis = task_db.get(BusinessAnalysis, analysis_id)
                await queue.put(("result", {"token": token, "teaser": guest_checkup.teaser(analysis)}))
            # 4b. The same follow-up work as a normal check-up (better tool
            #     stacks, tool discovery), started separately so the page isn't kept waiting.
            stacks = result["data"].get("recommended_tool_stacks") or []
            if stacks:
                _keep_running(_enrich_stacks_background(
                    analysis_id=analysis_id, raw_stacks=stacks, user_query=goal,
                    bottleneck_title=(result["data"].get("primary_bottleneck") or {}).get("title", "")))
            _keep_running(discover_tools_for_analysis(analysis_id, result["data"]))
        except Exception as exc:
            # 4c. Failed: saved as failed (the free slot is given back) and logged.
            logger.error(f"[guest-checkup] failed: {exc}", exc_info=True)
            guest_checkup.finish(task_db, checkup_id, error=str(exc))
            text = str(exc)
            if shown["teaser"]:
                # The page already has its teaser and has stopped listening;
                # signing up will show "can't be found, run a new one".
                pass
            elif text.startswith("UNSAFE_QUERY::"):
                parts = text.split("::", 2)
                await queue.put(("unsafe", {"reason": parts[1] if len(parts) > 1 else "This can't be processed."}))
            else:
                await queue.put(("error", {"message": "The check-up couldn't finish. Please try again."}))
        finally:
            await queue.put(None)
            if task_db is not db:
                task_db.close()

    async def stream():
        """5. Send the filler and the token first, then events as they come,
        with a keep-alive every 4 seconds. If the page goes away, the
        analysis carries on."""
        _keep_running(run())
        yield STREAM_PADDING
        yield _sse("started", {"token": token})
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=4.0)
            except TimeoutError:
                yield ": keepalive\n\n"
                continue
            if item is None:
                break
            yield _sse(*item)

    return StreamingResponse(stream(), media_type="text/event-stream", headers=STREAM_HEADERS)


@router.get("/{token}")
def get_checkup(token: str, db: Session = Depends(get_db)):
    """Where a check-up is up to, for a page that lost its connection or was
    reloaded: status running | completed | claimed | failed, and the teaser
    once it is ready."""
    # 1. Unknown or deleted.
    row = guest_checkup.find(db, token)
    if not row:
        raise HTTPException(status_code=404, detail="This check-up can't be found. Run a new one.")
    # 2. Still running, or failed: no teaser yet.
    status = "running" if row.status == "started" else row.status
    data = {"token": token, "status": status, "claimed": row.status == "claimed", "teaser": None}
    if status in ("running", "failed"):
        # The early result, if the visitor was already shown one.
        data["teaser"] = row.teaser or None
        return {"success": True, "data": data}
    # 3. Finished: the teaser (its analysis may have been deleted since).
    data["teaser"] = guest_checkup.shown_teaser(db, row)
    if data["teaser"] is None:
        raise HTTPException(status_code=404, detail="This check-up can't be found. Run a new one.")
    return {"success": True, "data": data}


@router.post("/{token}/email")
def email_checkup(token: str, body: EmailRequest, background_tasks: BackgroundTasks,
                  db: Session = Depends(get_db)):
    """
    "Email me my check-up": sends the result the page shows (problems, each
    plan's title and first step) with a link back to the check-up, so a
    visitor who can't sign up right now doesn't lose it (UX review,
    5 December 2026). At most 3 emails per check-up.
    """
    from emailing.email_service import email_service
    # 1. A check-up whose result the visitor has seen: the full one once it is
    #    saved, else the early one (it can be emailed while the rest finishes).
    row = guest_checkup.find(db, token)
    shown = guest_checkup.shown_teaser(db, row) if row else None
    if shown is None:
        raise HTTPException(status_code=404, detail="This check-up can't be found. Run a new one.")
    # 2. Not too many times (the address can't be used to send mail at will).
    if (row.emailed_count or 0) >= 3:
        raise HTTPException(status_code=429, detail="This check-up has already been emailed 3 times. Check your inbox and spam folder.")
    row.contact_email = str(body.email)[:255]
    row.emailed_count = (row.emailed_count or 0) + 1
    db.commit()
    # 3. Sent after the answer, with a link that opens this check-up again.
    resume = f"{email_service.frontend_url}/checkup?resume={token}"
    background_tasks.add_task(email_service.send_checkup_summary, str(body.email), shown, resume)
    return {"success": True, "message": f"Sent to {body.email}. Check your inbox (and spam folder) in a minute."}


@router.post("/claim")
def claim_checkup(body: ClaimRequest, request: Request, background_tasks: BackgroundTasks,
                  current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """After signup/login: the user becomes the owner and gets the analysis id to open."""
    # Resolve the check-up before claiming so a fast signup while the result is
    # still saving is handled the same way as guest_checkup.claim().
    guest_row = guest_checkup.wait_until_finished(db, body.token)
    # A CompleteRegistration is valid only for the first claim by a newly
    # created account. Existing logins and repeated claims must not count.
    first_claim_by_new_account = bool(
        guest_row
        and guest_row.status == "completed"
        and guest_row.created_at
        and current_user.created_at
        and current_user.created_at > guest_row.created_at
    )
    # 1. Hand the analysis over.
    analysis_id = guest_checkup.claim(db, body.token, current_user)
    # guest_checkup.claim() can fill missing ad attribution from the saved
    # UTM tags. Count the registration only after that source is resolved.
    registration_completed = bool(
        first_claim_by_new_account
        and current_user.acquisition_source == "facebook_ad"
    )
    # 2. Count an actual new account, not a returning user who logs in to claim.
    if registration_completed:
        record_event(
            db, event_id=body.event_id, event_name="CompleteRegistration",
            visitor_id=body.visitor_id, user_id=current_user.id,
            campaign=guest_row.utm_campaign if guest_row else None,
        )
        background_tasks.add_task(
            meta_capi.send_event, "CompleteRegistration", body.event_id, email=current_user.email,
            external_id=current_user.id, ip=_client_ip(request), user_agent=request.headers.get("user-agent"),
            fbp=body.fbp, fbc=body.fbc, custom_data={"content_name": "check-up"})
    return {"success": True, "data": {
        "analysis_id": analysis_id,
        "registration_completed": registration_completed,
    }}


class PageSignUpRequest(BaseModel):
    """Who signed up on the check-up page, and which ad (if any) brought them."""
    visitor_id: str | None = Field(None, max_length=64)
    campaign: str | None = Field(None, max_length=150)


# How new an account must be to count as "just signed up on the page".
PAGE_SIGNUP_WINDOW = timedelta(hours=2)


@router.post("/signed-up")
def record_page_signup(body: PageSignUpRequest, current_user=Depends(get_current_user),
                       db: Session = Depends(get_db)):
    """The website calls this right after an account is created on the
    check-up page (its Sign up tab, by email or Google). Counted once per
    account on the admin funnel; an old account logging in never counts."""
    # 1. Only an account made in the last two hours (a login is refused quietly).
    made = current_user.created_at
    if made and made.tzinfo is None:
        made = made.replace(tzinfo=timezone.utc)
    if not made or datetime.now(timezone.utc) - made > PAGE_SIGNUP_WINDOW:
        return {"success": True, "recorded": False}
    # 2. Saved once per account (the event id is built from the account id).
    recorded = record_event(
        db, event_id=f"page-signup-{current_user.id}", event_name="CheckupPageSignUp",
        visitor_id=body.visitor_id, user_id=current_user.id,
        campaign=body.campaign or current_user.utm_campaign,
    )
    return {"success": True, "recorded": recorded}


@router.post("/failure")
def report_failure(body: FailureReport, db: Session = Depends(get_db)):
    """The page lost a check-up (e.g. the connection dropped): log it with
    the reason. Several in an hour email the admin."""
    guest_checkup.record_failure(db, "browser", body.reason, visitor_id=body.visitor_id)
    return {"success": True}


@router.post("/track")
def track_event(body: TrackRequest, request: Request, background_tasks: BackgroundTasks,
                db: Session = Depends(get_db)):
    """Send one of the page's Meta Pixel events from the server as well, so
    ad blockers don't hide it. Only the ad page's events are accepted."""
    # 1. Only the known events (nobody can send made-up ones).
    if body.event not in meta_capi.BROWSER_EVENTS | meta_capi.SERVER_ONLY_EVENTS:
        raise HTTPException(status_code=400, detail="Unknown event.")
    # 2. Saved once per event id (a repeat with the same id is ignored).
    is_new = record_event(
        db, event_id=body.event_id, event_name=body.event,
        visitor_id=body.visitor_id, campaign=body.campaign,
    )
    # 3. Our-funnel-only events, and repeats, go no further.
    if body.event in meta_capi.SERVER_ONLY_EVENTS or not is_new:
        return {"success": True}
    # 4. Send it to Meta in the background (the page doesn't wait for Meta).
    background_tasks.add_task(
        meta_capi.send_event, body.event, body.event_id, external_id=body.visitor_id,
        ip=_client_ip(request), user_agent=request.headers.get("user-agent"), fbp=body.fbp, fbc=body.fbc,
        source_url=body.page_url)
    return {"success": True}
