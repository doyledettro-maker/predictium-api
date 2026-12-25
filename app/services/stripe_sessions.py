"""Closing the Checkout Sessions a customer could still pay.

Used by checkout, so only the newest page can be paid, and by account
deletion, so none can.
"""

import stripe

from app.services.stripe_fields import field


def is_missing(e: Exception) -> bool:
    """Stripe has no such object. That is an absence, not a fact about it: the
    key may simply belong to the other mode or another account. A customer
    deleted in Stripe is different, it still reads back with `deleted: true`."""
    return isinstance(e, stripe.InvalidRequestError) and getattr(e, "code", None) == "resource_missing"


def expire_open_checkouts(customer_id: str) -> int:
    """Close every open session. Returns how many were open."""
    try:
        open_sessions = list(
            stripe.checkout.Session.list(customer=customer_id, status="open", limit=100).auto_paging_iter()
        )
    except stripe.InvalidRequestError as e:
        if is_missing(e):
            return 0
        raise
    for s in open_sessions:
        try:
            stripe.checkout.Session.expire(s["id"])
        except stripe.InvalidRequestError:
            # Paid or expired since we listed it: Stripe refuses, and that is
            # fine. The caller looks at the subscriptions next. One that is
            # somehow still open could be paid, so stop there.
            if field(stripe.checkout.Session.retrieve(s["id"]), "status") == "open":
                raise
    return len(open_sessions)
