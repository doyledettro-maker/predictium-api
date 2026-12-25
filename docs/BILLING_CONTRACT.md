# Billing contract (paid launch)

> **Being built again (Doyle, 2026-12-22).** The hold of 2026-11-14 is over. Nothing here merges or deploys without Doyle's word, everything runs in Stripe **TEST** mode until then, and no launch date is set.

Doyle's rulings:
- One **Pro** plan covers every sport except tennis (2026-11-13). That includes **golf and soccer** (confirmed 2026-12-22).
- **Tennis** is a separate, higher tier, priced by Doyle (2026-11-13).
- A **Pro + Tennis bundle**, monthly or annual (2026-11-13).
- **No day pass and no season pass** (2026-11-13).
- **Founders get 50% off for as long as they stay subscribed.** Sign-ups count through 11:59 PM CT on Thursday, December 31, 2026 (2026-12-09).
- **A founder who cancels loses founder pricing** (2026-11-27). This replaces the ruling of 2026-11-14 that founders keep it after cancelling.

The approved terms text, which the code must match:

> Accounts created on or before December 31, 2026 get 50% off any paid plan for as long as that subscription stays active. Founder pricing ends if the subscription is cancelled or lapses, and does not return if you subscribe again later. Founder pricing carries over if you switch plans or between monthly and yearly billing, as long as the subscription does not lapse.

Everything here runs in Stripe **TEST** mode until Doyle's word. Merging this repo's `main` builds and pushes the production image (`buildspec.yml`), so the PR waits for that word.

## Catalog (`app/billing_catalog.py`)

Prices are Doyle's, ruled 2026-11-13. Founders pay half through FOUNDER50.

| plan | products | interval | price | founder | price setting |
|---|---|---|---|---|---|
| `pro_monthly` | pro | month | $14.99 | $7.49 | `STRIPE_PRO_MONTHLY_PRICE_ID` |
| `pro_annual` | pro | year | $119.99 | $59.99 | `STRIPE_PRO_ANNUAL_PRICE_ID` |
| `tennis_monthly` | tennis | month | $39.99 | $19.99 | `STRIPE_TENNIS_MONTHLY_PRICE_ID` |
| `tennis_annual` | tennis | year | $349.99 | $174.99 | `STRIPE_TENNIS_ANNUAL_PRICE_ID` |
| `bundle_monthly` | pro, tennis | month | $44.99 | $22.49 | `STRIPE_BUNDLE_MONTHLY_PRICE_ID` |
| `bundle_annual` | pro, tennis | year | $399.99 | $199.99 | `STRIPE_BUNDLE_ANNUAL_PRICE_ID` |

