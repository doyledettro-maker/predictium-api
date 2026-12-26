# Mobile app: push devices and account deletion

Built from predictium-app `docs/API_PROPOSAL.md` (main cd8413c), sections 1
and 5, plus the rate limit note in section 6. Sections 2 (alert preferences),
3 (sending) and 4 (entitlements) are not built here.

## Routes

| Route | Auth | Answers |
|---|---|---|
| `POST /devices` body `{ expo_push_token, platform, app_version }` | Cognito, `get_current_user_with_db` | `201 { device_id }`, 422 bad body (never echoes input), 401, 429 |
| `DELETE /devices/{device_id}` | same | 204 always for the caller (missing, or someone else's row: untouched), 401, 429 |
| `DELETE /me` | Cognito, verified on the request | `202 { status: "deleted" }`, repeat calls 202, 401, 429, 503 `{ detail, step }` with `Retry-After` |

Rate limits, per Cognito sub, in process memory (each API task counts on
its own): `/devices` 30 calls per 10 minutes (POST and DELETE share it),
`DELETE /me` 5 per 10 minutes.

The push token travels only in the `POST /devices` body. It is not in any
URL, and it is kept out of logs and errors: the engine sets
`hide_parameters=True`, so SQL echo and DB error text show no bound values,
and on `/devices` a 422 response drops the `input` field.

A daily task in the API process deletes devices not seen for 30 days.

## DELETE /me order

Each step can be repeated safely. If a step fails, the run stops there and
returns 503 with that step's name, and nothing a retry needs has been lost.

1. `billing`: any open Checkout Session is closed, then every billable
   Stripe subscription on the customer is set to `cancel_at_period_end`.
   This step comes first because the Stripe ids live on the subscription
   row. Steps 1 to 3 hold the per-user checkout lock. If Stripe does not
   know the customer while our row shows a subscription that may still
   bill, the step fails with its own `detail` sentence and nothing is
   deleted (docs/BILLING_CONTRACT.md).
2. `store_entitlements`: RevenueCat `DELETE /v1/subscribers/{sub}`. A 404
   counts as done. If `REVENUECAT_SECRET_KEY` is unset, the step is skipped
   with a warning.
3. `data`: one transaction deletes the push devices, the page_views rows
   keyed by the sub, coupon redemptions, the subscription row and the user
   row. If the page_views table does not exist (analytics never set up),
   that part is skipped. Coupons the user created are kept with
   `created_by` set to NULL. It also writes `account_deletions`: a SHA-256
   of the sub, a SHA-256 of the Stripe customer id, and a timestamp.
4. `identity`: Cognito `AdminDeleteUser` with `cognito:username`.
   `UserNotFoundException` counts as done.

Once step 3 has run, a token that is still valid cannot re-create the user
row through any other route. Those routes answer 401 "This account was
deleted".

Stripe cancellation is at period end for now. Doyle will decide whether it
should be immediate.

## Stripe webhooks after a deletion

Stripe events carry the customer id, not the Cognito sub, so matching uses
the hashed customer id on `account_deletions`.

- `checkout.session.completed` for a deleted account's customer (a checkout
  opened before DELETE /me and finished after it): the new subscription is
  cancelled at once. A one-time payment is logged for a manual refund.
- `customer.subscription.updated` for a deleted account's customer: if the
  subscription can still bill and is not already set to end, it is
  cancelled at once. The event that DELETE /me itself causes (setting
  `cancel_at_period_end`) is left alone.
- No user row is re-created either way.

## Stripe library

Stripe objects are read by key through `app/services/stripe_fields.py`.
From stripe-python 15, `.get()` raises AttributeError on them. From 12,
the pinned API version moved `current_period_end` onto the subscription
items. Both are handled, and `requirements.txt` caps stripe below 18
(tested on 17.0.0). I could not see which version the live image runs. A
build on 12 or later without this PR would break the existing
`handle_checkout_completed` and `handle_subscription_updated` on website
checkouts. Each webhook would be logged as an error and return 200, and
the plan would not update.

## Deploy steps (in order)

None of these have been run. Each needs a person with production access.

1. **Check foreign keys to `users`.** The canonical schema lives in
   Predictium_Front_End `database/migrations/`, which this change cannot
   see. Run
   `SELECT conrelid::regclass, conname, confdeltype FROM pg_constraint WHERE confrelid = 'users'::regclass;`.
   If any table other than subscriptions, coupons, coupon_redemptions or
   push_devices references users without `ON DELETE CASCADE`, the data step
   will fail safe with a 503. That table then needs adding to
   `delete_rows` before launch.
2. **Migration 009**: `psql -f database/migrations/009_push_devices_and_account_deletions.sql`.
   This MUST run before the new code deploys. Every new user's first
   request queries `account_deletions`, and without the table that request
   fails with a 500. It is idempotent and runs in a transaction.
