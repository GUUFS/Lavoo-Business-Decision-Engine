"""
Rewards Hub services (Earnings overview & Momentum leaderboard).

Provides:
  1. `compute_rewards_overview(db, user)`:
     Per-currency commission totals, enriched referral funnel with 6-month
     commission eligibility strips, month-by-month ledger tiles and rows
     (including missed calendar months within active 6-month windows), active
     payout account summary, live 51-level band progress, and recent Chops awards.

  2. `compute_momentum_leaderboard(db, limit, search, current_user)`:
     Ranks all active non-bot human builders by v37 Momentum score using canonical
     database aggregates (Chops, 30-day active days, Build Room posts, Build Room
     engagement given & received, people referred, and paying referrals), returning
     per-builder breakdowns, plan/staff marks, global rank totals, and `me` / `above`.
"""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple
import math
import re

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, aliased

from api.routes.user.profile import resolve_user_plan_tier
from api.routes.user.stats import LEVELS as STATS_LEVELS, _resolve_level
from api.services.buildroom_respect import non_bot_active_user_filters
from database.pg_models import (
    BusinessAnalysis,
    ChopsAward,
    Commission,
    CommunityActivity,
    CommunityDiscussion,
    DiscussionLike,
    DiscussionPollVote,
    DiscussionReply,
    PayoutAccount,
    Referral,
    Subscriptions,
    User,
)
from subscriptions.commission_service import (
    CommissionService,
    EARNING_WINDOW_MONTHS,
    PAID_MONTHS_LIMIT,
    PAID_SUBSCRIPTION_STATUSES,
    add_calendar_months,
    months_covered,
)
from subscriptions.free_trial import free_trial_active
from subscriptions.lifetime_premium import lifetime_premium_active

CURRENCY_META: Dict[str, Dict[str, Any]] = {
    "NGN": {"code": "NGN", "symbol": "₦", "name": "Naira", "decimals": 0},
    "GBP": {"code": "GBP", "symbol": "£", "name": "Pounds", "decimals": 2},
    "USD": {"code": "USD", "symbol": "$", "name": "Dollars", "decimals": 2},
}

PAID_COMMISSION_STATUSES = ("paid", "auto_settled")
PENDING_COMMISSION_STATUSES = ("pending", "processing", "approved")
# A refund or chargeback (subscriptions/commission_service.py
# reverse_commission_for_subscription): an unpaid share is "reversed"; a paid
# one becomes "clawed_back" with a negative "clawback" row beside it.
REFUNDED_COMMISSION_STATUSES = ("reversed", "clawed_back", "clawback")
# A payment that was given back (refund) or taken back by the bank (dispute).
REFUNDED_SUBSCRIPTION_STATUSES = ("refunded", "disputed")

MOMENTUM_RULES: List[Dict[str, Any]] = [
    {"key": "chops", "label": "Chops earned", "per": 0.1, "big": "+1", "text": "for every 10 Chops you earn"},
    {"key": "active", "label": "Active days", "per": 6, "big": "+6", "text": "for each day you used Lavoo in the last 30 days"},
    {"key": "posts", "label": "Posts", "per": 4, "big": "+4", "text": "for each post in The Build Room"},
    {"key": "engage", "label": "Replies, cooks, spices and gifts", "per": 1, "big": "+1", "text": "for each reply, cook, spice or gift, given or received"},
    {"key": "joined", "label": "People referred", "per": 12, "big": "+12", "text": "for each person who joins with your link"},
    {"key": "refs", "label": "Referrals who pay", "per": 20, "big": "+20", "text": "more when someone you referred pays"},
]


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize naive datetimes to UTC for safe sorting and comparison."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _round_half_up(value: float) -> int:
    """Match JavaScript Math.round() for Momentum point display parity."""
    return int(math.floor(value + 0.5))


def _currency_meta(code: Optional[str]) -> Dict[str, Any]:
    """Return canonical display metadata for any currency code."""
    c = (code or "USD").strip().upper()
    if c in CURRENCY_META:
        return CURRENCY_META[c]
    return {"code": c, "symbol": f"{c} ", "name": c, "decimals": 2}


def _infer_home_currency(user: User, payout_account: Optional[PayoutAccount]) -> str:
    """Determine the member's home currency from preference, payout rail, or profile location."""
    pref = (getattr(user, "preferred_currency", None) or "").strip().upper()
    if pref in CURRENCY_META:
        return pref

    if payout_account:
        method = (getattr(payout_account, "payment_method", None) or "").lower()
        if method == "flutterwave" or getattr(payout_account, "bank_code", None):
            return "NGN"

    loc = (getattr(user, "location", None) or "").lower()
    ng_markers = (
        "nigeria", "lagos", "abuja", "ibadan", "port harcourt", "portharcourt",
        "enugu", "kano", "oyo", "ogun", "kaduna", "benin", "owerri", "uyo", "aba", ", ng",
    )
    if any(tok in loc for tok in ng_markers):
        return "NGN"

    uk_markers = (
        "united kingdom", "england", "scotland", "wales", "london",
        "manchester", "birmingham", "leeds", "glasgow", "bristol", ", uk", ", gb",
    )
    if any(tok in loc for tok in uk_markers) or re.search(r"\b(uk|gb)\b", loc):
        return "GBP"

    return "USD"


def _infer_country_label(user: User, payout_account: Optional[PayoutAccount], home_currency: str) -> str:
    """Human-readable country/region label for the Payout account card."""
    loc = (getattr(user, "location", None) or "").strip()
    if loc:
        return loc
    if payout_account and (getattr(payout_account, "payment_method", None) or "").lower() == "flutterwave":
        return "Nigeria"
    return {"NGN": "Nigeria", "GBP": "United Kingdom"}.get(home_currency, "International")


