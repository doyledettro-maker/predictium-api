"""Webhook endpoints for external service integrations."""

import logging
from typing import Dict

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.services.account_deletion import LateCancelFailed
from app.services.billing_lock import stripe_slot
from app.services.stripe_fields import field
from app.services.stripe_service import WebhookUnmatched, stripe_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])


# Stripe event payloads are a few KB; 256 KiB is far above any real one.
MAX_WEBHOOK_BODY_BYTES = 256 * 1024


async def read_capped_body(request: Request, limit: int) -> bytes:
    """Read the request body, answering 413 once it passes `limit` bytes.

    Checks Content-Length first, then counts while streaming, so a chunked
    body with no length header is stopped at the cap too.
    """
    too_large = HTTPException(
        status_code=413,  # Content Too Large
        detail="Request body too large",
    )
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise too_large
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid Content-Length")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise too_large
    return bytes(body)


@router.post("/stripe")
async def handle_stripe_webhook(
    request: Request,
    stripe_signature: str = Header(..., alias="Stripe-Signature"),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, str]:
    """
    Handle Stripe webhook events.
    
    Processes subscription lifecycle events:
    - checkout.session.completed: Initial subscription setup
    - customer.subscription.created / updated / deleted: plan changes,
      renewals, cancellations
    - invoice.paid / invoice.payment_failed: renewal outcomes
    - charge.refunded, refund.*: a full refund ends access
    - charge.dispute.*: a disputed plan does not renew, a lost one is a refund
    
    No authentication required (uses Stripe signature verification).
    
    Args:
        request: Raw HTTP request for payload access.
        stripe_signature: Stripe-Signature header for verification.
        
    Returns:
        Dict with received status.
        
    Raises:
        HTTPException(400): If signature verification fails.
        HTTPException(413): If the body is far larger than any Stripe event.
        HTTPException(500, 503): If the event could not be applied; Stripe
            retries it.
    """
    # Get raw payload, refusing anything past the cap before it is all read:
    # this route is open to anyone until the signature check below.
    payload = await read_capped_body(request, MAX_WEBHOOK_BODY_BYTES)
    
    # Verify signature and construct event
    try:
        event = stripe_service.verify_webhook_signature(
            payload=payload,
            signature=stripe_signature,
        )
    except ValueError as e:
        logger.warning(f"Invalid webhook signature: {e}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid webhook signature",
        )
    
    event_type = event["type"]
    event_id = field(event, "id")  # never .get(): a Stripe object has none
    logger.info(f"Received Stripe webhook: {event_type} ({event_id})")

    # A failure is NEVER acknowledged: a 500 makes Stripe retry with backoff
    # for up to three days, and every handler is idempotent (it re-reads the
    # subscription from Stripe), so a retry is safe. Answering 200 on error,
    # as this route used to, dropped a paid upgrade with no retry.
    try:
        async with stripe_slot():
            await stripe_service.handle_event(event, db)
    except WebhookUnmatched as e:
        # No row will ever appear for it, so a retry loop helps nobody and
        # risks Stripe disabling the endpoint: acknowledge and alert.
        logger.error(f"ALERT unmatched Stripe webhook {event_type} ({event_id}): {e}")
        await db.rollback()
        return {"received": "true"}
    except LateCancelFailed:
        # A deleted account's subscription is still billing and Stripe would
        # not cancel it. Answer 5xx so Stripe sends the event again.
        logger.error(f"Webhook {event_type}: cancel for a deleted account failed, asking Stripe to retry")
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Temporary failure, retry",
        )
    except Exception as e:
        logger.error(f"Error processing webhook {event_type} ({event_id}): {e}")
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Webhook not applied; Stripe will retry",
        )

    return {"received": "true"}
