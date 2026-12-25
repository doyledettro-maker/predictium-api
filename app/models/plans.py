"""Every value the `plan` column may hold, on subscriptions and on coupons.

The database CHECK constraints (migration 012) allow exactly ALL_PLANS.
app/tests/test_plan_constraint.py derives the plans the code can write
(checkout, the Stripe webhooks, first login, coupons) and fails if one is
missing here or from the migration, so a new plan cannot ship without
the schema accepting it.

This module only names values. What each plan costs and unlocks is in
app/billing_catalog.py.
"""

from app.billing_catalog import PLANS

FREE = "free"
# Written at first login until paid launch (BETA_AUTO_PREMIUM).
BETA_DEFAULT = "premium"
# The six plans on sale, written by the Stripe webhooks.
CATALOG = tuple(PLANS)
# Plan names from before the catalog. A webhook for one of their prices still
# writes them (pro_monthly is in both lists).
PAID = ("pro_weekly", "pro_monthly", "pro_season", "data_api")
# From the website's original schema (Predictium_Front_End migration 002).
# No code writes them now; existing rows may still hold them.
LEGACY = ("pro", "elite")

ALL_PLANS = tuple(dict.fromkeys((FREE, BETA_DEFAULT, *CATALOG, *PAID, *LEGACY)))


def check_sql(column: str = "plan") -> str:
    values = ", ".join(f"'{p}'" for p in ALL_PLANS)
    return f"{column} IN ({values})"