def _format_plan_label(period: Optional[str], tier: Optional[str]) -> str:
    """Format e.g. 'Pro, monthly' or 'Premium, yearly' cleanly."""
    t_map = {"pro": "Pro", "premium": "Premium", "starter": "Starter", "lifetime": "Lifetime"}
    p_map = {"monthly": "monthly", "quarterly": "quarterly", "yearly": "yearly", "lifetime": "lifetime"}
    t_str = t_map.get((tier or "").lower(), "")
    p_str = p_map.get((period or "").lower(), (period or "").lower())
    if t_str and p_str:
        return f"{t_str}, {p_str}"
    return t_str or p_str.title() or "Subscriber"


def _commission_status_bucket(status: Optional[str]) -> str:
    """Map database Commission.status values into UI buckets
    ('paid' | 'pending' | 'refunded' | 'missed')."""
    st = (status or "").strip().lower()
    # A refunded payment says so: it is not a month the referral skipped.
    if st in REFUNDED_COMMISSION_STATUSES:
        return "refunded"
    if st in PAID_COMMISSION_STATUSES:
        return "paid"
    if st in PENDING_COMMISSION_STATUSES:
        return "pending"
    return "missed"


def _payment_cell(sub: Optional[Subscriptions], comm: Optional[Commission]) -> str:
    """One month of a referral's strip: the commission's state, or (with no
    commission) 'refunded' for a payment that was given back, else 'paid'."""
    if comm is not None:
        return _commission_status_bucket(comm.status)
    if sub is not None and (sub.status or "").lower() in REFUNDED_SUBSCRIPTION_STATUSES:
        return "refunded"
    return "paid"


def _build_invite_strip(
    *,
    paid_subs: List[Subscriptions],
    comm_by_sub_id: Dict[int, Commission],
    commissions: List[Commission],
    via_staff_pool: bool,
    referrer_tier_now: str,
    referrer_on_yearly: bool,
    now: datetime,
) -> Tuple[List[str], bool, List[Dict[str, Any]]]:
    """
    Build the 6-cell progress strip ('paid' | 'pending' | 'refunded' | 'missed' | 'future'),
    yearly flag, and any synthesized missed-month ledger events for one referral.
    """
    if not paid_subs and not commissions:
        return ["future"] * EARNING_WINDOW_MONTHS, False, []

    if paid_subs:
        first_period = (paid_subs[0].subscription_plan or "monthly").lower()
    else:
        first_period = "monthly"

    # Yearly payment covers 12 months and earns once upfront.
    if first_period == "yearly" and len(paid_subs) <= 1:
        first_comm = comm_by_sub_id.get(paid_subs[0].id) if paid_subs else (commissions[0] if commissions else None)
        cell = _payment_cell(paid_subs[0] if paid_subs else None, first_comm)
        return [cell], True, []

    if via_staff_pool:
        cells = []
        for sub in paid_subs[:EARNING_WINDOW_MONTHS]:
            comm = comm_by_sub_id.get(sub.id)
            cells.extend([_payment_cell(sub, comm)] * min(3, months_covered(sub.subscription_plan)))
        cells = (cells + ["future"] * EARNING_WINDOW_MONTHS)[:EARNING_WINDOW_MONTHS]
        return cells, False, []

    # Starter referrers only earn on the referral's first payment, once.
    if referrer_tier_now == "starter" and len(commissions) <= 1 and len(paid_subs) <= 1:
        comm = comm_by_sub_id.get(paid_subs[0].id) if paid_subs else (commissions[0] if commissions else None)
        cell = _payment_cell(paid_subs[0] if paid_subs else None, comm)
        return [cell], False, []

    first_dt = _as_utc(paid_subs[0].created_at) if paid_subs else _as_utc(commissions[0].created_at)
    assert first_dt is not None

    # Yearly referrers only consume paid months (missed months wait without expiring).
    if referrer_on_yearly:
        cells: List[str] = []
        for sub in paid_subs:
            comm = comm_by_sub_id.get(sub.id)
            span = months_covered(sub.subscription_plan)
            st = _payment_cell(sub, comm)
            cells.extend([st] * span)
            if len(cells) >= EARNING_WINDOW_MONTHS:
                break
        cells = (cells + ["future"] * EARNING_WINDOW_MONTHS)[:EARNING_WINDOW_MONTHS]
        return cells, False, []

    # Standard monthly/quarterly referrer: 6 calendar months from the referral's first payment.
    slots: List[Optional[str]] = [None] * EARNING_WINDOW_MONTHS
    missed_events: List[Dict[str, Any]] = []

    for sub in paid_subs:
        sub_dt = _as_utc(sub.created_at) or first_dt
        span = months_covered(sub.subscription_plan)
        comm = comm_by_sub_id.get(sub.id)
        # Skip payments that already fell past the 6-month window unless they have a recorded commission.
        slot_idx = 0
        for idx in range(EARNING_WINDOW_MONTHS):
            win_start = add_calendar_months(first_dt, idx)
            win_end = add_calendar_months(first_dt, idx + 1)
            # First slot allows exact timestamp; allow 36h grace at renewal boundary
            if idx == 0 and sub_dt < win_end:
                slot_idx = 0
                break
            if win_start - timedelta(hours=36) <= sub_dt < win_end:
                slot_idx = idx
                break
        else:
            if comm is None:
                continue
            slot_idx = min(EARNING_WINDOW_MONTHS - 1, max(0, (sub_dt.year - first_dt.year) * 12 + (sub_dt.month - first_dt.month)))

        st = _payment_cell(sub, comm)
        for offset in range(span):
            if slot_idx + offset < EARNING_WINDOW_MONTHS and slots[slot_idx + offset] is None:
                slots[slot_idx + offset] = st

    final_cells: List[str] = []
    for idx in range(EARNING_WINDOW_MONTHS):
        if slots[idx] is not None:
            final_cells.append(slots[idx])  # type: ignore[arg-type]
        else:
            slot_end = add_calendar_months(first_dt, idx + 1)
            if now >= slot_end:
                final_cells.append("missed")
                missed_events.append({
                    "when": add_calendar_months(first_dt, idx),
                    "currency": (commissions[0].currency if commissions else paid_subs[0].currency) or "USD",
                })
            else:
                final_cells.append("future")

    return final_cells, False, missed_events


