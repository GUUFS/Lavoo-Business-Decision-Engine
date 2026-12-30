# Install uvloop for better async performance (must be before any asyncio usage)
try:
    import uvloop
    uvloop.install()
except (ImportError, RuntimeError):
    import logging as _logging
    _logging.getLogger(__name__).debug(
        "uvloop not available; using default asyncio event loop"
    )

# Standard library imports
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone

# Third-party imports
from dotenv import load_dotenv
from fastapi import FastAPI, Depends, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
from passlib.context import CryptContext
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

# Local application imports
from api.cache import init_cache, close_cache
from api.routes import dependencies, notifications
from api.routes.admin import admin, security, firewall_scanner, revenue, users, dashboard, settings
from api.routes.auth import login, signup, forgot_password
from api.routes.auth.login import get_current_user
from api.routes.decision_engine import analyzer as business_analyzer
from api.routes.support import customer_service, reviews
from api.routes.signals import signals
from api.routes.user import stats as user_stats, alerts, insights, referrals, earnings, settings as user_settings, missions as user_missions
from api.security.firewall import FirewallMiddleware, initialize_default_firewall_rules, firewall_manager
from api.security.vulnerability_scanner import vulnerability_scanner
from config.logging import get_logger, setup_logging
from database.pg_connections import get_db_info, init_db, get_db, SessionLocal
from database.pg_models import User, CreateOrderRequest, CaptureRequest
from emailing import email_service
from subscriptions import paypal, flutterwave, stripe, commissions, stripe_connect
from subscriptions.beta_service import BetaService

# Load environment variables from .env file (must be done early)
try:
    from dotenv import load_dotenv

    # Get project root directory (one level up from api/)
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    # Try .env.local first (local development), fallback to .env
    env_local = os.path.join(project_root, '.env.local')
    env_file = os.path.join(project_root, '.env')

    if os.path.exists(env_local):
        load_dotenv(env_local)
        print("✅ Environment variables loaded from .env.local file")
    elif os.path.exists(env_file):
        load_dotenv(env_file)
        print("✅ Environment variables loaded from .env file")
    else:
        load_dotenv()  # Try default locations
        print("✅ Environment variables loaded from default location")
except ImportError:
    print("⚠️  python-dotenv not installed, using system environment")
except Exception as e:
    print(f"⚠️  Error loading environment variables: {e}")

# Initialize logging system
setup_logging(level=logging.INFO if os.getenv("DEBUG") != "true" else logging.DEBUG)
logger = get_logger(__name__)

# import the router page
# from api.routes import ai_db as ai  # PostgreSQL-based AI routes - DEPRECATED (uses deleted analyst_db)
from api.routes import dependencies
from api.routes.auth import login, signup, forgot_password, google_oauth
from api.routes.decision_engine import analyzer as business_analyzer
from api.routes.user import stats as user_stats, alerts, insights, referrals, earnings, settings as user_settings, missions as user_missions, profile as user_profile
from api.routes.support import customer_service, reviews, contact as support_contact
from api.routes.admin import admin, security, firewall_scanner, revenue, users, dashboard, settings, permissions, content as admin_content, contact as admin_contact, staff_referrals, fraud as admin_fraud

# Payment routes
from subscriptions import paypal, flutterwave, stripe, commissions, stripe_connect

# Email service
from emailing import email_service


logger.info("✓ Using Railway PostgreSQL database")


app = FastAPI(debug=os.getenv("DEBUG", "false").lower() == "true")

# Keep every error logged anywhere in the app, for the admin Engine Health
# page and its alert emails (api/services/monitoring.py).
from api.services import monitoring as _monitoring  # noqa: E402
_monitoring.install()

# Password context for admin creation
pwd_context = CryptContext(schemes=["argon2"], deprecated="auto")


# DEBUG: Global Request Logger to confirm traffic
@app.middleware("http")
async def log_requests(request: Request, call_next):
    """
    HTTP middleware that logs every incoming request path/method and the
    corresponding response status code. Useful for debugging traffic and
    verifying that the app is receiving requests in cloud environments.
    """
    from api.services import monitoring
    logger.info(f"INCOMING REQUEST: {request.method} {request.url.path}")
    try:
        response = await call_next(request)
    except Exception:
        # An unhandled error: counted on the Engine Health page, then raised as before.
        monitoring.record_request(request.method, request.url.path, 500)
        raise
    logger.info(f"RESPONSE STATUS: {request.method} {request.url.path} -> {response.status_code}")
    # A 500+ response is counted on the Engine Health page (api/services/monitoring.py).
    monitoring.record_request(request.method, request.url.path, response.status_code)
    return response


@app.middleware("http")
async def enforce_admin_access(request: Request, call_next):
    """Admin team roles (api/services/admin_access.py): an admin whose role
    doesn't allow this part of the admin panel gets a 403 before the route
    runs. Defined before record_admin_actions, so that one sits outside it
    and still stamps the refused attempt in Admin Activity."""
    from api.services import admin_access
    # 1. Only admin addresses are checked (everything else goes straight through).
    if admin_access.is_admin_path(request.url.path) and request.method.upper() != "OPTIONS":
        # 2. Ask, off the event loop (it reads the database).
        reason = await asyncio.to_thread(
            admin_access.check_request, request.headers.get("authorization"),
            request.cookies.get("access_token_cookie"), request.method, request.url.path,
        )
        # 3. Not allowed: say why (the admin panel shows this, it doesn't log them out).
        if reason:
            return JSONResponse(status_code=403, content={"detail": reason})
    return await call_next(request)


# Admin activity stamps: who changed what from the admin end, and when
# (api/services/admin_activity.py). Saved after the response, off the
# request path, so it never slows an admin action down.
_admin_activity_tasks: set = set()


@app.middleware("http")
async def record_admin_actions(request: Request, call_next):
    """Stamp every change an admin makes from the admin end (who, what, when)."""
    # 1. Handle the request as normal.
    response = await call_next(request)
    # 2. A change from the admin end: record it in the background.
    try:
        from api.services import admin_activity
        came_from = request.headers.get("origin") or request.headers.get("referer")
        if admin_activity.should_record(request.method, request.url.path, came_from):
            # Behind Railway's proxy the visitor's IP is the first X-Forwarded-For entry.
            forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
            ip = forwarded or (request.client.host if request.client else None)
            task = asyncio.create_task(asyncio.to_thread(
                admin_activity.record, request.headers.get("authorization"),
                request.cookies.get("access_token_cookie"), request.method, request.url.path,
                request.url.query, response.status_code, ip,
            ))
            # Keep a reference until it finishes (asyncio only holds weak ones).
            _admin_activity_tasks.add(task)
            task.add_done_callback(_admin_activity_tasks.discard)
    except Exception as e:
        logger.warning(f"[admin-activity] couldn't queue the stamp: {e}")
    return response


_origins_base = [
    "http://localhost:3000",
    "http://localhost:3001",
    "http://localhost:5173",
    "http://localhost:8080",
    # Production frontend domains — always allowed regardless of ALLOWED_ORIGINS env var
    "https://lavoo.io",
    "https://www.lavoo.io",
    "https://lavooai.com",
    "https://www.lavooai.com",
    "https://control.lavooai.com",
    "https://admin.lavooai.com",
    "https://control.lavoo.io",
    "https://admin.lavoo.io",
    # The admin panel on Cloudflare, before (and besides) its own domain
    "https://lavoo-admin.aitugosocial.workers.dev",
]
# Allow additional origins from environment (comma-separated list)
_extra_origins = os.getenv("ALLOWED_ORIGINS", "")
if _extra_origins:
    _origins_base.extend([o.strip() for o in _extra_origins.split(",") if o.strip()])

# Normalize origins: strip trailing slashes and deduplicate while preserving order
origins = list(dict.fromkeys([o.rstrip("/") for o in _origins_base if o.strip()]))


# GZip compression — reduces JSON payload size by ~70% for typical API responses.
# Excluded for SSE streaming routes: GZipMiddleware buffers every chunk through
# zlib, which doesn't flush until a deflate block boundary, so small SSE frames
# (heartbeats/keepalives) can sit unflushed indefinitely. That starves Railway's
# HTTP/2 edge proxy of bytes past its idle-stream timeout, which then RST_STREAMs
# the connection mid-response — surfacing client-side as net::ERR_HTTP2_PROTOCOL_ERROR
# right after a 200, even though both stream endpoints already emit app-level
# heartbeats specifically to avoid that.
_GZIP_EXCLUDED_PATHS = {"/api/mvp-features/stream", "/api/business/analyze/stream", "/api/public/checkup/stream"}


class _StreamingSafeGZipMiddleware:
    def __init__(self, app, **gzip_kwargs):
        self.plain_app = app
        self.gzip_app = GZipMiddleware(app, **gzip_kwargs)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] in _GZIP_EXCLUDED_PATHS:
            await self.plain_app(scope, receive, send)
        else:
            await self.gzip_app(scope, receive, send)


app.add_middleware(_StreamingSafeGZipMiddleware, minimum_size=500)

# Initialize and Register Firewall Middleware
app.add_middleware(FirewallMiddleware)


class _CrashAnswerMiddleware:
    """
    A request that crashes gets a real answer the website can read:
    HTTP 500 with {"detail": "Something went wrong on our side. Please try again."}.

    Before, an unexpected error went to Starlette's last-resort handler, which
    sits outside CORSMiddleware: its 500 had no CORS headers, so the browser
    hid it and the page could only say "Failed to fetch" (seen on sign-up,
    UX review of 5 December 2026). This sits inside CORSMiddleware, so the
    answer carries the CORS headers. A reply that had already started (a
    stream) can't be replaced, so that error is passed on as before.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        # 1. Only HTTP requests (not the startup events or websockets).
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def send_and_note(message):
            """Pass each part of the reply on, noting when it has started."""
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, send_and_note)
        except Exception as exc:
            # 2. Logged (and sent to Sentry when it is set up), with the address.
            logger.error(f"Unhandled error on {scope.get('method')} {scope.get('path')}: {exc!r}", exc_info=True)
            try:
                import sentry_sdk
                sentry_sdk.capture_exception(exc)
            except Exception:
                pass
            if started:
                raise
            # 3. A plain 500 the page can show, with CORS headers added outside.
            from fastapi.responses import JSONResponse
            answer = JSONResponse(status_code=500, content={"detail": "Something went wrong on our side. Please try again."})
            await answer(scope, receive, send)


app.add_middleware(_CrashAnswerMiddleware)

# Enable CORS for (React form requests)
# CORSMiddleware MUST be added after FirewallMiddleware to be the outermost layer
# (FastAPI processes middlewares in reverse order of addition)
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
    allow_headers=["*"],
)


# Health check endpoint for monitoring (Railway, Render, DigitalOcean, etc.)
@app.api_route("/health", methods=["GET", "HEAD"])
@app.api_route("/api/health", methods=["GET", "HEAD"]) # Alias for consistency
def health_check():
    """
    Liveness / readiness probe for Railway, Docker HEALTHCHECK, load balancers, etc.

    Returns a small JSON payload containing database type and a "healthy" status.
    Actually executes `SELECT 1` against the database rather than trusting local
    pool metadata, so `database.connected` reflects real connectivity — a stale
    or dropped connection is detected here instead of silently reporting healthy.
    Because this is defined before the heavy startup work, once the startup
    coroutine finishes this endpoint becomes reachable.
    """
    db_connected = False
    db_error = None
    db_type = None
    try:
        db_type = get_db_info().get("type")
        db = SessionLocal()
        try:
            db.execute(text("SELECT 1"))
            db_connected = True
        finally:
            db.close()
    except Exception as e:
        db_error = str(e)

    return {
        "status": "healthy" if db_connected else "unhealthy",
        "timestamp": datetime.now().isoformat(),
        "database": {"type": db_type, "connected": db_connected, **({"error": db_error} if db_error else {})},
        "version": "1.0.0",
    }


@app.get("/api/beta-status")
def get_beta_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Return the current beta / subscription status for the logged-in user,
    augmented with card info when appropriate. Used by the frontend to decide
    which UI elements (paywall, grace period banners, etc.) to show.
    """
    try:
        status = BetaService.get_user_status(current_user)

        if status.get("show_card_info") and current_user.card_last4:
            status["card_info"] = {
                "last4": current_user.card_last4, "brand": current_user.card_brand,
                "exp_month": current_user.card_exp_month, "exp_year": current_user.card_exp_year
            }

        status["is_beta_mode"] = BetaService.is_beta_mode()
        status["is_in_grace_period"] = BetaService.is_in_grace_period(current_user)
        return status
    except Exception as e:
        logger.error(f"Error in /api/beta-status: {e}")
        raise HTTPException(status_code=500, detail=str(e))


pwd_context = CryptContext(schemes=["argon2"], deprecated="auto")

async def run_scheduled_scans():
    """
    Infinite background loop (started via create_task at startup) that sleeps
    15 minutes then runs a full vulnerability/firewall scan using the
    vulnerability_scanner service. Failures are logged but do not crash the loop.
    """
    while True:
        try:
            # Wait 15 minutes between scans
            await asyncio.sleep(15 * 60)
            logger.info("Starting scheduled vulnerability scan...")
            db = SessionLocal()
            try:
                await vulnerability_scanner.run_full_scan(db)
            finally:
                db.close()
        except Exception as e:
            logger.error(f"Scheduled scan failed: {e}")
            await asyncio.sleep(60) # Wait a bit before retrying if it fails


