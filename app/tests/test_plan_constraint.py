"""The plan CHECK constraints accept every plan the code can write.

The 2026-11-16 smoke test failed on the first POST /devices: the website's
schema allowed only 'free', 'pro' and 'elite', while first login writes
'premium'. Here the written plans are derived from the code itself:
- every plan checkout sells (app.billing_catalog.PLANS);
- every plan a configured Stripe price maps to, which is what a webhook writes;
- the first-login default, before and after paid launch;
- "free", which the Stripe webhook writes when a subscription ends;
- the coupon default.

They are then checked against app/models/plans.py and against migration 012
on a real Postgres, from both states the live database can be in (the
website's original schema, and that schema after 011). Adding a plan to the code without the schema fails here.
"""

import asyncio
import os
import re
import uuid
from pathlib import Path

import pytest

from app.models import plans
from app.models.coupon import Coupon
from app.models.subscription import Subscription

PG_URL = os.environ.get("TEST_PG_URL")
MIGRATION = Path(__file__).resolve().parents[2] / "database" / "migrations" / "012_paid_plans_and_founder_facts.sql"
MIGRATION_011 = MIGRATION.with_name("011_plan_check_constraints.sql")


# --- what the code writes ----------------------------------------------------


class _FakeResult:
    def scalar_one_or_none(self):
        return None

    def first(self):
        return None


class _CaptureSession:
    """Just enough of an AsyncSession to run the first-login path."""

    def __init__(self):
        self.added = []

    async def execute(self, *a, **kw):
        return _FakeResult()

    def add(self, obj):
        if getattr(obj, "id", None) is None and hasattr(obj, "cognito_id"):
            obj.id = uuid.uuid4()
        self.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass

    async def rollback(self):
        pass


def _first_login_plans(monkeypatch):
    from app.config import get_settings
    from app.dependencies import get_current_user_with_db

    written = set()
    for beta in (True, False):
        monkeypatch.setattr(get_settings(), "beta_auto_premium", beta)
        db = _CaptureSession()
        asyncio.run(get_current_user_with_db({"sub": "sub-new", "email": "n@example.com"}, db))
        written |= {o.plan for o in db.added if isinstance(o, Subscription)}
    return written


def _webhook_plans(monkeypatch):
    from app.billing_catalog import plan_for_price
    from app.config import get_settings

    s = get_settings()
    fields = [f for f in type(s).model_fields if f.startswith("stripe_") and f.endswith("_price_id")]
    for i, f in enumerate(fields):
        monkeypatch.setattr(s, f, f"price_test_{i}")
    plans_written = {plan_for_price(f"price_test_{i}", s) for i in range(len(fields))}
    assert None not in plans_written and plan_for_price("price_unknown", s) is None
    return plans_written | {"free"}


def written_plans(monkeypatch):
    from app.billing_catalog import PLANS

    return (
        set(PLANS)
        | _webhook_plans(monkeypatch)
        | _first_login_plans(monkeypatch)
        | {Coupon.__table__.c.plan.default.arg, Subscription.__table__.c.plan.default.arg}
    )


def migration_plans(migration=MIGRATION):
    sql = migration.read_text()
    m = re.search(r"CHECK \(plan IN \((.*?)\)\) NOT VALID", sql, re.S)
    assert m, "the migration must build its CHECK (plan IN (...)) NOT VALID"
    return set(re.findall(r"''([a-z_]+)''", m.group(1)))


def test_every_written_plan_is_allowed(monkeypatch):
    written = written_plans(monkeypatch)
    # sanity: the derivation found the paths it is meant to find
    assert {"premium", "free", "pro_weekly", "pro_monthly", "pro_season", "data_api"} <= written
    assert {"pro_annual", "tennis_monthly", "tennis_annual", "bundle_monthly", "bundle_annual"} <= written
    missing = written - set(plans.ALL_PLANS)
    assert not missing, f"plans the code writes but the schema refuses: {sorted(missing)}"


def test_migration_012_allows_exactly_all_plans():
    assert migration_plans() == set(plans.ALL_PLANS)


def test_migration_012_keeps_every_value_011_allowed():
    assert migration_plans(MIGRATION_011) < migration_plans()
    assert len(set(plans.CATALOG) - migration_plans(MIGRATION_011)) == 5  # why 012 exists


def test_model_constraints_match_all_plans():
    for table, name in ((Subscription.__table__, "subscriptions_plan_check"), (Coupon.__table__, "coupons_plan_check")):
        checks = [c for c in table.constraints if c.name == name]
        assert len(checks) == 1
        assert set(re.findall(r"'([a-z_]+)'", str(checks[0].sqltext))) == set(plans.ALL_PLANS)


