"""
FastAPI dependencies for authentication and authorization.
"""

import logging
from typing import Any, Dict, Optional

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.database import get_db
from app.models.account_deletion import AccountDeletion, hash_sub
from app.models.plans import BETA_DEFAULT, FREE
from app.models.subscription import Subscription
from app.models.user import User
from app.services.cognito import cognito_service, user_info_from_claims

logger = logging.getLogger(__name__)


def _bearer_token(authorization: Optional[str]) -> str:
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authorization header format",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = authorization[7:]  # Remove "Bearer " prefix
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token


async def get_token_claims(
    authorization: Optional[str] = Header(None, description="Bearer token"),
) -> Dict[str, Any]:
    """
    Verify the Bearer token with Cognito (signature, issuer, expiry and the
    app client allowlist) on this request and return all of its claims.

    A missing header is a 401, like a bad token.
    """
    token = _bearer_token(authorization)
    try:
        return await cognito_service.validate_token(token)
    except ValueError as e:
        logger.warning(f"Token validation failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(e),
            headers={"WWW-Authenticate": "Bearer"},
        )


async def get_current_user(
    claims: Dict[str, Any] = Depends(get_token_claims),
) -> Dict[str, str]:
    """
    Validate JWT token and return user info.

    Returns:
        Dict with 'sub' (Cognito user ID) and 'email' keys.

    Raises:
        HTTPException(401): If token is missing, invalid, or expired.
    """
    try:
        return user_info_from_claims(claims)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(e),
            headers={"WWW-Authenticate": "Bearer"},
        )


async def get_current_user_with_db(
    user_info: Dict[str, str] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    """
    Get the current authenticated user from the database.
    
    Creates the user record if it doesn't exist (first login).
    
    Args:
        user_info: Validated user info from JWT.
        db: Database session.
        
    Returns:
        User model instance.
        
    Raises:
        HTTPException(401): If authentication fails.
    """
    cognito_id = user_info["sub"]
    email = user_info["email"]
    
    # Try to find existing user
    result = await db.execute(
        select(User).where(User.cognito_id == cognito_id)
    )
    user = result.scalar_one_or_none()
    
    if not user:
        # A deleted account's token stays valid until it expires. It must not
        # quietly bring the user back.
        deleted = await db.execute(
            select(AccountDeletion.id).where(AccountDeletion.sub_hash == hash_sub(cognito_id))
        )
        if deleted.first() is not None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="This account was deleted",
                headers={"WWW-Authenticate": "Bearer"},
            )
        # Create new user on first login
        try:
            user = User(
                cognito_id=cognito_id,
                email=email,
                role="subscriber",
            )
            db.add(user)
            await db.flush()  # Generate user.id before creating subscription

            # Create default subscription. BETA (until paid launch): every new
            # user gets the "premium" auto-grant, which unlocks no paid
            # product (app.billing_catalog). BETA_AUTO_PREMIUM=false at launch
            # starts new users on "free".
            subscription = Subscription(
                user_id=user.id,
                plan=BETA_DEFAULT if get_settings().beta_auto_premium else FREE,
                status="active",
            )
            db.add(subscription)

            await db.commit()
        except IntegrityError as e:
            # A constraint refused the new rows: a plan the schema does not
            # allow, an email already on another account, or a second
            # first-login request that won the race. Answer clearly instead
            # of a raw 500, and leave nothing half-created.
            await db.rollback()
            raced = await db.execute(select(User).where(User.cognito_id == cognito_id))
            user = raced.scalar_one_or_none()
            if user is not None:
                return user  # the other request created it
            logger.error("First-login account setup refused by the database (%s)", type(e.orig).__name__)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Your account could not be set up right now. Please try again later.",
            )
        await db.refresh(user)
        logger.info(f"Created new user: {email}")
    
    return user


async def get_subscription(
    user: User = Depends(get_current_user_with_db),
    db: AsyncSession = Depends(get_db),
) -> Subscription:
    """
    Get the current user's subscription.
    
    Args:
        user: Current authenticated user.
        db: Database session.
        
    Returns:
        Subscription model instance.
        
    Raises:
        HTTPException(404): If subscription not found.
    """
    result = await db.execute(
        select(Subscription).where(Subscription.user_id == user.id)
    )
    subscription = result.scalar_one_or_none()
    
    if not subscription:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Subscription not found",
        )
    
    return subscription


def require_plan(required_plans: list[str]):
    """
    Dependency factory that requires specific subscription plans.
    
    Args:
        required_plans: List of plan names that are allowed.
        
    Returns:
        Dependency function that validates the user's plan.
    """
    async def check_plan(
        subscription: Subscription = Depends(get_subscription),
    ) -> Subscription:
        if not subscription.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Subscription is not active",
            )
        
        if subscription.plan not in required_plans:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"This feature requires one of these plans: {', '.join(required_plans)}",
            )
        
        return subscription
    
    return check_plan


# Convenience dependencies for common plan requirements
require_premium = require_plan(["premium"])
require_any_active = require_plan(["free", "premium"])