def _safe_recent_chops_events(db: Session, user_id: int, limit: int = 12) -> List[Dict[str, Any]]:
    """Return recent Chops earn & gift ledger events newest-first (tolerates missing tables in tests)."""
    reason_labels = {
        "signup": "Signed up on Lavoo",
        "referred_signup": "Joined with a referral link",
        "referrer": "Someone joined with your invite link",
        "plan": "Plan Chops allotment",
        "referral_subscription": "Referral subscribed to a plan",
        "week_badge": "Seven-day builder badge",
    }
    events: List[Dict[str, Any]] = []

    try:
        awards = (
            db.query(ChopsAward)
            .filter(ChopsAward.user_id == user_id)
            .order_by(ChopsAward.created_at.desc())
            .limit(limit)
            .all()
        )
        for row in awards:
            label = reason_labels.get(row.reason, row.note or row.reason.replace("_", " ").title())
            amount = int(row.amount or 0)
            created = (_as_utc(row.created_at) or datetime.now(timezone.utc)).isoformat()
            # A row written as a take-back (negative): one line, as it is.
            if amount < 0:
                events.append({"id": f"award_{row.id}", "reason": f"Taken back: {label}", "amount": amount,
                               "date": created, "taken_back": True})
                continue
            # 1. The award as it was given.
            events.append({"id": f"award_{row.id}", "reason": label, "amount": amount, "date": created})
            # 2. Taken back after a refund or chargeback: its own line, so the
            #    balance going down is explained (it used to vanish silently).
            if row.reversed_at is not None:
                why = "the payment was charged back" if (row.reversed_reason or "") == "dispute" else "the payment was refunded"
                events.append({
                    "id": f"award_{row.id}_back",
                    "reason": f"Taken back: {label} ({why})",
                    "amount": -amount,
                    "date": (_as_utc(row.reversed_at) or datetime.now(timezone.utc)).isoformat(),
                    "taken_back": True,
                })
    except Exception:
        pass

    try:
        gifts = (
            db.query(CommunityActivity)
            .filter(
                CommunityActivity.user_id == user_id,
                CommunityActivity.action_type == "gifted_chops",
            )
            .order_by(CommunityActivity.created_at.desc())
            .limit(limit)
            .all()
        )
        for row in gifts:
            events.append({
                "id": f"gift_{row.id}",
                "reason": f"Gifted Chops on {row.target_name[:40]}" if row.target_name else "Gifted Chops in The Build Room",
                "amount": -5,  # fallback display magnitude if exact gift amount isn't stored on CommunityActivity
                "is_gift": True,
                "date": (_as_utc(row.created_at) or datetime.now(timezone.utc)).isoformat(),
            })
    except Exception:
        pass

    events.sort(key=lambda e: e["date"], reverse=True)
    return events[:limit]


def _build_level_band(total_chops: int) -> Dict[str, Any]:
    """Resolve the user's live 51-level standing and 6-card Builder milestone track."""
    lvl = _resolve_level(total_chops)
    current_num = lvl["level"]
    # The six cards (prototype v37): the level before yours, yours, and the next
    # four. At the start and the end of the ladder the window stays six long.
    band_start = max(0, min(current_num - 2, len(STATS_LEVELS) - 6))

    band_slice = STATS_LEVELS[band_start : band_start + 6]
    track = []
    for item in band_slice:
        n = item["level"]
        state = "done" if n < current_num else "now" if n == current_num else "next"
        track.append({
            "level": n,
            "title": item["title"],
            "tier": item["tier"],
            "min_chops": item["min_chops"],
            "state": state,
            "milestone": f"{item['tier']} tier · Builder rank milestone",
        })

    return {
        **lvl,
        "total_chops": total_chops,
        "band_start_level": track[0]["level"] if track else 1,
        "band_end_level": track[-1]["level"] if track else 6,
        "track": track,
        # Every level, for "See all 51 levels" (name and the Chops to reach it).
        "all_levels": [
            {"level": item["level"], "title": item["title"], "min_chops": item["min_chops"]}
            for item in STATS_LEVELS
        ],
    }


