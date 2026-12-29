"""
Google OAuth Authentication Routes

Handles Google OAuth 2.0 login flow for user authentication.

Endpoints:
    - GET /auth/google/login - Initiate Google OAuth flow
    - GET /auth/google/callback - Handle OAuth callback

Requirements:
    - GOOGLE_CLIENT_ID environment variable
    - GOOGLE_CLIENT_SECRET environment variable
    - GOOGLE_REDIRECT_URI environment variable (e.g., http://localhost:8000/api/v1/auth/google/callback)
"""

import os
import secrets
import logging
from typing import Optional
from fastapi import APIRouter, HTTPException, Request, Query
from fastapi.responses import RedirectResponse
import httpx
from sqlalchemy.orm import Session
from datetime import datetime, timedelta, timezone

from database.pg_connections import get_db
from database.pg_models import User, Referral, NotificationType
from api.routes.auth.login import create_access_token, get_effective_role
from api.routes.auth.signup import pwd_context, generate_referral_code
from api.services.streak_service import update_login_streak
from api.services.notification_service import NotificationService
from api.services.acquisition import clean_signup_page, signup_source

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth/google", tags=["Google OAuth"])

# Google OAuth settings
# .strip(): a trailing newline/space pasted into Railway's env var editor is
# invisible there and in a browser URL bar (the authorization leg tolerates
# it), but httpx's form-encoded POST for the token exchange preserves it
# exactly, byte for byte — Google then rejects the token exchange with the
# same generic "doesn't comply with Google's OAuth 2.0 policy" message the
# authorization leg uses for a mismatched redirect_uri, with no indication
# the real cause is a stray trailing character rather than a wrong value.
GOOGLE_CLIENT_ID = (os.getenv("GOOGLE_CLIENT_ID") or "").strip() or None
GOOGLE_CLIENT_SECRET = (os.getenv("GOOGLE_CLIENT_SECRET") or "").strip() or None
# Defaults corrected to match reality, not just left as a placeholder: the
# route is actually mounted at /api/auth/google/callback (api/main.py mounts
# this router at prefix="/api"; the old /api/v1/... default 404s), and the
# frontend is lavoo.io in production, not a Vite dev server on :5173 — same
# class of stale-default bug found this session in stripe_connect.py and
# payout_service.py, which each broke a redirect/callback whenever the real
# env var was unset.
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "http://localhost:8000/api/auth/google/callback").strip()
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://lavoo.io").strip()

logger.info("[Google OAuth] configured redirect_uri=%r client_id_set=%s", GOOGLE_REDIRECT_URI, bool(GOOGLE_CLIENT_ID))

# Google OAuth URLs
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"


@router.get("/login")
def google_login(
    ref: Optional[str] = Query(None),
    utm_source: Optional[str] = Query(None),
    utm_campaign: Optional[str] = Query(None),
    signup_page: Optional[str] = Query(None),
):
    """
    Initiate Google OAuth flow.
    
    Args:
        ref (str, optional): Referral code to pass through OAuth flow
        
    Returns:
        RedirectResponse: Redirect to Google OAuth consent page
    """
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=500, detail="Google OAuth not configured (missing GOOGLE_CLIENT_ID)")
    
    # Build OAuth authorization URL
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "offline",
        "prompt": "consent",
    }
    
    # Keep referral and campaign attribution through Google's round trip.
    state_values = {}
    if ref:
        state_values["ref"] = ref
    if utm_source:
        state_values["utm_source"] = utm_source[:100]
    if utm_campaign:
        state_values["utm_campaign"] = utm_campaign[:150]
    # The page the Google button was on (register | checkup).
    if clean_signup_page(signup_page):
        state_values["signup_page"] = clean_signup_page(signup_page)
    if state_values:
        from urllib.parse import urlencode as _urlencode
        params["state"] = _urlencode(state_values)
    
    # Construct authorization URL. urlencode (not raw f-string interpolation)
    # so "openid email profile" becomes openid+email+profile / %20-encoded —
    # the previous version sent a literal unencoded space in the query
    # string, which happened to be tolerated here but is invalid URL syntax.
    from urllib.parse import urlencode
    auth_url = f"{GOOGLE_AUTH_URL}?{urlencode(params)}"
    
    logger.info(f"Initiating Google OAuth flow{' with referral: ' + ref if ref else ''}")
    
    return RedirectResponse(url=auth_url)