# try creating an admin user if not exists
def create_admin_user(db: Session):
    """
    Idempotent helper that ensures a default administrative user exists.

    Credentials come from environment variables (admin_email, admin_password,
    admin_name) with safe development defaults. The function is called during
    startup; the passed Session is committed and should be closed by the caller.
    """
    admin_email = os.getenv("admin_email", "admin@gmail.com")
    admin_password = os.getenv("admin_password", "admin123")
    password = pwd_context.hash(admin_password)

    try:
        existing_admin = db.query(User).filter(User.email == admin_email).first()
        if existing_admin:
            logger.info("✓ Admin user already exists")
            return

        new_admin = User(
            name=os.getenv("admin_name", "Admin"),
            email=admin_email,
            password=password,
            confirm_password=password,
            is_admin=True
        )
        db.add(new_admin)
        db.commit()
        logger.info(f"✓ Admin user created: {admin_email}")
    except Exception as e:
        logger.error(f"❌ Failed to create admin user: {e}")


# =============================================================================
# SUBSCRIPTION RENEWAL HELPERS
#
# Design rules enforced here:
#   1. Per user, only the MOST RECENT expired subscription is processed.
#      Older expired rows (already superseded) are just marked expired.
#   2. The payment method used for THAT subscription is tried FIRST.
#      The other method is the fallback ONLY if the primary fails.
#   3. Bank transfer subscriptions: cannot auto-renew (no stored token).
#      User is notified and subscription expires.
#   4. A user is NEVER charged by both methods for the same renewal cycle.
# =============================================================================

def _attempt_flutterwave_renewal(user_id: int, plan: str, amount: float, currency: str, plan_tier: str = "pro") -> bool:
    """
    Attempt an off-session renewal charge via Flutterwave using a previously
    stored card token. Returns True only on a confirmed successful charge.
    Creates a fresh Subscriptions row on success and updates the user's status.

    Renews the same plan (plan_tier + plan) at its price today: founding or
    standard by the founding rules (subscriptions/founding.py). `amount` (what
    they paid last time) is only used if that price isn't set up in Stripe.
    """
    try:
        import requests as _req
        import secrets
        from database.pg_connections import SessionLocal
        from database.pg_models import User, Subscriptions
        from decimal import Decimal

        with SessionLocal() as db:
            user = db.query(User).filter(User.id == user_id).first()
            if not user or not getattr(user, "flutterwave_card_token", None):
                logger.info("[flw-renewal] no token for user %s — skipped", user_id)
                return False
            # Never without their say-so (subscriptions/card_consent.py).
            if not getattr(user, "auto_renew", False):
                logger.info("[flw-renewal] user %s didn't agree to automatic renewal — not charged", user_id)
                return False

            secret_key = os.getenv("NEXT_PUBLIC_FLUTTERWAVE_SECRET_KEY", "")
            if not secret_key:
                logger.error("[flw-renewal] FLUTTERWAVE_SECRET_KEY not set")
                return False

            from subscriptions import founding
            from subscriptions.plan_prices import get_plan_price
            price_type = founding.price_type_for(db, user, plan)
            plan_price = get_plan_price(plan_tier, plan, currency, price_type)
            if plan_price is not None:
                amount = float(plan_price)
            else:
                # Never charge an old amount (that is how a card got charged a
                # price that no longer exists). No current price = no charge;
                # the plan ends and the customer renews by hand.
                logger.error(
                    "[flw-renewal] no %s price set for %s/%s/%s; NOT charging user %s (last amount was %s)",
                    price_type, plan_tier, plan, currency, user_id, amount,
                )
                return False

            tx_ref = f"LAVOO-RENEW-{plan.upper()}-{int(datetime.now(timezone.utc).timestamp())}-{secrets.token_hex(3).upper()}"
            parts = (user.name or "Customer Name").split()

            # Gross up the charge by Flutterwave's own processing fee + VAT
            # (NGN only — the same reasoning as the initial-checkout path in
            # subscriptions/flutterwave.py) so the card on file absorbs the
            # fee and the full `amount` (the real plan price) is what's left
            # for the referrer/Lavoo split. new_sub.amount below still uses
            # the original `amount` param, not this inflated charge — a
            # renewal has no frontend checkout round-trip to echo a base
            # amount back through meta, so it's simply kept as a local
            # variable instead.
            charge_amount = amount
            if currency == "NGN":
                from subscriptions.flutterwave_split import get_flutterwave_processing_fee
                fee = get_flutterwave_processing_fee(Decimal(str(amount)), currency, "card")
                if fee is not None:
                    charge_amount = float(Decimal(str(amount)) + fee)

            payload = {
                "token": user.flutterwave_card_token,
                "currency": currency,
                "country": "NG",
                "amount": charge_amount,
                "email": user.email,
                "first_name": parts[0],
                "last_name": parts[-1] if len(parts) > 1 else ".",
                "tx_ref": tx_ref,
                "narration": f"Lavoo {plan.title()} Subscription Renewal",
            }
            # This is server-initiated (no separate frontend checkout for a
            # renewal), so — unlike the initial-payment path in
            # subscriptions/flutterwave.py, which reads back what the
            # frontend's checkout config actually did via meta — this
            # function decides the split itself, right here, in the same
            # payload it charges.
            from subscriptions.flutterwave_split import (
                build_split_config,
                get_split_config_for_referred_user,
            )
            split_config = get_split_config_for_referred_user(user_id, db, billing_period=plan)
            if split_config:
                payload["subaccounts"] = [
                    build_split_config(split_config["subaccount_id"], split_config["main_account_charge_percentage"])
                ]
            headers = {
                "Authorization": f"Bearer {secret_key}",
                "Content-Type": "application/json",
            }
            resp = _req.post(
                "https://api.flutterwave.com/v3/charges?type=token",
                json=payload, headers=headers, timeout=30
            )
            logger.info("[flw-renewal] charge response status=%s body=%s",
                        resp.status_code, resp.text[:300])

            if resp.status_code == 200:
                data = resp.json()
                charge = data.get("data", {})
                if data.get("status") == "success" and charge.get("status") in ("successful", "completed"):
                    start = datetime.now(timezone.utc)
                    end = start + timedelta(days=PLAN_DURATION_MAP.get(plan, 30))
                    new_sub = Subscriptions(
                        user_id=user_id,
                        tx_ref=tx_ref,
                        transaction_id=str(charge.get("id", "")),
                        amount=Decimal(str(amount)),
                        payment_provider="Flutterwave",
                        currency=currency,
                        subscription_plan=plan,
                        status="successful",
                        subscription_status="active",
                        start_date=start,
                        end_date=end,
                    )
                    db.add(new_sub)
                    db.flush()
                    founding.record_payment(db, user, new_sub, plan_tier, price_type)
                    user.subscription_status = "active"
                    user.subscription_plan = plan
                    db.commit()
                    db.refresh(new_sub)

                    # Renewals never created a Commission at all before this
                    # (only the initial Flutterwave payment did, via
                    # subscriptions/flutterwave.py) — referrers were earning
                    # nothing on a referred user's recurring months. Fixed
                    # here rather than left as a separate task since a split
                    # renewal charge with no matching Commission row would
                    # itself be a correctness gap in the earnings history.
                    # The payment is already committed above. The commission
                    # (and any payout it sent, and the subscriber's chops) is
                    # saved by its own commit here: without it, leaving the
                    # `with SessionLocal()` block rolled it all back, while a
                    # transfer to the referrer had already really been sent.
                    try:
                        from subscriptions.commission_service import CommissionService
                        CommissionService.calculate_commission(
                            subscription=new_sub, db=db, already_settled=bool(split_config)
                        )
                        db.commit()
                    except Exception as comm_exc:
                        db.rollback()
                        logger.error("[flw-renewal] commission calc failed for user %s: %s", user_id, comm_exc, exc_info=True)

                    logger.info("[flw-renewal] ✅ renewed user %s plan=%s tx=%s split=%s", user_id, plan, tx_ref, bool(split_config))
                    return True
                logger.warning("[flw-renewal] charge not successful: %s", data.get("message"))
    except Exception as exc:
        logger.error("[flw-renewal] error for user %s: %s", user_id, exc, exc_info=True)
    return False


# Plan duration map reused by both renewal functions
PLAN_DURATION_MAP = {"monthly": 30, "quarterly": 90, "yearly": 365}


def _attempt_stripe_renewal(user_id: int, plan_type: str, plan_tier: str = "pro", currency: str = "") -> bool:
    """
    Attempt an off-session Stripe Subscription.create using the customer's
    saved payment method. On success a local Subscriptions record is also
    written via the shared _create_active_subscription_record helper.
    """
    try:
        import stripe as _stripe
        import os
        from database.pg_connections import SessionLocal
        from database.pg_models import User

        _stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
        with SessionLocal() as db:
            user = db.query(User).filter(User.id == user_id).first()
            if not user or not user.stripe_customer_id or not user.stripe_payment_method_id:
                return False
            # Never without their say-so (subscriptions/card_consent.py).
            if not getattr(user, "auto_renew", False):
                logger.info("[renewal] user %s didn't agree to automatic renewal — not charged", user_id)
                return False

            from subscriptions.stripe import get_stripe_price_id, get_amount_from_stripe_price, _create_active_subscription_record
            # Renew on the same plan (Pro or Premium) AND currency they were on.
            # Stripe won't put one customer on two currencies, so guessing
            # GBP for a USD/NGN subscriber made the renewal fail (or bill in
            # the wrong currency if their card allowed it).
            # Founding or standard price, by the founding rules
            # (subscriptions/founding.py).
            from subscriptions import founding
            price_type = founding.price_type_for(db, user, plan_type)
            price_id = get_stripe_price_id(plan_type, currency, plan_tier, price_type) if currency else ""
            if not price_id:
                price_id = (
                    get_stripe_price_id(plan_type, "GBP", plan_tier, price_type)
                    or get_stripe_price_id(plan_type, "USD", plan_tier, price_type)
                )
            if not price_id:
                logger.warning("[renewal] no price_id for plan=%s user=%s", plan_type, user_id)
                return False

            try:
                _stripe.PaymentMethod.attach(user.stripe_payment_method_id, customer=user.stripe_customer_id)
            except Exception:
                pass  # already attached

            sub = _stripe.Subscription.create(
                customer=user.stripe_customer_id,
                items=[{"price": price_id}],
                default_payment_method=user.stripe_payment_method_id,
                expand=["latest_invoice.payment_intent"],
                metadata={"user_id": str(user_id), "plan_type": plan_type, "plan_tier": plan_tier,
                          "price_type": price_type, "source": "auto_renewal"},
            )
            if sub.get("status") in ("active", "trialing"):
                amount = get_amount_from_stripe_price(price_id)
                _create_active_subscription_record(db, user, sub, plan_type, amount, tx_ref_prefix="RENEW")
                logger.info("[renewal] ✅ renewed user %s plan=%s", user_id, plan_type)
                return True
            logger.warning("[renewal] Stripe status=%s for user %s", sub.get("status"), user_id)
    except Exception as exc:
        logger.error("[renewal] failed for user %s: %s", user_id, exc, exc_info=True)
    return False


