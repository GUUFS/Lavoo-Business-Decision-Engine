
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from sqlalchemy.orm import Session
from sqlalchemy import func, extract, case, or_
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from database.pg_connections import get_db
from database.pg_models import User, Subscriptions, Commission, Payout, ApproveCommissionsRequest
from api.routes.auth.login import get_current_user
from subscriptions.commission_service import CommissionService
from subscriptions.payout_service import PayoutService
from subscriptions.stripe_revenue import stripe_payment_status, when_counted
import asyncio
import json

router = APIRouter(prefix="/control/revenue", tags=["admin-revenue"])


def verify_admin(current_user):
    """Verify user is admin"""
    if isinstance(current_user, dict):
        if "user" in current_user:
            user_data = current_user["user"]
            if isinstance(user_data, dict):
                is_admin = user_data.get("is_admin", False)
            elif hasattr(user_data, 'is_admin'):
                is_admin = user_data.is_admin
            else:
                is_admin = False
        else:
            is_admin = current_user.get("is_admin", False)
    else:
        is_admin = current_user.is_admin if hasattr(current_user, 'is_admin') else False
    
    if not is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")


def compute_revenue_stats(db: Session) -> dict:
    """Revenue per currency, as shown on the admin Revenue page. Also used
    by the admin dashboard's Total Revenue card (api/routes/admin/dashboard.py)
    so the two always show the same numbers.

    For each currency: this month's revenue and growth, total subscription
    revenue (successful payments minus every builder bonus earned on them,
    both in the payment's own currency), bonuses paid out, and money held
    in this currency's account for a payout sent through another provider.
    Also, for transparency, what customers were CHARGED in each currency
    (charged_monthly_revenue / charged_revenue), even when Stripe converted
    it into another balance, e.g. a $ payment that landed in the £ balance.
    The $ row then shows the dollars charged, and `landed_as` says where they
    went ({"GBP": 30.20}). The balance figures above stay as they are (the
    £ money is counted in £), so nothing is counted twice in a balance.
    Returns {"by_currency": {...}, "currencies": [...]}.
    """
    now = datetime.now(timezone.utc)
    current_month_start = datetime(now.year, now.month, 1)
    last_month = now.month - 1 if now.month > 1 else 12
    last_year = now.year if now.month > 1 else now.year - 1
    last_month_start = datetime(last_year, last_month, 1)

    def sum_by_currency(amount_col, currency_col, *filters):
        rows = db.query(
            currency_col.label('currency'),
            func.coalesce(func.sum(amount_col), 0).label('total')
        ).filter(*filters).group_by(currency_col).all()
        return {(row.currency or 'USD'): float(row.total) for row in rows}

    ok_status = ['active', 'completed', 'successful', 'succeeded']
    is_stripe = func.lower(Subscriptions.payment_provider) == 'stripe'

    # A. NON-Stripe payments (Flutterwave): counted the moment they are
    # recorded, as before.
    monthly_gross_by_ccy = sum_by_currency(
        Subscriptions.amount, Subscriptions.currency,
        Subscriptions.status.in_(ok_status), ~is_stripe,
        Subscriptions.created_at >= current_month_start,
    )
    last_month_gross_by_ccy = sum_by_currency(
        Subscriptions.amount, Subscriptions.currency,
        Subscriptions.status.in_(ok_status), ~is_stripe,
        Subscriptions.created_at >= last_month_start,
        Subscriptions.created_at < current_month_start,
    )
    total_subscription_gross_by_ccy = sum_by_currency(
        Subscriptions.amount, Subscriptions.currency,
        Subscriptions.status.in_(ok_status), ~is_stripe,
    )
    commissions_paid_by_ccy = sum_by_currency(
        Payout.amount, Payout.currency,
        Payout.status == 'completed',
    )

    # Builder bonus EARNED (not just paid) in the same currency the
    # subscription was charged in — Commission.currency always matches
    # the originating Subscription's currency (it's a straight
    # percentage of it), unlike Payout.currency above, which can be a
    # different, FX-converted currency once the bonus is actually sent
    # (e.g. a USD commission paid out as NGN). The moment a referred
    # user's payment creates a commission, that share is owed to the
    # referrer regardless of whether it's been paid out yet — every
    # status (pending/approved/processing/paid/auto_settled) is real,
    # committed money that was never Lavoo's to keep, so all of them
    # count here, not just 'paid'.
    # Here: bonuses on NON-Stripe payments (or on no payment), when earned.
    # Bonuses on Stripe payments are taken off in B below, in the same
    # month their payment is counted.
    # A 'reversed' bonus was cancelled before it was paid, because its payment
    # was refunded (commission_service.py): it never cost us anything, and
    # the refunded payment is already out of revenue, so it isn't taken off.
    stripe_payment_ids = db.query(Subscriptions.id).filter(is_stripe)
    not_on_stripe = or_(Commission.subscription_id.is_(None), ~Commission.subscription_id.in_(stripe_payment_ids))
    not_cancelled = Commission.status != 'reversed'
    monthly_bonus_by_ccy = sum_by_currency(
        Commission.amount, Commission.currency, not_on_stripe, not_cancelled,
        Commission.created_at >= current_month_start,
    )
    last_month_bonus_by_ccy = sum_by_currency(
        Commission.amount, Commission.currency, not_on_stripe, not_cancelled,
        Commission.created_at >= last_month_start,
        Commission.created_at < current_month_start,
    )
    total_bonus_by_ccy = sum_by_currency(Commission.amount, Commission.currency, not_on_stripe, not_cancelled)

    # B. STRIPE payments: counted only once Stripe makes the money
    # AVAILABLE, in the month it became available, at what we receive
    # (after Stripe's fee) — so these figures follow the Stripe available
    # balance instead of running ahead of it (subscriptions/stripe_revenue.py).
    # Money still incoming is reported separately (stripe_incoming).
    stripe_map = stripe_payment_status()
    month_start_utc = current_month_start.replace(tzinfo=timezone.utc)
    last_month_start_utc = last_month_start.replace(tzinfo=timezone.utc)
    incoming_by_ccy: dict = {}

    # C. What customers were CHARGED, in the currency they paid in, before
    # any conversion (every successful payment, any provider, by the day it
    # was paid), minus the builder bonuses earned on them (a bonus is always
    # in its payment's currency). Shown next to the balance figures, so the $
    # paid is visible even when Stripe turned it into £.
    charged_total_by_ccy = sum_by_currency(Subscriptions.amount, Subscriptions.currency,
                                           Subscriptions.status.in_(ok_status))
    charged_month_by_ccy = sum_by_currency(Subscriptions.amount, Subscriptions.currency,
                                           Subscriptions.status.in_(ok_status),
                                           Subscriptions.created_at >= current_month_start)
    charged_bonus_total_by_ccy = sum_by_currency(Commission.amount, Commission.currency, not_cancelled)
    charged_bonus_month_by_ccy = sum_by_currency(Commission.amount, Commission.currency, not_cancelled,
                                                 Commission.created_at >= current_month_start)
    # Charged in one currency, available in another: {charged: {landed: amount}}.
    landed_as_by_ccy: dict = {}

    def add_to(totals: dict, ccy, amount) -> None:
        """Add an amount to a per-currency total."""
        totals[ccy or 'USD'] = totals.get(ccy or 'USD', 0.0) + float(amount)

    # 1. Every successful Stripe payment, and the bonuses earned on each.
    stripe_rows = db.query(Subscriptions).filter(is_stripe, Subscriptions.status.in_(ok_status)).all()
    bonuses_by_payment: dict = {}
    if stripe_rows:
        for bonus in db.query(Commission).filter(Commission.subscription_id.in_([r.id for r in stripe_rows]),
                                                 not_cancelled).all():
            bonuses_by_payment.setdefault(bonus.subscription_id, []).append(bonus)

    def bonus_in_landed_currency(bonus, row, counted) -> float:
        """The bonus in the currency the payment LANDED in, so both come off
        the same column. E.g. a $ payment that landed in the £ balance: its
        $1.70 bonus becomes £1.34 at that payment's own rate. Before this,
        the payment went to £ and the bonus came off $, making $ negative."""
        bonus_ccy = bonus.currency or row.currency or counted["currency"]
        if bonus_ccy == counted["currency"]:
            return float(bonus.amount)
        return float(bonus.amount * counted["rate"])

    for row in stripe_rows:
        # 2. When (and for how much) this payment counts.
        counted = when_counted(row, stripe_map, now)
        if not counted["counted"]:
            add_to(incoming_by_ccy, counted["currency"], counted["amount"])
            continue
        bonuses = bonuses_by_payment.get(row.id, [])
        # 2b. Charged in one currency, landed in another: note where it went.
        charged_ccy = row.currency or counted["currency"]
        if charged_ccy != counted["currency"]:
            add_to(landed_as_by_ccy.setdefault(charged_ccy, {}), counted["currency"], counted["amount"])
        # 3. All-time totals (payment and its bonuses in the same currency).
        add_to(total_subscription_gross_by_ccy, counted["currency"], counted["amount"])
        for bonus in bonuses:
            add_to(total_bonus_by_ccy, counted["currency"], bonus_in_landed_currency(bonus, row, counted))
        # 4. This month or last month, by the date the money became available.
        month_of = counted["month_of"]
        if month_of and month_of >= month_start_utc:
            gross, bonus_totals = monthly_gross_by_ccy, monthly_bonus_by_ccy
        elif month_of and last_month_start_utc <= month_of < month_start_utc:
            gross, bonus_totals = last_month_gross_by_ccy, last_month_bonus_by_ccy
        else:
            continue
        add_to(gross, counted["currency"], counted["amount"])
        for bonus in bonuses:
            add_to(bonus_totals, counted["currency"], bonus_in_landed_currency(bonus, row, counted))

    currencies = sorted(
        set(monthly_gross_by_ccy) | set(total_subscription_gross_by_ccy)
        | set(commissions_paid_by_ccy) | set(incoming_by_ccy) | set(charged_total_by_ccy)
    )

    # Money earned in this currency but actually settled through a
    # DIFFERENT provider's rail — see PayoutService.get_cross_rail_
    # settled_total's docstring. It's still sitting in this currency's
    # own account (never physically sent), which is why the available
    # balance alone doesn't tally with "what we've paid out": a chunk
    # of referral_commissions_paid above left a DIFFERENT currency's
    # balance, not this one's.
    held_via_other_rail_by_ccy = {
        ccy: float(PayoutService.get_cross_rail_settled_total(db, ccy))
        for ccy in (set(currencies) | {"NGN", "USD", "GBP"})
    }
    currencies = sorted(set(currencies) | {
        ccy for ccy, amt in held_via_other_rail_by_ccy.items() if amt > 0
    })

    by_currency = {}
    for ccy in currencies:
        this_month = monthly_gross_by_ccy.get(ccy, 0.0) - monthly_bonus_by_ccy.get(ccy, 0.0)
        prior_month = last_month_gross_by_ccy.get(ccy, 0.0) - last_month_bonus_by_ccy.get(ccy, 0.0)
        if prior_month > 0:
            growth = ((this_month - prior_month) / prior_month) * 100
        else:
            growth = 100.0 if this_month > 0 else 0.0
        by_currency[ccy] = {
            "monthly_revenue": this_month,
            "total_subscription_revenue": total_subscription_gross_by_ccy.get(ccy, 0.0) - total_bonus_by_ccy.get(ccy, 0.0),
            "referral_commissions_paid": commissions_paid_by_ccy.get(ccy, 0.0),
            "held_via_other_rail": held_via_other_rail_by_ccy.get(ccy, 0.0),
            "growth_rate": round(growth, 1),
            # Stripe money charged but not available yet: not in the figures above.
            "stripe_incoming": round(incoming_by_ccy.get(ccy, 0.0), 2),
            # What customers paid in this currency, before any conversion (bonuses taken off).
            "charged_monthly_revenue": round(charged_month_by_ccy.get(ccy, 0.0)
                                             - charged_bonus_month_by_ccy.get(ccy, 0.0), 2),
            "charged_revenue": round(charged_total_by_ccy.get(ccy, 0.0)
                                     - charged_bonus_total_by_ccy.get(ccy, 0.0), 2),
            # Where that money landed when Stripe converted it, e.g. {"GBP": 30.2}.
            "landed_as": {k: round(v, 2) for k, v in landed_as_by_ccy.get(ccy, {}).items()},
        }

    return {
        "by_currency": by_currency,
        "currencies": currencies,
        # How Stripe payments are counted, for the page's note.
        "stripe_counting": {"basis": "available", "stripe_reachable": stripe_map is not None},
    }


