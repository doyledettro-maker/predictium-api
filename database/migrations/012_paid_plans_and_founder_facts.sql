-- Paid plans: the six plan names on sale, and the two facts that decide
-- founder pricing.
--
-- 1. The plan CHECK on subscriptions and coupons. 011 accepts only one of the
--    six (pro_monthly); a webhook writing any other would fail, Stripe would
--    retry for days, and the person who paid would stay locked out. This
--    allows every name in app/models/plans.py ALL_PLANS (a test checks this)
--    and keeps every value 011 and the website's original schema allowed, so
--    no existing row becomes invalid. It works from either starting point:
--    the website's CHECK (plan IN ('free','pro','elite')), or 011.
-- 2. users.signed_up_at and users.paid_subscription_ended_at.
--
-- RUN THIS BEFORE MERGING the change that carries it: merging to main pushes
-- the image. That build reads
-- the two new columns on every signed-in request, so without them every
-- signed-in request fails. The build before it is not affected by them.
--
-- Do not run 011 again after this file: it would put the shorter list back.
-- To roll the API back, redeploy the previous image and leave this in place.
--
-- Safe to rerun, and safe while the API is serving: see 011 for how the
-- constraint is swapped without a gap or a long lock. If it stops on
-- lock_timeout nothing has changed; run it again.
-- Run the whole file with: psql -v ON_ERROR_STOP=1 -f 012_paid_plans_and_founder_facts.sql

-- Part 1
BEGIN;
SET LOCAL lock_timeout = '5s';

-- Two nullable columns with no default: instant, no table rewrite.
ALTER TABLE public.users ADD COLUMN IF NOT EXISTS signed_up_at TIMESTAMPTZ;
ALTER TABLE public.users ADD COLUMN IF NOT EXISTS paid_subscription_ended_at TIMESTAMPTZ;
COMMENT ON COLUMN public.users.signed_up_at IS
    'When the Cognito account was created. created_at is only the first signed-in API request. NULL: not looked up yet';
COMMENT ON COLUMN public.users.paid_subscription_ended_at IS
    'When a paid subscription first really ended. Set once, never cleared: it ends founder pricing';

DO $$
DECLARE
    t   text;
    c   record;
BEGIN
    FOREACH t IN ARRAY ARRAY['subscriptions', 'coupons'] LOOP
        IF to_regclass('public.' || t) IS NULL THEN
            CONTINUE;
        END IF;
        -- Drop every CHECK on the plan column alone, whatever it is named,
        -- so a differently named live constraint cannot survive.
        FOR c IN
            SELECT con.conname
            FROM pg_constraint con
            JOIN pg_attribute att
              ON att.attrelid = con.conrelid AND att.attnum = ANY (con.conkey)
            WHERE con.conrelid = ('public.' || t)::regclass
              AND con.contype = 'c'
              AND att.attname = 'plan'
              AND array_length(con.conkey, 1) = 1
        LOOP
            EXECUTE format('ALTER TABLE public.%I DROP CONSTRAINT %I', t, c.conname);
        END LOOP;
        EXECUTE format(
            'ALTER TABLE public.%I ADD CONSTRAINT %I CHECK (plan IN ('
            '''free'', ''premium'', '
            '''pro_monthly'', ''pro_annual'', ''tennis_monthly'', ''tennis_annual'', '
            '''bundle_monthly'', ''bundle_annual'', '
            '''pro_weekly'', ''pro_season'', ''data_api'', ''pro'', ''elite'')) NOT VALID',
            t, t || '_plan_check');
    END LOOP;
END $$;

COMMIT;

-- Part 2
DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['subscriptions', 'coupons'] LOOP
        IF to_regclass('public.' || t) IS NOT NULL THEN
            EXECUTE format('ALTER TABLE public.%I VALIDATE CONSTRAINT %I', t, t || '_plan_check');
        END IF;
    END LOOP;
END $$;

-- Check afterwards:
--   SELECT conrelid::regclass, conname, convalidated, pg_get_constraintdef(oid)
--   FROM pg_constraint WHERE conname IN ('subscriptions_plan_check', 'coupons_plan_check');
--   (two rows, convalidated = true, thirteen names)
--   SELECT column_name FROM information_schema.columns WHERE table_name = 'users'
--   AND column_name IN ('signed_up_at', 'paid_subscription_ended_at');   (two rows)