async def run_subscription_expiry_job():
    """
    Background job — runs once at startup then every 24 h.

    For each expired Stripe subscription that has a saved payment method,
    attempts an automatic renewal off-session.  If renewal succeeds the sub
    stays active.  If renewal fails (or no Stripe card), the sub is expired
    and the user's status is set to Free.

    Covers users who haven't logged in — complementing the lazy per-request
    sync in sync_user_subscription().

    Per-user deduplication: only the MOST RECENT expired sub per user drives
    the renewal decision.  Older superseded rows are silently marked expired.
    """
    # Wait before the first run so we don't block the startup event handler
    await asyncio.sleep(60)

    while True:
        try:
            from database.pg_connections import SessionLocal
            from database.pg_models import User, Subscriptions
            from datetime import timezone as _tz
            from api.services.notification_service import NotificationService
            # First: anyone who didn't agree to automatic renewal has their
            # saved card forgotten and their Stripe subscriptions set not to
            # renew by themselves (subscriptions/card_consent.py).
            consent_db = SessionLocal()
            try:
                from subscriptions.card_consent import stop_old_price_renewals, sweep_unconsented
                sweep_unconsented(consent_db)
                # Stripe renews at the price ON the subscription: stop any on a price no longer sold (e.g. old $1).
                stop_old_price_renewals(consent_db)
            except Exception as exc:
                logger.error("[subscription-expiry-job] card consent sweep error: %s", exc, exc_info=True)
                consent_db.rollback()
            finally:
                consent_db.close()
            db = SessionLocal()
            try:
                now = datetime.now(_tz.utc)
                active_statuses = ('active', 'completed', 'paid', 'successful', 'succeeded')
                # subscription_status != 'Free' is what makes this scan only
                # pick up rows this job hasn't already processed — status
                # (the original payment-success record) is deliberately
                # never changed by this job (see below), so it can't be
                # used to tell "already handled" apart from "still needs
                # handling" the way it used to.
                all_expired = db.query(Subscriptions).filter(
                    Subscriptions.end_date < now,
                    Subscriptions.status.in_(active_statuses),
                    Subscriptions.subscription_status != 'Free',
                ).order_by(Subscriptions.user_id, Subscriptions.end_date.desc()).all()

                # Deduplicate: keep only the most-recent expired sub per user.
                # Older rows for the same user are already superseded — just mark
                # them expired without attempting another charge.
                latest_per_user: dict[int, Subscriptions] = {}
                older_subs: list[Subscriptions] = []
                for sub in all_expired:
                    if sub.user_id not in latest_per_user:
                        latest_per_user[sub.user_id] = sub
                    else:
                        older_subs.append(sub)

                # Silently expire older superseded rows. Only
                # subscription_status (the LIFECYCLE field) changes —
                # Subscriptions.status is "Original payment status" (see
                # that column's own comment on the model): a payment that
                # succeeded stays recorded as succeeded forever, same as a
                # bank statement entry doesn't un-happen when an account
                # later closes. Overwriting it to 'expired' here used to
                # permanently erase that this row ever represented real
                # revenue, which silently corrupted every revenue query
                # that filters on payment-success status the moment ANY
                # subscription's period lapsed (confirmed: this alone
                # explained a real account's "Subscription Revenue"
                # reading negative on the admin Revenue page).
                for sub in older_subs:
                    sub.subscription_status = 'Free'

                renewed = 0
                expired_count = 0
                affected_users: set[int] = set()
                # Partners on their free 6 months of Premium
                # (subscriptions/partner_service.py): not charged for a
                # renewal and not moved to Free until it ends.
                # Premium-forever accounts (subscriptions/lifetime_premium.py)
                # are skipped the same way, for good.
                from subscriptions.lifetime_premium import lifetime_premium_user_ids
                from subscriptions.partner_service import partner_premium_user_ids
                on_partner_premium = partner_premium_user_ids(db, now) | lifetime_premium_user_ids(db)

                for user_id, sub in latest_per_user.items():
                    # Yield to the event loop between users to prevent blocking health checks
                    await asyncio.sleep(0.1)
                    if user_id in on_partner_premium:
                        continue

                    user = db.query(User).filter(User.id == user_id).first()
                    plan = sub.subscription_plan or "monthly"
                    provider = (sub.payment_provider or "").lower()
                    amount = float(sub.amount or 0)
                    currency = sub.currency or "NGN"

                    has_stripe = bool(user and user.stripe_customer_id and user.stripe_payment_method_id)
                    has_flw_token = bool(user and getattr(user, "flutterwave_card_token", None))
                    is_bank_transfer = (provider == "flutterwave" and not has_flw_token)
                    # Only customers who ticked "Save my card and renew
                    # automatically" are ever charged without them
                    # (subscriptions/card_consent.py). Everyone else's plan
                    # simply ends, and they are told how to renew.
                    agreed_to_renewal = bool(user and getattr(user, "auto_renew", False))

                    # ── No consent, or bank transfer: never charged, plan ends ────────
                    if is_bank_transfer or not agreed_to_renewal:
                        logger.info(
                            "[expiry-job] user %s: no automatic renewal (%s); plan ends, notifying",
                            user_id, "bank transfer" if is_bank_transfer else "card not saved",
                        )
                        if user:
                            NotificationService.create_notification(
                                db=db, user_id=user_id,
                                type="subscription_expired",
                                title="Your subscription has expired",
                                message=(
                                    "Your subscription period has ended. "
                                    "Please make a new payment to continue using Lavoo."
                                ),
                                link="/dashboard/upgrade",
                            )
                        # See the older_subs loop above for why status
                        # (the immutable original-payment-success record)
                        # is never overwritten here, only
                        # subscription_status (the lifecycle field).
                        sub.subscription_status = 'Free'
                        affected_users.add(user_id)
                        expired_count += 1
                        continue

                    # ── Build ordered renewal strategy from the original provider ────
                    # Primary = the method the user originally paid with.
                    # Fallback = the other method, only if both tokens are on file.
                    # This guarantees ONE charge attempt per cycle.
                    if provider == "stripe":
                        strategy = (
                            [("stripe", {})] +
                            ([("flutterwave", {"amount": amount, "currency": currency})] if has_flw_token and amount > 0 else [])
                        )
                    else:  # flutterwave card
                        strategy = (
                            ([("flutterwave", {"amount": amount, "currency": currency})] if has_flw_token and amount > 0 else []) +
                            ([("stripe", {})] if has_stripe else [])
                        )

                    # Renew the plan that just ended: Pro or Premium as saved on
                    # the payment (older rows: worked out from the amount paid).
                    from subscriptions.plan_prices import resolve_tier
                    tier = getattr(sub, "plan_tier", None) or resolve_tier(amount, currency, plan) or "pro"

                    success = False
                    for method, kwargs in strategy:
                        if method == "stripe":
                            success = _attempt_stripe_renewal(user_id, plan, tier, currency)
                        elif method == "flutterwave":
                            success = _attempt_flutterwave_renewal(user_id, plan, kwargs["amount"], kwargs["currency"], tier)
                        if success:
                            logger.info("[expiry-job] ✅ renewed user %s via %s plan=%s", user_id, method, plan)
                            renewed += 1
                            break
                        logger.warning("[expiry-job] %s renewal failed for user %s — trying fallback", method, user_id)

                    if not success:
                        # See the older_subs loop above for why status is
                        # left untouched here.
                        sub.subscription_status = 'Free'
                        affected_users.add(user_id)
                        expired_count += 1
                        if user:
                            NotificationService.create_notification(
                                db=db, user_id=user_id,
                                type="subscription_expired",
                                title="Subscription renewal failed",
                                message=(
                                    "We were unable to renew your subscription automatically. "
                                    "Please update your payment method to continue."
                                ),
                                link="/dashboard/upgrade",
                            )

                if affected_users:
                    db.query(User).filter(User.id.in_(affected_users)).update(
                        {"subscription_status": "Free", "subscription_plan": None},
                        synchronize_session=False,
                    )
                db.commit()
                logger.info(
                    "[subscription-expiry-job] processed=%d renewed=%d expired=%d "
                    "users_downgraded=%d older_cleaned=%d",
                    len(latest_per_user), renewed, expired_count,
                    len(affected_users), len(older_subs),
                )
            except Exception as exc:
                logger.error("[subscription-expiry-job] error: %s", exc, exc_info=True)
                db.rollback()
            finally:
                db.close()

            # Partners whose free 6 months of Premium have ended go back to
            # what they actually pay for, or Free.
            partner_db = SessionLocal()
            try:
                from subscriptions.partner_service import end_expired_partner_premium
                end_expired_partner_premium(partner_db)
            except Exception as exc:
                logger.error("[subscription-expiry-job] partner premium error: %s", exc, exc_info=True)
                partner_db.rollback()
            finally:
                partner_db.close()

            # Move founding members' Stripe subscriptions to the standard
            # price once it's due (subscriptions/founding.py). Normally done
            # after each payment; this catches anything a webhook missed.
            sweep_db = SessionLocal()
            try:
                from subscriptions.founding import sweep_founding_subscriptions
                await asyncio.to_thread(sweep_founding_subscriptions, sweep_db)
            except Exception as exc:
                logger.error("[subscription-expiry-job] founding sweep error: %s", exc, exc_info=True)
            finally:
                sweep_db.close()
        except Exception as outer:
            logger.error("[subscription-expiry-job] outer error: %s", outer)
        await asyncio.sleep(24 * 60 * 60)


async def run_new_alert_notifications_job():
    """
    Runs every 5 minutes. Finds alerts inserted by the crawler cron job
    since the last check and fans out in-app notifications to all active
    subscribers. The admin-endpoint path already fires fan-out immediately;
    this job covers the cron-job insertion path where no HTTP handler runs.
    """
    from datetime import timezone as _tz
    _last_checked = datetime.now(_tz.utc)  # start from now; don't re-notify old alerts
    while True:
        await asyncio.sleep(5 * 60)  # wait 5 minutes before first poll
        try:
            from database.pg_connections import SessionLocal
            from database.pg_models import Alert, User
            from api.services.notification_service import NotificationService

            now = datetime.now(_tz.utc)
            with SessionLocal() as db:
                new_alerts = db.query(Alert).filter(
                    Alert.is_active == True,
                    Alert.created_at >= _last_checked,
                    Alert.created_at < now,
                ).all()

                if new_alerts:
                    subscriber_ids = [
                        row[0]
                        for row in db.query(User.id).filter(
                            User.is_active == True,
                            User.subscription_status == "active",
                        ).all()
                    ]
                    for alert in new_alerts:
                        short = (alert.why_act_now[:97] + "…") if len(alert.why_act_now or "") > 100 else (alert.why_act_now or "")
                        for uid in subscriber_ids:
                            NotificationService.create_notification(
                                db=db,
                                user_id=uid,
                                type="new_alert",
                                title=f"🆕 {alert.title}",
                                message=short,
                                link="/dashboard/opportunity-alerts",
                            )
                    logger.info(
                        "[alert-notify-job] fanned out %d new alerts to %d subscribers",
                        len(new_alerts), len(subscriber_ids)
                    )
            _last_checked = now
        except Exception as exc:
            logger.error("[alert-notify-job] error: %s", exc, exc_info=True)


async def run_scheduled_reflections_job():
    """
    Runs every 5 minutes in the background inside FastAPI.
    Processes completed mission notes for users who opted in ('show_mission_comments_in_community'),
    synthesizes catching single-sentence Reflections, and awards +50 Chops.
    Zero external cron deployment needed!
    """
    while True:
        await asyncio.sleep(5 * 60)
        try:
            from database.pg_connections import SessionLocal
            from api.routes.community.community import cron_process_pending_reflections
            with SessionLocal() as db:
                await cron_process_pending_reflections(db=db)
        except Exception as exc:
            logger.error("[reflections-job] error: %s", exc)


async def run_clarity_teacher_job():
    """
    Runs every 3 hours. The LLM checks up to 20 of the micromodel's least
    certain decisions and saves its answers as new examples to learn from
    (see decision_engine/clarity_teacher.py).

    The wait is worked out from the last run stored in the database, not
    from when this server started, so a restart or redeploy doesn't push
    the next run back (before, a redeploy within 6 hours meant no run).
    """
    from datetime import datetime, timedelta, timezone
    from decision_engine import clarity_teacher
    from database.pg_connections import SessionLocal
    # 0. Tell the admin page this server's scheduler is running.
    clarity_teacher.scheduler_started_at = datetime.now(timezone.utc)
    while True:
        # 1. How long until the next run is due (from the last run in the DB).
        try:
            with SessionLocal() as db:
                wait = clarity_teacher.seconds_until_next_run(db)
        except Exception as exc:
            clarity_teacher.last_job_error = f"Couldn't read the last run time from the database: {exc}"
            logger.error("[clarity-teacher-job] %s", clarity_teacher.last_job_error)
            wait = clarity_teacher.RUN_EVERY_SECONDS
        # 2. Shown on the admin Micromodel page as "next run".
        clarity_teacher.next_scheduled_run_at = datetime.now(timezone.utc) + timedelta(seconds=wait)
        await asyncio.sleep(wait)
        # 3. Run, unless a run (e.g. "Run now") happened while we waited.
        try:
            with SessionLocal() as db:
                if clarity_teacher.seconds_until_next_run(db) > clarity_teacher.MIN_FIRST_WAIT_SECONDS:
                    continue
                result = await clarity_teacher.run_teacher_batch(db, limit=20, trigger="scheduled")
            clarity_teacher.last_job_error = None
            logger.info("[clarity-teacher-job] %s", result)
        except Exception as exc:
            # 4. Keep the exact reason for the admin page, then try again next time.
            clarity_teacher.last_job_error = str(exc)[:500]
            logger.error("[clarity-teacher-job] error: %s", exc)


async def run_micromodel_exam_job():
    """
    The micromodel's weekly exam (decision_engine/micromodel_exam.py): it
    answers the exam questions an admin wrote, and the result shows whether
    it is getting smarter. Looks every 6 hours whether a week has passed,
    so a restart doesn't skip a week. No LLM calls.
    """
    from decision_engine.micromodel_exam import exam_is_due, run_exam
    from database.pg_connections import SessionLocal
    # 1. Let the server start first (the embedding model loads).
    await asyncio.sleep(600)
    while True:
        # 2. Take the exam if there are questions and a week has passed.
        try:
            with SessionLocal() as db:
                if exam_is_due(db):
                    logger.info("[exam-job] %s", run_exam(db, trigger="weekly"))
        except Exception as exc:
            logger.error("[exam-job] error: %s", exc)
        # 3. Look again in 6 hours.
        await asyncio.sleep(6 * 3600)


async def run_guest_checkup_cleanup_job():
    """
    Daily: delete ad checkups (decision_engine/guest_checkup.py) that nobody
    claimed by signing up within 7 days, with their ownerless analyses.
    """
    from decision_engine.guest_checkup import delete_unclaimed
    from database.pg_connections import SessionLocal
    # 1. Let the server start first.
    await asyncio.sleep(900)
    while True:
        # 2. Delete the old unclaimed ones.
        try:
            with SessionLocal() as db:
                deleted = delete_unclaimed(db)
                if deleted:
                    logger.info("[guest-checkup-cleanup] deleted %s unclaimed checkup(s)", deleted)
        except Exception as exc:
            logger.error("[guest-checkup-cleanup] error: %s", exc)
        # 3. Again tomorrow.
        await asyncio.sleep(24 * 3600)