def compute_rewards_overview(db: Session, user: User) -> Dict[str, Any]:
    """Build the unified Rewards -> Earnings payload from real PostgreSQL tables."""
    now = datetime.now(timezone.utc)
    user_id = user.id

    # 1. Payout account & home currency
    payout_account = (
        db.query(PayoutAccount)
        .filter(
            PayoutAccount.user_id == user_id,
            or_(
                PayoutAccount.bank_name.isnot(None),
                PayoutAccount.stripe_account_id.isnot(None),
                PayoutAccount.paypal_email.isnot(None),
            ),
        )
        .order_by(PayoutAccount.updated_at.desc().nullslast(), PayoutAccount.id.desc())
        .first()
    )
    home_currency = _infer_home_currency(user, payout_account)
    country_label = _infer_country_label(user, payout_account, home_currency)

    payout_summary = {
        "configured": False,
        "payment_method": None,
        "method_label": "No payout account yet",
        "detail_label": "Connect Stripe Express or a Nigerian bank account",
        "country": country_label,
        "home_currency": home_currency,
        "bank_name": None,
        "account_last_4": None,
        "account_name": None,
        "auto_settle_active": False,
    }
    if payout_account:
        pm = (getattr(payout_account, "payment_method", None) or "").lower()
        has_bank = bool(payout_account.bank_name and payout_account.account_number)
        has_stripe = bool(payout_account.stripe_account_id)
        if pm == "flutterwave" or (has_bank and not has_stripe):
            acct_str = str(payout_account.account_number or "")
            last4 = acct_str[-4:] if len(acct_str) >= 4 else acct_str
            payout_summary.update({
                "configured": True,
                "payment_method": "flutterwave",
                "method_label": "Bank transfer through Flutterwave",
                "detail_label": f"{payout_account.bank_name or 'Bank'} · Account ending {last4}",
                "bank_name": payout_account.bank_name,
                "account_last_4": last4,
                "account_name": payout_account.account_name,
                "auto_settle_active": bool(payout_account.flutterwave_subaccount_id)
                and payout_account.subaccount_status == "active",
            })
        elif pm == "stripe" or has_stripe:
            payout_summary.update({
                "configured": True,
                "payment_method": "stripe",
                "method_label": "Stripe Connect Express",
                "detail_label": "Verified · USD / GBP payouts" if payout_account.is_verified else "Verification in progress",
                "stripe_connected": True,
                "auto_settle_active": bool(payout_account.is_verified),
            })

    # 2. Plan, rate & commission rules metadata
    commission_tier = CommissionService._resolve_referrer_tier(user_id, db)
    commission_rate = int(CommissionService._get_rate_for_referrer(user_id, db) * 100)
    own_plan_tier = resolve_user_plan_tier(db, user)
    referrer_on_yearly = CommissionService._referrer_on_yearly_plan(user_id, db)

    # 3. Commissions and Referrals batched
    commissions = (
        db.query(Commission)
        .filter(Commission.user_id == user_id)
        .order_by(Commission.created_at.desc())
        .all()
    )
    referrals = (
        db.query(Referral)
        .filter(Referral.referrer_id == user_id)
        .order_by(Referral.created_at.desc())
        .all()
    )

    ref_user_ids = list({r.referred_user_id for r in referrals if r.referred_user_id} | {c.referred_user_id for c in commissions if c.referred_user_id})
    users_by_id: Dict[int, User] = {}
    subs_by_user: Dict[int, List[Subscriptions]] = defaultdict(list)
    if ref_user_ids:
        for u_row in db.query(User).filter(User.id.in_(ref_user_ids)).all():
            users_by_id[u_row.id] = u_row
        sub_rows = (
            db.query(Subscriptions)
            .filter(
                Subscriptions.user_id.in_(ref_user_ids),
                Subscriptions.status.in_(tuple(PAID_SUBSCRIPTION_STATUSES) + REFUNDED_SUBSCRIPTION_STATUSES),
            )
            .order_by(Subscriptions.created_at.asc())
            .all()
        )
        for s_row in sub_rows:
            subs_by_user[s_row.user_id].append(s_row)

    # The commission earned on each payment (a clawback row is the refund's
    # bookkeeping, never the payment's own commission).
    comm_by_sub_id: Dict[int, Commission] = {
        c.subscription_id: c for c in commissions
        if c.subscription_id is not None and (c.status or "").lower() != "clawback"
    }
    comms_by_ref_user: Dict[int, List[Commission]] = defaultdict(list)
    for c in sorted(commissions, key=lambda row: _as_utc(row.created_at) or now):
        if c.referred_user_id is not None:
            comms_by_ref_user[c.referred_user_id].append(c)

    # 4. Build Invite Funnel + 6-month Strips + synthesize missed rows
    paying_invites: List[Dict[str, Any]] = []
    not_paying_invites: List[Dict[str, Any]] = []
    synthesized_missed_rows: List[Dict[str, Any]] = []
    currencies_paying_users: Dict[str, set] = defaultdict(set)

    for ref in referrals:
        ru = users_by_id.get(ref.referred_user_id)
        if not ru:
            continue
        user_subs = subs_by_user.get(ru.id, [])
        user_comms = comms_by_ref_user.get(ru.id, [])
        has_paid = bool(user_subs or user_comms)

        if not has_paid:
            not_paying_invites.append({
                "id": ref.id,
                "user_id": ru.id,
                "name": ru.name or ru.username or (ru.email.split("@")[0] if ru.email else "Member"),
                "username": ru.username,
                "location": ru.location or "",
                "joined_at": (_as_utc(ref.created_at) or now).isoformat(),
                "via_staff_pool": bool(getattr(ref, "via_staff_pool", False)),
            })
            continue

        latest_sub = user_subs[-1] if user_subs else None
        latest_comm = user_comms[-1] if user_comms else None
        cur_code = ((latest_comm.currency if latest_comm else None) or (latest_sub.currency if latest_sub else None) or home_currency).upper()
        cur_meta = _currency_meta(cur_code)
        currencies_paying_users[cur_code].add(ru.id)

        tier_guess = CommissionService._subscription_tier(latest_sub) if latest_sub else "pro"
        period_guess = latest_sub.subscription_plan if latest_sub else "monthly"
        plan_label = _format_plan_label(period_guess, tier_guess)

        strip, is_yearly, missed_events = _build_invite_strip(
            paid_subs=user_subs,
            comm_by_sub_id=comm_by_sub_id,
            commissions=user_comms,
            via_staff_pool=bool(getattr(ref, "via_staff_pool", False)),
            referrer_tier_now=commission_tier,
            referrer_on_yearly=referrer_on_yearly,
            now=now,
        )

        ref_name = ru.name or ru.username or (ru.email.split("@")[0] if ru.email else "Member")
        # Payments of theirs that were given back (refund or chargeback).
        refunded_payments = sum(1 for s_row in user_subs if (s_row.status or "").lower() in REFUNDED_SUBSCRIPTION_STATUSES)
        paying_invites.append({
            "id": ref.id,
            "user_id": ru.id,
            "name": ref_name,
            "username": ru.username,
            "location": ru.location or "",
            "plan": plan_label,
            "currency": cur_code,
            "currency_name": cur_meta["name"],
            "yearly": is_yearly,
            "strip": strip,
            "months_total": 1 if len(strip) == 1 and (is_yearly or commission_tier == "starter") else EARNING_WINDOW_MONTHS,
            "via_staff_pool": bool(getattr(ref, "via_staff_pool", False)),
            "joined_at": (_as_utc(ref.created_at) or now).isoformat(),
            "refunded_payments": refunded_payments,
        })

        for idx, mevent in enumerate(missed_events):
            when_dt = _as_utc(mevent["when"]) or now
            synthesized_missed_rows.append({
                "id": f"missed_{ref.id}_{idx}",
                "created_at": when_dt.isoformat(),
                "year": when_dt.year,
                "month": when_dt.month,
                "day": when_dt.day,
                "who": ref_name,
                "referred_user_id": ru.id,
                "referred_username": ru.username,
                "what": "Missed this month's payment. This month is lost",
                "currency": (mevent["currency"] or cur_code).upper(),
                "amount": 0.0,
                "status": "missed",
                "rate": commission_rate,
            })

    # 5. Per-currency aggregates (home currency always included + every currency with commissions/paying invites)
    totals_by_cur: Dict[str, Dict[str, float]] = defaultdict(lambda: {"paid": 0.0, "pending": 0.0, "total": 0.0, "refunded": 0.0})
    for c in commissions:
        code = (c.currency or home_currency).upper()
        amt = float(c.amount or 0)
        bucket = _commission_status_bucket(c.status)
        if bucket == "paid":
            totals_by_cur[code]["paid"] += amt
            totals_by_cur[code]["total"] += amt
        elif bucket == "pending":
            totals_by_cur[code]["pending"] += amt
            totals_by_cur[code]["total"] += amt
        elif bucket == "refunded" and (c.status or "").lower() != "clawback":
            # The share that was lost to a refund (its clawback row is the same money).
            totals_by_cur[code]["refunded"] += amt
        if c.referred_user_id:
            currencies_paying_users[code].add(c.referred_user_id)

    relevant_codes = [home_currency]
    for code in list(totals_by_cur.keys()) + list(currencies_paying_users.keys()):
        if code not in relevant_codes:
            relevant_codes.append(code)

    currencies = []
    for code in relevant_codes:
        meta = _currency_meta(code)
        t_cur = totals_by_cur.get(code, {"paid": 0.0, "pending": 0.0, "total": 0.0, "refunded": 0.0})
        decimals = meta["decimals"]
        currencies.append({
            "code": meta["code"],
            "symbol": meta["symbol"],
            "name": meta["name"],
            "decimals": decimals,
            "paying_invites": len(currencies_paying_users.get(code, set())),
            "total": round(t_cur["total"], decimals),
            "paid": round(t_cur["paid"], decimals),
            "pending": round(t_cur["pending"], decimals),
            "refunded": round(t_cur.get("refunded", 0.0), decimals),
        })

    # 6. Month-by-month tiles + payment rows
    sub_id_to_payment_index: Dict[int, Tuple[int, str]] = {}
    for uid, s_list in subs_by_user.items():
        for idx, s in enumerate(s_list, start=1):
            tier_guess = CommissionService._subscription_tier(s) or "pro"
            period_guess = s.subscription_plan or "monthly"
            sub_id_to_payment_index[s.id] = (idx, _format_plan_label(period_guess, tier_guess))

    ledger_rows: List[Dict[str, Any]] = []
    ref_lookup = {r.referred_user_id: bool(getattr(r, "via_staff_pool", False)) for r in referrals}

    for c in commissions:
        dt = _as_utc(c.created_at) or now
        ru = users_by_id.get(c.referred_user_id) if c.referred_user_id else None
        who_name = (ru.name or ru.username or ru.email.split("@")[0]) if ru else "Lavoo Member"
        pay_idx, p_label = sub_id_to_payment_index.get(c.subscription_id or -1, (1, "Subscription"))
        rate_val = float(c.commission_rate or commission_rate)
        is_pool = bool(c.referred_user_id and ref_lookup.get(c.referred_user_id))

        status_now = (c.status or "").lower()
        refund_kind = None
        if status_now == "clawback":
            # The refund of a share already paid out: it comes off the next earnings.
            refund_kind = "taken_back"
            what = "Refunded after it was paid to you. Taken off your next earnings"
        elif status_now == "clawed_back":
            refund_kind = "paid_then_refunded"
            what = f"{p_label} · Paid to you, then the payment was refunded"
        elif status_now == "reversed":
            refund_kind = "cancelled"
            what = f"{p_label} · The payment was refunded, so this share is cancelled"
        elif is_pool:
            what = f"{p_label} · Staff pool ({int(round(rate_val))}%)"
        elif "yearly" in p_label.lower():
            what = f"{p_label} · Your share of the whole year, at once"
        elif int(round(rate_val)) == 10:
            what = f"{p_label} · First payment reward"
        else:
            what = f"{p_label} · Payment {min(pay_idx, 6)} of 6"

        ledger_rows.append({
            "id": f"comm_{c.id}",
            "created_at": dt.isoformat(),
            "year": dt.year,
            "month": dt.month,
            "day": dt.day,
            "who": who_name,
            "referred_user_id": c.referred_user_id,
            "referred_username": ru.username if ru else None,
            "what": what,
            "currency": (c.currency or home_currency).upper(),
            "amount": float(c.amount or 0),
            "status": _commission_status_bucket(c.status),
            "rate": int(round(rate_val)),
            # cancelled | paid_then_refunded | taken_back (refunded rows only).
            "refund_kind": refund_kind,
        })

    all_events = ledger_rows + synthesized_missed_rows
    month_buckets: Dict[Tuple[int, int], List[Dict[str, Any]]] = defaultdict(list)
    for ev in all_events:
        month_buckets[(ev["year"], ev["month"])].append(ev)

    earliest_ym = min(month_buckets.keys()) if month_buckets else (now.year, now.month)
    cur_ym = (now.year, now.month)
    # Build contiguous months from current month back to earliest event (max 24 months)
    ym_cursor_y, ym_cursor_m = cur_ym
    ordered_yms: List[Tuple[int, int]] = []
    for _ in range(24):
        ordered_yms.append((ym_cursor_y, ym_cursor_m))
        if (ym_cursor_y, ym_cursor_m) <= earliest_ym:
            break
        if ym_cursor_m == 1:
            ym_cursor_y -= 1
            ym_cursor_m = 12
        else:
            ym_cursor_m -= 1

    history_months = []
    for idx, (yr, mo) in enumerate(ordered_yms):
        rows_for_month = sorted(month_buckets.get((yr, mo), []), key=lambda x: x["created_at"], reverse=True)
        cur_totals: Dict[str, float] = defaultdict(float)
        has_pending = False
        for item in rows_for_month:
            if item["status"] in ("missed", "refunded"):
                continue
            cur_totals[item["currency"]] += float(item["amount"])
            if item["status"] == "pending":
                has_pending = True
        month_dt = datetime(yr, mo, 1, tzinfo=timezone.utc)
        history_months.append({
            "key": f"{yr:04d}-{mo:02d}",
            "year": yr,
            "month": mo,
            "label": month_dt.strftime("%b"),
            "full_label": month_dt.strftime("%B %Y"),
            "short_year": month_dt.strftime("%y") if yr != now.year else None,
            "is_current": idx == 0,
            "has_pending": has_pending,
            "totals_by_currency": {
                k: round(v, _currency_meta(k)["decimals"]) for k, v in cur_totals.items() if v > 0
            },
            "items": rows_for_month,
        })

    total_chops = int(user.total_chops or 0)
    return {
        "home_currency": home_currency,
        "plan_tier": own_plan_tier,
        "commission_tier": commission_tier,
        "commission_rate": commission_rate,
        "is_partner_or_staff": bool(getattr(user, "is_partner", False) or getattr(user, "is_staff", False)),
        "referrer_on_yearly": referrer_on_yearly,
        "referral_code": user.referral_code or "",
        "currencies": currencies,
        "level": _build_level_band(total_chops),
        "funnel": {
            "joined": len(referrals),
            "paying": len(paying_invites),
            "not_paying": len(not_paying_invites),
        },
        "paying_invites": paying_invites,
        "not_paying_invites": not_paying_invites,
        "history_months": history_months,
        "payout": payout_summary,
        "chops_events": _safe_recent_chops_events(db, user_id, limit=12),
    }


