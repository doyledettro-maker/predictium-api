"""The paid catalog: plans, the products they unlock, and their Stripe prices.

Doyle, 2026-11-13: one Pro plan for every sport except tennis (golf and
soccer included, confirmed 2026-12-22), a standalone Tennis tier, and a Pro +
Tennis bundle, each monthly or annual. There is no day pass and no season pass. A user holds one subscription row, so a plan
names the whole set of products it unlocks; the bundle is its own plan.

Entitlements are products, never plan names: the frontend's claims routes ask
"does this user hold `pro`" or "`tennis`", so a new plan never needs a
frontend change. Legacy plan names written before this catalog are mapped
here, so a row written by the old code still reads correctly.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, FrozenSet, List, Optional

from app.config import Settings

PRODUCT_PRO = "pro"
PRODUCT_TENNIS = "tennis"
PRODUCTS = (PRODUCT_PRO, PRODUCT_TENNIS)


@dataclass(frozen=True)
class Plan:
    """A purchasable plan: the products it unlocks and its billing interval."""

    id: str
    products: FrozenSet[str]
    interval: str  # "month" | "year"
    price_setting: str  # the Settings attribute holding its Stripe price id
    # Doyle's price (2026-11-13), in US cents. Stripe holds the real price;
    # this is what `app.launch_check` verifies the configured price charges.
    # Founders pay half through FOUNDER50.
    amount_cents: int


PLANS: Dict[str, Plan] = {
    p.id: p
    for p in (
        Plan("pro_monthly", frozenset({PRODUCT_PRO}), "month", "stripe_pro_monthly_price_id", 1499),
        Plan("pro_annual", frozenset({PRODUCT_PRO}), "year", "stripe_pro_annual_price_id", 11999),
        Plan("tennis_monthly", frozenset({PRODUCT_TENNIS}), "month", "stripe_tennis_monthly_price_id", 3999),
        Plan("tennis_annual", frozenset({PRODUCT_TENNIS}), "year", "stripe_tennis_annual_price_id", 34999),
        Plan("bundle_monthly", frozenset({PRODUCT_PRO, PRODUCT_TENNIS}), "month", "stripe_bundle_monthly_price_id", 4499),
        Plan("bundle_annual", frozenset({PRODUCT_PRO, PRODUCT_TENNIS}), "year", "stripe_bundle_annual_price_id", 39999),
    )
}

# Plan names the old code wrote. `premium` is the beta auto-grant every user
# received at sign-up: it is not a purchase and unlocks no paid product.
# `pro_weekly` and `pro_season` were never purchasable in production (the old
# checkout contract always failed), but a row carrying them unlocks Pro rather
# than nothing. `data_api` is a separate product and unlocks no picks.
LEGACY_PLAN_PRODUCTS: Dict[str, FrozenSet[str]] = {
    "free": frozenset(),
    "premium": frozenset(),
    "pro_weekly": frozenset({PRODUCT_PRO}),
    "pro_season": frozenset({PRODUCT_PRO}),
    "data_api": frozenset(),
}


def plan_products(plan: Optional[str]) -> FrozenSet[str]:
    """The products a stored plan name unlocks; an unknown name unlocks none."""
    if not plan:
        return frozenset()
    if plan in PLANS:
        return PLANS[plan].products
    return LEGACY_PLAN_PRODUCTS.get(plan, frozenset())


def combined_plan(plan: str, others: List[Optional[str]]) -> str:
    """The plan that opens everything `plan` and `others` open together.

    That is `plan` itself unless somebody pays for two products separately;
    then it is the plan on sale with exactly that set, at `plan`'s interval.
    """
    products = plan_products(plan).union(*(plan_products(o) for o in others))
    if products == plan_products(plan):
        return plan
    interval = PLANS[plan].interval if plan in PLANS else "month"
    return next((p.id for p in PLANS.values() if p.products == products and p.interval == interval), plan)


def price_id_for(plan_id: str, settings: Settings) -> str:
    """The configured Stripe price id for a catalog plan, or "" when unset."""
    return getattr(settings, PLANS[plan_id].price_setting, "") or ""


def retired_prices(raw: str) -> Dict[str, str]:
    """{price id: plan} for prices we no longer sell but people still pay.

    Written "plan:price_id", comma separated. Raises ValueError on anything
    else, so a typo stops startup instead of locking out subscribers.
    """
    found: Dict[str, str] = {}
    for item in (raw or "").split(","):
        if not item.strip():
            continue
        plan, _, price_id = (part.strip() for part in item.partition(":"))
        if plan not in PLANS or not price_id:
            raise ValueError(f"retired price must be plan:price_id with a plan on sale, got {item.strip()!r}")
        if found.setdefault(price_id, plan) != plan:
            raise ValueError(f"retired price {price_id} is listed for two plans")
    return found


def plan_for_price(price_id: Optional[str], settings: Settings) -> Optional[str]:
    """The catalog plan whose price, current or retired, is `price_id`, or None.

    Unconfigured (empty) prices never match, so an empty price id can never
    resolve to a plan.
    """
    if not price_id:
        return None
    for plan in PLANS.values():
        if price_id_for(plan.id, settings) == price_id:
            return plan.id
    retired = retired_prices(settings.stripe_retired_price_ids).get(price_id)
    if retired:
        return retired
    legacy = {
        settings.stripe_weekly_price_id: "pro_weekly",
        settings.stripe_monthly_price_id: "pro_monthly",
        settings.stripe_premium_price_id: "pro_monthly",
        settings.stripe_season_price_id: "pro_season",
        settings.stripe_data_api_price_id: "data_api",
    }
    legacy.pop("", None)
    return legacy.get(price_id)


# Founder sign-ups close at 11:59 PM Central on Thursday, December 31, 2026:
# the first instant that no longer counts is midnight CST, 06:00 UTC on
# January 1, 2027. Fixed by Doyle and the same instant the website uses
# (Predictium_Front_End lib/founder-offer.ts). It is deliberately not a
# setting: nothing an environment leaves out may turn everyone into a founder.
# Single accounts honored after it are in Settings.founder_exceptions.
FOUNDER_CUTOFF = datetime(2027, 1, 1, 6, 0, 0, tzinfo=timezone.utc)


def founder_decision(
    *,
    user_created_at: Optional[datetime],
    signed_up_at: Optional[datetime],
    paid_subscription_ended_at: Optional[datetime],
    excepted: bool = False,
) -> Optional[bool]:
    """Whether founder pricing applies, or None when it cannot be told yet.

    Two facts decide it. The account was created before FOUNDER_CUTOFF, and
    no paid subscription of theirs has ended (Doyle, 2026-11-27: founder
    pricing "ends if the subscription is cancelled or lapses, and does not
    return if you subscribe again later").

    `signed_up_at` is the Cognito account's creation time. `user_created_at`
    is only the first time our API saw them, which can be weeks later, so it
    can prove a founder (the account existed by then) but never rule one out.

    `excepted` is that Doyle honors this account although it came too late
    (Settings.founder_exceptions). It stands in for the date and nothing else.
    """
    if paid_subscription_ended_at is not None:
        return False
    if excepted:
        return True
    if any(t is not None and _utc(t) < FOUNDER_CUTOFF for t in (signed_up_at, user_created_at)):
        return True
    return False if signed_up_at is not None else None


def _utc(dt: datetime) -> datetime:
    """Read a naive timestamp as UTC (SQLite in tests drops the zone)."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