async def run_stuck_checkups_job():
    """
    Every 15 minutes: finish checkups left at 'started' for over 30 minutes
    (a server restart mid-run, or an outcome that couldn't be saved), so the
    user gets the checkup back and Engine Health counts it correctly.
    """
    from database.pg_connections import SessionLocal
    from decision_engine.checkup_limits import close_stuck_checkups
    from decision_engine.guest_checkup import close_stuck
    # 1. Let the server start first.
    await asyncio.sleep(60)
    while True:
        # 2. Account checkups, then ad check-ups.
        try:
            with SessionLocal() as db:
                counts = close_stuck_checkups(db)
                guests = close_stuck(db)
                if counts["completed"] or counts["failed"] or guests:
                    logger.info("[stuck-checkups] closed %s, ad check-ups failed %s", counts, guests)
        except Exception as exc:
            logger.error("[stuck-checkups] error: %s", exc)
        # 3. Again in 15 minutes.
        await asyncio.sleep(15 * 60)


async def run_tool_discovery_job():
    """
    Runs every hour. Looks up tool names analyses suggested that the
    catalog doesn't have and are still pending, or failed and are under
    the retry limit, and adds them to ai_tools (decision_engine/tool_discovery.py).
    Most names are handled straight after their analysis; this catches
    the rest (a restart mid-lookup, a website that was down).
    """
    from decision_engine.tool_discovery import process_pending
    from database.pg_connections import SessionLocal
    # 1. Give the server time to start before the first pass.
    await asyncio.sleep(300)
    while True:
        # 2. Up to 10 names per pass; nothing to do costs one small query.
        try:
            with SessionLocal() as db:
                result = await process_pending(db, limit=10)
            if result.get("looked_up"):
                logger.info("[tool-discovery-job] %s", result)
        except Exception as exc:
            logger.error("[tool-discovery-job] error: %s", exc)
        # 3. Again in an hour.
        await asyncio.sleep(3600)


async def run_scheduled_voo_bot_job():
    """
    Runs every 60 seconds in the background inside FastAPI.
    Checks for question discussions where voo_status == 'scheduled' and voo_scheduled_for <= now.
    Generates intelligent follow-up via Voo and posts as Voo (System Bot).
    """
    await asyncio.sleep(12)
    try:
        from database.pg_connections import SessionLocal
        from api.routes.community.community import recover_missing_voo_summaries, recover_skipped_voo_posts
        raw_ids = os.getenv("VOO_RECOVERY_POST_IDS", "244")
        target_ids = [int(tok.strip()) for tok in raw_ids.split(",") if tok.strip().isdigit()]
        if target_ids:
            with SessionLocal() as db:
                recovered = await recover_skipped_voo_posts(db=db, post_ids=target_ids)
                if recovered:
                    logger.info("[voo-bot-job] Startup recovery posted Voo's Angle for posts: %s", recovered)
        raw_sum_ids = os.getenv("VOO_SUMMARY_RECOVERY_POST_IDS", "246,239")
        sum_target_ids = [int(tok.strip()) for tok in raw_sum_ids.split(",") if tok.strip().isdigit()]
        if sum_target_ids:
            with SessionLocal() as db:
                recovered_sum = await recover_missing_voo_summaries(db=db, post_ids=sum_target_ids)
                if recovered_sum:
                    logger.info("[voo-bot-job] Startup recovery generated Voo's Summary for posts: %s", recovered_sum)
    except Exception as exc:
        logger.warning("[voo-bot-job] Startup recovery check error: %s", exc)

    while True:
        await asyncio.sleep(60)
        try:
            from database.pg_connections import SessionLocal
            from api.routes.community.community import cron_process_pending_voo_replies
            with SessionLocal() as db:
                await cron_process_pending_voo_replies(db=db)
        except Exception as exc:
            logger.error("[voo-bot-job] error: %s", exc)


def _run_weekly_buildroom_insight_once():
    """Ensure the current ISO week's Build Room sidebar insight exists in DB (idempotent)."""
    from database.pg_connections import SessionLocal
    from decision_engine.build_room_weekly_insight import get_or_generate_weekly_insight

    with SessionLocal() as db:
        return get_or_generate_weekly_insight(
            db=db,
            force_refresh=False,
            background_tasks=None,
            read_only_if_missing=False,
        )


async def run_weekly_buildroom_insight_job():
    """
    Runs 45s after startup and then every 6 hours inside FastAPI.
    Idempotent per ISO week: uses NVIDIA NIM to generate Monday's Build Room insight
    proactively so no extra external cron job is required.
    """
    await asyncio.sleep(45)
    while True:
        try:
            result = await asyncio.to_thread(_run_weekly_buildroom_insight_once)
            logger.info(
                "[weekly-buildroom-job] week=%s source=%s cached=%s",
                (result or {}).get("week_key"),
                (result or {}).get("source"),
                (result or {}).get("cached"),
            )
        except Exception as exc:
            logger.error("[weekly-buildroom-job] error: %s", exc)
        await asyncio.sleep(6 * 60 * 60)


async def run_flutterwave_payout_reconcile_job():
    """
    Runs every 2 minutes. A Flutterwave transfer being accepted doesn't mean
    it succeeded (it can still fail — e.g. insufficient wallet balance), and
    when Flutterwave's webhook doesn't reach us the payout would sit at
    'processing' — and its commission at 'auto_settled' — forever. This asks
    Flutterwave directly and syncs our records to the real outcome.
    """
    from fastapi import BackgroundTasks
    while True:
        await asyncio.sleep(2 * 60)
        try:
            from database.pg_connections import SessionLocal
            from subscriptions.payout_service import PayoutService
            bg = BackgroundTasks()
            with SessionLocal() as db:
                counts = await asyncio.to_thread(PayoutService.reconcile_flutterwave_payouts, db, bg)
            logger.info("[flw-reconcile-job] %s", counts)
            await bg()
        except Exception as exc:
            logger.error("[flw-reconcile-job] error: %s", exc)


async def run_flutterwave_balance_monitor_job():
    """
    Runs every 10 minutes. Reads Lavoo's real Flutterwave NGN balance,
    records a PlatformBalanceSnapshot (so the admin Revenue page has a
    live number + trend instead of nothing), and emails the admin alert
    address the moment it drops below either a safety floor
    (FLUTTERWAVE_MIN_BALANCE_NGN) or what's already owed in pending/
    processing Flutterwave payouts — whichever is higher — so a low
    wallet is caught before it causes Builder Bonus payouts to fail,
    not after.
    """
    from fastapi import BackgroundTasks
    while True:
        await asyncio.sleep(10 * 60)
        try:
            from database.pg_connections import SessionLocal
            from subscriptions.payout_service import PayoutService
            bg = BackgroundTasks()
            with SessionLocal() as db:
                result = await asyncio.to_thread(PayoutService.check_flutterwave_balance, db, bg)
            logger.info("[flw-balance-job] %s", result)
            await bg()
        except Exception as exc:
            logger.error("[flw-balance-job] error: %s", exc)


async def run_stripe_balance_monitor_job():
    """
    Runs every 10 minutes. The Stripe-side counterpart to
    run_flutterwave_balance_monitor_job above — records a
    PlatformBalanceSnapshot per currency Lavoo actually sends Stripe
    payouts in (USD, GBP) so the admin Revenue page shows a live Stripe
    balance the same way it already shows Flutterwave's, and alerts the
    admin the moment either drops below what's already owed.
    """
    from fastapi import BackgroundTasks
    while True:
        await asyncio.sleep(10 * 60)
        try:
            from database.pg_connections import SessionLocal
            from subscriptions.payout_service import PayoutService
            bg = BackgroundTasks()
            with SessionLocal() as db:
                for ccy in ("USD", "GBP"):
                    result = await asyncio.to_thread(PayoutService.check_stripe_balance, db, bg, ccy)
                    logger.info("[stripe-balance-job] %s %s", ccy, result)
            await bg()
        except Exception as exc:
            logger.error("[stripe-balance-job] error: %s", exc)


async def run_payout_integrity_check_job():
    """
    Runs every 15 minutes. Answers "is the payout system actually working
    right now" by directly checking the same tables every payout job
    writes to — see PayoutService.check_payout_system_integrity for the
    exact checks. Alerts the admin on the transition into trouble (status
    changes away from 'healthy'), and again at most once every 6 hours
    while it stays unhealthy, instead of emailing every single cycle.
    """
    from datetime import timedelta
    from fastapi import BackgroundTasks
    while True:
        await asyncio.sleep(15 * 60)
        try:
            from database.pg_connections import SessionLocal
            from subscriptions.payout_service import PayoutService
            bg = BackgroundTasks()
            with SessionLocal() as db:
                result = await asyncio.to_thread(PayoutService.check_payout_system_integrity, db)
            logger.info("[payout-integrity-job] status=%s checks=%s", result["status"], result["checks"])
            # Kept for the admin Engine Health page, which shows the latest
            # result without calling Stripe and Flutterwave again.
            PayoutService._last_integrity_result = result

            if result["status"] != "healthy":
                now = datetime.now(timezone.utc)
                became_unhealthy = PayoutService._last_integrity_status == "healthy"
                last_alert = PayoutService._last_integrity_alert
                due_for_reminder = last_alert is None or (now - last_alert) > timedelta(hours=6)
                if became_unhealthy or due_for_reminder:
                    problems = "\n".join(
                        f"- [{c['status'].upper()}] {c['name']}: {c['detail']}"
                        for c in result["checks"] if c["status"] != "ok"
                    )
                    PayoutService._queue_admin_alert(
                        bg,
                        subject=f"⚠️ Payout system integrity check: {result['status']}",
                        body=f"The payout system health check found real problems:\n\n{problems}\n\nSee the admin Revenue page for full detail.",
                    )
                    PayoutService._last_integrity_alert = now
            PayoutService._last_integrity_status = result["status"]
            await bg()
        except Exception as exc:
            logger.error("[payout-integrity-job] error: %s", exc)


async def run_stripe_commission_settlement_job():
    """
    Runs every 10 minutes. Pays commissions that are waiting to go out through
    Stripe Connect (a foreign referrer whose referred user paid via
    Flutterwave/NGN) — typically because the platform's Stripe balance was
    empty when the commission was earned. It checks the balance before creating
    anything, so an unfunded cycle sends nothing and leaves no failed rows
    behind; the commission is paid automatically on the first cycle after the
    balance is topped up or pending funds settle.
    """
    while True:
        await asyncio.sleep(10 * 60)
        try:
            from database.pg_connections import SessionLocal
            from subscriptions.commission_service import CommissionService
            with SessionLocal() as db:
                counts = await asyncio.to_thread(CommissionService.settle_pending_stripe_commissions, db)
            if counts["checked"]:
                logger.info("[stripe-settle-job] %s", counts)
        except Exception as exc:
            logger.error("[stripe-settle-job] error: %s", exc)


async def run_flutterwave_commission_settlement_job():
    """
    Runs every 10 minutes. The Flutterwave-side counterpart to
    run_stripe_commission_settlement_job above — pays commissions waiting to
    go out through a referrer's Flutterwave bank account (typically a
    USD/GBP commission converted to NGN via live FX rate), usually because
    the platform's Flutterwave wallet was empty when the commission was
    earned. Checks the balance before creating anything, so an unfunded
    cycle sends nothing and leaves no failed rows behind.
    """
    while True:
        await asyncio.sleep(10 * 60)
        try:
            from database.pg_connections import SessionLocal
            from subscriptions.commission_service import CommissionService
            with SessionLocal() as db:
                counts = await asyncio.to_thread(CommissionService.settle_pending_flutterwave_commissions, db)
            if counts["checked"]:
                logger.info("[flutterwave-settle-job] %s", counts)
        except Exception as exc:
            logger.error("[flutterwave-settle-job] error: %s", exc)


async def run_stripe_payout_reconcile_job():
    """
    Runs every 30 minutes, and checks two separate things against Stripe:
    1. Has any transfer we sent to a referrer been reversed
       (PayoutService.reconcile_stripe_payouts)?
    2. Has Stripe since paid a referrer's own Stripe balance out to their
       real bank account (PayoutService.reconcile_stripe_bank_settlements)?
       This is a fallback for the payout.paid webhook (stripe_connect.py),
       which normally handles this the moment it happens.
    """
    from fastapi import BackgroundTasks
    while True:
        await asyncio.sleep(30 * 60)
        try:
            from database.pg_connections import SessionLocal
            from subscriptions.payout_service import PayoutService
            bg = BackgroundTasks()
            with SessionLocal() as db:
                counts = await asyncio.to_thread(PayoutService.reconcile_stripe_payouts, db, bg)
                settle_counts = await asyncio.to_thread(PayoutService.reconcile_stripe_bank_settlements, db, bg)
            if counts["checked"]:
                logger.info("[stripe-reconcile-job] %s", counts)
            if settle_counts["accounts_checked"]:
                logger.info("[stripe-bank-settle-job] %s", settle_counts)
            await bg()
        except Exception as exc:
            logger.error("[stripe-reconcile-job] error: %s", exc)


