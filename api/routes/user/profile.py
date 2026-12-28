from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile, File
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional, List
import base64
import binascii
import re

from api.routes.auth.login import get_current_user
from api.routes.dependencies import decision_engine_access_ends_at, has_decision_engine_access
from subscriptions.free_trial import free_trial_active, free_trial_ends_at
from api.utils.sub_utils import sync_user_subscription
from database.pg_connections import get_db

# Import PostgreSQL user models
from database.pg_models import User, CommunityDiscussion, DiscussionLike, Subscriptions
from subscriptions.lifetime_premium import lifetime_premium_active
from api.routes.user.stats import (
    _resolve_level,
    compute_user_execution_score,
    compute_user_mission_pulse,
)

router = APIRouter(prefix="/api/profile", tags=["profile"])


def resolve_user_plan_tier(db: Session, user: User) -> str:
    """Resolve the user's current plan tier ('starter' | 'pro' | 'premium')."""
    if lifetime_premium_active(user) or free_trial_active(user):
        return "premium"
    if getattr(user, "is_partner", False):
        partner_until = getattr(user, "partner_premium_until", None)
        if partner_until:
            return "premium"
    sub_status = (getattr(user, "subscription_status", None) or "").lower()
    if sub_status in ("premium",):
        return "premium"
    try:
        latest_sub = (
            db.query(Subscriptions)
            .filter(
                Subscriptions.user_id == user.id,
                Subscriptions.status.in_(("completed", "active", "paid", "successful", "succeeded")),
            )
            .order_by(Subscriptions.id.desc())
            .first()
        )
        if latest_sub:
            from subscriptions.commission_service import CommissionService
            resolved = CommissionService._subscription_tier(latest_sub)
            if resolved in ("pro", "premium"):
                return resolved
    except Exception:
        pass
    if sub_status in ("active", "trialing", "pro", "enterprise"):
        pref = (getattr(user, "preferred_plan_tier", None) or "").lower()
        return pref if pref in ("pro", "premium") else "pro"
    return "starter"


def _has_paid_profile_features(user: User) -> bool:
    sub_status = (getattr(user, "subscription_status", None) or "Free").lower()
    return (
        sub_status in ("active", "trialing", "pro", "premium", "enterprise")
        or lifetime_premium_active(user)
        or free_trial_active(user)
        or bool(getattr(user, "is_admin", False) or getattr(user, "is_partner", False))
    )


class ProfileUpdateRequest(BaseModel):
    """Profile update request model"""
    name: Optional[str] = None
    username: Optional[str] = None
    company_name: Optional[str] = None
    industry: Optional[str] = None
    location: Optional[str] = None
    venture_stage: Optional[str] = None
    bio: Optional[str] = None
    expertise: Optional[List[str]] = None
    open_to: Optional[List[str]] = None
    recent_wins: Optional[List[str]] = None


class PinPostsRequest(BaseModel):
    post_ids: List[int]


class PrivacyToggleRequest(BaseModel):
    hide_public_metrics: bool


def _clean_optional_str(value: Optional[str], max_len: Optional[int] = None) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned[:max_len] if max_len else cleaned


def _clean_str_list(items: Optional[List[str]], limit: Optional[int] = None) -> List[str]:
    if not isinstance(items, list):
        return []
    cleaned = [str(item).strip() for item in items if isinstance(item, str) and str(item).strip()]
    return cleaned[:limit] if limit is not None else cleaned