**Founder cents: the page and the charge must match (TEST check, required).** Every price ends in 99 cents, so half of it is always half a cent. The site shows the lower cent, as in the table.
- **What Stripe documents:** a coupon's `percent_off` comes off the subtotal ([coupons](https://docs.stripe.com/billing/subscriptions/coupons)). Its docs do not say how a half cent is rounded.
- **What others report:** Stripe works out the *discount* in whole cents and rounds a half up, so $59.99 gets $30.00 off and pays $29.99 (a developer's test-mode result, [not Stripe's word](https://github.com/BurrowSoft/moodbow-web/pull/412)). That gives exactly our founder column. It is a good sign, not proof.
- **The check:** in TEST mode, open a founder checkout for each of the six plans and compare the amount on Stripe's page with the founder column. Then finish at least one monthly and one annual purchase, compare the paid invoices, and use a [test clock](https://docs.stripe.com/billing/testing/test-clocks) to compare the first renewal.
- **If any is a cent higher,** change the site's founder prices to what Stripe charges. Six separate founder prices are the other way out, but they cost more: the portal cannot offer two prices with the same product and interval ([portal limits](https://docs.stripe.com/customer-management#limitations)), so founders would need their own products and their own portal configuration.

`Plan.amount_cents` holds these amounts, and `app.launch_check` fails any configured price that charges a different amount, currency or interval.

- **One row per user.** A user holds one subscription row, so the bundle is its own plan, and moving between Pro, Tennis and Bundle goes through the Customer Portal.
- **Gates read products, not plan names.** The frontend gates on **products** (`pro`, `tennis`).
- **Legacy plan names** still read correctly:
  - `premium` (the beta auto-grant) unlocks no paid product;
  - `pro_weekly` and `pro_season` unlock Pro;
  - `data_api` unlocks no picks.

## Endpoints

All of these require the Cognito bearer token.

- **`POST /billing/create-checkout-session`**
  - **Request:** `{ "plan": "<catalog plan>" }`. Nothing else from the client is used: no price, no URL, no discount.
  - **Response:** `{ url, checkout_url }`, two keys carrying the same value.
  - **Refusals:**
    - 400: unknown plan.
    - 409: a **live Stripe subscription** exists (active, trialing or past_due), per our row or per Stripe's own list for the customer. Change plans in the portal instead.
    - 503: the plan's price isn't configured, **or** we cannot tell right now whether founder pricing applies. `detail` holds a sentence that can be shown as it is. No checkout was opened and nothing was charged, so the person can try again.
    - 422: a request without `plan` (the old `{priceId, mode}` shape).
  - **What the session is built with:**
    - success URL `{FRONTEND_URL}/billing?success=true&session_id={CHECKOUT_SESSION_ID}`, cancel URL `{FRONTEND_URL}/billing?canceled=true`;
    - `client_reference_id` set to the user id, with plan metadata on the session and the subscription;
    - for founders, `discounts: [{coupon: STRIPE_FOUNDER_COUPON_ID}]`;
    - for everyone else, `allow_promotion_codes`. The two never stack.
    - no free trial: a `trial_days` sent by a client is ignored;
    - any older open Checkout Session for the same customer is expired first, so two tabs cannot both pay.
- **`POST /billing/create-portal-session`**
  - **Request:** no body; any body is ignored. It returns to `{FRONTEND_URL}/billing`.
  - **Response:** `{ url, portal_url }`.
  - **Refusals:** 400 when the user has no Stripe customer yet.
- **`GET /billing/subscription`** returns:
  ```json
  {
    "plan": "pro_monthly",
    "status": "active",
    "is_active": true,
    "has_premium_access": true,
    "trial_ends_at": null,
    "current_period_end": "2027-03-01T00:00:00Z",
    "stripe_customer_id": "cus_123",
    "entitlements": ["pro"],
    "founder": true,
    "interval": "month"
  }
  ```
  `interval` is `"month"`, `"year"` or `null` (no catalog plan). A user with no subscription row gets 404.
- **`GET /billing/entitlements`** returns:
  ```json
  {
    "products": ["pro", "tennis"],
    "paid": true,
    "plan": "bundle_annual",
    "status": "active",
    "founder": null,
    "current_period_end": "2028-01-15T00:00:00Z"
  }
  ```
  The frontend's claims routes call this with the user's own token before any signed read of paid data. With no subscription row, `plan` is `"free"` and `status` is `"none"`.
- **`status`** is one of `trialing`, `active`, `past_due`, `canceled`, `expired` (and `none`, above).
- **`founder`** has three values. `true`: founder pricing applies. `false`: it does not, because the account was created after the close or a paid subscription has ended. **`null`: we cannot tell right now.** Never show `null` as "not a founder"; hide the founder price or say we are checking.

## Access windows (`Subscription.is_active_at`)

- **`trialing`** is active until `trial_ends_at`. Coupon trials no longer run forever.
- **`active`** with a `current_period_end` is active until that time plus `SUBSCRIPTION_GRACE_HOURS` (default 72), so a late renewal webhook doesn't lock out a payer.
- **`active`** with no period end (the beta auto-grant) keeps its status.
- **`past_due`** grants nothing by default, so a failing card loses access at once. This is a deliberate product setting, `PAST_DUE_GRANTS_ACCESS` (default false); turning it on keeps access while Stripe retries the card, up to the period end plus grace.
- **`canceled` and `expired`** grant nothing.

This also changes the legacy `has_premium_access`. A coupon trial whose `trial_ends_at` has passed now reads as inactive, which is the bug fix. That path only affects the NBA game-detail serializer.

## Webhooks (`POST /webhooks/stripe`)

**Events handled:**
- `checkout.session.completed` (subscription mode)
- `customer.subscription.created`, `.updated` and `.deleted`
- `invoice.paid` and `invoice.payment_failed`

**How each event is applied:**
- Every handler re-reads the subscription from Stripe and writes its current state, so replays and out-of-order events converge. That is the idempotency; no event table is needed.
- The current period end is read from the subscription, or from its first item on API 2025-03-31 and later.
- The user's row is locked before the subscription is read, so two events handled at the same moment cannot leave the older answer behind.

**One row, many subscriptions.** A subscription that has ended, or never started, only changes the row that follows it. So a late `deleted` for an old sub_1 never locks out the sub_2 payer, and an abandoned or declined first payment changes nothing. If the row's own subscription ends while another is still billing, the row moves to that one. Two live subscriptions for one user log an `ALERT`.

**A deleted account** (`DELETE /me`) that starts billing again, for example a checkout finished after the deletion, is canceled in Stripe at once. If Stripe will not cancel it, the route answers 503 and Stripe sends the event again.

**An event that matches no row** is acknowledged with a 200 and an `ALERT` log line. Retrying can never fix it.

**A body over 256 KiB** is refused with a 413 before the signature is checked. Real events are a few KB.

**When an event can't be applied,** the route answers **500** so Stripe retries for up to three days. That covers an unknown price or a Stripe error. It never answers 200 and drops the event, and an unknown price is never a silent downgrade to free.

## Coupons

`/billing/redeem-coupon` counts uses in one conditional update, so parallel requests cannot pass `max_uses`. It answers 409 while a live Stripe subscription exists, so a coupon can never overwrite a paying row. A coupon's plan is usually `premium`, which unlocks no paid product after launch. Doyle should confirm that is intended, or say which product a coupon should grant.

## Founders

`app.billing_catalog.founder_decision` is the rule. Two facts decide it, both stored on the `users` row:

| column | meaning |
|---|---|
| `signed_up_at` | when the Cognito account was created |
| `paid_subscription_ended_at` | when a paid subscription first really ended; set once, never cleared |

A founder's account was created before the cutoff, and no paid subscription of theirs has ended.

**The cutoff is fixed in the code:** `2027-01-01T06:00:00Z`, which is midnight Central after 11:59 PM CT on December 31, 2026. Strictly before counts. It is the same instant as the site's `lib/founder-offer.ts`. It is not a setting and is not tied to a launch date. `FOUNDER_CUTOFF_UTC` no longer exists.

**When the account was created** comes from Cognito (`UserCreateDate`), not from `users.created_at`. That column is only the first signed-in request that worked, which can be weeks later: every Google sign-in was refused from December 11 to 18, 2026.
- If `users.created_at` is itself before the cutoff, the account existed by then, so no lookup is needed.
- Otherwise the API asks Cognito once (`ListUsers`, filtered on the exact sub) and stores the answer.
- **If Cognito cannot answer,** checkout answers 503 and opens nothing. It never charges full price or gives half price on a guess. Reads answer `founder: null`.
- It needs `cognito-idp:ListUsers` on the user pool, the permission the daily traffic report's new-account count already uses.

**When founder pricing ends.** Only when a subscription that was really paid for is over in Stripe (`canceled`), whether the person canceled it or Stripe did after failed payments.

| what happened | founder pricing |
|---|---|
| a canceled subscription reaches the end of its period | ends |
| Stripe cancels it after the last failed retry | ends |
| cancel scheduled, then undone before the period ends | stays |
| plan or interval switched in the portal | stays |
| a card fails, then a retry works | stays |
| checkout abandoned, or the first payment never went through | stays |
| a duplicate subscription canceled while the other kept running | stays |

- "Really paid for" means Stripe holds a paid invoice above $0 for it.
- It is worked out from Stripe's list of the customer's subscriptions, so late, repeated and out-of-order events give the same answer.
- Checkout asks Stripe as well, so a missing `deleted` event cannot sell a second half-price subscription.
- `unpaid` in Stripe does not end it, because that subscription can still be paid. So **Stripe must be set to cancel** after the last retry (see the settings below).
- **Making an exception for someone:** clearing the column is not enough, because checkout reads Stripe's record again. Add FOUNDER50 to their new subscription by hand in the Stripe Dashboard.

## Launch gate

- **`PAID_LAUNCH=true`** makes startup refuse to run unless `STRIPE_FOUNDER_COUPON_ID` is set and `BETA_AUTO_PREMIUM=false`. Without the coupon every founder's checkout is refused, and without the second new users still get the beta grant.
- **`python -m app.launch_check`** prints PASS/FAIL lines, ids only, and exits non-zero on any failure. It checks:
  - every catalog price exists, is active and is in the key's mode;
  - FOUNDER50 is 50% off with duration forever, has no redemption limit, end date or product limit, and has **no active customer-facing promotion code**;
  - the two settings above.

  Run it at P12 and again at launch.
- **Before deploying, run these read-only production counts.** Deploying changes two things:
  - coupon trials past `trial_ends_at` lose premium;
  - `active` rows more than 72 hours past `current_period_end` go inactive.

  Count both first:
  ```sql
  SELECT count(*) FROM subscriptions WHERE status='trialing' AND trial_ends_at < now();
  SELECT count(*) FROM subscriptions WHERE status='active' AND current_period_end < now() - interval '72 hours';
  SELECT stripe_customer_id, count(*) FROM subscriptions WHERE stripe_customer_id IS NOT NULL GROUP BY 1 HAVING count(*) > 1;
  ```

## Sign-up

`BETA_AUTO_PREMIUM` defaults to `true`, which is today's behaviour: new users get `premium`, and that unlocks no paid product. Set it to `false` at launch so new users start on `free`.

## The Stripe account

The Stripe account belongs to Predictium LLC (Doyle, 2026-11-13). Its live mode still holds a webhook endpoint and a portal configuration that are not Predictium's.

- **Never modify, disable or reuse that endpoint or that portal configuration.** Doyle is moving them himself.
- **At launch, Predictium adds its own** live webhook endpoint, pointing at this API, and its own portal configuration. Both use their own signing secret.

## Configuration to set (TEST mode first): Claudia, P1

**Stripe objects, created in TEST mode:**
- **Products:** Pro and Tennis, plus a Bundle product.
- **Prices:**
  - Pro: $14.99/month and $119.99/year.
  - Tennis: $39.99/month and $349.99/year.
  - Bundle: $44.99/month and $399.99/year.
- **Coupon `FOUNDER50`:** percent_off 50, duration `forever`.
- **Webhook endpoint:** `https://<api>/webhooks/stripe`, subscribed to the six events listed under Webhooks.
- **Customer Portal:**
  - cancellation on, **at the end of the billing period**; card updates on, invoices on;
  - plan switching between the six prices (Pro, Tennis and Bundle, monthly and annual);
  - pausing **off**, promotion codes on plan changes **off**, retention coupons **off** (each could stack on FOUNDER50 or leave a state the terms do not cover).
- **Failed payments:** after the last retry, **cancel the subscription** (not "mark as unpaid", not "leave past due"). This is one Dashboard setting for the whole account, so check with Doyle before changing it in live mode.
- **Payment methods:** leave delayed ones such as ACH bank debit off. Stripe can mark those subscriptions active before the money arrives.

**API environment variables:**
- the `STRIPE_*_PRICE_ID` values above;
- `STRIPE_FOUNDER_COUPON_ID=FOUNDER50`;
- `FRONTEND_URL`;
- `STRIPE_SECRET_KEY` and `STRIPE_WEBHOOK_SECRET`, in the same mode as the prices.

**Test and live data must not mix.** A TEST subscription that ends would mark that user as lapsed for good, and TEST customer ids do not work in live mode. Run the TEST-mode end-to-end check against a non-production database.

**Database: run migration 012 before deploying this build.** `database/migrations/012_paid_plans_and_founder_facts.sql`:
- lets `subscriptions.plan` and `coupons.plan` hold all six plan names. Migration 011 allowed only `pro_monthly`; a webhook writing any other would fail and the payer would stay locked out;
- adds the two founder columns to `users`. **This build reads them on every signed-in request, so deploying it first breaks every signed-in request.** The build before it does not mind them.

It works on the website's original schema and on that schema after 011, keeps every value either one allowed, and is safe to run twice. Do not run 011 again after it. Look first, read-only, for a value neither allows; one would make the last step of the migration fail:
```sql
SELECT plan, count(*) FROM subscriptions GROUP BY 1;
SELECT plan, count(*) FROM coupons GROUP BY 1;
```

## Stripe Managed Payments (not chosen)

Managed Payments makes Stripe the merchant of record: it sells to the customer, handles sales tax, VAT and GST in more than 80 countries, and takes fraud, disputes and payment support ([how it works](https://docs.stripe.com/payments/managed-payments/how-it-works)). Doyle has not decided. The one switch is `STRIPE_MANAGED_PAYMENTS`, default `false`, which adds nothing to a Checkout Session. `true` adds `managed_payments: {enabled: true}` and nothing else. (Read in Stripe's docs on 2026-12-25; not tried.)

**Decide before the first live sale.** It works only for new subscriptions bought through a Managed Payments checkout and cannot be turned on for an existing one ([update a Checkout integration](https://docs.stripe.com/payments/managed-payments/update-checkout)). Moving a founder later would mean canceling and buying again, which the terms say ends founder pricing.

| part of our design | with Managed Payments |
|---|---|
| Checkout Session | We already send none of the parameters it refuses (`automatic_tax`, `payment_method_types`, `customer_update[name]`, `customer_update[address]`, `subscription_data.invoice_settings` and [others](https://docs.stripe.com/payments/managed-payments/update-checkout#remove-unsupported-parameters)). |
| API version | `2025-03-31.basil` or later. The tests run on stripe-python 17.2, which uses `2026-12-16.endive`. `requirements.txt` still allows versions too old for it, so its floor would have to rise. |
| Products | Each needs an [eligible tax code](https://docs.stripe.com/payments/managed-payments/eligibility#eligible-tax-codes). Nearest by description: `txcd_10701401` (website information services, personal use) or `txcd_10103000` (SaaS, personal use). The choice is a tax question, not ours. |
| Being accepted | Stripe reviews the business and its type first ([eligibility](https://docs.stripe.com/payments/managed-payments/eligibility)). Its page does not mention sports predictions either way, so **ask Stripe before planning around it**. |
| FOUNDER50, forever | `discounts` is not on the refused list, and no page says coupons work or do not. Check in TEST. |
| Existing customer | Allowed. Checkout writes the buyer's name and billing address onto our Stripe customer. |
| Portal and plan switching | The portal [works with it](https://docs.stripe.com/customer-management#features). Customers can also cancel or change on link.com, outside our site; the same webhooks tell us. |
| Tax | Added **on top** of the price unless the price says `tax_behavior: inclusive`. The page would have to say "plus tax". |
| Prices shown | Adaptive Pricing is always on, so buyers abroad pay in their own currency, not the dollar amount on the page. |
| Webhooks | The same events. Delayed payment methods would add `checkout.session.async_payment_succeeded` and `async_payment_failed`, which we do not handle. |
| Refunds | Stripe may refund within 60 days without asking us. A refund alone changes neither access nor founder pricing here. |
| Data deletion | A buyer can ask Stripe to delete their data, which cancels the subscription and so ends founder pricing. |
| Statement and emails | Both come from Link: the card statement reads `LINK.COM*`. |

**Without it, no tax is collected at all today:** the Checkout Session does not turn on Stripe Tax. That needs its own decision before the first live sale.

## Not in this change

These are tracked in the FE session's build plan:
- the frontend's `/billing` page and claims routes;
- the free pick and the redaction in each model repo;
- the copy and the terms page;
- the Data API product. Its self-serve tier is no longer sold through checkout.