@router.get("/stats")
async def get_revenue_stats(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Overall revenue statistics, broken out per currency (see
    compute_revenue_stats for what each number means).

    Subscriptions and Payouts are both genuinely multi-currency (NGN/USD/
    GBP). Every figure is grouped by the row's actual currency, never
    blended into one total.
    """
    verify_admin(current_user)

    try:
        # In a worker thread: it may call Stripe (cached for 5 minutes).
        return await asyncio.to_thread(compute_revenue_stats, db)
    except Exception as e:
        print(f"Error in revenue stats: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/transactions")
def get_transactions(
    limit: int = 50,
    offset: int = 0,
    currency: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get all subscription transactions with user details"""
    verify_admin(current_user)

    try:
        query = db.query(
            Subscriptions.id,
            Subscriptions.transaction_id,
            Subscriptions.user_id,
            User.name.label('user_name'),
            User.email.label('user_email'),
            Subscriptions.subscription_plan,
            Subscriptions.amount,
            Subscriptions.currency,
            Subscriptions.status,
            Subscriptions.payment_provider,
            Subscriptions.created_at
        ).join(
            User, Subscriptions.user_id == User.id
        )
        count_query = db.query(func.count(Subscriptions.id))
        if currency:
            query = query.filter(Subscriptions.currency == currency.upper())
            count_query = count_query.filter(Subscriptions.currency == currency.upper())

        transactions = query.order_by(
            Subscriptions.created_at.desc()
        ).limit(limit).offset(offset).all()

        total = count_query.scalar()
        
        result = []
        for txn in transactions:
            result.append({
                "id": f"TXN-{txn.id}",
                "transaction_id": txn.transaction_id,
                "user": txn.user_name,
                "user_email": txn.user_email,
                "plan": txn.subscription_plan,
                "amount": float(txn.amount),
                "currency": txn.currency,
                "type": "subscription",
                "status": txn.status,
                "method": txn.payment_provider,
                "date": txn.created_at.strftime("%Y-%m-%d %H:%M")
            })
        
        return {
            "transactions": result,
            "total": total,
            "limit": limit,
            "offset": offset
        }
        
    except Exception as e:
        print(f"Error in transactions: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/commissions")
def get_commissions(
    limit: int = 50,
    offset: int = 0,
    currency: Optional[str] = None,
    search: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    One row PER COMMISSION, each with its own real status — not grouped or
    totalled by user. A per-user "payout_status" used to be computed by
    picking whichever status (pending/processing/approved/auto_settled/
    paid) needed the most attention across that user's ENTIRE history and
    showing only that one, with every individual record's actual status
    collapsed into it — a user with one 3-month-old 'pending' commission
    and ten 'paid' ones read as just "pending," and the amounts shown were
    SUMS across however many records happened to share a status, not any
    one real transaction. Explicit instruction: render each record by its
    own individual nature, not totalled to the user. search filters by
    name/email so an admin can still find one user's records without the
    table pre-aggregating them.

    Commission.status has five live values: pending, approved (set by
    CommissionService.approve_commission / auto_approve_commissions — see
    commission_service.py — but never acted on by this file's own
    /commissions/approve/{user_id} below, which only ever reads 'pending'
    rows directly; that gap is real and unresolved, flagged rather than
    silently worked around here), processing, paid, and auto_settled (paid
    automatically at charge time or via immediate FX payout, never touched
    by an admin).
    """
    verify_admin(current_user)

    try:
        from database.pg_models import PayoutAccount

        # A commission's OWN currency (Commission.currency) is only the
        # right thing to show when nothing special happened to it. When it
        # was actually settled by converting it and sending it through a
        # DIFFERENT provider's rail (_attempt_immediate_payout /
        # _attempt_stripe_immediate_payout in commission_service.py — e.g. a
        # GBP commission with no Stripe Connect account on file gets paid
        # out as NGN via Flutterwave instead), the money that actually moved
        # is the linked Payout's amount/currency/provider, not the
        # commission's own. A LEFT JOIN onto the linked Payout (via
        # Commission.payout_id) and COALESCE-ing onto it is what finds that
        # real amount/currency; Commission's own values are the correct
        # fallback for pending/approved rows, which have no payout yet, and
        # for auto_settled rows that were never routed through our own
        # Payout table at all (a Flutterwave subaccount split happening
        # directly at charge time — see flutterwave_split.py — settles in
        # exactly the commission's own currency with nothing to join to).
        real_currency = func.coalesce(Payout.currency, Commission.currency)
        real_amount = func.coalesce(Payout.amount, Commission.amount)

        query = db.query(
            Commission.id.label('commission_id'),
            Commission.user_id,
            Commission.status,
            Commission.created_at,
            User.name.label('user_name'),
            User.email.label('user_email'),
            real_currency.label('settled_currency'),
            real_amount.label('amount'),
            Payout.provider.label('provider'),
            Payout.original_currency.label('original_currency'),
            Payout.original_amount.label('original_amount'),
        ).join(
            User, Commission.user_id == User.id
        ).outerjoin(
            Payout, Commission.payout_id == Payout.id
        )

        if currency:
            # Scoping by currency means "ended up in this currency" (the
            # real settled currency), not "originally earned in it" — a
            # GBP commission actually paid out as NGN belongs on the NGN
            # page, since that's the money that actually exists there.
            query = query.filter(real_currency == currency.upper())
        if search:
            term = f"%{search}%"
            query = query.filter(or_(User.name.ilike(term), User.email.ilike(term)))

        total = query.with_entities(func.count(Commission.id)).scalar()

        rows = query.order_by(Commission.created_at.desc()).limit(limit).offset(offset).all()

        # Batch the payout-account lookup for the page's users, rather than
        # one query per row.
        page_user_ids = {r.user_id for r in rows}
        accounts_by_user = {
            a.user_id: a
            for a in db.query(PayoutAccount).filter(PayoutAccount.user_id.in_(page_user_ids)).all()
        } if page_user_ids else {}

        result = []
        for row in rows:
            account = accounts_by_user.get(row.user_id)
            available_methods = []
            if account:
                if account.stripe_account_id:
                    available_methods.append("stripe")
                if account.bank_name and account.account_number:
                    available_methods.append("flutterwave")

            result.append({
                "commission_id": row.commission_id,
                "user_id": row.user_id,
                "user": row.user_name,
                "user_email": row.user_email,
                "status": row.status,
                "currency": row.settled_currency,
                "amount": float(row.amount or 0),
                "provider": row.provider,
                "cross_settled": row.original_currency is not None,
                "original_currency": row.original_currency,
                "original_amount": float(row.original_amount) if row.original_amount is not None else None,
                "created_at": row.created_at.strftime("%Y-%m-%d %H:%M") if row.created_at else None,
                "available_payment_methods": available_methods,
                "has_payout_account": len(available_methods) > 0,
            })

        return {
            "commissions": result,
            "total": total,
            "limit": limit,
            "offset": offset
        }

    except Exception as e:
        print(f"Error in commissions: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/commissions/approve/{user_id}")
def approve_user_commissions(
    user_id: int,
    request: ApproveCommissionsRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Approve and pay user commissions.
    
    Flow:
    1. pending → commission awaiting admin approval
    2. processing → admin approved, payout initiated, waiting for provider
    3. paid → payout completed successfully
    
    On failure: commissions stay 'pending', payout marked as 'failed'
    """
    verify_admin(current_user)
    
    try:
        from database.pg_models import PayoutAccount
        
        # Get pending commissions
        pending_commissions = db.query(Commission).filter(
            Commission.user_id == user_id,
            Commission.status == 'pending'
        ).all()
        
        if not pending_commissions:
            return {"status": "info", "message": "No pending commissions to approve", "count": 0}

        total_pending = sum(Decimal(str(c.amount)) for c in pending_commissions)

        # Use requested amount or full pending amount
        payout_amount = Decimal(str(request.amount)) if request.amount is not None else total_pending

        if payout_amount > total_pending:
            raise HTTPException(
                status_code=400, 
                detail=f"Requested ${payout_amount} exceeds available ${total_pending}"
            )

        if payout_amount < Decimal("5.00"):
            raise HTTPException(status_code=400, detail="Minimum payout is $5.00")

        # Check payout account BEFORE making any changes
        payout_account = db.query(PayoutAccount).filter(
            PayoutAccount.user_id == user_id
        ).first()
        
        if not payout_account:
            raise HTTPException(
                status_code=400, 
                detail="User has no payout account configured. Cannot process payout."
            )

        # Check available payment methods
        available_methods = []
        if payout_account.stripe_account_id:
            available_methods.append('stripe')
        if payout_account.bank_name and payout_account.account_number:
            available_methods.append('flutterwave')

        if not available_methods:
            raise HTTPException(
                status_code=400, 
                detail="User has no valid payout method configured (no Stripe account or bank details)."
            )

        # Use admin-selected method or default
        payment_method = request.payment_method or available_methods[0]
        
        if payment_method not in available_methods:
            raise HTTPException(
                status_code=400, 
                detail=f"Payment method '{payment_method}' is not available for this user."
            )

        # Select and potentially split commissions for this payout
        # If payout amount is less than total pending, we need to split commissions
        selected_commissions = []
        amount_to_allocate = payout_amount
        
        for comm in sorted(pending_commissions, key=lambda x: x.created_at):
            if amount_to_allocate <= Decimal("0.0"):
                break
                
            comm_amount = Decimal(str(comm.amount))
            
            if comm_amount <= amount_to_allocate:
                # Use entire commission
                selected_commissions.append(comm)
                amount_to_allocate -= comm_amount
                print(f"[Admin] Using full commission {comm.id}: ${comm_amount}")
            else:
                # Need to split this commission
                paid_portion = amount_to_allocate
                remaining_portion = comm_amount - paid_portion
                
                print(f"[Admin] Splitting commission {comm.id}: ${paid_portion} to pay, ${remaining_portion} remains pending")
                
                # Create a NEW commission for the REMAINING/unpaid portion (stays pending)
                new_pending_commission = Commission(
                    user_id=comm.user_id,
                    referred_user_id=comm.referred_user_id,
                    subscription_id=comm.subscription_id,
                    amount=remaining_portion,  # The portion NOT being paid
                    original_amount=comm.original_amount,
                    currency=comm.currency,
                    commission_rate=comm.commission_rate,
                    status='pending',  # Stays pending for future payouts
                    created_at=comm.created_at,  # Keep original date for FIFO ordering
                    approved_at=None,
                    paid_at=None,
                    payout_id=None
                )
                db.add(new_pending_commission)
                db.flush()  # Ensure the new commission is written with its own ID
                
                # Update the ORIGINAL commission to the PAID amount
                comm.amount = paid_portion
                selected_commissions.append(comm)
                amount_to_allocate = Decimal("0.00")
                
                print(f"[Admin] New pending commission created with ID {new_pending_commission.id}, amount ${remaining_portion}")

        actual_payout_amount = payout_amount
        linked_amount = sum(Decimal(str(c.amount)) for c in selected_commissions)

        print(f"[Admin] Processing ${actual_payout_amount} payout for user {user_id} via {payment_method}")
        print(f"[Admin] Linked commissions total: ${linked_amount}")

        # A Flutterwave transfer is always a plain NGN bank transfer — see
        # payout_service.py's process_flutterwave_payout, which debits
        # Lavoo's NGN balance for whatever currency `payout.currency` says
        # and has no FX-conversion step of its own. This endpoint used to
        # hardcode currency='USD' on every payout regardless of method, so
        # an admin-approved Flutterwave payout for a non-NGN commission was
        # silently sent to Flutterwave's transfer API tagged "USD" — a
        # currency Lavoo doesn't hold any Flutterwave balance in, and a
        # plausible real cause of payouts failing outright.
        commission_currency = (selected_commissions[0].currency or 'USD').upper()
        fx_rate = None
        original_currency = None
        original_amount = None
        if payment_method == 'flutterwave' and commission_currency != 'NGN':
            # Same live-rate conversion the automatic immediate-payout path
            # (commission_service.py) already does at commission-creation
            # time — this endpoint previously just blocked this combination
            # outright, which left an admin with no manual way to pay a
            # USD/GBP commission to a referrer whose only account is
            # Flutterwave/NGN (exactly the case that needed this button).
            from subscriptions.flutterwave_split import get_flutterwave_fx_rate
            fx_rate = get_flutterwave_fx_rate(commission_currency, "NGN")
            if fx_rate is None:
                raise HTTPException(
                    status_code=503,
                    detail=(
                        f"Could not fetch a live {commission_currency}->NGN exchange rate right now. "
                        "Try again shortly."
                    ),
                )
            original_currency = commission_currency
            original_amount = actual_payout_amount
            actual_payout_amount = (actual_payout_amount * fx_rate).quantize(Decimal("0.01"))
        payout_currency = 'NGN' if payment_method == 'flutterwave' else commission_currency

        # Create payout record with status 'pending'
        user = db.query(User).filter(User.id == user_id).first()

        # Build account details string for the payout record
        if payment_method == 'stripe':
            account_details = f"Stripe Connect: {payout_account.stripe_account_id}"
        else:
            account_details = f"Bank: {payout_account.bank_name}, Account: ****{payout_account.account_number[-4:] if payout_account.account_number else 'N/A'}"

        payout = Payout(
            user_id=user_id,
            amount=actual_payout_amount,  # In payout_currency — already FX-converted if applicable
            currency=payout_currency,
            payment_method=payment_method,
            status='pending',
            recipient_email=user.email,
            recipient_name=user.name,
            account_details=account_details,
            original_currency=original_currency,
            original_amount=original_amount,
            fx_rate=fx_rate,
            failure_reason='',  # Initialize as empty string (will be populated on failure)
            requested_at=datetime.now(timezone.utc)
        )
        db.add(payout)
        db.flush()  # Get payout ID

        # Link selected commissions to this payout and mark as 'processing'
        for comm in selected_commissions:
            comm.payout_id = payout.id
            comm.status = 'processing'
            comm.approved_at = datetime.now(timezone.utc)
        
        db.flush()

        # Now process the payout with the provider
        try:
            if payment_method == 'stripe':
                result = PayoutService.process_stripe_payout(payout, background_tasks, db)
                # Stripe is synchronous - on success, commissions are marked 'paid' inside the service
                # Update: Explicitly mark commissions as paid because payout_service might only set payout status
                for comm in selected_commissions:
                    comm.status = 'paid'
                    comm.paid_at = datetime.now(timezone.utc)
                
                db.commit()
                
                return {
                    "status": "success",
                    "message": f"Paid {actual_payout_amount} {payout_currency} via Stripe",
                    "payout_amount": float(actual_payout_amount),
                    "payout_id": payout.id,
                    "payout_status": payout.status,
                    "transfer_id": result.get("transfer_id"),
                    "method": payment_method,
                    "provider_response": json.loads(payout.provider_response) if payout.provider_response else None
                }
            else:
                # Flutterwave is async - payout goes to 'processing', webhook will complete
                result = PayoutService.process_flutterwave_payout(payout, db)
                
                db.commit()
                
                return {
                    "status": "processing",
                    "message": (
                        f"Payout of {actual_payout_amount} {payout_currency} initiated via Flutterwave"
                        + (f" (converted from {original_amount} {original_currency} @ {fx_rate})" if fx_rate else "")
                        + ". Awaiting confirmation."
                    ),
                    "payout_amount": float(actual_payout_amount),
                    "payout_id": payout.id,
                    "payout_status": payout.status,
                    "transfer_id": result.get("transfer_id"),
                    "method": payment_method
                }

        except Exception as payout_error:
            # Payout failed - revert commission status to 'pending'
            print(f"[Admin] Payout failed: {str(payout_error)}")
            
            for comm in selected_commissions:
                comm.payout_id = None
                comm.status = 'pending'
                comm.approved_at = None
            
            # Mark payout as failed
            payout.status = 'failed'
            payout.failure_reason = str(payout_error)
            payout.failed_at = datetime.now(timezone.utc)
            
            db.commit()
            
            return {
                "status": "failed",
                "message": f"Payout failed: {str(payout_error)}",
                "payout_id": payout.id,
                "payout_status": "failed",
                "failure_reason": str(payout_error),
                "commissions_reverted": True
            }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        print(f"[Admin] Error in approve_user_commissions: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
        

@router.get("/commissions/user/{user_id}")
def get_user_commission_details(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get detailed commission breakdown for a specific user"""
    verify_admin(current_user)
    
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        
        # Get payout account info
        from database.pg_models import PayoutAccount
        payout_account = db.query(PayoutAccount).filter(
            PayoutAccount.user_id == user_id
        ).first()
        
        # Check available payment methods
        available_methods = []
        if payout_account:
            if payout_account.stripe_account_id:
                available_methods.append({
                    "method": "stripe",
                    "label": "Stripe Connect",
                    "account_id": payout_account.stripe_account_id,
                    "is_default": payout_account.payment_method == "stripe"
                })
            if payout_account.bank_name and payout_account.account_number:
                available_methods.append({
                    "method": "flutterwave",
                    "label": f"Flutterwave ({payout_account.bank_name})",
                    "account_last_4": payout_account.account_number[-4:] if payout_account.account_number else None,
                    "is_default": payout_account.payment_method == "flutterwave"
                })
        
        commissions = db.query(
            Commission.id,
            Commission.amount,
            Commission.status,
            Commission.created_at,
            Commission.approved_at,
            Commission.paid_at,
            User.name.label('referred_user_name'),
            User.email.label('referred_user_email'),
            Subscriptions.subscription_plan,
            Payout.payment_method,
            Payout.id.label('payout_id')
        ).join(
            User, Commission.referred_user_id == User.id
        ).join(
            Subscriptions, Commission.subscription_id == Subscriptions.id
        ).outerjoin(
            Payout, Commission.payout_id == Payout.id
        ).filter(
            Commission.user_id == user_id
        ).order_by(
            Commission.created_at.desc()
        ).all()
        
        result = []
        for comm in commissions:
            result.append({
                "commission_id": comm.id,
                "amount": float(comm.amount),
                "status": comm.status,
                "created_at": comm.created_at.strftime("%Y-%m-%d %H:%M"),
                "approved_at": comm.approved_at.strftime("%Y-%m-%d %H:%M") if comm.approved_at else None,
                "paid_at": comm.paid_at.strftime("%Y-%m-%d %H:%M") if comm.paid_at else None,
                "referred_user": comm.referred_user_name,
                "referred_user_email": comm.referred_user_email,
                "subscription_plan": comm.subscription_plan,
                "payout_method": comm.payment_method,
                "payout_id": comm.payout_id
            })
        
        return {
            "user": {
                "id": user.id,
                "name": user.name,
                "email": user.email
            },
            "available_payment_methods": available_methods,
            "has_payout_account": payout_account is not None,
            "commissions": result,
            "total": len(result)
        }
        
    except HTTPException:
        raise
    except Exception as e:
        print(f"Error getting user commission details: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))



@router.get("/platform-balance")
def get_platform_balance(
    provider: str = "flutterwave",
    currency: str = "NGN",
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Latest platform payout-provider balance snapshot, written every 10
    minutes by run_flutterwave_balance_monitor_job or
    run_stripe_balance_monitor_job (api/main.py), depending on `provider`.
    Returns a "no_data_yet" status if the matching job hasn't run since
    this table was added, rather than a confusing empty/zeroed response.
    """
    verify_admin(current_user)

    try:
        from database.pg_models import PlatformBalanceSnapshot

        snapshot = db.query(PlatformBalanceSnapshot).filter(
            PlatformBalanceSnapshot.provider == provider,
            PlatformBalanceSnapshot.currency == currency,
        ).order_by(PlatformBalanceSnapshot.checked_at.desc()).first()

        # Computed live, not read off the snapshot (the 10-minute job never
        # persisted this) — see PayoutService.get_cross_rail_settled_total's
        # docstring: money earned in this currency but actually paid out
        # through a DIFFERENT provider's rail, so it's still sitting here
        # even though it already counts as "paid" in Builder Bonuses.
        # Without this, available_balance alone never tallies with what's
        # been paid out.
        held_via_other_rail = float(PayoutService.get_cross_rail_settled_total(db, currency))

        if not snapshot:
            return {
                "status": "no_data_yet",
                "provider": provider,
                "currency": currency,
                "held_via_other_rail": held_via_other_rail,
            }

        return {
            "status": "ok",
            "provider": snapshot.provider,
            "currency": snapshot.currency,
            "available_balance": float(snapshot.available_balance) if snapshot.available_balance is not None else None,
            "ledger_balance": float(snapshot.ledger_balance) if snapshot.ledger_balance is not None else None,
            "pending_obligations": float(snapshot.pending_obligations) if snapshot.pending_obligations is not None else None,
            "threshold": float(snapshot.threshold) if snapshot.threshold is not None else None,
            "below_threshold": snapshot.below_threshold,
            "check_failed": snapshot.check_failed,
            "error_message": snapshot.error_message,
            "checked_at": snapshot.checked_at.isoformat() if snapshot.checked_at else None,
            "held_via_other_rail": held_via_other_rail,
        }

    except Exception as e:
        print(f"Error fetching platform balance: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/flutterwave-settlements")
def get_flutterwave_settlements(
    days: int = 365,
    refresh: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Money settled by Flutterwave, matched against our own payment records
    (subscriptions/flutterwave_settlements.py): what we collected, what
    Flutterwave paid into the bank (with fees), what is still waiting, and
    any payment that is on one side only. refresh=true skips the 10-minute copy.
    """
    # 1. Admins only; the period is 1 day to 2 years.
    verify_admin(current_user)
    days = max(1, min(days, 730))
    # 2. The report (Flutterwave errors come back inside it, never as a 500).
    from subscriptions.flutterwave_settlements import settlement_report
    return settlement_report(db, days=days, use_cache=not refresh)


@router.post("/flutterwave-settlements/record")
def record_flutterwave_payment(
    body: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Adds a payment Flutterwave settled, but our records lack, to our records
    (subscriptions/flutterwave_settlements.record_missing_payment). Body:
    {"tx_ref": "..."}. Checked with Flutterwave first; records the money only
    (no plan, no chops). Ends that payment's "missing from our records" line.
    """
    # 1. Admins only, and a reference to look up.
    verify_admin(current_user)
    tx_ref = str((body or {}).get("tx_ref") or "").strip()
    if not tx_ref:
        raise HTTPException(status_code=400, detail="tx_ref is required")
    # 2. Record it; anything that stops it comes back as a plain message.
    from subscriptions.flutterwave_settlements import record_missing_payment
    result = record_missing_payment(db, tx_ref)
    if result["status"] not in ("recorded", "exists"):
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.get("/payout-health")
def get_payout_system_health(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Live answer to "is the payout system actually working right now" —
    see PayoutService.check_payout_system_integrity for exactly what it
    checks. Computed fresh on every call (not a stored snapshot), so this
    always reflects the current, real state of the tables underneath it.
    """
    verify_admin(current_user)
    try:
        result = PayoutService.check_payout_system_integrity(db)
        return result
    except Exception as e:
        print(f"Error checking payout system health: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/payouts")
def get_all_payouts(
    limit: int = 50,
    offset: int = 0,
    currency: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get all payout records"""
    verify_admin(current_user)

    try:
        query = db.query(
            Payout.id,
            Payout.user_id,
            User.name.label('user_name'),
            User.email.label('user_email'),
            Payout.amount,
            Payout.currency,
            Payout.status,
            Payout.payment_method,
            Payout.requested_at,
            Payout.completed_at,
            Payout.failure_reason,
            Payout.provider_payout_id
        ).join(
            User, Payout.user_id == User.id
        )
        count_query = db.query(func.count(Payout.id))
        if currency:
            query = query.filter(Payout.currency == currency.upper())
            count_query = count_query.filter(Payout.currency == currency.upper())

        payouts = query.order_by(
            Payout.requested_at.desc()
        ).limit(limit).offset(offset).all()

        total = count_query.scalar()
        
        result = []
        for payout in payouts:
            result.append({
                "id": payout.id,
                "user": payout.user_name,
                "user_email": payout.user_email,
                "amount": float(payout.amount),
                "currency": payout.currency,
                "status": payout.status,
                "method": payout.payment_method,
                "requested_at": payout.requested_at.strftime("%Y-%m-%d %H:%M") if payout.requested_at else None,
                "completed_at": payout.completed_at.strftime("%Y-%m-%d %H:%M") if payout.completed_at else None,
                "failure_reason": payout.failure_reason if payout.status == 'failed' else None,
                "provider_payout_id": payout.provider_payout_id
            })
        
        return {
            "payouts": result,
            "total": total,
            "limit": limit,
            "offset": offset
        }
        
    except Exception as e:
        print(f"Error fetching payouts: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/detail/{kind}/{record_id}")
def get_revenue_detail(
    kind: str,
    record_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Full detail for one row from any of the three lists above (subscription
    transaction, payout, or commission/builder bonus), for the admin's
    "View" modal — the list endpoints only return a thin projection, and
    none of them include the raw provider response, FX audit trail, or the
    other two records a given row links to.
    """
    verify_admin(current_user)
    kind = (kind or "").lower()

    try:
        if kind == "subscription":
            txn = db.query(Subscriptions).filter(Subscriptions.id == record_id).first()
            if not txn:
                raise HTTPException(status_code=404, detail="Transaction not found")
            user = db.query(User).filter(User.id == txn.user_id).first()
            commission = db.query(Commission).filter(Commission.subscription_id == txn.id).first()
            return {
                "kind": "subscription",
                "id": txn.id,
                "transaction_id": txn.transaction_id,
                "tx_ref": txn.tx_ref,
                "user": {"id": user.id, "name": user.name, "email": user.email} if user else None,
                "plan": txn.subscription_plan,
                "amount": float(txn.amount),
                "currency": txn.currency,
                "status": txn.status,
                "subscription_status": txn.subscription_status,
                "payment_provider": txn.payment_provider,
                "start_date": txn.start_date.isoformat() if txn.start_date else None,
                "end_date": txn.end_date.isoformat() if txn.end_date else None,
                "created_at": txn.created_at.isoformat() if txn.created_at else None,
                "linked_commission": (
                    {"id": commission.id, "amount": float(commission.amount), "currency": commission.currency,
                     "status": commission.status, "referrer_user_id": commission.user_id}
                    if commission else None
                ),
            }

        if kind == "payout":
            payout = db.query(Payout).filter(Payout.id == record_id).first()
            if not payout:
                raise HTTPException(status_code=404, detail="Payout not found")
            user = db.query(User).filter(User.id == payout.user_id).first()
            linked_commissions = db.query(Commission).filter(Commission.payout_id == payout.id).all()
            try:
                provider_response = json.loads(payout.provider_response) if payout.provider_response else None
            except (TypeError, ValueError):
                provider_response = {"raw": payout.provider_response}
            return {
                "kind": "payout",
                "id": payout.id,
                "user": {"id": user.id, "name": user.name, "email": user.email} if user else None,
                "amount": float(payout.amount),
                "currency": payout.currency,
                "status": payout.status,
                "provider": payout.provider,
                "payment_method": payout.payment_method,
                "provider_payout_id": payout.provider_payout_id,
                "account_details": payout.account_details,
                "recipient_name": payout.recipient_name,
                "recipient_email": payout.recipient_email,
                "original_currency": payout.original_currency,
                "original_amount": float(payout.original_amount) if payout.original_amount is not None else None,
                "fx_rate": float(payout.fx_rate) if payout.fx_rate is not None else None,
                "provider_settled_amount": float(payout.provider_settled_amount) if payout.provider_settled_amount is not None else None,
                "provider_fee": float(payout.provider_fee) if payout.provider_fee is not None else None,
                "failure_reason": payout.failure_reason,
                "requested_at": payout.requested_at.isoformat() if payout.requested_at else None,
                "processed_at": payout.processed_at.isoformat() if payout.processed_at else None,
                "completed_at": payout.completed_at.isoformat() if payout.completed_at else None,
                "created_at": payout.created_at.isoformat() if payout.created_at else None,
                "provider_response": provider_response,
                "linked_commissions": [
                    {"id": c.id, "amount": float(c.amount), "currency": c.currency, "status": c.status,
                     "referred_user_id": c.referred_user_id}
                    for c in linked_commissions
                ],
            }

        if kind == "commission":
            commission = db.query(Commission).filter(Commission.id == record_id).first()
            if not commission:
                raise HTTPException(status_code=404, detail="Builder bonus not found")
            referrer = db.query(User).filter(User.id == commission.user_id).first()
            referred_user = db.query(User).filter(User.id == commission.referred_user_id).first() if commission.referred_user_id else None
            payout = db.query(Payout).filter(Payout.id == commission.payout_id).first() if commission.payout_id else None
            subscription = db.query(Subscriptions).filter(Subscriptions.id == commission.subscription_id).first() if commission.subscription_id else None
            return {
                "kind": "commission",
                "id": commission.id,
                "referrer": {"id": referrer.id, "name": referrer.name, "email": referrer.email} if referrer else None,
                "referred_user": {"id": referred_user.id, "name": referred_user.name, "email": referred_user.email} if referred_user else None,
                "amount": float(commission.amount),
                "original_amount": float(commission.original_amount) if commission.original_amount is not None else None,
                "currency": commission.currency,
                "commission_rate": float(commission.commission_rate) if commission.commission_rate is not None else None,
                "status": commission.status,
                "created_at": commission.created_at.isoformat() if commission.created_at else None,
                "approved_at": commission.approved_at.isoformat() if commission.approved_at else None,
                "paid_at": commission.paid_at.isoformat() if commission.paid_at else None,
                "linked_subscription": (
                    {"id": subscription.id, "amount": float(subscription.amount), "currency": subscription.currency,
                     "plan": subscription.subscription_plan}
                    if subscription else None
                ),
                "linked_payout": (
                    {"id": payout.id, "amount": float(payout.amount), "currency": payout.currency, "status": payout.status,
                     "payment_method": payout.payment_method, "provider_payout_id": payout.provider_payout_id}
                    if payout else None
                ),
            }

        raise HTTPException(status_code=400, detail="kind must be one of: subscription, payout, commission")

    except HTTPException:
        raise
    except Exception as e:
        print(f"Error fetching revenue detail: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/payouts/retry/{payout_id}")
def retry_failed_payout(
    payout_id: int,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Retry a failed payout"""
    verify_admin(current_user)
    
    try:
        payout = db.query(Payout).filter(Payout.id == payout_id).first()
        
        if not payout:
            raise HTTPException(status_code=404, detail="Payout not found")
        
        if payout.status != 'failed':
            raise HTTPException(
                status_code=400,
                detail=f"Payout is not failed (status: {payout.status})"
            )
        
        # Reset status and retry
        payout.status = 'pending'
        payout.failure_reason = ''
        db.commit()
        
        # Process again
        if payout.payment_method == 'stripe':
            result = PayoutService.process_stripe_payout(payout, background_tasks, db)
        elif payout.payment_method == 'flutterwave':
            result = PayoutService.process_flutterwave_payout(payout, db)
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported payment method: {payout.payment_method}"
            )
        
        return {
            "status": "success",
            "message": "Payout retry initiated",
            "payout_id": payout.id,
            "result": result
        }
        
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/payouts/simulate-complete/{payout_id}")
def simulate_payout_completion(
    payout_id: int,
    background_tasks: BackgroundTasks,
    success: bool = True,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    TEST ENDPOINT: Simulate payout completion (for testing without real webhooks).
    
    Use this in development/test mode to verify the payout completion flow.
    
    Args:
        payout_id: ID of the payout to complete
        success: True to simulate success, False to simulate failure
    """
    verify_admin(current_user)
    
    try:
        payout = db.query(Payout).filter(Payout.id == payout_id).first()
        
        if not payout:
            raise HTTPException(status_code=404, detail="Payout not found")
        
        if payout.status not in ['pending', 'processing']:
            raise HTTPException(
                status_code=400,
                detail=f"Payout is already {payout.status}"
            )
        
        # Simulate webhook completion based on payment method
        if payout.payment_method == 'stripe':
            stripe_status = "paid" if success else "failed"
            PayoutService.complete_stripe_payout(payout_id, background_tasks, stripe_status, db)
            status_text = "completed" if success else "failed"
            return {
                "status": "success",
                "message": f"Simulated {stripe_status} completion for Stripe payout {payout_id}",
                "payout_status": status_text
            }
        else:
            # Default to Flutterwave (current behavior)
            fw_status = "successful" if success else "failed"
            PayoutService.complete_flutterwave_payout(payout_id, background_tasks, fw_status, db)
            status_text = "completed" if success else "failed"
            return {
                "status": "success",
                "message": f"Simulated {fw_status} completion for payout {payout_id}",
                "payout_status": status_text
            }
        
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))