@router.get("")
def get_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get current user profile"""
    sync_user_subscription(db, current_user)

    # Fetch pinned build room posts
    pinned_posts = []
    pinned_ids = getattr(current_user, 'pinned_profile_post_ids', None) or []
    if pinned_ids:
        discussions = db.query(CommunityDiscussion).filter(
            CommunityDiscussion.id.in_(pinned_ids),
            CommunityDiscussion.user_id == current_user.id
        ).all()
        for d in discussions:
            pinned_posts.append({
                "id": d.id,
                "title": d.title,
                "content": d.content[:140] if d.content else "",
                "channel": d.channel.name if d.channel else "general",
                "like_count": d.like_count or 0,
                "reply_count": d.reply_count or 0,
                "created_at": d.created_at.isoformat() if d.created_at else None
            })

    saved_username = getattr(current_user, 'username', None)
    username_val = saved_username or re.sub(r'[^a-zA-Z0-9]', '', current_user.name.lower() if current_user.name else 'user')
    raw_expertise = getattr(current_user, 'expertise', None)
    raw_open_to = getattr(current_user, 'open_to', None)
    raw_wins = getattr(current_user, 'recent_wins', None)
    total_chops = current_user.total_chops or 0
    level_info = _resolve_level(total_chops)
    mission_pulse = compute_user_mission_pulse(db, current_user.id, include_private_details=True)
    execution_score = compute_user_execution_score(db, current_user.id)
    plan_tier = resolve_user_plan_tier(db, current_user)
    sub_expires = getattr(current_user, 'subscription_expires_at', None)

    return {
        "id": current_user.id,
        "name": current_user.name,
        "username": username_val,
        "has_custom_username": bool(saved_username),
        "email": current_user.email,
        "company_name": current_user.company_name or "",
        "industry": current_user.industry or "",
        "location": getattr(current_user, 'location', None) or "",
        "venture_stage": getattr(current_user, 'venture_stage', None) or "",
        "bio": current_user.bio or "",
        "avatar_url": current_user.avatar_url,
        "role": getattr(current_user, 'role', 'normal_user') or 'normal_user',
        "is_admin": bool(getattr(current_user, 'is_admin', False)),
        "is_staff": bool(getattr(current_user, 'is_staff', False) or getattr(current_user, 'is_partner', False) or getattr(current_user, 'role', None) in ('staff', 'admin')),
        "is_partner": bool(getattr(current_user, 'is_partner', False)),
        # When a partner's free 6 months of Premium end (subscriptions/partner_service.py).
        "partner_premium_until": current_user.partner_premium_until.isoformat() if getattr(current_user, 'partner_premium_until', None) else None,
        # Premium forever, without paying (subscriptions/lifetime_premium.py).
        "lifetime_premium": lifetime_premium_active(current_user),
        "is_moderator": bool(getattr(current_user, 'role', None) == 'moderator' or getattr(current_user, 'is_staff', False) or getattr(current_user, 'is_partner', False) or getattr(current_user, 'role', None) in ('staff', 'admin') or getattr(current_user, 'is_admin', False)),
        "subscription_status": current_user.subscription_status or "Free",
        "subscription_plan": current_user.subscription_plan,
        "plan_tier": plan_tier,
        "subscription_expires_at": sub_expires.isoformat() if sub_expires else None,
        "stripe_payment_method_id": getattr(current_user, 'stripe_payment_method_id', None),
        "has_saved_card": bool(getattr(current_user, 'stripe_payment_method_id', None)),
        "card_last4": getattr(current_user, 'card_last4', None),
        "card_brand": getattr(current_user, 'card_brand', None),
        "card_exp_month": getattr(current_user, 'card_exp_month', None),
        "card_exp_year": getattr(current_user, 'card_exp_year', None),
        # Can they open the Decision Engine? Subscribers, admins, and new
        # accounts in their free trial (api/routes/dependencies.py).
        "decision_engine_access": has_decision_engine_access(current_user),
        # When the free trial ("3 days of Premium") ends, while it lasts.
        "free_trial_ends_at": free_trial_ends_at(current_user).isoformat() if free_trial_active(current_user) else None,
        # When Decision Engine access stops: the trial's end if the trial is the
        # ONLY reason they have access (not paying, not an admin), else None.
        # The app shuts the Decision Engine at that moment without a reload.
        "decision_engine_access_ends_at": decision_engine_access_ends_at(current_user),
        "is_beta_user": getattr(current_user, 'is_beta_user', False),
        "total_chops": total_chops,
        "login_streak": current_user.login_streak or 0,
        "execution_score": execution_score,
        "mission_pulse": mission_pulse,
        **level_info,
        "hide_public_metrics": getattr(current_user, 'hide_public_metrics', False),
        "referral_code": current_user.referral_code or "",
        "expertise": _clean_str_list(raw_expertise, limit=5),
        "open_to": _clean_str_list(raw_open_to),
        "recent_wins": _clean_str_list(raw_wins),
        "pinned_posts": pinned_posts,
        "pinned_ids": pinned_ids,
        "created_at": current_user.created_at.isoformat() if current_user.created_at else None,
    }


@router.put("")
def update_profile(
    profile_data: ProfileUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update user profile"""
    try:
        if profile_data.expertise is not None and len(profile_data.expertise) > 5:
            raise HTTPException(status_code=400, detail="Expertise list cannot exceed 5 items.")

        if profile_data.name is not None:
            clean_name = profile_data.name.strip()
            if not clean_name:
                raise HTTPException(status_code=400, detail="Full name cannot be empty.")
            current_user.name = clean_name
        if profile_data.username is not None and profile_data.username.strip():
            clean_username = re.sub(r'[^a-zA-Z0-9_]', '', profile_data.username.strip().lower())
            if not clean_username:
                raise HTTPException(status_code=400, detail="Username must use letters, numbers, or underscores.")
            if clean_username != (getattr(current_user, 'username', None) or ''):
                existing = db.query(User).filter(User.username == clean_username, User.id != current_user.id).first()
                if existing:
                    raise HTTPException(status_code=400, detail="Username is already taken.")
                current_user.username = clean_username
        if profile_data.company_name is not None:
            current_user.company_name = _clean_optional_str(profile_data.company_name, 255)
        if profile_data.industry is not None:
            current_user.industry = _clean_optional_str(profile_data.industry, 100)
        if profile_data.location is not None:
            current_user.location = _clean_optional_str(profile_data.location, 100)
        if profile_data.venture_stage is not None:
            current_user.venture_stage = _clean_optional_str(profile_data.venture_stage, 100)
        if profile_data.bio is not None:
            current_user.bio = _clean_optional_str(profile_data.bio)
        if profile_data.expertise is not None:
            current_user.expertise = _clean_str_list(profile_data.expertise, limit=5)
        if profile_data.open_to is not None:
            current_user.open_to = _clean_str_list(profile_data.open_to)
        if profile_data.recent_wins is not None:
            current_user.recent_wins = _clean_str_list(profile_data.recent_wins)

        db.commit()
        db.refresh(current_user)

        saved_username = getattr(current_user, 'username', None)
        username_val = saved_username or re.sub(r'[^a-zA-Z0-9]', '', current_user.name.lower() if current_user.name else 'user')

        return {
            "success": True,
            "message": "Profile updated successfully",
            "data": {
                "id": current_user.id,
                "name": current_user.name,
                "username": username_val,
                "has_custom_username": bool(saved_username),
                "email": current_user.email,
                "company_name": current_user.company_name or "",
                "industry": current_user.industry or "",
                "location": current_user.location or "",
                "venture_stage": current_user.venture_stage or "",
                "bio": current_user.bio or "",
                "avatar_url": current_user.avatar_url,
                "expertise": current_user.expertise or [],
                "open_to": current_user.open_to or [],
                "recent_wins": current_user.recent_wins or [],
                "subscription_status": current_user.subscription_status or "Free",
            }
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to update profile: {str(e)}")


@router.put("/privacy")
def update_profile_privacy(
    payload: PrivacyToggleRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Toggle public metric privacy (Pro/Paid feature only)."""
    if not _has_paid_profile_features(current_user):
        raise HTTPException(
            status_code=403,
            detail="Public metric privacy customization is a Pro feature. Please upgrade your account to enable."
        )

    current_user.hide_public_metrics = payload.hide_public_metrics
    db.commit()
    db.refresh(current_user)
    return {
        "success": True,
        "hide_public_metrics": current_user.hide_public_metrics,
        "message": "Public metric privacy updated."
    }


@router.put("/pin-posts")
def update_pinned_posts(
    payload: PinPostsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Pin up to 3 favorite Build Room posts to profile (Pro/Paid feature only)."""
    if not _has_paid_profile_features(current_user):
        raise HTTPException(
            status_code=403,
            detail="Pinning favorite decision posts is a Pro feature. Please upgrade your account to enable."
        )

    if len(payload.post_ids) > 3:
        raise HTTPException(status_code=400, detail="You can pin a maximum of 3 decision posts.")

    # Verify posts belong to the current user
    if payload.post_ids:
        owned_count = db.query(CommunityDiscussion).filter(
            CommunityDiscussion.id.in_(payload.post_ids),
            CommunityDiscussion.user_id == current_user.id
        ).count()
        if owned_count != len(payload.post_ids):
            raise HTTPException(status_code=400, detail="One or more selected posts do not belong to you.")

    current_user.pinned_profile_post_ids = payload.post_ids
    db.commit()
    db.refresh(current_user)
    return {
        "success": True,
        "pinned_ids": current_user.pinned_profile_post_ids,
        "message": "Pinned decision posts updated successfully."
    }


@router.post("/avatar")
async def upload_avatar(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Upload a user profile avatar. Accepts image files up to 5MB."""
    # Validate file type
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Only image files are allowed")

    # Read file content
    content = await file.read()

    # Limit to 5MB
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large. Maximum size is 5MB.")

    # Convert to base64 data URL for simple storage (no external storage required)
    mime_type = file.content_type
    b64 = base64.b64encode(content).decode("utf-8")
    data_url = f"data:{mime_type};base64,{b64}"

    # Store in avatar_url field
    current_user.avatar_url = data_url
    db.commit()

    return {"message": "Avatar uploaded successfully", "avatar_url": data_url}


@router.delete("/avatar")
def remove_avatar(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Clear the current user's profile avatar."""
    current_user.avatar_url = None
    db.commit()
    return {"success": True, "message": "Avatar removed", "avatar_url": None}


@router.get("/avatar/{user_id}")
def get_user_avatar(user_id: int, db: Session = Depends(get_db)):
    """Serve an uploaded user avatar as cacheable image bytes instead of base64 JSON blobs."""
    row = db.query(User.avatar_url).filter(User.id == user_id).first()
    raw = (row[0] or "").strip() if row else ""
    if not raw:
        raise HTTPException(status_code=404, detail="Avatar not found.")
    if raw.startswith("http://") or raw.startswith("https://"):
        return RedirectResponse(url=raw, status_code=307, headers={"Cache-Control": "public, max-age=3600"})
    match = re.match(r"data:(image/[a-zA-Z0-9.+-]+);base64,(.*)", raw, re.S)
    if not match:
        raise HTTPException(status_code=404, detail="Avatar not found.")
    try:
        picture = base64.b64decode(match.group(2))
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=404, detail="Avatar not found.")
    return Response(
        content=picture,
        media_type=match.group(1),
        headers={"Cache-Control": "public, max-age=86400"},
    )