def run_heavy_schema_migrations():
    """
    Background task that performs all non-critical, potentially slow schema
    evolution, table creation, index creation, and data back-filling.

    Executed via asyncio.create_task() from startup_event *after* the fast-path
    init (init_db + admin + cache) has completed. This guarantees that uvicorn
    reaches "Application startup complete" and the /health endpoint responds
    quickly even when there are many ALTER/CREATE/UPDATE statements or a large
    security_setup.sql file.

    All statements are written to be idempotent (CREATE TABLE IF NOT EXISTS,
    ALTER ... ADD COLUMN IF NOT EXISTS, etc.) so it is safe to run while the
    rest of the application is already serving traffic.
    """
    logger.info("Starting background schema migrations & index builds...")

    # Ensure admin exists (moved here from startup_event to prevent blocking the event loop)
    admin_db = SessionLocal()
    try:
        create_admin_user(admin_db)
    except Exception as e:
        logger.error(f"Failed to create admin user in background: {e}")
    finally:
        admin_db.close()

    # --- Auto-migration for users/reviews/payouts/subscriptions columns (was first big block) ---
    db = SessionLocal()
    try:
        try:
            db.execute(text("""
                ALTER TABLE users
                ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE,
                ADD COLUMN IF NOT EXISTS department VARCHAR(100),
                ADD COLUMN IF NOT EXISTS location VARCHAR(100),
                ADD COLUMN IF NOT EXISTS bio TEXT,
                ADD COLUMN IF NOT EXISTS two_factor_enabled BOOLEAN DEFAULT FALSE,
                ADD COLUMN IF NOT EXISTS email_notifications BOOLEAN DEFAULT TRUE,
                ADD COLUMN IF NOT EXISTS company_name VARCHAR(255),
                ADD COLUMN IF NOT EXISTS industry VARCHAR(100),
                ADD COLUMN IF NOT EXISTS avatar_url TEXT;
            """))

            db.execute(text("ALTER TABLE reviews ADD COLUMN IF NOT EXISTS is_attended BOOLEAN DEFAULT FALSE"))

            db.execute(text("""
                ALTER TABLE payout_accounts
                DROP CONSTRAINT IF EXISTS payout_accounts_user_id_key;
            """))

            db.execute(text("""
                ALTER TABLE subscriptions
                ADD COLUMN IF NOT EXISTS subscription_status VARCHAR(20);
            """))

            db.execute(text("""
                UPDATE subscriptions
                SET subscription_status = CASE
                    WHEN end_date < NOW() THEN 'expired'
                    WHEN status NOT IN ('completed', 'active', 'paid', 'successful') THEN 'Payment failed'
                    ELSE 'active'
                END
                WHERE subscription_status IS NULL;
            """))

            try:
                db.execute(text("ALTER TABLE business_analyses ADD COLUMN IF NOT EXISTS recommended_tool_stacks JSON"))
            except Exception as e:
                logger.warning(f"Failed to add recommended_tool_stacks: {e}")

            try:
                db.execute(text("ALTER TABLE business_analyses ADD COLUMN IF NOT EXISTS roadmap_task_summaries JSON"))
            except Exception as e:
                logger.warning(f"Failed to add roadmap_task_summaries: {e}")

            try:
                db.execute(text("ALTER TABLE business_analyses ADD COLUMN IF NOT EXISTS recommendation_mode VARCHAR"))
                db.execute(text("ALTER TABLE business_analyses ADD COLUMN IF NOT EXISTS single_tool_recommendation JSON"))
                db.execute(text("ALTER TABLE business_analyses ADD COLUMN IF NOT EXISTS voo_insight TEXT"))
                db.execute(text("ALTER TABLE business_analyses ADD COLUMN IF NOT EXISTS voo_insight_line TEXT"))
                db.execute(text("ALTER TABLE business_analyses ADD COLUMN IF NOT EXISTS voo_insight_type VARCHAR(40)"))
                # The version 3.5 check-up (stages, seven Missions with steps and tools).
                db.execute(text("ALTER TABLE business_analyses ADD COLUMN IF NOT EXISTS checkup JSON"))
            except Exception as e:
                logger.warning(f"Failed to add recommendation mode / voo_insight columns: {e}")

            try:
                # Team accounts used for testing: kept out of trusted examples and counts.
                db.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_test_account BOOLEAN NOT NULL DEFAULT false"))
            except Exception as e:
                logger.warning(f"Failed to add users.is_test_account: {e}")

            try:
                db.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS flutterwave_card_token VARCHAR(500)"))
                db.commit()
            except Exception as e:
                logger.warning(f"Failed to add flutterwave_card_token: {e}")

            try:
                # Staff is a role a user can hold ALONGSIDE moderator (and
                # independently of is_admin) — not a mutually-exclusive
                # value of users.role, which stays moderator/normal_user
                # only. See api/routes/admin/permissions.py.
                db.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_staff BOOLEAN DEFAULT FALSE"))
                db.commit()
            except Exception as e:
                logger.warning(f"Failed to add is_staff: {e}")

            try:
                # Idempotency key for CommissionService._award_plan_signup_chops
                # (subscriptions/commission_service.py): one row = one real
                # payment, so "has THIS row already paid out chops" is a
                # direct, reliable per-renewal guard against a webhook retry
                # double-awarding — unlike checking subscription STATUS,
                # which a retry would see as unchanged-and-already-paid.
                db.execute(text("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS chops_awarded BOOLEAN DEFAULT FALSE"))
                db.commit()
            except Exception as e:
                logger.warning(f"Failed to add subscriptions.chops_awarded: {e}")

            try:
                # Founding pricing (same as alembic migration a7f3c9e1b2d4;
                # see subscriptions/founding.py).
                db.execute(text("""
                    ALTER TABLE users
                        ADD COLUMN IF NOT EXISTS is_founding_member BOOLEAN DEFAULT FALSE,
                        ADD COLUMN IF NOT EXISTS founding_number INTEGER,
                        ADD COLUMN IF NOT EXISTS founding_member_at TIMESTAMPTZ,
                        ADD COLUMN IF NOT EXISTS preferred_currency VARCHAR(3),
                        ADD COLUMN IF NOT EXISTS preferred_plan_tier VARCHAR(20),
                        ADD COLUMN IF NOT EXISTS acquisition_source VARCHAR(32) NOT NULL DEFAULT 'normal_signup',
                        ADD COLUMN IF NOT EXISTS utm_source VARCHAR(100),
                        ADD COLUMN IF NOT EXISTS utm_campaign VARCHAR(150)
                """))
                db.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_founding_number ON users (founding_number)"))
                db.execute(text("""
                    ALTER TABLE subscriptions
                        ADD COLUMN IF NOT EXISTS plan_tier VARCHAR(20),
                        ADD COLUMN IF NOT EXISTS price_type VARCHAR(20)
                """))
                db.execute(text("""
                    ALTER TABLE system_settings
                        ADD COLUMN IF NOT EXISTS founding_watch_enabled BOOLEAN DEFAULT FALSE,
                        ADD COLUMN IF NOT EXISTS founding_member_limit INTEGER DEFAULT 500,
                        ADD COLUMN IF NOT EXISTS founding_monthly_ends_at TIMESTAMPTZ
                """))
                db.execute(text("""
                    UPDATE users u SET acquisition_source = 'referral'
                    WHERE u.acquisition_source = 'normal_signup'
                      AND EXISTS (SELECT 1 FROM referrals r WHERE r.referred_user_id = u.id AND COALESCE(r.via_staff_pool, FALSE) = FALSE)
                """))
                db.execute(text("""
                    UPDATE users SET acquisition_source = 'facebook_ad'
                    WHERE acquisition_source = 'normal_signup'
                      AND LOWER(COALESCE(utm_source, '')) IN ('facebook', 'fb', 'meta', 'instagram', 'ig')
                """))
                db.commit()
            except Exception as e:
                db.rollback()
                logger.warning(f"Failed to add founding pricing columns: {e}")

            try:
                # Columns the micromodel needs to learn (same as alembic
                # migrations 6c1e2f3a4b5d and c1e3a5b7d9f2).
                db.execute(text("""
                    ALTER TABLE clarity_corpus
                        ADD COLUMN IF NOT EXISTS reasoning JSON,
                        ADD COLUMN IF NOT EXISTS decision_path VARCHAR(20),
                        ADD COLUMN IF NOT EXISTS answers JSON,
                        ADD COLUMN IF NOT EXISTS teacher_reviewed_at TIMESTAMPTZ,
                        ADD COLUMN IF NOT EXISTS teacher_agreed BOOLEAN,
                        ADD COLUMN IF NOT EXISTS answer_trusted BOOLEAN,
                        ADD COLUMN IF NOT EXISTS answer_flag VARCHAR(60)
                """))
                db.commit()
            except Exception as e:
                db.rollback()
                logger.warning(f"Failed to add clarity_corpus learning columns: {e}")

            # Security table fixes
            try:
                db.execute(text("""
                    DO $$
                    BEGIN
                        IF EXISTS (SELECT 1 FROM information_schema.columns
                                   WHERE table_name='failed_login_attempts' AND column_name='attempt_time') THEN
                            ALTER TABLE failed_login_attempts RENAME COLUMN attempt_time TO created_at;
                        END IF;
                    END $$;
                """))
            except Exception as e:
                logger.warning(f"Failed to rename attempt_time: {e}")

            try:
                db.execute(text("ALTER TABLE firewall_rules ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE"))
            except Exception as e:
                logger.warning(f"Failed to add is_active to firewall_rules: {e}")

            try:
                db.execute(text("""
                    ALTER TABLE system_settings
                    ADD COLUMN IF NOT EXISTS created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP;
                """))
            except Exception as e:
                logger.warning(f"Failed to add columns to system_settings: {e}")

            try:
                db.execute(text("""
                    CREATE TABLE IF NOT EXISTS user_notifications (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id),
                        type VARCHAR(50) NOT NULL,
                        title VARCHAR(255) NOT NULL,
                        message TEXT NOT NULL,
                        link VARCHAR(255),
                        is_read BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE INDEX IF NOT EXISTS idx_user_notifications_user_unread ON user_notifications(user_id, is_read);
                """))
            except Exception as e:
                logger.warning(f"Failed to create user_notifications table: {e}")

            try:
                db.execute(text("ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS notification_prefs JSON;"))
            except Exception as e:
                logger.warning(f"Failed to add notification_prefs to user_settings: {e}")

        except Exception as e:
            logger.warning(f"Batch migration warning: {e}")

        db.commit()
        logger.info("✓ User/reviews/subscription column migrations checked")
    except Exception as e:
        logger.warning(f"Migration block warning: {e}")
        db.rollback()
    finally:
        db.close()

    # --- Email column on ip_blacklist ---
    db = SessionLocal()
    try:
        db.execute(text("ALTER TABLE ip_blacklist ADD COLUMN IF NOT EXISTS email VARCHAR(255);"))
        db.commit()
        logger.info("✓ Added email column to ip_blacklist table")
    except Exception as e:
        logger.warning(f"Email column migration: {e}")
        db.rollback()
    finally:
        db.close()

    # --- Voo AI Bot Columns & Bot User Initialization ---
    db = SessionLocal()
    try:
        db.execute(text("""
            ALTER TABLE users ADD COLUMN IF NOT EXISTS is_bot BOOLEAN DEFAULT FALSE;
            ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS voo_status VARCHAR(30) DEFAULT 'untracked';
            ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS voo_scheduled_for TIMESTAMP WITH TIME ZONE;
            ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS voo_reply_id INTEGER;
            ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS is_resolved BOOLEAN DEFAULT FALSE;
        """))
        db.commit()
        from api.routes.community.community import ensure_voo_bot_user
        ensure_voo_bot_user(db)
        logger.info("✓ Voo AI bot schema & user account verified")
    except Exception as e:
        logger.warning(f"Voo bot schema migration warning: {e}")
        db.rollback()
    finally:
        db.close()

    # --- Execute security_setup.sql (views, functions, triggers, firewall init) ---
    try:
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        sql_file = os.path.join(project_root, "database", "security_setup.sql")
        if os.path.exists(sql_file):
            with open(sql_file, "r") as f:
                sql_content = f.read()

            db = SessionLocal()
            try:
                try:
                    db.execute(text("DROP TABLE IF EXISTS security_metrics_summary CASCADE"))
                    db.commit()
                    logger.info("Dropped existing security_metrics_summary table if present")
                except Exception as drop_error:
                    logger.debug(f"No table to drop: {drop_error}")
                    db.rollback()

                db.execute(text(sql_content))
                db.commit()
                logger.info("✓ Security views and triggers initialized from security_setup.sql")

                try:
                    initialize_default_firewall_rules(db)
                    firewall_manager.load_rules(db)
                    logger.info("✓ Firewall rules initialized")
                except Exception as fw_error:
                    logger.warning(f"Firewall initialization: {fw_error}")

            except Exception as e:
                logger.error(f"Failed to execute security setup SQL: {e}")
                db.rollback()
            finally:
                db.close()
        else:
            logger.warning(f"security_setup.sql not found at {sql_file}")
    except Exception as e:
        logger.error(f"Error during security SQL initialization: {e}")

    # --- Community tables (large block of CREATEs) ---
    db = SessionLocal()
    try:
        db.execute(text("""
            CREATE TABLE IF NOT EXISTS community_channels (
                id SERIAL PRIMARY KEY,
                name VARCHAR(100) NOT NULL,
                slug VARCHAR(100) UNIQUE NOT NULL,
                description TEXT,
                category VARCHAR(50) NOT NULL DEFAULT 'General',
                member_count INTEGER DEFAULT 0,
                post_count INTEGER DEFAULT 0,
                icon VARCHAR(10),
                is_public BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS channel_members (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                channel_id INTEGER NOT NULL REFERENCES community_channels(id) ON DELETE CASCADE,
                is_moderator BOOLEAN DEFAULT FALSE,
                joined_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, channel_id)
            );
            CREATE TABLE IF NOT EXISTS community_discussions (
                id SERIAL PRIMARY KEY,
                channel_id INTEGER NOT NULL REFERENCES community_channels(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                title VARCHAR(255) NOT NULL,
                content TEXT NOT NULL,
                tags JSONB,
                like_count INTEGER DEFAULT 0,
                reply_count INTEGER DEFAULT 0,
                view_count INTEGER DEFAULT 0,
                is_pinned BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS discussion_replies (
                id SERIAL PRIMARY KEY,
                discussion_id INTEGER NOT NULL REFERENCES community_discussions(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                content TEXT NOT NULL,
                like_count INTEGER DEFAULT 0,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS discussion_likes (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                discussion_id INTEGER NOT NULL REFERENCES community_discussions(id) ON DELETE CASCADE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, discussion_id)
            );
            CREATE TABLE IF NOT EXISTS community_events (
                id SERIAL PRIMARY KEY,
                title VARCHAR(255) NOT NULL,
                description TEXT,
                event_type VARCHAR(50) NOT NULL DEFAULT 'Webinar',
                scheduled_at TIMESTAMP WITH TIME ZONE,
                duration_minutes INTEGER DEFAULT 60,
                max_attendees INTEGER,
                attendee_count INTEGER DEFAULT 0,
                host_name VARCHAR(100),
                meeting_link VARCHAR(500),
                is_published BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS event_registrations (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                event_id INTEGER NOT NULL REFERENCES community_events(id) ON DELETE CASCADE,
                registered_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, event_id)
            );
            CREATE TABLE IF NOT EXISTS community_activities (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                action_type VARCHAR(50) NOT NULL,
                target_id INTEGER,
                target_type VARCHAR(50),
                target_name VARCHAR(255),
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS saved_items (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                item_id INTEGER NOT NULL,
                item_type VARCHAR(50) NOT NULL,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, item_id, item_type)
            );
            CREATE INDEX IF NOT EXISTS idx_channel_members_user ON channel_members(user_id);
            CREATE INDEX IF NOT EXISTS idx_channel_members_channel ON channel_members(channel_id);
            CREATE INDEX IF NOT EXISTS idx_discussions_channel ON community_discussions(channel_id);
            CREATE INDEX IF NOT EXISTS idx_discussions_user ON community_discussions(user_id);
            CREATE INDEX IF NOT EXISTS idx_community_activities_user ON community_activities(user_id);
            CREATE INDEX IF NOT EXISTS idx_saved_items_user ON saved_items(user_id);
        """))
        db.commit()
        logger.info("✓ Community tables created/verified (background)")
    except Exception as e:
        logger.warning(f"Community table migration: {e}")
        db.rollback()
    finally:
        db.close()

    # --- Signal v37 Reader State, Bookmarks, Newsletter & Editorial Meta ---
    _signal_ddl = [
        "ALTER TABLE signals ADD COLUMN IF NOT EXISTS editorial_meta JSON;",
        """
        CREATE TABLE IF NOT EXISTS signal_bookmarks (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            signal_id INTEGER NOT NULL REFERENCES signals(id) ON DELETE CASCADE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, signal_id)
        );
        """,
        "CREATE INDEX IF NOT EXISTS idx_signal_bookmarks_user_signal ON signal_bookmarks(user_id, signal_id);",
        """
        CREATE TABLE IF NOT EXISTS signal_reader_states (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
            progress_map JSON,
            completed_ids JSON,
            moves JSON,
            daily_checkins JSON,
            weekly_subscribed BOOLEAN DEFAULT FALSE,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS signal_newsletter_subscribers (
            id SERIAL PRIMARY KEY,
            email VARCHAR(255) NOT NULL UNIQUE,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            source VARCHAR(60) DEFAULT 'signal_weekly',
            is_active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS signal_events (
            id SERIAL PRIMARY KEY,
            signal_id INTEGER NOT NULL REFERENCES signals(id) ON DELETE CASCADE,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            event_type VARCHAR(40) NOT NULL,
            problem_tag VARCHAR(40),
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        """,
        "CREATE INDEX IF NOT EXISTS idx_signal_events_signal_type ON signal_events(signal_id, event_type);",
    ]
    db = SessionLocal()
    try:
        for stmt in _signal_ddl:
            try:
                with db.begin_nested():
                    db.execute(text(stmt))
            except Exception as stmt_err:
                logger.warning(f"Signal DDL step warning: {stmt_err}")
        db.commit()
        try:
            with db.begin_nested():
                db.execute(text("DELETE FROM signal_events WHERE event_type = 'view' AND user_id IS NULL;"))
            from api.routes.signals.signals import reconcile_signal_per_user_views
            reconciled = reconcile_signal_per_user_views(db)
            db.commit()
            if reconciled:
                logger.info(f"✓ Reconciled per-user view counts across {reconciled} Signal rows")
        except Exception as rec_err:
            logger.warning(f"Signal view reconciliation warning: {rec_err}")
        logger.info("✓ Signal tables & columns verified")
    except Exception as e:
        logger.warning(f"Signal schema migration warning: {e}")
        db.rollback()
    finally:
        db.close()

    # --- Marketplace tables ---
    db = SessionLocal()
    try:
        db.execute(text("""
            CREATE TABLE IF NOT EXISTS marketplace_tools (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                author VARCHAR(100) NOT NULL,
                description TEXT NOT NULL,
                full_description TEXT,
                category VARCHAR(100) NOT NULL DEFAULT 'AI Tools',
                price FLOAT DEFAULT 0.0,
                tags JSONB,
                features JSONB,
                icon_name VARCHAR(50) NOT NULL DEFAULT 'Cpu',
                color_theme VARCHAR(30) NOT NULL DEFAULT 'orange',
                sales_count INTEGER DEFAULT 0,
                rating FLOAT DEFAULT 0.0,
                review_count INTEGER DEFAULT 0,
                is_active BOOLEAN DEFAULT TRUE,
                purchase_url VARCHAR(500),
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL
            );
            CREATE TABLE IF NOT EXISTS marketplace_purchases (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                tool_id INTEGER NOT NULL REFERENCES marketplace_tools(id) ON DELETE CASCADE,
                status VARCHAR(50) NOT NULL DEFAULT 'pending',
                amount_paid FLOAT DEFAULT 0.0,
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, tool_id)
            );
            CREATE TABLE IF NOT EXISTS marketplace_requests (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                title VARCHAR(255) NOT NULL,
                description TEXT NOT NULL,
                budget VARCHAR(100),
                timeline VARCHAR(100),
                status VARCHAR(50) NOT NULL DEFAULT 'open',
                created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
            );
        """))
        db.commit()
        logger.info("✓ Marketplace tables created/verified (background)")
    except Exception as e:
        logger.warning(f"Marketplace table migration: {e}")
        db.rollback()
    finally:
        db.close()

    # --- Performance indexes (many CREATE INDEX IF NOT EXISTS) ---
    try:
        db2 = SessionLocal()
        index_statements = [
            "CREATE INDEX IF NOT EXISTS idx_ba_user_id ON business_analyses(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_ba_created_at ON business_analyses(created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_sub_user_id ON subscriptions(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_sub_status ON subscriptions(subscription_status)",
            "CREATE INDEX IF NOT EXISTS idx_sub_created_at ON subscriptions(created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_alerts_is_active ON alerts(is_active)",
            "CREATE INDEX IF NOT EXISTS idx_alerts_created_at ON alerts(created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_ua_user_id ON user_alerts(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_ua_alert_id ON user_alerts(alert_id)",
            "CREATE INDEX IF NOT EXISTS idx_ua_composite ON user_alerts(user_id, alert_id)",
            "CREATE INDEX IF NOT EXISTS idx_upa_user_id ON user_pinned_alerts(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_upa_alert_id ON user_pinned_alerts(alert_id)",
            "CREATE INDEX IF NOT EXISTS idx_upa_composite ON user_pinned_alerts(user_id, alert_id)",
            "CREATE INDEX IF NOT EXISTS idx_ref_referrer_id ON referrals(referrer_id)",
            "CREATE INDEX IF NOT EXISTS idx_ref_referred_id ON referrals(referred_user_id)",
            "CREATE INDEX IF NOT EXISTS idx_com_user_id ON commissions(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_com_referred_id ON commissions(referred_user_id)",
            "CREATE INDEX IF NOT EXISTS idx_com_sub_id ON commissions(subscription_id)",
            "CREATE INDEX IF NOT EXISTS idx_com_status ON commissions(status)",
            "CREATE INDEX IF NOT EXISTS idx_com_created_at ON commissions(created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_payout_user_id ON payouts(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_payout_status ON payouts(status)",
            "CREATE INDEX IF NOT EXISTS idx_pa_user_id ON payout_accounts(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_un_user_id ON user_notifications(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_un_created_at ON user_notifications(created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_insights_is_active ON insights(is_active)",
            "CREATE INDEX IF NOT EXISTS idx_insights_created_at ON insights(created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_ui_user_id ON user_insights(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_ui_insight_id ON user_insights(insight_id)",
            "CREATE INDEX IF NOT EXISTS idx_upi_user_id ON user_pinned_insights(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_reviews_user_id ON reviews(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_conv_review_id ON conversations(review_id)",
            "CREATE INDEX IF NOT EXISTS idx_conv_is_read ON conversations(is_read)",
            "CREATE INDEX IF NOT EXISTS idx_users_sub_status ON users(subscription_status)",
            "CREATE INDEX IF NOT EXISTS idx_users_is_active ON users(is_active)",
            "CREATE INDEX IF NOT EXISTS idx_users_created_at ON users(created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_cm_user_id ON channel_members(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_cm_channel_id ON channel_members(channel_id)",
            "CREATE INDEX IF NOT EXISTS idx_cd_channel_id ON community_discussions(channel_id)",
            "CREATE INDEX IF NOT EXISTS idx_cd_user_id ON community_discussions(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_dr_discussion_id ON discussion_replies(discussion_id)",
            "CREATE INDEX IF NOT EXISTS idx_dl_user_id ON discussion_likes(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_mp_user_id ON marketplace_purchases(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_mp_tool_id ON marketplace_purchases(tool_id)",
            "CREATE INDEX IF NOT EXISTS idx_mp_status ON marketplace_purchases(status)",
            "CREATE INDEX IF NOT EXISTS idx_si_user_id ON saved_items(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_si_composite ON saved_items(user_id, item_type)",
            "CREATE INDEX IF NOT EXISTS idx_um_user_id ON user_missions(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_cs_user_id ON commission_summaries(user_id)",
            "ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS chops_gifted INTEGER DEFAULT 0",
            "ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS post_type VARCHAR(50) DEFAULT 'discussion'",
            "ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS spice_count INTEGER DEFAULT 0",
            "ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS quoted_discussion_id INTEGER REFERENCES community_discussions(id) ON DELETE SET NULL",
            "ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS ai_takeaways JSON",
            "ALTER TABLE voo_angle_log ADD COLUMN IF NOT EXISTS direct_answer TEXT",
            "ALTER TABLE voo_angle_log ADD COLUMN IF NOT EXISTS warnings JSON",
            "ALTER TABLE build_room_weekly_insights ADD COLUMN IF NOT EXISTS lesson TEXT",
            "ALTER TABLE build_room_weekly_insights ADD COLUMN IF NOT EXISTS cta VARCHAR(60)",
            "ALTER TABLE build_room_weekly_insights ADD COLUMN IF NOT EXISTS based_on JSON",
            "ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS show_mission_comments_in_community BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS pinned_profile_post_ids JSON DEFAULT '[]'",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS hide_public_metrics BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS expertise JSON DEFAULT '[]'",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS open_to JSON DEFAULT '[]'",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS recent_wins JSON DEFAULT '[]'",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS current_goal TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS venture_stage VARCHAR(100)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS username VARCHAR(100)",
            "ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS tagged_user_ids JSON DEFAULT '[]'",
            "ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS visibility VARCHAR(30) DEFAULT 'public'",
            "ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS cooked_milestone_awarded BOOLEAN DEFAULT FALSE",
            "ALTER TABLE discussion_replies ADD COLUMN IF NOT EXISTS tagged_user_ids JSON DEFAULT '[]'",
            "ALTER TABLE payout_accounts ADD COLUMN IF NOT EXISTS flutterwave_subaccount_id VARCHAR(255)",
            "ALTER TABLE payout_accounts ADD COLUMN IF NOT EXISTS subaccount_status VARCHAR(50)",
            "ALTER TABLE payout_accounts ALTER COLUMN default_payout_method DROP NOT NULL",
            "ALTER TABLE payouts ADD COLUMN IF NOT EXISTS original_currency VARCHAR(10)",
            "ALTER TABLE payouts ADD COLUMN IF NOT EXISTS original_amount NUMERIC(10,2)",
            "ALTER TABLE payouts ADD COLUMN IF NOT EXISTS fx_rate NUMERIC(18,6)",
            "ALTER TABLE payouts ADD COLUMN IF NOT EXISTS bank_settled_at TIMESTAMPTZ",
            "ALTER TABLE referrals ADD COLUMN IF NOT EXISTS via_staff_pool BOOLEAN DEFAULT FALSE",
            """CREATE TABLE IF NOT EXISTS staff_referral_pool (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) UNIQUE,
                email VARCHAR(255) NOT NULL,
                is_active BOOLEAN DEFAULT TRUE,
                assigned_count INTEGER DEFAULT 0,
                last_assigned_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )""",
            "UPDATE users SET username = LOWER(REGEXP_REPLACE(name, '[^a-zA-Z0-9]', '', 'g')) WHERE username IS NULL OR username = ''",
            "CREATE TABLE IF NOT EXISTS founder_insight_cards (id SERIAL PRIMARY KEY, highlight_stat VARCHAR(50), insight_text TEXT NOT NULL, source VARCHAR(255) NOT NULL, category VARCHAR(50) DEFAULT 'african_tech', accent_color VARCHAR(20) DEFAULT '#e87a02', is_active BOOLEAN DEFAULT TRUE, created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP)",
            """CREATE TABLE IF NOT EXISTS platform_balance_snapshots (
                id SERIAL PRIMARY KEY,
                provider VARCHAR(50) NOT NULL,
                currency VARCHAR(10) NOT NULL,
                available_balance NUMERIC(14,2),
                ledger_balance NUMERIC(14,2),
                pending_obligations NUMERIC(14,2),
                threshold NUMERIC(14,2),
                below_threshold BOOLEAN NOT NULL DEFAULT FALSE,
                check_failed BOOLEAN NOT NULL DEFAULT FALSE,
                error_message TEXT,
                checked_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )""",
            "CREATE INDEX IF NOT EXISTS idx_platform_balance_provider_currency_time ON platform_balance_snapshots(provider, currency, checked_at DESC)",
            """CREATE TABLE IF NOT EXISTS flutterwave_transfer_events (
                id SERIAL PRIMARY KEY,
                event_type VARCHAR(50),
                reference VARCHAR(255),
                transfer_id VARCHAR(50),
                status VARCHAR(30),
                amount NUMERIC(14,2),
                currency VARCHAR(10),
                matched_payout_id INTEGER REFERENCES payouts(id),
                raw_payload TEXT,
                received_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )""",
            "CREATE INDEX IF NOT EXISTS idx_flw_transfer_events_reference ON flutterwave_transfer_events(reference)",
            "CREATE INDEX IF NOT EXISTS idx_flw_transfer_events_transfer_id ON flutterwave_transfer_events(transfer_id)",
            "CREATE INDEX IF NOT EXISTS idx_flw_transfer_events_matched_payout_id ON flutterwave_transfer_events(matched_payout_id)",
        ]
        for stmt in index_statements:
            try:
                db2.execute(text(stmt))
                db2.commit()
            except Exception:
                db2.rollback()

        # Seed default curated builder insights if table is empty or missing regions
        try:
            # Normalize legacy categories on existing production rows
            db2.execute(text("UPDATE founder_insight_cards SET category = 'global' WHERE category = 'build_room'"))
            db2.execute(text("UPDATE founder_insight_cards SET category = 'nigeria' WHERE category = 'african_tech'"))
            db2.execute(text("UPDATE founder_insight_cards SET category = 'global' WHERE category = 'nigeria' AND (insight_text ILIKE '%South Africa%' OR insight_text ILIKE '%East Africa%' OR insight_text ILIKE '%Kenya%')"))
            db2.commit()

            # Seed missing categories and curated cards
            cat_seeds = {
                "nigeria": [
                    ('78%', 'of successful solo builders in West Africa pre-sell their service before writing their first line of backend code.', 'Based on Disrupt Africa Founder Survey', 'nigeria', '#e87a02'),
                    ('3.5x', 'faster user acquisition is achieved by African B2B startups prioritizing WhatsApp integration over custom portals.', 'Based on TechCabal African Tech Report', 'nigeria', '#2f7de1'),
                    ('62%', 'of profitable tech ventures in Lagos report achieving cash-flow positive unit economics within 9 months of launch.', 'Based on Stears African Tech Index', 'nigeria', '#10b981'),
                    ('4.2x', 'higher retention is seen in Nigerian fintech and commerce apps with localized community onboarding channels.', 'Disrupt Africa Builder Benchmark', 'nigeria', '#8b5cf6'),
                ],
                "us": [
                    ('68%', 'of US B2B software builders achieve faster profitability by focusing on niche vertical workflows over horizontal platforms.', 'YC Founder Research & US SaaS Benchmarks', 'us', '#2563eb'),
                    ('2.4x', 'higher customer lifetime value is generated by US solo founders who launch with transparent, upfront public pricing.', 'SaaS Capital Annual Benchmarking', 'us', '#0ea5e9'),
                    ('81%', 'of top-performing US bootstrapped startups iterate their core value proposition at least 3 times in their first year.', 'MicroConf State of Independent SaaS', 'us', '#3b82f6'),
                    ('55%', 'of US enterprise software buyers prefer working with agile specialized solo builders over bureaucratic agency teams.', 'Gartner Emerging Tech Report', 'us', '#6366f1'),
                ],
                "uk": [
                    ('£2.4M', 'average seed valuation premium is secured by UK tech founders who demonstrate clear unit economics within 6 months.', 'Based on UK Tech Nation Founder Index', 'uk', '#7c3aed'),
                    ('73%', 'of London and European B2B startups cite early GDPR compliance and automated workflows as their top sales accelerator.', 'Dealroom European Venture Report', 'uk', '#6d28d9'),
                    ('3.1x', 'faster enterprise sales cycles are closed by UK B2B tech founders utilizing interactive product diagnostics.', 'British Business Bank Startup Monitor', 'uk', '#8b5cf6'),
                    ('64%', 'of independent UK software creators reach sustainable revenue through specialized B2B micro-solutions.', 'UK Tech Founder Survey', 'uk', '#9333ea'),
                ],
                "global": [
                    ('42%', 'of solo builders who review decisions weekly ship products twice as fast as unguided teams.', 'Based on Build Room builder activity', 'global', '#e87a02'),
                    ('9 in 10', 'startups fail from lack of market demand, not lack of effort. Validate the decision before you build.', 'CB Insights, Global Startup Post-Mortems', 'global', '#1f9d6b'),
                    ('71%', 'of successful product launches began with a single core workflow that solved an acute, high-frequency pain point.', 'Harvard Business Review Innovation Lab', 'global', '#059669'),
                    ('2.8x', 'higher conversion rates are unlocked when product value is demonstrated within 60 seconds of initial user onboarding.', 'First Round Review Founder Guide', 'global', '#d97706'),
                ]
            }

            for cat, items in cat_seeds.items():
                for stat, text_val, src, cat_val, accent in items:
                    exists = db2.execute(
                        text("SELECT id FROM founder_insight_cards WHERE highlight_stat = :stat AND insight_text = :text_val"),
                        {"stat": stat, "text_val": text_val}
                    ).first()
                    if not exists:
                        db2.execute(
                            text("INSERT INTO founder_insight_cards (highlight_stat, insight_text, source, category, accent_color) VALUES (:stat, :text_val, :src, :cat_val, :accent)"),
                            {"stat": stat, "text_val": text_val, "src": src, "cat_val": cat_val, "accent": accent}
                        )
            db2.commit()
        except Exception as seed_err:
            logger.warning(f"Seeding founder insights failed: {seed_err}")
        logger.info(f"✓ Performance indexes verified ({len(index_statements)} statements) (background)")
    except Exception as idx_err:
        logger.warning(f"Index creation batch failed: {idx_err}")
    finally:
        try:
            db2.close()
        except Exception:
            pass

    logger.info("✓ Background heavy schema migrations completed.")


