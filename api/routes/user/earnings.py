from fastapi import APIRouter, Depends, HTTPException, Header, Cookie
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, and_, case, extract
from datetime import datetime, timedelta, timezone
from typing import Optional
from jose import jwt, JWTError
import traceback
from decimal import Decimal

from database.pg_connections import get_db
from database.pg_models import User, Referral, Subscriptions, Commission
from subscriptions.commission_service import CommissionService

from api.routes.auth.login import get_current_user

router = APIRouter(prefix="", tags=["earnings"])

COMMISSION_RATE = 0.4           # 40% — fallback/legacy flat rate; see CommissionService._get_rate_for_referrer
COMMISSION_RATE_PARTNER = 0.5   # 50% — actual payout for partners/staff (not shown)

# A successful payment lands in Subscriptions.status under a different
# word depending on which provider wrote it — Flutterwave uses
# "successful", Stripe uses "completed" (see subscriptions/stripe.py).
# "succeeded"/"paid"/"active" cover older/other write paths. Matches the
# same set already used elsewhere (api/main.py, api/utils/sub_utils.py,
# api/routes/admin/revenue.py) — filtering on "successful" alone silently
# drops every Stripe-paid referral from "paid this month" counts.
PAID_SUBSCRIPTION_STATUSES = ('completed', 'active', 'paid', 'successful', 'succeeded')


# Remove local get_user_id_from_request and risky SECRET_KEY fallback


def get_month_ranges():
    """Pre-calculate month ranges to avoid repeated calculations"""
    today = datetime.now()
    first_day_this_month = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    if today.month == 1:
        last_month = today.replace(year=today.year-1, month=12, day=1)
    else:
        # Reset day to 1 FIRST to avoid day-out-of-range errors
        # e.g. March 31 -> replace(month=2) would fail since Feb has no day 31
        last_month = today.replace(day=1, month=today.month-1)

    first_day_last_month = last_month.replace(day=1)
    last_day_last_month = (last_month.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)

    return {
        'this_month_start': first_day_this_month,
        'last_month_start': first_day_last_month,
        'last_month_end': last_day_last_month
    }