@router.get("/callback")
async def google_callback(
    request: Request,
    code: str = Query(...),
    state: Optional[str] = Query(None)
):
    """
    Handle Google OAuth callback.
    
    Exchanges authorization code for access token, fetches user info,
    creates/updates user in database, and redirects to frontend with JWT.
    
    Args:
        code (str): Authorization code from Google
        state (str, optional): State parameter (contains referral code if passed)
        
    Returns:
        RedirectResponse: Redirect to frontend with access token
    """
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise HTTPException(status_code=500, detail="Google OAuth not configured")
    
    try:
        # Extract referral code from state if present
        from urllib.parse import parse_qs
        state_values = parse_qs(state or "", keep_blank_values=False)
        referral_code = (state_values.get("ref") or [None])[0]
        utm_source = (state_values.get("utm_source") or [None])[0]
        utm_campaign = (state_values.get("utm_campaign") or [None])[0]
        signup_page = clean_signup_page((state_values.get("signup_page") or [None])[0])
        
        # Exchange authorization code for access token
        async with httpx.AsyncClient() as client:
            token_response = await client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": GOOGLE_CLIENT_ID,
                    "client_secret": GOOGLE_CLIENT_SECRET,
                    "redirect_uri": GOOGLE_REDIRECT_URI,
                    "grant_type": "authorization_code",
                }
            )
            
            if token_response.status_code != 200:
                logger.error(f"Google token exchange failed: {token_response.text}")
                raise HTTPException(status_code=400, detail="Failed to exchange authorization code")
            
            tokens = token_response.json()
            access_token = tokens.get("access_token")
            
            # Fetch user info from Google
            userinfo_response = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"}
            )
            
            if userinfo_response.status_code != 200:
                logger.error(f"Failed to fetch Google user info: {userinfo_response.text}")
                raise HTTPException(status_code=400, detail="Failed to fetch user information")
            
            user_info = userinfo_response.json()
        
        # Extract user details
        google_id = user_info.get("id")
        email = user_info.get("email")
        name = user_info.get("name")
        picture = user_info.get("picture")
        
        if not google_id or not email:
            raise HTTPException(status_code=400, detail="Missing required user information from Google")
        
        # Get database session
        db: Session = next(get_db())
        
        try:
            # User has no google_id/profile_image_url/email_verified columns —
            # this previously filtered/assigned all three, raising an
            # AttributeError on the very first query for every single
            # attempt (new signup, existing user, all alike), which the
            # broad except below silently turned into a generic
            # ?error=oauth_failed redirect. Matched by email only, same as
            # every other lookup in this codebase (see e.g.
            # subscriptions/flutterwave.py's /verify).
            user = db.query(User).filter(User.email == email).first()
            # True only when this sign-in creates the account (the website
            # then sends Meta's CompleteRegistration once; never on a login).
            new_account = user is None

            if user:
                user.avatar_url = picture or user.avatar_url
                user.last_login = datetime.now(timezone.utc)
                logger.info(f"Existing user logged in via Google: {email}")
            else:
                # New account via Google: password/confirm_password are
                # NOT NULL columns with no OAuth carve-out, so a real (but
                # unusable — the user never sees it) hash goes in both,
                # matching signup.py's pattern of hashing into each field
                # rather than leaving either unset.
                placeholder_password = pwd_context.hash(secrets.token_urlsafe(32))

                user_refcode = generate_referral_code()
                while db.query(User).filter(User.referral_code == user_refcode).first():
                    user_refcode = generate_referral_code()

                referrer = None
                if referral_code:
                    referrer = db.query(User).filter(User.referral_code == referral_code).first()
                came_from_referral_link = referrer is not None

                # No referral code at all — auto-assign a staff member from
                # the pool. Same logic and rate treatment as manual signup;
                # see api/routes/auth/signup.py's verify_signup.
                via_staff_pool = False
                if not referrer:
                    from api.services.staff_referral_service import assign_next_staff_referrer
                    referrer = assign_next_staff_referrer(db)
                    via_staff_pool = referrer is not None

                user = User(
                    email=email,
                    name=name or email.split("@")[0],
                    avatar_url=picture,
                    password=placeholder_password,
                    confirm_password=placeholder_password,
                    referral_code=user_refcode,
                    referrer_code=referrer.referral_code if referrer else None,
                    is_active=True,
                    created_at=datetime.now(timezone.utc),
                    last_login=datetime.now(timezone.utc),
                    acquisition_source=signup_source(
                        referral_code if came_from_referral_link else None,
                        utm_source,
                    ),
                    utm_source=(utm_source or "")[:100] or None,
                    utm_campaign=(utm_campaign or "")[:150] or None,
                    signup_page=signup_page,
                )

                from subscriptions.beta_service import BetaService
                BetaService.initialize_grace_period(user, db)

                db.add(user)
                db.flush()  # assigns user.id, needed for the Referral row below
                logger.info(f"New user created via Google OAuth: {email}")

                # Sign-up chops (api/services/chops_ledger.py): 50 with no
                # referral code; 80 each to the new member and the referrer
                # with one. A staff member from the pool gets none.
                from api.services import chops_ledger
                referrer_chops = chops_ledger.award_signup_chops(db, user, referrer, via_staff_pool)
                if referrer:
                    referrer.referral_count = (referrer.referral_count or 0) + 1
                    db.add(Referral(
                        referrer_id=referrer.id,
                        referred_user_id=user.id,
                        chops_awarded=referrer_chops,
                        created_at=datetime.now(timezone.utc),
                        via_staff_pool=via_staff_pool,
                    ))
                    if not via_staff_pool:
                        NotificationService.create_notification(
                            db=db,
                            user_id=referrer.id,
                            type=NotificationType.REFERRAL_REGISTERED.value,
                            title=f"New referral! +{referrer_chops} chops",
                            message=f"{user.name} signed up with your referral code. You earned {referrer_chops} chops!",
                            link="/l/earnings",
                        )
                    logger.info(
                        f"New user created via Google OAuth with "
                        f"{'staff-pool assignment' if via_staff_pool else f'referral: {referral_code}'}"
                    )
                joined_chops = chops_ledger.REFERRED_SIGNUP_CHOPS if referrer_chops else chops_ledger.SIGNUP_CHOPS
                NotificationService.create_notification(
                    db=db,
                    user_id=user.id,
                    type=NotificationType.REFERRAL_REGISTERED.value,
                    title="Welcome Bonus!",
                    message=(f"You received {joined_chops} chops for joining with a referral code." if referrer_chops
                             else f"You received {joined_chops} chops for joining Lavoo!"),
                    link="/dashboard/earnings",
                )

            update_login_streak(db, user)

            db.commit()
            db.refresh(user)

            # sub must be the user's email, not id — get_current_user (the
            # dependency every authenticated endpoint uses) decodes `sub`
            # and looks the user up by User.email == sub. This previously
            # put the numeric id in `sub`, which would have made every
            # request with this token fail auth even had the rest of this
            # function not already been crashing before reaching here.
            effective_role = get_effective_role(user)
            jwt_token = create_access_token(
                data={
                    "sub": user.email,
                    "id": user.id,
                    "role": effective_role,
                    "is_admin": bool(user.is_admin),
                },
                expires_delta=timedelta(days=30)
            )

            # Redirect to frontend with token
            redirect_url = f"{FRONTEND_URL}/auth/callback?token={jwt_token}&user_id={user.id}&role={effective_role}"
            if new_account:
                redirect_url += "&new_account=1"

            logger.info(f"Google OAuth successful for user {email}, redirecting to frontend")
            
            return RedirectResponse(url=redirect_url)
            
        finally:
            db.close()
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Google OAuth callback error: {e}", exc_info=True)
        # Redirect to frontend with error
        error_url = f"{FRONTEND_URL}/login?error=oauth_failed"
        return RedirectResponse(url=error_url)