@app.on_event("startup")
async def startup_event():
    """
    FastAPI startup handler.

    Performs only the *minimum* work required before the application can serve
    traffic:

      1. Starts the three long-running background job tasks (scans, expiry, alerts).
      2. Calls init_db() (creates core tables via SQLAlchemy metadata).
      3. Ensures an admin user exists.
      4. Initializes the cache backend (our Redis-safe version).
      5. Fires the heavy schema-migration / index / security-setup work as a
         background task via create_task so that uvicorn can emit
         "Application startup complete" and the /health endpoint becomes
         reachable quickly.

    All expensive DDL (CREATE TABLE IF NOT EXISTS for community/marketplace,
    the large security_setup.sql execution, dozens of CREATE INDEX, the
    subscription_status backfill UPDATE, etc.) now live in
    run_heavy_schema_migrations() which runs after the startup coroutine has
    finished. This directly addresses the Railway symptom of the startup
    handler hanging after init_db().

    Because the migrations use idempotent "IF NOT EXISTS" statements they are
    safe to execute while the app is already accepting requests.
    """
    # Every background job, started through monitoring.watch_job so the
    # Engine Health page shows (and the alert job emails) if one stops.
    from api.services.monitoring import run_health_alert_job, watch_job
    _monitoring.install()
    watch_job("Security scans", run_scheduled_scans())
    watch_job("Subscription expiry", run_subscription_expiry_job())
    watch_job("New alert notifications", run_new_alert_notifications_job())
    watch_job("Scheduled reflections", run_scheduled_reflections_job())
    watch_job("Voo bot posts", run_scheduled_voo_bot_job())
    watch_job("Weekly Build Room insight", run_weekly_buildroom_insight_job())
    watch_job("Micromodel teacher", run_clarity_teacher_job())
    watch_job("Tool discovery", run_tool_discovery_job())
    watch_job("Micromodel exam", run_micromodel_exam_job())
    watch_job("Ad check-up cleanup", run_guest_checkup_cleanup_job())
    watch_job("Stuck checkups", run_stuck_checkups_job())
    watch_job("Flutterwave payout reconcile", run_flutterwave_payout_reconcile_job())
    watch_job("Flutterwave balance monitor", run_flutterwave_balance_monitor_job())
    watch_job("Stripe balance monitor", run_stripe_balance_monitor_job())
    watch_job("Payout integrity check", run_payout_integrity_check_job())
    watch_job("Stripe commission settlement", run_stripe_commission_settlement_job())
    watch_job("Flutterwave commission settlement", run_flutterwave_commission_settlement_job())
    watch_job("Stripe payout reconcile", run_stripe_payout_reconcile_job())
    watch_job("Health alerts", run_health_alert_job())

    try:
        # --- MINIMAL WORK REQUIRED FOR "Application startup complete" ---
        init_db()
        db_info = get_db_info()
        logger.info(f"✓ Database initialized: {db_info['type']} at {db_info['host']}")

        # Tool-recommendation embeddings pre-warm — backgrounded, NOT awaited.
        #
        # History: originally (2026-07-28) this deliberately BLOCKED startup so
        # the 90-100s SentenceTransformer.encode() cost over the full tool
        # catalog would never land on a live user's request — a cold-cache
        # encode had previously run synchronously inside a request, blocked
        # the single asyncio event loop for the whole process, and Railway's
        # HTTP/2 proxy killed every other open connection (including SSE
        # streams) in that window. That version awaited the prewarm directly
        # so /health wouldn't return 200 until the cache was genuinely warm.
        #
        # Incident 2026-07-29: that awaited call hung indefinitely on Railway
        # (confirmed via metrics — CPU stayed busy, single container, never
        # crashed or restarted, never recovered) which meant startup_event()
        # never returned and the deploy never became healthy — a full
        # production outage (users couldn't log in at all, since no replica
        # ever passed its healthcheck). Root cause of the hang itself was not
        # identified (encode() and the cache write both provably completed
        # per the logs; nothing after them should be expensive). A bounded
        # `asyncio.wait_for(..., timeout=200.0)` was tried first but still
        # left every deploy attempt able to take up to 200s AND still
        # dependent on the hang being transient rather than deterministic —
        # not acceptable for something actively blocking production.
        #
        # Fix: fire this via asyncio.create_task like the schema-migration
        # jobs below, so it can NEVER block "Application startup complete" or
        # /health, no matter how long it takes or whether it hangs entirely.
        # The safety net this depended on already exists independently of
        # this pre-warm: recommend_tools()/recommend_automation_stacks() are
        # already called via asyncio.to_thread from agentic_analyzer.py, so a
        # cold cache at request time is slow for that one request but no
        # longer capable of blocking other connections. Losing the pre-warm
        # (if the hang is deterministic and it never completes) degrades to
        # "first tool recommendation after a deploy is slow" — acceptable —
        # instead of "the whole app is unreachable" — not acceptable.
        def _prewarm_tool_embeddings():
            from decision_engine.recommender_db import get_recommender
            _sync_db = SessionLocal()
            try:
                get_recommender(_sync_db)
                logger.info("✓ Tool-recommendation embeddings pre-warmed")
            except Exception as e:
                logger.error(f"⚠️ Tool embeddings pre-warm failed (non-fatal, will warm on first request): {e}")
            finally:
                _sync_db.close()

        asyncio.create_task(asyncio.to_thread(_prewarm_tool_embeddings))

        # Ensure admin exists (moved to a background task so synchronous DB queries don't block the event loop)
        # It is now called at the beginning of run_heavy_schema_migrations()

        # Init cache wrapped in a strict timeout to prevent network black-hole hangs
        try:
            await asyncio.wait_for(init_cache(), timeout=4.0)
        except Exception as e:
            logger.error(f"⚠️ Cache init timed out or failed: {e}. Forcing in-memory fallback.")
            from fastapi_cache.backends.inmemory import InMemoryBackend
            from fastapi_cache import FastAPICache
            FastAPICache.init(InMemoryBackend(), prefix="aianalyst:")

        # Schema columns — run as background tasks so the startup handler
        # returns immediately and uvicorn starts accepting health probes.
        # All columns already exist on Railway (added directly); IF NOT EXISTS
        # makes every statement a sub-millisecond no-op on subsequent boots.
        def _run_critical_migrations():
            _sync_db = SessionLocal()
            try:
                _sync_db.execute(text("SET lock_timeout = '5s'"))
                _sync_db.execute(text("ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS post_type VARCHAR(50) DEFAULT 'discussion'"))
                _sync_db.execute(text("ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS show_mission_comments_in_community BOOLEAN DEFAULT FALSE"))
                _sync_db.execute(text("ALTER TABLE user_mission_steps ADD COLUMN IF NOT EXISTS reflection TEXT"))
                _sync_db.execute(text("ALTER TABLE user_mission_steps ADD COLUMN IF NOT EXISTS completed_at TIMESTAMP WITH TIME ZONE"))
                _sync_db.execute(text("UPDATE user_settings SET show_mission_comments_in_community = FALSE WHERE show_mission_comments_in_community IS NULL"))
                _sync_db.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS role VARCHAR(20) NOT NULL DEFAULT 'normal_user'"))
                _sync_db.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS acquisition_source VARCHAR(32) NOT NULL DEFAULT 'normal_signup'"))
                _sync_db.execute(text("ALTER TABLE pending_signups ADD COLUMN IF NOT EXISTS utm_source VARCHAR(100)"))
                _sync_db.execute(text("ALTER TABLE pending_signups ADD COLUMN IF NOT EXISTS utm_campaign VARCHAR(150)"))
                # The page an account was made on (register | checkup).
                _sync_db.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS signup_page VARCHAR(16)"))
                _sync_db.execute(text("ALTER TABLE pending_signups ADD COLUMN IF NOT EXISTS signup_page VARCHAR(16)"))
                _sync_db.execute(text("""
                    CREATE TABLE IF NOT EXISTS acquisition_events (
                        id SERIAL PRIMARY KEY,
                        event_id VARCHAR(100) NOT NULL UNIQUE,
                        event_name VARCHAR(40) NOT NULL,
                        visitor_id VARCHAR(64),
                        user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                        campaign VARCHAR(150),
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                """))
                _sync_db.execute(text("CREATE INDEX IF NOT EXISTS ix_acquisition_events_created_at ON acquisition_events (created_at)"))
                _sync_db.execute(text("CREATE INDEX IF NOT EXISTS ix_acquisition_events_event_name ON acquisition_events (event_name)"))
                _sync_db.execute(text("CREATE INDEX IF NOT EXISTS ix_acquisition_events_visitor_id ON acquisition_events (visitor_id)"))
                _sync_db.execute(text("CREATE INDEX IF NOT EXISTS ix_acquisition_events_user_id ON acquisition_events (user_id)"))
                _sync_db.execute(text("CREATE INDEX IF NOT EXISTS ix_acquisition_events_campaign ON acquisition_events (campaign)"))
                _sync_db.execute(text("ALTER TABLE ai_tools ADD COLUMN IF NOT EXISTS embedding TEXT"))
                # Stop new users from inheriting legacy hardcoded column defaults.
                _sync_db.execute(text("ALTER TABLE users ALTER COLUMN location DROP DEFAULT"))
                _sync_db.execute(text("ALTER TABLE users ALTER COLUMN venture_stage DROP DEFAULT"))
                _sync_db.execute(text("ALTER TABLE users ALTER COLUMN bio DROP DEFAULT"))
                # Build Room posts an admin marked off-topic: never indexed (api/services/buildroom_seo.py).
                _sync_db.execute(text("ALTER TABLE community_discussions ADD COLUMN IF NOT EXISTS off_topic BOOLEAN NOT NULL DEFAULT FALSE"))
                _sync_db.execute(text("""
                    CREATE TABLE IF NOT EXISTS voo_mission_studies (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        analysis_id INTEGER NOT NULL REFERENCES business_analyses(id) ON DELETE CASCADE,
                        step_day INTEGER NOT NULL DEFAULT 1,
                        evidence_hash VARCHAR(64) NOT NULL,
                        badge VARCHAR(80) NOT NULL,
                        insight_type VARCHAR(40) NOT NULL DEFAULT 'tactical',
                        insight_text TEXT NOT NULL,
                        study_summary TEXT,
                        observations JSONB,
                        next_move TEXT,
                        dossier_snapshot JSONB,
                        model_used VARCHAR(100),
                        source VARCHAR(30) NOT NULL DEFAULT 'ai',
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    )
                """))
                _sync_db.execute(text("CREATE INDEX IF NOT EXISTS idx_voo_studies_lookup ON voo_mission_studies(user_id, analysis_id, step_day, updated_at DESC)"))
                _sync_db.execute(text("CREATE INDEX IF NOT EXISTS idx_voo_studies_hash ON voo_mission_studies(evidence_hash)"))
                _sync_db.commit()
                for _ddl in (
                    "ALTER TABLE voo_angle_log ADD COLUMN IF NOT EXISTS direct_answer TEXT",
                    "ALTER TABLE voo_angle_log ADD COLUMN IF NOT EXISTS obvious_answer TEXT",
                    "ALTER TABLE voo_angle_log ADD COLUMN IF NOT EXISTS warnings JSON",
                    "ALTER TABLE business_analyses ADD COLUMN IF NOT EXISTS voo_insight TEXT",
                    "ALTER TABLE business_analyses ADD COLUMN IF NOT EXISTS voo_insight_line TEXT",
                    "ALTER TABLE business_analyses ADD COLUMN IF NOT EXISTS voo_insight_type VARCHAR(40)",
                    "ALTER TABLE build_room_weekly_insights ADD COLUMN IF NOT EXISTS lesson TEXT",
                    "ALTER TABLE build_room_weekly_insights ADD COLUMN IF NOT EXISTS cta VARCHAR(60)",
                    "ALTER TABLE build_room_weekly_insights ADD COLUMN IF NOT EXISTS based_on JSON",
                    "ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS notification_prefs JSON",
                    "CREATE INDEX IF NOT EXISTS idx_user_notifications_user_created ON user_notifications(user_id, created_at DESC, id DESC)",
                ):
                    try:
                        _sync_db.execute(text(_ddl))
                        _sync_db.commit()
                    except Exception as _col_err:
                        _sync_db.rollback()
                        logger.warning(f"Voo v2 column migration note: {_col_err}")
                logger.info("✓ Schema columns ensured (background)")
            except Exception as _e:
                logger.warning(f"Schema column migration warning (non-fatal): {_e}")
                _sync_db.rollback()
            finally:
                _sync_db.close()

        # Both migration jobs run in thread-pool workers — startup returns
        # instantly and /health becomes reachable before either job finishes.
        asyncio.create_task(asyncio.to_thread(_run_critical_migrations))
        asyncio.create_task(asyncio.to_thread(run_heavy_schema_migrations))

        logger.info("✓ Startup complete — schema migrations running in background.")
        # Returning from here lets uvicorn log "Application startup complete"
        # and makes /health (and all routers) reachable.

    except Exception as e:
        logger.error(f"❌ Critical startup failure: {e}")
        raise