@router.get("/user/me")
def get_current_user_data(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get current user's data - OPTIMIZED"""
    # current_user is already the User object from DB
    return {
        "id": current_user.id,
        "name": current_user.name,
        "email": current_user.email,
        "total_chops": current_user.total_chops or 0,
        "referral_chops": current_user.referral_chops or 0,
        "referral_count": current_user.referral_count or 0,
        "referral_code": current_user.referral_code or "",
        "subscription_status": current_user.subscription_status or "inactive",
        "subscription_plan": current_user.subscription_plan or "free",
        "created_at": current_user.created_at.isoformat() if current_user.created_at else None
    }
        



@router.get("/earnings/summary")
def get_earnings_summary(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get earnings summary - commission-based model"""
    user_id = current_user.id
    try:
        print(f"[/earnings/summary] Starting for user {user_id}")
        date_ranges = get_month_ranges()
        
        referral_user_ids_subquery = db.query(Referral.referred_user_id).filter(
            Referral.referrer_id == user_id
        ).subquery()

        # Count paid referrals (users who have an 'active' subscription status)
        paid_referrals = db.query(func.count(User.id)).filter(
            User.id.in_(db.query(referral_user_ids_subquery.c.referred_user_id)),
            func.lower(User.subscription_status) == "active"
        ).scalar() or 0
        
        # Calculate commissions from the Commission table (more accurate).
        # 'auto_settled' (a Flutterwave subaccount split, or the new
        # immediate-payout path) counts as paid — it previously matched
        # neither case here, so a freshly auto-settled commission vanished
        # from both totals until something else (like an admin action)
        # happened to touch it. It's later flipped to 'paid' once the
        # payout webhook confirms completion; both statuses mean money
        # already moved, so both belong in the paid bucket.
        #
        # GROUPED BY CURRENCY: a referrer can have commissions in more than
        # one currency (a Stripe/USD referral and a Flutterwave/NGN referral
        # both crediting the same user) — summing Commission.amount across
        # currencies with no grouping added raw NGN and raw USD figures
        # together into one number, then the frontend labelled the result
        # with a bare "$". Confirmed live: user 16 had ['NGN', 'USD'] with a
        # blended "total" of 439.91 that was neither a real NGN nor a real
        # USD amount. Every currency actually present gets its own row here;
        # the frontend renders one stat-card set per currency as tabs.
        commission_rows = db.query(
            Commission.currency,
            func.sum(case((Commission.status.in_(['paid', 'auto_settled']), Commission.amount), else_=0)).label('paid_amount'),
            func.sum(case((Commission.status.in_(['pending', 'processing', 'approved']), Commission.amount), else_=0)).label('pending_amount'),
            func.count(case((Commission.status.in_(['paid', 'auto_settled']), 1), else_=None)).label('paid_count')
        ).filter(Commission.user_id == user_id).group_by(Commission.currency).all()

        print(f"[DEBUG] Raw Commission Stats for User {user_id}: {commission_rows}")

        by_currency = []
        for row in commission_rows:
            currency = row.currency or "USD"
            paid = float(row.paid_amount or 0)
            pending = float(row.pending_amount or 0)
            by_currency.append({
                "currency": currency,
                "paid": paid,
                "pending": pending,
                "total": paid + pending,
            })
        # Stable order, largest total first, so the frontend's default tab
        # is whichever currency this referrer actually earns the most in.
        by_currency.sort(key=lambda c: c["total"], reverse=True)

        # Legacy top-level fields (still consumed by a couple of older
        # callers) now report the PRIMARY currency's own figures instead of
        # a cross-currency blend — never a mix of two units pretending to be
        # one number. Falls back to 0 for a referrer with no commissions yet.
        primary = by_currency[0] if by_currency else {"paid": 0.0, "pending": 0.0, "total": 0.0, "currency": "USD"}
        paid_commissions = primary["paid"]
        pending_commissions = primary["pending"]
        total_commissions = primary["total"]
        
        # Count distinct paid referrals from Commission table if possible, or fallback to subscription query
        # Actually, using the previous query for paid_referrals count is fine as it counts users who successfully subscribed
        
        print(f"[/earnings/summary] Commissions: Paid=${paid_commissions}, Pending=${pending_commissions}, Total=${total_commissions}")
        
        # Get referral stats
        stats = db.query(
            func.count(Referral.id).label('total_referrals'),
            func.coalesce(func.sum(Referral.chops_awarded), 0).label('referral_chops'),
            func.sum(case((Referral.created_at >= date_ranges['this_month_start'], 1), else_=0)).label('this_month'),
            func.sum(case((and_(
                Referral.created_at >= date_ranges['last_month_start'],
                Referral.created_at <= date_ranges['last_month_end']
            ), 1), else_=0)).label('last_month')
        ).filter(Referral.referrer_id == user_id).first()
        
        total_referrals = stats.total_referrals or 0
        referral_chops = int(stats.referral_chops or 0)
        this_month_count = int(stats.this_month or 0)
        last_month_count = int(stats.last_month or 0)
        
        # Calculate growth rate
        if last_month_count == 0 and this_month_count == 0:
            growth_rate = 0.0
        elif last_month_count == 0 and this_month_count > 0:
            growth_rate = 100.0
        elif last_month_count > 0 and this_month_count == 0:
            growth_rate = -100.0
        else:
            growth_rate = round(((this_month_count - last_month_count) / last_month_count) * 100, 1)
        
        print(f"[/earnings/summary] Growth rate: {growth_rate}%")
        
        result_payload = {
            "totalCommissions": total_commissions,
            "paidCommissions": paid_commissions,
            "pendingCommissions": pending_commissions,
            # Authoritative multi-currency breakdown — one entry per
            # currency this referrer actually has commissions in, each
            # correctly summed within its own currency. The frontend renders
            # this as currency tabs instead of trusting the single blended
            # totalCommissions/paidCommissions/pendingCommissions above,
            # which only ever reflect the primary (largest) currency.
            "byCurrency": by_currency,
            "totalPaidReferrals": paid_referrals,
            "referralChops": referral_chops,
            "growthRate": growth_rate,
            "totalRevenue": total_commissions,
            "transactions": total_referrals,
            "avgOrderValue": round(total_commissions / paid_referrals, 2) if paid_referrals > 0 else 0,
            # The real rate this referrer actually earns — 50% for a
            # partner/staff member, 40% for a subscribed/active referrer,
            # 15% on the free plan. Previously hidden behind a hardcoded 40
            # for partners; an assigned role's privilege (e.g. Staff's 50%
            # rate) has to actually show up here, not just change what gets
            # paid out silently. See _get_rate_for_referrer.
            "commissionRate": int(CommissionService._get_rate_for_referrer(user_id, db) * 100)
        }
        print(f"[/earnings/summary] RETURNING PAYLOAD: {result_payload}")
        return result_payload

    except Exception as e:
        print(f"[ERROR] /earnings/summary: {str(e)}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to fetch earnings summary: {str(e)}")


@router.get("/api/referrals/stats")
def get_referral_stats(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get referral statistics"""
    user_id = current_user.id
    try:
        print(f"[/api/referrals/stats] Starting for user {user_id}")
        date_ranges = get_month_ranges()
        
        # Basic referral stats
        stats = db.query(
            func.count(Referral.id).label('total'),
            func.coalesce(func.sum(Referral.chops_awarded), 0).label('chops'),
            func.sum(case((Referral.created_at >= date_ranges['this_month_start'], 1), else_=0)).label('this_month')
        ).filter(Referral.referrer_id == user_id).first()
        
        # Get recent referrals with user info
        recent_refs = db.query(Referral).options(
            joinedload(Referral.referred_user)
        ).filter(
            Referral.referrer_id == user_id
        ).order_by(
            Referral.created_at.desc()
        ).limit(10).all()
        
        recent_referrals = [
            {
                "id": ref.id,
                "referred_user_email": ref.referred_user.email if ref.referred_user else "Unknown",
                "referred_user_name": ref.referred_user.name if ref.referred_user else "Unknown",
                "chops_awarded": ref.chops_awarded or 0,
                "created_at": ref.created_at.isoformat() if ref.created_at else None
            }
            for ref in recent_refs
        ]
        
        print(f"[/api/referrals/stats] ✅ Complete")
        return {
            "total_referrals": stats.total or 0,
            "total_chops_earned": int(stats.chops or 0),
            "referrals_this_month": int(stats.this_month or 0),
            "recent_referrals": recent_referrals
        }
        
    except Exception as e:
        print(f"[ERROR] /api/referrals/stats: {str(e)}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to fetch referral stats: {str(e)}")


@router.get("/earnings/monthly")
def get_monthly_performance(
    months: int = 6,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get monthly performance with commission calculations"""
    user_id = current_user.id
    try:
        print(f"[/earnings/monthly] Starting for user {user_id}")
        today = datetime.now()
        monthly_data = []
        
        # Build month ranges
        month_ranges = []
        for i in range(months):
            if today.month - i <= 0:
                month = today.month - i + 12
                year = today.year - 1
            else:
                month = today.month - i
                year = today.year
            
            month_start = datetime(year, month, 1)
            if month == 12:
                month_end = datetime(year + 1, 1, 1) - timedelta(days=1)
            else:
                month_end = datetime(year, month + 1, 1) - timedelta(days=1)
            
            month_ranges.append((month_start, month_end))
        
        oldest_date = month_ranges[-1][0]
        
        # Get all referrals in date range
        all_refs = db.query(
            Referral.id,
            Referral.created_at,
            Referral.referred_user_id,
            Referral.chops_awarded
        ).filter(
            Referral.referrer_id == user_id,
            Referral.created_at >= oldest_date
        ).all()
        
        print(f"[/earnings/monthly] Found {len(all_refs)} referrals")
        
        # Get referred user IDs
        referred_user_ids = [ref.referred_user_id for ref in all_refs]
        
        # Get subscription payments for referred users
        if referred_user_ids:
            subscription_payments = db.query(
                Subscriptions.user_id,
                Subscriptions.amount,
                Subscriptions.currency,
                Subscriptions.created_at,
                Subscriptions.status
            ).filter(
                Subscriptions.user_id.in_(referred_user_ids),
                Subscriptions.status.in_(PAID_SUBSCRIPTION_STATUSES),
                Subscriptions.created_at >= oldest_date
            ).all()
            
            print(f"[/earnings/monthly] Found {len(subscription_payments)} successful payments")
        else:
            subscription_payments = []

        # Commission actually earned, fetched once for the whole range and
        # bucketed per month below — NOT recomputed from referred-user
        # payments × the referrer's current rate (see
        # /earnings/monthly/{year}/{month}'s own comment for why that drifts
        # from the real, already-recorded amount).
        commission_rows = db.query(
            Commission.currency,
            Commission.amount,
            Commission.created_at
        ).filter(
            Commission.user_id == user_id,
            Commission.created_at >= oldest_date
        ).all()

        # Process each month
        for month_start, month_end in reversed(month_ranges):
            # Referrals made this month
            month_refs = [
                ref for ref in all_refs
                if month_start <= ref.created_at <= month_end
            ]
            
            # Chops earned this month
            month_chops = sum(ref.chops_awarded or 0 for ref in month_refs)
            
            # Payments made by referred users this month
            month_payments = [
                payment for payment in subscription_payments
                if month_start <= payment.created_at <= month_end
            ]
            
            # Commission actually earned this month, summed from the real
            # Commission rows (see commission_rows above). GROUPED BY
            # CURRENCY, same reasoning as /earnings/summary above: a NGN row
            # and a USD row summed together with no grouping produced one
            # meaningless blended figure.
            month_commission_rows = [
                c for c in commission_rows
                if month_start <= c.created_at <= month_end
            ]
            commission_by_currency: dict = {}
            for c in month_commission_rows:
                currency = c.currency or "USD"
                commission_by_currency[currency] = commission_by_currency.get(currency, 0.0) + float(c.amount)
            commission_by_currency = {
                currency: round(total, 2) for currency, total in commission_by_currency.items()
            }
            # Legacy single-number fields now report the largest currency's
            # figure only (never a cross-currency blend) — kept for any
            # older consumer; the frontend should prefer commission_by_currency.
            month_commissions = max(commission_by_currency.values(), default=0.0)

            # Count paid users this month (users who made payment) — this
            # already correctly scopes to month_payments; the previous
            # paid_referral_count below re-derived it via a separate query
            # that ALSO required User.subscription_status == "active" right
            # now, which wrongly drops a referred user who paid this month
            # but has since churned. Reuse this value directly instead.
            paid_users_this_month = len(set(p.user_id for p in month_payments))

            monthly_data.append({
                "month": month_start.strftime("%b"),
                "year": month_start.year,
                "referral_count": len(month_refs),
                "paid_referral_count": paid_users_this_month,
                "referral_chops": month_chops,
                "commission": month_commissions,
                "revenue": month_commissions,
                "commission_by_currency": commission_by_currency,
            })
        
        print(f"[/earnings/monthly] ✅ Complete: {len(monthly_data)} months")
        return monthly_data
        
    except Exception as e:
        print(f"[ERROR] /earnings/monthly: {str(e)}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to fetch monthly performance: {str(e)}")


@router.get("/earnings/available-years")
def get_available_years(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get list of years from 2025 onwards up to current year"""
    user_id = current_user.id
    try:
        print(f"[/earnings/available-years] Starting for user {user_id}")
        
        current_year = datetime.now().year
        
        # Always start from 2025 and go up to current year
        start_year = 2025
        years = list(range(start_year, current_year + 1))
        
        print(f"[/earnings/available-years] ✅ Years: {years}")
        return {"years": sorted(years, reverse=True)}  # Most recent first
        
    except Exception as e:
        print(f"[ERROR] /earnings/available-years: {str(e)}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to fetch available years: {str(e)}")


@router.get("/earnings/monthly/{year}/{month}")
def get_monthly_metrics_for_period(
    year: int,
    month: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get metrics for a specific month and year"""
    user_id = current_user.id
    try:
        print(f"[/earnings/monthly/{year}/{month}] Starting for user {user_id}")
        
        # Validate month
        if month < 1 or month > 12:
            raise HTTPException(status_code=400, detail="Month must be between 1 and 12")
        
        # Validate year (not too far in past or future)
        current_year = datetime.now().year
        if year < 2024 or year > current_year + 1:
            raise HTTPException(status_code=400, detail=f"Year must be between 2024 and {current_year + 1}")
        
        # Calculate month boundaries
        month_start = datetime(year, month, 1)
        if month == 12:
            month_end = datetime(year + 1, 1, 1) - timedelta(days=1)
        else:
            month_end = datetime(year, month + 1, 1) - timedelta(days=1)
        
        print(f"[/earnings/monthly/{year}/{month}] Date range: {month_start} to {month_end}")
        
        # Total Referrals: Users who registered with this user's referral code in this month
        month_referrals = db.query(
            func.count(Referral.id).label('referral_count'),
            func.coalesce(func.sum(Referral.chops_awarded), 0).label('referral_chops')
        ).filter(
            Referral.referrer_id == user_id,
            Referral.created_at >= month_start,
            Referral.created_at <= month_end
        ).first()
        
        referral_count = month_referrals.referral_count or 0
        referral_chops = int(month_referrals.referral_chops or 0)
        
        print(f"[/earnings/monthly/{year}/{month}] Referrals created in month: {referral_count}, Chops: {referral_chops}")
        
        # Paid Referrals for THIS SPECIFIC MONTH: distinct referred users who
        # made a successful payment within [month_start, month_end] — not
        # "however many of them currently happen to be active", which used
        # to ignore the month entirely and just report the referrer's
        # all-time active count on every month/year selected (confirmed:
        # the UI showed the same "Paid Referrals" figure switching between
        # different months, since this query never looked at month_start/
        # month_end at all). A referred user counts as "paid" for the month
        # they actually paid in, even if they've since churned.
        all_referred_user_ids = db.query(Referral.referred_user_id).filter(
            Referral.referrer_id == user_id
        ).subquery()

        paid_referral_count = db.query(func.count(func.distinct(Subscriptions.user_id))).filter(
            Subscriptions.user_id.in_(db.query(all_referred_user_ids.c.referred_user_id)),
            Subscriptions.status.in_(PAID_SUBSCRIPTION_STATUSES),
            Subscriptions.created_at >= month_start,
            Subscriptions.created_at <= month_end
        ).scalar() or 0

        print(f"[/earnings/monthly/{year}/{month}] Paid referrals (actually paid in this month): {paid_referral_count}")

        # Commission actually earned this month — summed straight from the
        # Commission rows themselves, NOT recomputed as "referred-user
        # payments this month × the referrer's CURRENT rate". That
        # recomputation used today's rate for every past month, and ignored
        # eligibility entirely (a payment outside the 6-month window, or a
        # second yearly payment, has no Commission row at all but still got
        # counted here) — e.g. a real $200 Commission showing as $250
        # because the referrer's rate had since changed. The actual amount
        # recorded at the time, for the rate and eligibility that applied
        # THEN, is always correct; a current-rate recomputation can only
        # drift from it. GROUPED BY CURRENCY — same reasoning as
        # /earnings/summary and /earnings/monthly.
        month_commissions_by_currency = db.query(
            Commission.currency,
            func.coalesce(func.sum(Commission.amount), 0).label('total_amount')
        ).filter(
            Commission.user_id == user_id,
            Commission.created_at >= month_start,
            Commission.created_at <= month_end
        ).group_by(Commission.currency).all()

        commission_by_currency = {
            (row.currency or "USD"): round(float(row.total_amount or 0), 2)
            for row in month_commissions_by_currency
        }
        # Legacy single-number field reports the largest currency only.
        month_commission = max(commission_by_currency.values(), default=0.0)

        print(f"[/earnings/monthly/{year}/{month}] Commission from payments in month: {commission_by_currency}")
        
        # Get month name
        month_name = month_start.strftime("%B")
        
        result = {
            "month": month_name,
            "month_number": month,
            "year": year,
            "referral_count": referral_count,
            "paid_referral_count": paid_referral_count,
            "referral_chops": referral_chops,
            "commission": month_commission,
            "revenue": month_commission,
            "commission_by_currency": commission_by_currency,
        }
        
        print(f"[/earnings/monthly/{year}/{month}] ✅ Complete")
        print(f"[/earnings/monthly/{year}/{month}] RETURNING PAYLOAD: {result}")
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] /earnings/monthly/{year}/{month}: {str(e)}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to fetch monthly metrics: {str(e)}")


@router.get("/earnings/rewards-overview")
def get_rewards_overview(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Unified Rewards -> Earnings overview backing v37 UI with real PostgreSQL data."""
    try:
        from api.services.rewards_service import compute_rewards_overview
        return compute_rewards_overview(db, current_user)
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] /earnings/rewards-overview: {str(e)}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Failed to fetch rewards overview: {str(e)}")


# Opportunities (Rewards -> Opportunities) is not open yet. People can ask to be
# on the early list, which gets the first 24 hours when it opens. The choice is
# kept in users.user_metadata["opportunities_list"] (an existing JSON column),
# so no new table is needed; admins can list everyone where it is true.
OPPS_LIST_KEY = "opportunities_list"


def _opps_list_on(user: User) -> bool:
    """Whether this user asked to be on the Opportunities early list."""
    # 1. user_metadata can be empty or hold something other than a dict on old rows.
    meta = user.user_metadata if isinstance(user.user_metadata, dict) else {}
    # 2. The flag is a plain true/false.
    return bool(meta.get(OPPS_LIST_KEY))


@router.get("/earnings/opportunities-list")
def get_opportunities_list(current_user: User = Depends(get_current_user)):
    """Is the signed-in user on the Opportunities early list?"""
    return {"on": _opps_list_on(current_user)}


@router.post("/earnings/opportunities-list")
def set_opportunities_list(
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Put the signed-in user on the Opportunities early list, or take them off it."""
    # 1. Read the wanted state; anything but an explicit false means "on".
    on = body.get("on") is not False
    # 2. Copy the metadata into a new dict so SQLAlchemy sees the JSON column change.
    meta = dict(current_user.user_metadata) if isinstance(current_user.user_metadata, dict) else {}
    if on:
        meta[OPPS_LIST_KEY] = True
        meta[OPPS_LIST_KEY + "_at"] = datetime.now(timezone.utc).isoformat()
    else:
        meta.pop(OPPS_LIST_KEY, None)
        meta.pop(OPPS_LIST_KEY + "_at", None)
    # 3. Save and answer with the stored state.
    current_user.user_metadata = meta
    db.commit()
    return {"on": on}


@router.get("/earnings/health")
def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "service": "Earnings API",
        "commission_rate": "40%",
        "timestamp": datetime.now(timezone.utc).isoformat()
    }


# ============= DATABASE INDEXES (run once) =============
"""
Ensure these indexes exist for optimal performance:

CREATE INDEX IF NOT EXISTS idx_referrals_referrer_id ON referrals(referrer_id);
CREATE INDEX IF NOT EXISTS idx_referrals_created_at ON referrals(created_at);
CREATE INDEX IF NOT EXISTS idx_referrals_referrer_created ON referrals(referrer_id, created_at);
CREATE INDEX IF NOT EXISTS idx_subscriptions_user_id ON subscriptions(user_id);
CREATE INDEX IF NOT EXISTS idx_subscriptions_status ON subscriptions(status);
CREATE INDEX IF NOT EXISTS idx_subscriptions_created_at ON subscriptions(created_at);
CREATE INDEX IF NOT EXISTS idx_subscriptions_user_status ON subscriptions(user_id, status);
"""