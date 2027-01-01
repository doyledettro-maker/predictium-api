"""Billing and subscription endpoints."""

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import stripe
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import or_, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing_catalog import PLANS, PRODUCTS, price_id_for
from app.config import get_settings
from app.db.database import get_db
from app.dependencies import get_current_user_with_db, get_subscription
from app.models.coupon import Coupon, CouponRedemption
from app.models.subscription import Subscription
from app.models.user import User
from app.services.billing_lock import BillingBusy, checkout_lock, stripe_slot
from app.services.cognito_accounts import AccountsUnavailable
from app.services.founder import founder_or_unknown, is_founder
from app.services.stripe_service import StripeRecordMissing, stripe_service
from app.services.stripe_sessions import is_missing

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["Billing"])
settings = get_settings()


class SubscriptionResponse(BaseModel):
    """Response model for subscription info."""

    plan: str
    status: str
    is_active: bool
    has_premium_access: bool
    trial_ends_at: Optional[datetime] = None
    current_period_end: Optional[datetime] = None
    stripe_customer_id: Optional[str] = None
    # Added 2026-11-13 (paid launch). `entitlements` are products ("pro",
    # "tennis"), never plan names, so the frontend gates on what was bought.
    entitlements: List[str] = []
    # True: founder pricing applies. False: it does not. Null: we could not
    # tell just now; say so or say nothing, never "you are not a founder".
    founder: Optional[bool] = None
    interval: Optional[str] = None


class EntitlementsResponse(BaseModel):
    """What the user may read right now. The frontend's claims routes call
    this with the user's own token before any signed read of paid data."""

    products: List[str]
    paid: bool
    plan: str
    status: str
    founder: Optional[bool]  # null means unknown right now, never "no"
    current_period_end: Optional[datetime] = None


class RedeemCouponRequest(BaseModel):
    """Request model for redeeming a coupon."""
    
    code: str


class RedeemCouponResponse(BaseModel):
    """Response model for coupon redemption."""
    
    success: bool
    message: str
    plan: Optional[str] = None
    trial_ends_at: Optional[datetime] = None


class CheckoutSessionRequest(BaseModel):
    """Request model for creating a checkout session.

    Only the plan comes from the client. The price, the success and cancel
    URLs and any founder discount are decided here.
    """

    plan: str  # a key of app.billing_catalog.PLANS


class CheckoutSessionResponse(BaseModel):
    """Response model for checkout session."""

    url: str
    checkout_url: str  # same value; kept for older callers


class PortalSessionResponse(BaseModel):
    """Response model for portal session."""

    url: str
    portal_url: str  # same value; kept for older callers


ALREADY_SUBSCRIBED = "You already have a subscription. Change plans from Manage Subscription."
FOUNDER_UNKNOWN = (
    "We couldn't confirm your founder pricing just now, so we haven't started a checkout. "
    "Please try again in a minute."
)
CHECKOUT_FAILED = "We couldn't open the checkout just now. You haven't been charged. Please try again in a minute."
PORTAL_FAILED = "We couldn't open your billing page just now. Please try again in a minute."
COUPON_BUSY = "We couldn't apply this coupon just now. Please try again in a minute."
NO_CUSTOMER = "No Stripe customer found. Please subscribe first."

# Past this a checkout gives up instead of holding its place in line.
CHECKOUT_SECONDS = 25.0


def _account_gone() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="This account was deleted",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _lock_timed_out(e: DBAPIError) -> bool:
    return getattr(e.orig, "sqlstate", None) == "55P03"  # lock_not_available


def _try_again(detail: str) -> HTTPException:
    """Something we depend on is not answering: safe to repeat the request."""
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail, headers={"Retry-After": "30"}
    )


def _interval(plan: str) -> Optional[str]:
    return PLANS[plan].interval if plan in PLANS else None