def test_legacy_values_are_kept():
    assert {"free", "pro", "elite"} <= set(plans.ALL_PLANS)


# --- the real constraint on Postgres -----------------------------------------


_USERS = "CREATE TABLE users (id serial PRIMARY KEY, cognito_id text UNIQUE NOT NULL, created_at timestamptz DEFAULT now())"


@pytest.mark.parametrize("after_011", [False, True])
@pytest.mark.skipif(not PG_URL, reason="TEST_PG_URL not set")
def test_migration_012_on_the_website_schema(monkeypatch, after_011):
    import asyncpg

    written = sorted(written_plans(monkeypatch))
    dsn = PG_URL.replace("postgresql+asyncpg://", "postgresql://")

    async def go():
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("DROP TABLE IF EXISTS plan_t_redemptions, subscriptions, coupons, users CASCADE")
            await conn.execute(_USERS)
            await conn.execute("INSERT INTO users (cognito_id) VALUES ('someone')")
            # As the website's migrations 002 and 003 made them: an inline
            # (auto-named) check on subscriptions, and on coupons a check
            # with another name, to prove it finds it by column, not name.
            await conn.execute(
                "CREATE TABLE subscriptions (id serial PRIMARY KEY, "
                "plan text NOT NULL DEFAULT 'free' CHECK (plan IN ('free','pro','elite')), "
                "status text NOT NULL DEFAULT 'active' CHECK (status <> ''))")
            await conn.execute(
                "CREATE TABLE coupons (code text PRIMARY KEY, plan text NOT NULL, "
                "CONSTRAINT legacy_coupon_plan CHECK (plan IN ('free','pro','elite')))")
            # Existing rows in every legacy value
            for p in ("free", "pro", "elite"):
                await conn.execute("INSERT INTO subscriptions (plan) VALUES ($1)", p)
                await conn.execute("INSERT INTO coupons VALUES ($1, $2)", f"C-{p}", p)

            if after_011:
                await conn.execute(MIGRATION_011.read_text())
                for p in sorted(migration_plans(MIGRATION_011)):
                    await conn.execute("INSERT INTO subscriptions (plan) VALUES ($1)", p)

            # Before 012 a paid webhook could not be written
            for p in ("pro_annual", "bundle_monthly"):
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute("INSERT INTO subscriptions (plan) VALUES ($1)", p)

            sql = MIGRATION.read_text()
            await conn.execute(sql)
            await conn.execute(sql)  # idempotent

            for p in written:
                await conn.execute("INSERT INTO subscriptions (plan) VALUES ($1)", p)
                await conn.execute("INSERT INTO coupons VALUES ($1, $2)", f"N-{p}", p)
            for bad in ("bogus", "PREMIUM", ""):
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute("INSERT INTO subscriptions (plan) VALUES ($1)", bad)
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute("INSERT INTO coupons VALUES ($1, $2)", f"B-{bad}", bad)

            user = await conn.fetchrow("SELECT * FROM users")  # kept, both facts unknown
            assert user["signed_up_at"] is None and user["paid_subscription_ended_at"] is None
            rows = await conn.fetch(
                "SELECT conrelid::regclass::text AS t, conname, convalidated FROM pg_constraint "
                "WHERE contype = 'c' AND conrelid IN ('subscriptions'::regclass, 'coupons'::regclass) "
                "ORDER BY 1, 2")
            return [tuple(r) for r in rows]
        finally:
            await conn.execute("DROP TABLE IF EXISTS subscriptions, coupons, users CASCADE")
            await conn.close()

    rows = asyncio.run(go())
    # the old checks are gone, the new ones are validated, other checks untouched
    assert ("coupons", "coupons_plan_check", True) in rows
    assert ("subscriptions", "subscriptions_plan_check", True) in rows
    assert not any(name == "legacy_coupon_plan" for _, name, _ in rows)
    assert ("subscriptions", "subscriptions_status_check", True) in rows


@pytest.mark.skipif(not PG_URL, reason="TEST_PG_URL not set")
def test_migration_012_skips_a_missing_coupons_table():
    import asyncpg

    dsn = PG_URL.replace("postgresql+asyncpg://", "postgresql://")

    async def go():
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("DROP TABLE IF EXISTS subscriptions, coupons, users CASCADE")
            await conn.execute(_USERS)
            await conn.execute(MIGRATION.read_text())
        finally:
            await conn.execute("DROP TABLE IF EXISTS users CASCADE")
            await conn.close()

    asyncio.run(go())