@app.on_event("shutdown")
async def shutdown_event():
    """
    FastAPI shutdown handler: lets running check-ups finish, then closes the
    (optional) Redis connection used by the cache layer.

    A deploy or restart used to stop check-ups halfway (every failed
    check-up from 2 to 8 December 2026 was "the server restarted mid-run";
    one visitor had already seen their result). Now the old server
    waits up to SHUTDOWN_WAIT_SECONDS for them. Railway must give it that
    long: set RAILWAY_DEPLOYMENT_DRAINING_SECONDS (180) on the service.
    """
    await _wait_for_running_checkups()
    await close_cache()


# Longest the old server waits for running check-ups when it is stopped
# (a check-up takes about 60-90 s; keep under RAILWAY_DEPLOYMENT_DRAINING_SECONDS).
SHUTDOWN_WAIT_SECONDS = 150


async def _wait_for_running_checkups(limit: float = SHUTDOWN_WAIT_SECONDS) -> int:
    """Wait (up to `limit` seconds) for the check-ups still running: the
    signed-in ones and the ad page's. Returns how many were still running."""
    # 1. The running work: signed-in check-ups, and the ad page's (which also
    #    holds its short follow-up tasks).
    from api.routes.decision_engine.analyzer import _running_analyses
    from api.routes.public_checkup import _running
    tasks = [entry["task"] for entry in _running_analyses.values() if entry.get("task") and not entry["task"].done()]
    tasks += [task for task in _running if not task.done()]
    if not tasks:
        return 0
    # 2. Wait for them, but not forever.
    logger.info("[shutdown] waiting up to %ss for %s running check-up task(s)", limit, len(tasks))
    done, pending = await asyncio.wait(tasks, timeout=limit)
    logger.info("[shutdown] %s finished, %s still running at the limit", len(done), len(pending))
    return len(tasks)