@router.get("/subscription", response_model=SubscriptionResponse)
async def get_user_subscription(
    subscription: Subscription = Depends(get_subscription),
    user: User = Depends(get_current_user_with_db),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Get the current user's subscription status.
    
    Requires authentication.
    
    Returns:
        SubscriptionResponse with current plan and status.
    """
    return {
        "plan": subscription.plan,
        "status": subscription.status,
        "is_active": subscription.is_active,
        "has_premium_access": subscription.has_premium_access,
        "trial_ends_at": subscription.trial_ends_at,
        "current_period_end": subscription.current_period_end,
        "stripe_customer_id": subscription.stripe_customer_id,
        "entitlements": sorted(subscription.entitlements),
        "founder": await founder_or_unknown(db, user.id),
        "interval": _interval(subscription.plan),
    }


@router.get("/entitlements", response_model=EntitlementsResponse)
async def get_entitlements(
    user: User = Depends(get_current_user_with_db),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    The paid products the current user may read right now.

    Requires authentication. A user with no subscription row has none. The
    frontend never decides access from a plan name: it asks for a product.
    """
    subscription = (
        await db.execute(select(Subscription).where(Subscription.user_id == user.id))
    ).scalar_one_or_none()
    products = sorted(subscription.entitlements) if subscription else []
    return {
        "products": [p for p in PRODUCTS if p in products],
        "paid": bool(products),
        "plan": subscription.plan if subscription else "free",
        "status": subscription.status if subscription else "none",
        "founder": await founder_or_unknown(db, user.id),
        "current_period_end": subscription.current_period_end if subscription else None,
    }


@router.post("/redeem-coupon", response_model=RedeemCouponResponse)
async def redeem_coupon(
    request: RedeemCouponRequest,
    user: User = Depends(get_current_user_with_db),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Validate and apply a coupon code.
    
    Coupons grant trial access to Pro or Elite plans.
    Each user can only redeem each coupon once.
    
    Requires authentication.
    
    Args:
        request: RedeemCouponRequest with coupon code.
        
    Returns:
        RedeemCouponResponse with success status and new plan details.
        
    Raises:
        HTTPException(400): If coupon is invalid or already redeemed.
    """
    code = request.code.strip().upper()
    
    # Find the coupon
    result = await db.execute(
        select(Coupon).where(Coupon.code == code)
    )
    coupon = result.scalar_one_or_none()
    
    if not coupon:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid coupon code",
        )
    
    # Check if coupon is valid
    if not coupon.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This coupon is no longer active",
        )
    
    if coupon.expires_at and datetime.now(timezone.utc) > coupon.expires_at:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This coupon has expired",
        )
    
    if coupon.max_uses and coupon.current_uses >= coupon.max_uses:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This coupon has reached its maximum uses",
        )
    
    # Check if user already redeemed this coupon
    result = await db.execute(
        select(CouponRedemption).where(
            CouponRedemption.user_id == user.id,
            CouponRedemption.coupon_code == code,
        )
    )
    existing_redemption = result.scalar_one_or_none()
    
    if existing_redemption:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You have already redeemed this coupon",
        )
    
    # Get or create subscription. The row stays locked until the commit, so a
    # webhook activating a paid plan runs either wholly before this (and the
    # check below refuses the coupon) or wholly after (and the paid plan wins).
    if db.bind.dialect.name == "postgresql":
        await db.execute(text("SET LOCAL lock_timeout = '5s'"))
    try:
        result = await db.execute(
            select(Subscription)
            .where(Subscription.user_id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    except DBAPIError as e:
        if not _lock_timed_out(e):
            raise
        await db.rollback()
        raise _try_again(COUPON_BUSY)
    subscription = result.scalar_one_or_none()
    
    if not subscription:
        subscription = Subscription(user_id=user.id)
        db.add(subscription)
    elif subscription.has_live_stripe_subscription:
        # A coupon would overwrite the paying row: its entitlements would
        # vanish while Stripe kept charging.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You already have a paid subscription, so this coupon cannot be applied.",
        )

    # Apply coupon
    trial_ends_at = datetime.now(timezone.utc) + timedelta(days=coupon.trial_days)
    subscription.plan = coupon.plan
    subscription.status = "trialing"
    subscription.trial_ends_at = trial_ends_at
    # Only an ended subscription gets here. Left on the row, its id beside
    # "trialing" would read as a live one and block checkout for good.
    subscription.stripe_subscription_id = None
    
    # Record redemption
    redemption = CouponRedemption(
        user_id=user.id,
        coupon_code=code,
    )
    db.add(redemption)
    
    # Increment coupon uses in one conditional UPDATE, so concurrent
    # redemptions cannot go past max_uses (the check above reads a value that
    # another request may have changed since).
    try:
        claimed = await db.execute(
            update(Coupon)
            .where(
                Coupon.code == code,
                or_(Coupon.max_uses.is_(None), Coupon.max_uses == 0, Coupon.current_uses < Coupon.max_uses),
            )
            .values(current_uses=Coupon.current_uses + 1)
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This coupon has reached its maximum uses",
            )
        await db.commit()
    except IntegrityError:
        # The (user_id, coupon_code) unique index caught a concurrent second
        # redemption by the same user.
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You have already redeemed this coupon",
        )
    except DBAPIError as e:
        # Someone else is redeeming the same coupon and holds its row.
        await db.rollback()
        if not _lock_timed_out(e):
            raise
        raise _try_again(COUPON_BUSY)

    return {
        "success": True,
        "message": f"Coupon applied! You now have {coupon.trial_days} days of {coupon.plan.title()} access.",
        "plan": coupon.plan,
        "trial_ends_at": trial_ends_at,
    }


@router.post("/create-checkout-session", response_model=CheckoutSessionResponse)
async def create_checkout_session(
    request: CheckoutSessionRequest,
    user: User = Depends(get_current_user_with_db),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, str]:
    """
    Create a Stripe Checkout Session for a catalog plan.

    Requires authentication. The client sends only `plan`; the price comes
    from configuration, the success and cancel URLs are built from
    `FRONTEND_URL`, and a founder's FOUNDER50 coupon is attached here.

    Raises:
        HTTPException(400): unknown plan.
        HTTPException(409): the user already holds a paid subscription
            (plan changes go through the customer portal, so nobody is
            billed twice).
        HTTPException(503): the plan's price is not configured, real money
            without PAID_LAUNCH, or Stripe or
            Cognito is not answering. Safe to retry; nothing was charged.
    """
    if request.plan not in PLANS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid plan. Must be one of: {', '.join(PLANS)}",
        )
    price_id = price_id_for(request.plan, settings)
    if not price_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="This plan is not on sale yet",
        )
    if not settings.sales_open:
        logger.error(
            "ALERT checkout refused: this plan has a price and the Stripe key is not a TEST key, but PAID_LAUNCH is off. "
            "Nothing was sold. Turn PAID_LAUNCH on to sell, or take the price id out."
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="This plan is not on sale yet",
        )

    # Give the connection back before waiting for a turn.
    await db.commit()
    try:
        async with checkout_lock(db, user.id):
            url = await _open_checkout(db, user, request.plan, price_id)
    except AccountsUnavailable:
        raise _try_again(FOUNDER_UNKNOWN)
    except BillingBusy as e:
        logger.warning(f"Checkout not opened: {e}")
        raise _try_again(CHECKOUT_FAILED)
    except StripeRecordMissing as e:
        logger.error(
            f"ALERT Stripe has no {e}, which we hold for user {user.id}. Is this the right key and mode? "
            "Nothing was changed."
        )
        raise _try_again(CHECKOUT_FAILED)
    except stripe.StripeError as e:
        logger.error(f"Checkout not opened: {type(e).__name__} code={getattr(e, 'code', None)}")
        raise _try_again(CHECKOUT_FAILED)
    logger.info(f"Checkout created for plan={request.plan}")
    return {"url": url, "checkout_url": url}


async def _open_checkout(db: AsyncSession, user: User, plan: str, price_id: str) -> str:
    """One user's checkout, start to finish. Runs under checkout_lock."""
    started = time.monotonic()
    # DELETE /me takes the same lock, so by now it is either done or waiting.
    if (await db.execute(select(User.id).where(User.id == user.id))).first() is None:
        raise _account_gone()
    subscription = (
        await db.execute(
            select(Subscription)
            .where(Subscription.user_id == user.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if subscription is None:
        subscription = Subscription(user_id=user.id, plan="free", status="active")
        db.add(subscription)
    old_customer = subscription.stripe_customer_id
    await db.commit()

    # Close what could still be paid, THEN ask Stripe what this user has. In
    # the other order a tab that pays in between would go unseen.
    if old_customer:
        await asyncio.to_thread(stripe_service.expire_open_checkouts, old_customer)
    state = await stripe_service.sync_customer(db, user.id)
    if state.live:
        # Keyed on what Stripe may still charge, not on access: a second
        # checkout beside a failing card would charge twice.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=ALREADY_SUBSCRIBED)

    # After the sync, which records a paid subscription that has ended.
    founder = await is_founder(db, user.id)
    if founder and not settings.stripe_founder_coupon_id:
        logger.error("ALERT founder checkout refused: STRIPE_FOUNDER_COUPON_ID is not set")
        raise _try_again(FOUNDER_UNKNOWN)

    customer_id = state.customer_id
    if not customer_id:
        customer_id = await stripe_service.create_customer(
            email=user.email, user_id=str(user.id), replaces=old_customer
        )
        saved = await db.execute(
            update(Subscription).where(Subscription.user_id == user.id).values(stripe_customer_id=customer_id)
        )
        await db.commit()
        if saved.rowcount != 1:
            raise _account_gone()  # never open a page nobody could trace

    if time.monotonic() - started > CHECKOUT_SECONDS:
        raise BillingBusy("Stripe is slow")
    return await stripe_service.create_checkout_session(
        customer_id=customer_id,
        price_id=price_id,
        plan_id=plan,
        user_id=str(user.id),
        founder=founder,
    )


@router.post("/create-portal-session", response_model=PortalSessionResponse)
async def create_portal_session(
    subscription: Subscription = Depends(get_subscription),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, str]:
    """
    Create a Stripe Customer Portal session (change plan, update card,
    invoices, cancel). It returns to /billing on our own site; the client
    sends no URL, and any body it sends is ignored.

    Raises:
        HTTPException(400): the user has no Stripe customer.
        HTTPException(503): Stripe is not answering. Safe to retry.
    """
    if not subscription.stripe_customer_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=NO_CUSTOMER)
    await db.commit()  # give the connection back while Stripe answers
    try:
        async with stripe_slot():
            url = await stripe_service.create_portal_session(customer_id=subscription.stripe_customer_id)
    except StripeRecordMissing as e:
        logger.error(
            f"ALERT Stripe has no {e}, which we hold for user {subscription.user_id}. Is this the right key and mode?"
        )
        raise _try_again(PORTAL_FAILED)
    except (stripe.StripeError, BillingBusy) as e:
        if isinstance(e, stripe.StripeError) and is_missing(e):
            # Deleted in Stripe. Their next checkout makes a new customer.
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=NO_CUSTOMER)
        logger.error(f"Portal not opened: {type(e).__name__} code={getattr(e, 'code', None)}")
        raise _try_again(PORTAL_FAILED)
    return {"url": url, "portal_url": url}