def _batch_user_plan_tiers(db: Session, users: List[User]) -> Dict[int, str]:
    """Resolve 'starter' | 'pro' | 'premium' for many users without N+1 queries."""
    if not users:
        return {}
    user_ids = [u.id for u in users]
    latest_sub_by_user: Dict[int, Subscriptions] = {}
    try:
        sub_rows = (
            db.query(Subscriptions)
            .filter(
                Subscriptions.user_id.in_(user_ids),
                Subscriptions.status.in_(PAID_SUBSCRIPTION_STATUSES),
            )
            .order_by(Subscriptions.id.desc())
            .all()
        )
        for row in sub_rows:
            if row.user_id not in latest_sub_by_user:
                latest_sub_by_user[row.user_id] = row
    except Exception:
        pass

    tiers: Dict[int, str] = {}
    for u in users:
        if lifetime_premium_active(u) or free_trial_active(u):
            tiers[u.id] = "premium"
            continue
        if getattr(u, "is_partner", False) and getattr(u, "partner_premium_until", None):
            tiers[u.id] = "premium"
            continue
        sub_status = (getattr(u, "subscription_status", None) or "").lower()
        if sub_status == "premium":
            tiers[u.id] = "premium"
            continue
        latest_sub = latest_sub_by_user.get(u.id)
        if latest_sub:
            resolved = CommissionService._subscription_tier(latest_sub)
            if resolved in ("pro", "premium"):
                tiers[u.id] = resolved
                continue
        if sub_status in ("active", "canceling", "trialing", "pro", "enterprise"):
            pref = (getattr(u, "preferred_plan_tier", None) or "").lower()
            tiers[u.id] = pref if pref in ("pro", "premium") else "pro"
            continue
        tiers[u.id] = "starter"
    return tiers


