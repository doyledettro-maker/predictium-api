"""Billing and subscription endpoints."""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.database import get_db
from app.dependencies import get_current_user_with_db, get_subscription
from app.models.coupon import Coupon, CouponRedemption
from app.models.subscription import Subscription
from app.models.user import User
from app.services.stripe_service import stripe_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["Billing"])
settings = get_settings()

PLAN_PRICE_MAP = {
    "pro_weekly": settings.stripe_weekly_price_id,
    "pro_monthly": settings.stripe_monthly_price_id,
    "pro_season": settings.stripe_season_price_id,
    "data_api": settings.stripe_data_api_price_id,
}

# Plans that use one-time payment mode instead of subscription
ONE_TIME_PLANS = {"pro_season"}

# Plans eligible for free trial
TRIAL_ELIGIBLE_PLANS = {"pro_weekly", "pro_monthly"}

# Free-trial length for checkout, set on the server. No free trial is offered
# today, so it is 0. The client's trial_days is ignored: a client that could
# pick its own trial length could ask Stripe for up to two years free.
CHECKOUT_TRIAL_DAYS = 0


class SubscriptionResponse(BaseModel):
    """Response model for subscription info."""
    
    plan: str
    status: str
    is_active: bool
    has_premium_access: bool
    trial_ends_at: Optional[datetime] = None
    current_period_end: Optional[datetime] = None
    stripe_customer_id: Optional[str] = None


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
    """Request model for creating a checkout session."""

    plan: str  # "pro_weekly", "pro_monthly", "pro_season", "data_api"
    success_url: str
    cancel_url: str
    # Ignored (kept so older clients that send it still validate). The trial
    # length is CHECKOUT_TRIAL_DAYS, set on the server.
    trial_days: Optional[int] = None


class CheckoutSessionResponse(BaseModel):
    """Response model for checkout session."""
    
    checkout_url: str


class PortalSessionRequest(BaseModel):
    """Request model for creating a portal session."""
    
    return_url: str


class PortalSessionResponse(BaseModel):
    """Response model for portal session."""
    
    portal_url: str


@router.get("/subscription", response_model=SubscriptionResponse)
async def get_user_subscription(
    subscription: Subscription = Depends(get_subscription),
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
    
    # Get or create subscription
    result = await db.execute(
        select(Subscription).where(Subscription.user_id == user.id)
    )
    subscription = result.scalar_one_or_none()
    
    if not subscription:
        subscription = Subscription(user_id=user.id)
        db.add(subscription)
    
    # Apply coupon
    trial_ends_at = datetime.now(timezone.utc) + timedelta(days=coupon.trial_days)
    subscription.plan = coupon.plan
    subscription.status = "trialing"
    subscription.trial_ends_at = trial_ends_at
    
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
    Create a Stripe checkout session for subscription purchase.
    
    Creates or retrieves the Stripe customer for the user,
    then creates a checkout session for the selected plan.
    
    Requires authentication.
    
    Args:
        request: CheckoutSessionRequest with plan and URLs.
        
    Returns:
        CheckoutSessionResponse with checkout URL.
        
    Raises:
        HTTPException(400): If plan is invalid.
    """
    # Validate plan
    if request.plan not in PLAN_PRICE_MAP:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid plan. Must be one of: {', '.join(PLAN_PRICE_MAP.keys())}",
        )

    # Get price ID for plan
    price_id = PLAN_PRICE_MAP[request.plan]

    if not price_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stripe price ID not configured for this plan",
        )

    # Determine checkout mode
    mode = "payment" if request.plan in ONE_TIME_PLANS else "subscription"

    # Get or create subscription record
    result = await db.execute(
        select(Subscription).where(Subscription.user_id == user.id)
    )
    subscription = result.scalar_one_or_none()

    # Trial length comes from the server, and only a user who has never had a
    # trial or a Stripe subscription gets one.
    trial_days = None
    if (
        CHECKOUT_TRIAL_DAYS > 0
        and request.plan in TRIAL_ELIGIBLE_PLANS
        and (
            subscription is None
            or (not subscription.stripe_subscription_id and subscription.trial_ends_at is None)
        )
    ):
        trial_days = CHECKOUT_TRIAL_DAYS

    logger.info(f"Creating checkout for plan={request.plan}, mode={mode}, trial_days={trial_days}")

    if not subscription:
        subscription = Subscription(user_id=user.id)
        db.add(subscription)
        await db.flush()

    # Get or create Stripe customer
    if not subscription.stripe_customer_id:
        customer_id = await stripe_service.create_customer(
            email=user.email,
            user_id=str(user.id),
        )
        subscription.stripe_customer_id = customer_id
        await db.commit()
    else:
        customer_id = subscription.stripe_customer_id

    # Create checkout session
    checkout_url = await stripe_service.create_checkout_session(
        customer_id=customer_id,
        price_id=price_id,
        success_url=request.success_url,
        cancel_url=request.cancel_url,
        mode=mode,
        trial_days=trial_days,
    )

    return {"checkout_url": checkout_url}


@router.post("/create-portal-session", response_model=PortalSessionResponse)
async def create_portal_session(
    request: PortalSessionRequest,
    subscription: Subscription = Depends(get_subscription),
) -> Dict[str, str]:
    """
    Create a Stripe customer portal session.
    
    Allows the user to manage their subscription,
    update payment methods, and view invoices.
    
    Requires authentication and an existing Stripe customer.
    
    Args:
        request: PortalSessionRequest with return URL.
        
    Returns:
        PortalSessionResponse with portal URL.
        
    Raises:
        HTTPException(400): If user has no Stripe customer ID.
    """
    if not subscription.stripe_customer_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No Stripe customer found. Please subscribe first.",
        )
    
    portal_url = await stripe_service.create_portal_session(
        customer_id=subscription.stripe_customer_id,
        return_url=request.return_url,
    )
    
    return {"portal_url": portal_url}
