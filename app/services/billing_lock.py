"""Two limits around work that waits on Stripe.

1. `stripe_slot`: at most STRIPE_SLOTS requests at a time may hold a database
   connection while they wait for Stripe. The pool has 15; a checkout uses
   two at its busiest, so a slow Stripe can take 10 and never the rest of the
   site's.
2. `checkout_lock`: one checkout at a time per user, across every server, from
   the first look at Stripe to the new session. Without it two tabs open two
   sessions, and both can be paid.

Nobody waits in line while holding a connection, and nobody waits for long:
past the limit it raises BillingBusy, which the routes answer with a 503.
"""

import asyncio
import hashlib
import time
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator
from weakref import WeakKeyDictionary

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

STRIPE_SLOTS = 5
WAIT_SECONDS = 10.0

_slots: "WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = WeakKeyDictionary()


class BillingBusy(Exception):
    """Too much waits on Stripe right now, or this user's other checkout does."""


@asynccontextmanager
async def stripe_slot(wait: float = WAIT_SECONDS) -> AsyncIterator[None]:
    """Take this BEFORE the request holds a database connection."""
    slots = _slots.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(STRIPE_SLOTS))
    try:
        await asyncio.wait_for(slots.acquire(), max(wait, 0.01))
    except asyncio.TimeoutError:
        raise BillingBusy("no Stripe slot free") from None
    try:
        yield
    finally:
        slots.release()


def _key(user_id: uuid.UUID) -> int:
    digest = hashlib.sha256(b"checkout:" + user_id.bytes).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


@asynccontextmanager
async def checkout_lock(db: AsyncSession, user_id: uuid.UUID, wait: float = WAIT_SECONDS) -> AsyncIterator[None]:
    """A Postgres advisory lock on a connection of its own, so the commits the
    checkout makes along the way do not let go of it. It ends with that
    connection's transaction, so a crashed server cannot leave it behind."""
    engine = db.bind
    if engine.dialect.name != "postgresql":  # SQLite, in tests only
        yield
        return
    give_up = time.monotonic() + wait
    while True:
        async with stripe_slot(give_up - time.monotonic()):
            async with engine.connect() as conn:
                got = await conn.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _key(user_id)})
                if got.scalar_one():
                    yield
                    return
        if time.monotonic() >= give_up:
            raise BillingBusy("another checkout for this user is still running")
        await asyncio.sleep(0.2)