def compute_momentum_leaderboard(
    db: Session,
    *,
    limit: int = 200,
    search: Optional[str] = None,
    current_user: Optional[User] = None,
) -> Dict[str, Any]:
    """
    Rank all active non-bot human builders by v37 Momentum score:
      momentum = round(chops * 0.1) + active_days * 6 + posts * 4 + engage * 1 + joined * 12 + refs * 20
    """
    now = datetime.now(timezone.utc)
    cutoff_30d = now - timedelta(days=30)

    users = db.query(User).filter(*non_bot_active_user_filters()).all()
    if not users:
        return {
            "success": True,
            "total_builders": 0,
            "weights": MOMENTUM_RULES,
            "data": [],
            "me": None,
            "above": None,
        }

    human_ids = {u.id for u in users}
    human_ids_sq = (
        db.query(User.id.label("id"))
        .filter(*non_bot_active_user_filters())
        .subquery("lb_human_users")
    )

    plan_tiers = _batch_user_plan_tiers(db, users)

    # 1. Posts per user
    posts_count: Dict[int, int] = defaultdict(int)
    for uid, cnt in (
        db.query(CommunityDiscussion.user_id, func.count(CommunityDiscussion.id))
        .filter(
            CommunityDiscussion.user_id.in_(human_ids),
            or_(CommunityDiscussion.visibility == "public", CommunityDiscussion.visibility.is_(None)),
        )
        .group_by(CommunityDiscussion.user_id)
        .all()
    ):
        posts_count[uid] = int(cnt or 0)

    # 2. Engagement (replies given & received + cooks given & received + spices given & received + gifts given)
    engage_count: Dict[int, int] = defaultdict(int)

    # Replies given
    for uid, cnt in (
        db.query(DiscussionReply.user_id, func.count(DiscussionReply.id))
        .filter(DiscussionReply.user_id.in_(human_ids))
        .group_by(DiscussionReply.user_id)
        .all()
    ):
        engage_count[uid] += int(cnt or 0)

    # Replies received (excluding self-replies and bot replies)
    for uid, cnt in (
        db.query(CommunityDiscussion.user_id, func.count(DiscussionReply.id))
        .join(DiscussionReply, DiscussionReply.discussion_id == CommunityDiscussion.id)
        .filter(
            CommunityDiscussion.user_id.in_(human_ids),
            DiscussionReply.user_id != CommunityDiscussion.user_id,
            DiscussionReply.user_id.in_(db.query(human_ids_sq.c.id)),
        )
        .group_by(CommunityDiscussion.user_id)
        .all()
    ):
        engage_count[uid] += int(cnt or 0)

    # Cooks given
    for uid, cnt in (
        db.query(DiscussionLike.user_id, func.count(DiscussionLike.id))
        .filter(DiscussionLike.user_id.in_(human_ids))
        .group_by(DiscussionLike.user_id)
        .all()
    ):
        engage_count[uid] += int(cnt or 0)

    # Cooks received (excluding self-cooks)
    for uid, cnt in (
        db.query(CommunityDiscussion.user_id, func.count(DiscussionLike.id))
        .join(DiscussionLike, DiscussionLike.discussion_id == CommunityDiscussion.id)
        .filter(
            CommunityDiscussion.user_id.in_(human_ids),
            DiscussionLike.user_id != CommunityDiscussion.user_id,
            DiscussionLike.user_id.in_(db.query(human_ids_sq.c.id)),
        )
        .group_by(CommunityDiscussion.user_id)
        .all()
    ):
        engage_count[uid] += int(cnt or 0)

    # Spices given
    for uid, cnt in (
        db.query(CommunityDiscussion.user_id, func.count(CommunityDiscussion.id))
        .filter(
            CommunityDiscussion.user_id.in_(human_ids),
            CommunityDiscussion.quoted_discussion_id.isnot(None),
        )
        .group_by(CommunityDiscussion.user_id)
        .all()
    ):
        engage_count[uid] += int(cnt or 0)

    # Spices received
    orig_d = aliased(CommunityDiscussion, name="orig_d")
    spice_d = aliased(CommunityDiscussion, name="spice_d")
    for uid, cnt in (
        db.query(orig_d.user_id, func.count(spice_d.id))
        .join(orig_d, spice_d.quoted_discussion_id == orig_d.id)
        .filter(
            orig_d.user_id.in_(human_ids),
            spice_d.user_id != orig_d.user_id,
            spice_d.user_id.in_(db.query(human_ids_sq.c.id)),
        )
        .group_by(orig_d.user_id)
        .all()
    ):
        engage_count[uid] += int(cnt or 0)

    # Chops gifts given & received (logged via CommunityActivity)
    try:
        for uid, cnt in (
            db.query(CommunityActivity.user_id, func.count(CommunityActivity.id))
            .filter(
                CommunityActivity.user_id.in_(human_ids),
                CommunityActivity.action_type == "gifted_chops",
            )
            .group_by(CommunityActivity.user_id)
            .all()
        ):
            engage_count[uid] += int(cnt or 0)

        for uid, cnt in (
            db.query(CommunityDiscussion.user_id, func.count(CommunityActivity.id))
            .join(CommunityDiscussion, CommunityActivity.target_id == CommunityDiscussion.id)
            .filter(
                CommunityDiscussion.user_id.in_(human_ids),
                CommunityActivity.action_type == "gifted_chops",
                CommunityActivity.user_id != CommunityDiscussion.user_id,
            )
            .group_by(CommunityDiscussion.user_id)
            .all()
        ):
            engage_count[uid] += int(cnt or 0)
    except Exception:
        pass

    # 3. Referrals joined & paying referrals (excluding auto-assigned staff pool signups)
    joined_count: Dict[int, int] = defaultdict(int)
    paying_refs_count: Dict[int, int] = defaultdict(int)

    referred_ids_by_referrer: Dict[int, set] = defaultdict(set)
    all_referred_ids: set = set()
    try:
        ref_rows = (
            db.query(Referral.referrer_id, Referral.referred_user_id)
            .filter(
                Referral.referrer_id.in_(human_ids),
                or_(Referral.via_staff_pool == False, Referral.via_staff_pool.is_(None)),
            )
            .all()
        )
        for referrer_id, referred_user_id in ref_rows:
            if referred_user_id:
                referred_ids_by_referrer[referrer_id].add(referred_user_id)
                all_referred_ids.add(referred_user_id)
    except Exception:
        pass

    paid_sub_user_ids: set = set()
    if all_referred_ids:
        try:
            for (uid,) in (
                db.query(Subscriptions.user_id)
                .filter(
                    Subscriptions.user_id.in_(all_referred_ids),
                    Subscriptions.status.in_(PAID_SUBSCRIPTION_STATUSES),
                )
                .distinct()
                .all()
            ):
                paid_sub_user_ids.add(uid)
        except Exception:
            pass
        for (uid,) in (
            db.query(User.id)
            .filter(
                User.id.in_(all_referred_ids),
                func.lower(func.coalesce(User.subscription_status, "")).in_(("active", "canceling")),
            )
            .all()
        ):
            paid_sub_user_ids.add(uid)

    for rid, refs in referred_ids_by_referrer.items():
        joined_count[rid] = len(refs)
        paying_refs_count[rid] = len(refs & paid_sub_user_ids)

    # 4. Active days in the last 30 days (SQLite + Postgres safe)
    active_days_map: Dict[int, set] = defaultdict(set)
    for model in (
        BusinessAnalysis,
        CommunityDiscussion,
        DiscussionReply,
        DiscussionLike,
        DiscussionPollVote,
    ):
        try:
            rows = (
                db.query(model.user_id, model.created_at)
                .filter(model.user_id.in_(human_ids), model.created_at >= cutoff_30d)
                .all()
            )
            for uid, ts in rows:
                dt_utc = _as_utc(ts)
                if dt_utc and uid in human_ids:
                    active_days_map[uid].add(dt_utc.date())
        except Exception:
            continue

    for u in users:
        ll = _as_utc(getattr(u, "last_login", None))
        if ll and ll >= cutoff_30d:
            active_days_map[u.id].add(ll.date())
        ls_date = getattr(u, "login_streak_date", None)
        if ls_date and ls_date >= cutoff_30d.date():
            active_days_map[u.id].add(ls_date)

    # 5. Compute Momentum score + rank every builder
    rows_unsorted = []
    for u in users:
        chops = int(u.total_chops or 0)
        act_days = min(30, max(len(active_days_map.get(u.id, set())), 1 if getattr(u, "login_streak", 0) and getattr(u, "login_streak_date", None) and u.login_streak_date >= cutoff_30d.date() else 0))
        p_cnt = posts_count.get(u.id, 0)
        e_cnt = engage_count.get(u.id, 0)
        j_cnt = joined_count.get(u.id, 0)
        pr_cnt = paying_refs_count.get(u.id, 0)

        pts_chops = _round_half_up(chops * 0.1)
        pts_active = act_days * 6
        pts_posts = p_cnt * 4
        pts_engage = e_cnt * 1
        pts_joined = j_cnt * 12
        pts_refs = pr_cnt * 20
        score = pts_chops + pts_active + pts_posts + pts_engage + pts_joined + pts_refs

        lvl = _resolve_level(chops)
        rows_unsorted.append({
            "user_id": u.id,
            "name": u.name or u.username or "Lavoo Builder",
            "username": u.username,
            "avatar_url": u.avatar_url,
            "total_chops": chops,
            "referral_count": j_cnt,
            "joined_referrals": j_cnt,
            "paying_referrals": pr_cnt,
            "active_days": act_days,
            "posts": p_cnt,
            "engage": e_cnt,
            "score": score,
            "momentum": score,
            "level": lvl["level"],
            "level_title": lvl["level_title"],
            "is_staff": bool(getattr(u, "is_staff", False)),
            "plan_tier": plan_tiers.get(u.id, "starter"),
            "joined_at": (_as_utc(u.created_at) or now).isoformat() if getattr(u, "created_at", None) else None,
            "breakdown": {
                "chops": {"count": chops, "pts": pts_chops},
                "active": {"count": act_days, "pts": pts_active},
                "posts": {"count": p_cnt, "pts": pts_posts},
                "engage": {"count": e_cnt, "pts": pts_engage},
                "joined": {"count": j_cnt, "pts": pts_joined},
                "refs": {"count": pr_cnt, "pts": pts_refs},
            },
            "_created_ts": (_as_utc(u.created_at) or now).timestamp(),
        })

    rows_sorted = sorted(
        rows_unsorted,
        key=lambda r: (-r["score"], -r["total_chops"], r["_created_ts"], r["user_id"]),
    )

    me_id = current_user.id if current_user and hasattr(current_user, "id") else None
    ranked: List[Dict[str, Any]] = []
    me_entry: Optional[Dict[str, Any]] = None
    above_entry: Optional[Dict[str, Any]] = None

    for idx, r in enumerate(rows_sorted):
        r.pop("_created_ts", None)
        r["rank"] = idx + 1
        r["is_current_user"] = bool(me_id is not None and r["user_id"] == me_id)
        ranked.append(r)
        if r["is_current_user"]:
            me_entry = r
            if idx > 0:
                above_entry = rows_sorted[idx - 1]

    if search and search.strip():
        q = search.strip().lower()
        filtered = [
            r for r in ranked
            if q in (r["name"] or "").lower() or q in (r["username"] or "").lower()
        ]
    else:
        filtered = ranked

    return {
        "success": True,
        "total_builders": len(ranked),
        "weights": MOMENTUM_RULES,
        "data": filtered[:limit],
        "me": me_entry,
        "above": above_entry,
    }
