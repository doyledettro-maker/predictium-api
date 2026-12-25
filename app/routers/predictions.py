"""Prediction endpoints."""

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.database import get_db
from app.dependencies import get_current_user, get_current_user_with_db
from app.models.subscription import Subscription
from app.models.user import User
from app.services.game_detail_serializer import serialize_game_detail
from app.services.prediction_service import is_valid_game_id, prediction_service
from app.services.response_guard import guard_response

router = APIRouter(prefix="/predictions", tags=["Predictions"])
logger = logging.getLogger(__name__)


async def needs_pro_once_on_sale(
    user_info: Dict[str, str] = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """The same gate as the game detail: from the moment any Pro or bundle
    plan has a price, only the `pro` product opens it. Until then anyone
    signed in may read, and the database is not asked."""
    if not get_settings().pro_on_sale:
        return
    user = await get_current_user_with_db(user_info, db)
    subscription = (
        await db.execute(select(Subscription).where(Subscription.user_id == user.id))
    ).scalar_one_or_none()
    if not (subscription and subscription.has_premium_access):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="NBA predictions need the Pro plan.")


@router.get("/latest", dependencies=[Depends(needs_pro_once_on_sale)])
async def get_latest_predictions(
    user_info: Dict[str, str] = Depends(get_current_user),
) -> Dict[str, Any]:
    """
    Get the latest predictions: the whole of latest.json.

    Serves the full object as published, through the book guard only (book
    fields and book-naming strings are removed). That includes every day it
    carries (today, tomorrow, day_three, the days list and any other key),
    model metadata and summary statistics. Games 2 or more days out keep
    their `lead_forecast` and `lead_forecast_reason` markers beside their
    model numbers. This endpoint does no lead-time filtering of its own.
    
    Requires authentication, and the `pro` product once Pro is on sale.
    
    Returns:
        BackendPredictionResponse structure.
        
    Raises:
        HTTPException(403): Pro is on sale and the user does not hold it.
        HTTPException(503): If predictions are unavailable.
    """
    # Log access for auditing
    prediction_service.log_prediction_access(
        user_id=user_info["sub"],
        endpoint="latest",
    )
    
    predictions = await prediction_service.get_latest_predictions()
    
    if not predictions:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Predictions are currently unavailable",
        )

    # latest.json is served as a passthrough, so the book guard is the only
    # thing between a pipeline regression and the user: it drops book-keyed
    # fields and book-naming strings from a copy (never the cached object)
    # and logs what it removed with data in it, so a regression is visible
    # (empty book fields, on every game today, are dropped without a log).
    clean, removed = guard_response(predictions)
    if removed:
        logger.warning("latest predictions: book guard removed %d fields: %s",
                       len(removed), removed[:20])
    return clean


@router.get("/games/{game_id}")
async def get_game_detail(
    game_id: str,
    user: User = Depends(get_current_user_with_db),
) -> Dict[str, Any]:
    """
    Get detailed predictions for a specific game.
    
    Returns extended game information including:
    - Full player adjustments breakdown
    - Scenario analysis
    - Player impact details
    - Recent form data
    - Prediction history
    
    Requires authentication.
    Pro/Elite plans get additional detailed data.
    
    Args:
        game_id: The game identifier (e.g., "PHI@MEM_2025-12-30").
        
    Returns:
        BackendGameDetailFile structure.
        
    Raises:
        HTTPException(404): If game not found.
        HTTPException(403): If user lacks required plan for detailed data.
    """
    # Log access for auditing. A refused id is logged as a quoted, truncated
    # repr so it cannot inject lines into the audit log.
    prediction_service.log_prediction_access(
        user_id=str(user.id),
        game_id=game_id if is_valid_game_id(game_id) else f"invalid:{game_id[:64]!r}",
        endpoint="game_detail",
    )
    
    game_detail = await prediction_service.get_game_detail(game_id)
    
    if not game_detail:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Game not found: {game_id}",
        )
    
    # Every response is built from an allowlist (game_detail_serializer):
    # premium users get the model detail, free users the basic prediction,
    # and neither ever gets a market line, a book or a field nobody named.
    premium = bool(user.subscription and user.subscription.has_premium_access)
    return serialize_game_detail(game_detail, premium=premium)