# Include API routers (specific routes)
# app.include_router(ai.router, prefix="/api")  # DEPRECATED: ai_db uses deleted analyst_db module
app.include_router(signup.router, prefix="/api")  # For React frontend that uses /api/signup
app.include_router(google_oauth.router, prefix="/api")  # Google OAuth — /api/auth/google/login, /api/auth/google/callback
app.include_router(login.router, prefix="/api")  # For React frontend that uses /api/login
app.include_router(forgot_password.router, prefix="/api")  # Password reset endpoints
app.include_router(signup.router)  # Also register without prefix for /signup
app.include_router(login.router)  # Also register without prefix for /login
app.include_router(forgot_password.router)  # Also register without prefix for /auth/forgot-password
app.include_router(business_analyzer.router)  # internally prefix /api/business
# The Seven-day builder badge (/api/user/week-badge), before the other /api/user routes.
from api.routes.user import week_badge as user_week_badge
app.include_router(user_week_badge.router)
# Preview a plan, staff only (/api/user/plan-preview).
from api.routes.user import plan_preview as user_plan_preview
app.include_router(user_plan_preview.router)
app.include_router(user_stats.router)  # internally prefix /api/user
app.include_router(admin.router, prefix="/api") # prefix /api to match frontend /api/admin
app.include_router(paypal.router) # endpoints start with /api/paypal
app.include_router(flutterwave.router) # internally prefix /api/payments
app.include_router(stripe.router) # internally prefix /api/stripe
app.include_router(customer_service.router, prefix="/api") # internally prefix /api/customer-service
app.include_router(customer_service.router) # internally prefix /customer-service
app.include_router(support_contact.router, prefix="/api") # endpoints: /api/support/contact
app.include_router(support_contact.router) # endpoints: /support/contact
app.include_router(reviews.router, prefix="/api") # endpoints: /api/reviews, /api/admin/reviews
app.include_router(alerts.router, prefix="/api")
app.include_router(insights.router, prefix="/api")  # internally prefix /api
app.include_router(referrals.router, prefix="/api")
app.include_router(earnings.router, prefix="/api")
app.include_router(commissions.router, prefix="/api") # internally prefix /api/commissions
app.include_router(revenue.router, prefix="/api")
app.include_router(settings.router, prefix="/api")
app.include_router(user_settings.router, prefix="/api")  # User settings
app.include_router(user_missions.router, prefix="/api")  # Missions system
app.include_router(user_profile.router)  # User profile — prefix /api/profile is set internally
app.include_router(stripe_connect.router)  # router itself carries prefix="/api/stripe/connect"
app.include_router(security.router, prefix="/api")
app.include_router(firewall_scanner.router, prefix="/api")
app.include_router(users.router, prefix="/api")
app.include_router(permissions.router, prefix="/api")
app.include_router(admin_fraud.router, prefix="/api")
app.include_router(staff_referrals.router, prefix="/api")
app.include_router(admin_contact.router, prefix="/api")
from api.routes.admin import refunds as admin_refunds_routes, user_emails as admin_user_emails_routes
app.include_router(admin_refunds_routes.router, prefix="/api")  # /api/control/refunds (admin Refunds page)
from api.routes.admin import waitlist as admin_waitlist_routes
app.include_router(admin_waitlist_routes.router, prefix="/api")  # /api/control/waitlist (admin Waitlist page)
app.include_router(admin_user_emails_routes.router, prefix="/api")  # /api/control/user-emails (admin "Email a user")
from api.routes.admin import payout_tracker as admin_payout_tracker_routes
app.include_router(admin_payout_tracker_routes.router, prefix="/api")  # /api/control/payout-tracker (admin Payout Tracker)
from api.routes.admin import creators as admin_creators_routes
app.include_router(admin_creators_routes.router, prefix="/api")  # /api/control/creators (admin Creators: the UGC campaign)
from api.routes.admin import account as admin_account_routes, activity as admin_activity_routes
app.include_router(admin_account_routes.router, prefix="/api")  # /api/control/account (admin changes own password)
app.include_router(admin_activity_routes.router, prefix="/api")  # /api/control/activity (who did what, and when)
from api.routes.admin import team as admin_team_routes
app.include_router(admin_team_routes.router, prefix="/api")  # /api/control/team (admin team, roles and access)
from api.routes import public_checkup as public_checkup_routes
app.include_router(public_checkup_routes.router)  # /api/public/checkup (ad checkup before signup, lavoo.io/checkup)
# Shared check-up cards: the key for a link, and its public preview text.
from api.routes.decision_engine import checkup_share as checkup_share_routes
app.include_router(checkup_share_routes.router)  # /api/checkup-share, /api/public/checkup-share
app.include_router(signals.router, prefix="/api")

app.include_router(dashboard.router, prefix="/api")
app.include_router(admin_content.router, prefix="/api")
app.include_router(email_service.router)
app.include_router(notifications.router, prefix="/api")
from api.routes.community import community as community_routes
app.include_router(community_routes.router)  # internally prefixed /api/community
from api.routes.marketplace import marketplace as marketplace_routes
app.include_router(marketplace_routes.router)  # internally prefixed /api/marketplace
from api.routes.admin.mvp_features import admin_router as mvp_admin_router, public_router as mvp_public_router
app.include_router(mvp_admin_router)  # /api/admin/mvp-features
app.include_router(mvp_public_router)  # /api/mvp-features + /api/mvp-features/stream

# Note: Index/catch-all router removed as we're using Next.js frontend