3. **Migration 010**: `psql -f database/migrations/010_page_views_user_id_index.sql`.
   Run it after 009, on its own and outside a transaction (it uses CREATE
   INDEX CONCURRENTLY). It is safe while serving. Then check it:
   `SELECT indisvalid FROM pg_index WHERE indexrelid = 'idx_page_views_user_id'::regclass;`.
   If that returns false, run `DROP INDEX CONCURRENTLY idx_page_views_user_id;`
   and then run 010 again.

   The numbers follow Predictium_Front_End `database/migrations`, the
   canonical series (001 to 008). Both files must be applied, in the order
   009 then 010. They also need copying into that repo, which this PR
   cannot push to.
4. **IAM**: give the API task role `cognito-idp:AdminDeleteUser` on this
   user pool's ARN only.
5. **Env vars** (names only; values come from the secret store):
   - `COGNITO_CLIENT_IDS`: the website client ID AND `2du0mq32r8o5lua5m089hrsdeo`
     (predictium-mobile), comma-separated. Setting it replaces the
     `COGNITO_CLIENT_ID` default, so leaving the website client out would
     lock out every website user.
   - `REVENUECAT_SECRET_KEY`: needed before external TestFlight, because the
     app already logs in to RevenueCat with the Cognito sub. Without it,
     DELETE /me leaves the RevenueCat subscriber in place.
   - `STRIPE_SECRET_KEY`, `COGNITO_USER_POOL_ID`, `COGNITO_REGION`: these
     already exist and are unchanged.
6. **Deploy** the API build.
7. **Smoke test** with a throwaway test account in a non-production pool
   first: `POST /devices`, `DELETE /devices/{id}`, then `DELETE /me`.

## Where this departs from API_PROPOSAL.md

- **Step order in DELETE /me.** The proposal lists rows, Cognito, Stripe,
  RevenueCat. Here the order is Stripe, RevenueCat, rows, Cognito. Deleting
  the rows first would lose the Stripe ids, so a failed Stripe call could
  never be retried and the subscription would keep billing. Deleting Cognito
  before the other steps finish would stop the person from signing in to
  retry once their token expired.
- **Upsert key.** The brief said to upsert on (sub, token). The proposal
  makes the token unique on its own and moves it to the caller on a shared
  phone, and that is what is built. The effect for one user is the same.
  The difference is that one phone can never get two accounts' alerts.
- **Preferences.** The proposal's step 1 also deletes notification
  preferences. That table does not exist yet (section 2 is not built), so
  there is nothing to delete. Add it to `delete_rows` when section 2 lands.
- **Analytics rows.** page_views rows keyed by the sub are deleted, as the
  proposal says. They are not anonymised.
- **Migrations.** They are numbered 009 and 010 after Predictium_Front_End's
  series, and the files live in this repo under `database/migrations/` for
  now. They need copying into that repo.
- **Audit row.** The proposal says the audit log keeps a timestamp and a
  hash of the sub. It also keeps a hash of the Stripe customer id, so a
  late webhook can be matched and its subscription cancelled.
- **Missing Authorization header.** This is now 401 on every route. It used
  to be FastAPI's 422.

## Plan constraints (migration 011, after the 2026-11-16 rollback)

The deploy of f034012b was rolled back to a69143f. The smoke test's first
`POST /devices` returned a 500 because `subscriptions_plan_check` (from
Predictium_Front_End migration 002) allows only `free`, `pro` and `elite`,
and first login writes `premium`. Checkout and the Stripe webhooks write
`pro_weekly`, `pro_monthly`, `pro_season` and `data_api`. Coupons have the
same check (migration 003), and a redeemed coupon's plan is copied onto the
subscription.

Migration 011 replaces both checks with the union, which keeps the legacy
values: `free`, `premium`, `pro_weekly`, `pro_monthly`, `pro_season`,
`data_api`, `pro`, `elite`.
- It drops any CHECK on the `plan` column alone, whatever its name, and adds
  the new one `NOT VALID` in the same short transaction (`lock_timeout` 5s).
  It then runs `VALIDATE` under a lock that lets reads and writes continue.
- It is idempotent and skips a missing table.
- `app/models/plans.py` holds the same list. `app/tests/test_plan_constraint.py`
  derives every plan the code writes and fails if the schema or the
  migration would refuse one.

This only lets the schema accept values the code already writes. Paid
plans and pricing stay on hold.

If first-login account setup is refused by the database anyway, the
request now answers 503 "Your account could not be set up right now.
Please try again later." instead of a raw 500. Nothing is left
half-created. If a parallel first request already created the user, that
user is used.

### Deploy order

1. Run 011 on the production database:
   `psql -v ON_ERROR_STOP=1 -f database/migrations/011_plan_check_constraints.sql`.
   If it stops on the lock timeout, run it again. Then check that both
   constraints show `convalidated = true` (the query is at the end of the
   file). 011 also fixes live a69143f for new users and paid checkouts, so
   it can go first on its own.
2. Deploy the API build (f034012b plus this change).
3. Repeat the same smoke test: `POST /devices`, `DELETE /devices/{id}`,
   `DELETE /me`, website sign-in.
4. On any failure, roll back to a69143f. 011 can stay, because a69143f
   writes the same plan values.

The paid-plans build needs 012 as well, before it is merged. Never rerun
011 after 012 (docs/BILLING_CONTRACT.md).
