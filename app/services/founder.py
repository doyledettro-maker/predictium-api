"""Who gets founder pricing: reads the stored facts, and fills in the one that
may be missing (when the Cognito account was created).

The rule itself is app.billing_catalog.founder_decision. Reads and checkout
differ only in what they do when it cannot be answered: a read says "unknown"
(null), checkout refuses, so nobody is charged full price or given half price
on a guess.
"""

import asyncio
import time
import uuid
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing_catalog import founder_decision
from app.config import get_settings
from app.models.user import User
from app.services import cognito_accounts
from app.services.cognito_accounts import AccountNotFound, AccountsUnavailable

# After Cognito fails, reads answer "unknown" at once for this long instead of
# each waiting out the timeout. Checkout always asks.
READ_COOLDOWN_SECONDS = 60.0
_reads_wait_until = 0.0


async def is_founder(db: AsyncSession, user_id: uuid.UUID) -> bool:
    """For checkout. Raises AccountsUnavailable when it cannot be told."""
    known = await _resolve(db, user_id)
    assert known is not None
    return known


async def founder_or_unknown(db: AsyncSession, user_id: uuid.UUID) -> Optional[bool]:
    """For read endpoints: true, false, or None when it cannot be told."""
    try:
        return await _resolve(db, user_id, reading=True)
    except AccountsUnavailable:
        return None


async def _resolve(db: AsyncSession, user_id: uuid.UUID, reading: bool = False) -> Optional[bool]:
    global _reads_wait_until
    # Read from the database, not a loaded User: a webhook, or the checkout
    # that is calling, may have just written the end of a subscription.
    row = (
        await db.execute(
            select(
                User.cognito_id, User.created_at, User.signed_up_at, User.paid_subscription_ended_at
            ).where(User.id == user_id)
        )
    ).one()
    facts = dict(
        user_created_at=row.created_at,
        paid_subscription_ended_at=row.paid_subscription_ended_at,
        excepted=(row.cognito_id or "").lower() in get_settings().founder_exceptions,
    )
    known = founder_decision(signed_up_at=row.signed_up_at, **facts)
    if known is not None:
        return known
    if reading and time.monotonic() < _reads_wait_until:
        return None

    await db.commit()  # give the connection back while Cognito answers
    try:
        signed_up_at = await asyncio.to_thread(cognito_accounts.account_created_at, row.cognito_id)
    except AccountNotFound:
        raise
    except AccountsUnavailable:
        _reads_wait_until = time.monotonic() + READ_COOLDOWN_SECONDS
        raise
    await db.execute(
        update(User)
        .where(User.id == user_id, User.signed_up_at.is_(None))
        .values(signed_up_at=signed_up_at)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return founder_decision(signed_up_at=signed_up_at, **facts)
