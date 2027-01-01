"""Paid-launch readiness, run by hand before Doyle's word (P12) and again at
launch: `python -m app.launch_check`.

It reads Stripe (in whatever mode the configured key is) and one Cognito
account's creation date, and prints only ids,
counts and pass/fail lines, never a secret. Exit status is non-zero on any
failure, so it can gate a deploy script.
"""

import sys

import stripe

from app.billing_catalog import FOUNDER_CUTOFF, PLANS, price_id_for, retired_prices
from app.config import get_settings
from app.services import cognito_accounts
from app.services.stripe_fields import field


def cognito_lookup_works() -> bool:
    """The lookup founder pricing depends on, on one real account. Prints
    nothing about it. Needs the API's own AWS role, so run it there."""
    try:
        page = cognito_accounts._lookup_client().list_users(
            UserPoolId=get_settings().cognito_user_pool_id, AttributesToGet=["sub"], Limit=1
        )
        sub = cognito_accounts._sub_of((page.get("Users") or [{}])[0])
        return bool(sub) and cognito_accounts.account_created_at(sub) is not None
    except Exception as e:
        print(f"     Cognito lookup failed: {type(e).__name__}")
        return False


def checks():
    s = get_settings()
    stripe.api_key = s.stripe_secret_key
    mode = "live" if s.stripe_live_key else "test"
    yield mode == "test" or s.stripe_key_is_known_live, (
        f"Stripe key mode: {mode}" + ("" if mode == "test" or s.stripe_key_is_known_live else
                                      ", but it does not start with sk_live_ or rk_live_ (a stray space or quote mark?)")
    )

    on_sale = []
    for plan in PLANS:
        pid = price_id_for(plan, s)
        if not pid:
            yield True, f"{plan}: NOT ON SALE (no price id); checkout answers 503"
            continue
        on_sale.append(plan)
        price = stripe.Price.retrieve(pid)
        recurring = field(price, "recurring")
        ok = (
            bool(field(price, "active"))
            and field(price, "livemode") == (mode == "live")
            and field(price, "unit_amount") == PLANS[plan].amount_cents
            and field(price, "currency") == "usd"
            and field(recurring, "interval") == PLANS[plan].interval
            and field(recurring, "interval_count", 1) == 1
        )
        # Tax goes on top of the price (Doyle, 2026-12-25). Nothing collects
        # it until Managed Payments is on; from then it must be said so.
        behavior = field(price, "tax_behavior")
        yield behavior == "exclusive" or not s.stripe_managed_payments, (
            f"{plan}: tax_behavior={behavior} (want exclusive; required once STRIPE_MANAGED_PAYMENTS is on)"
        )
        yield ok, f"{plan}: {pid} active={field(price, 'active')} livemode={field(price, 'livemode')} " \
                  f"amount={field(price, 'unit_amount')} (want {PLANS[plan].amount_cents}) " \
                  f"interval={field(recurring, 'interval')} (want {PLANS[plan].interval})"

    yield bool(on_sale), f"On sale: {', '.join(on_sale) or 'nothing'}"
    for monthly in [p for p in PLANS if p.endswith("_monthly")]:
        pair = {monthly, monthly.replace("_monthly", "_annual")}
        yield len(pair & set(on_sale)) != 1, f"{' and '.join(sorted(pair))}: both on sale or neither"

    for pid, plan in retired_prices(s.stripe_retired_price_ids).items():
        price = stripe.Price.retrieve(pid)
        ok = field(price, "livemode") == (mode == "live") and field(price, "active") is False
        yield ok, f"{plan} (retired): {pid} active={field(price, 'active')} (want False) livemode={field(price, 'livemode')}"

    yield cognito_lookup_works(), "Cognito: an account's creation time can be looked up by its sub"

    coupon_id = s.stripe_founder_coupon_id
    if not coupon_id:
        yield False, "STRIPE_FOUNDER_COUPON_ID is not set"
    else:
        # One coupon serves every founder on every plan with no end, so any
        # limit on it would one day turn a founder away or charge them more.
        c = stripe.Coupon.retrieve(coupon_id, expand=["applies_to"])
        limits = [k for k in ("max_redemptions", "redeem_by", "applies_to") if field(c, k)]
        yield (field(c, "percent_off") == 50 and field(c, "duration") == "forever" and bool(field(c, "valid"))
               and not limits), \
            f"{coupon_id}: percent_off={field(c, 'percent_off')} duration={field(c, 'duration')} valid={field(c, 'valid')} " \
            f"limits={','.join(limits) or 'none'} (want none)"
        codes = stripe.PromotionCode.list(coupon=coupon_id, active=True, limit=10)
        n = len(field(codes, "data", []))
        yield n == 0, f"{coupon_id}: {n} active customer-facing promotion code(s) (must be 0)"

    yield True, f"Founder sign-ups close {FOUNDER_CUTOFF.isoformat()} (fixed in app/billing_catalog.py)"
    yield s.founder_exceptions_malformed == 0, (
        f"FOUNDER_EXCEPTION_SUBS: {len(s.founder_exceptions)} account(s) honored after the close, "
        f"{s.founder_exceptions_malformed} malformed (want 0)"
    )
    yield True, f"STRIPE_MANAGED_PAYMENTS={s.stripe_managed_payments}"
    yield not s.beta_auto_premium or not s.pro_on_sale, (
        f"BETA_AUTO_PREMIUM={s.beta_auto_premium} (must be False once Pro is on sale; Pro on sale: {s.pro_on_sale})"
    )
    yield True, (
        f"Access while Stripe retries a card: {s.past_due_grants_access}, at most {s.past_due_access_days} days. "
        "Check by hand that the Dashboard's retry window is at least 5 days shorter"
    )
    yield s.paid_launch, f"PAID_LAUNCH={s.paid_launch}"


def main() -> int:
    failed = 0
    for ok, line in checks():
        print(("PASS " if ok else "FAIL ") + line)
        failed += not ok
    print(f"{failed} failure(s)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
