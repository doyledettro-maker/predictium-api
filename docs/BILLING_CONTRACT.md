# Billing contract (paid launch)

> **Being built again (Doyle, 2026-12-22).** The hold of 2026-11-14 is over. Nothing here merges or deploys without Doyle's word (merging `main` deploys), everything runs in Stripe **TEST** mode until then, and no launch date is set.

Doyle's rulings:
- One **Pro** plan covers every sport except tennis (2026-11-13). That includes **golf and soccer** (confirmed 2026-12-22).
- **Tennis** is a separate, higher tier, priced by Doyle (2026-11-13).
- A **Pro + Tennis bundle**, monthly or annual (2026-11-13).
- **No day pass and no season pass** (2026-11-13).
- **Founders get 50% off for as long as they stay subscribed.** **Everyone who signs up before paid plans go on sale is a founder** (2027-01-01). This replaces the fixed close of December 31, 2026 (2026-12-09).
- **A founder who cancels loses founder pricing** (2026-11-27). This replaces the ruling of 2026-11-14 that founders keep it after cancelling.
- **Tennis opens first** (2026-12-25). Pro and the bundle go on sale later.
- **People keep access while Stripe retries a failed card** (2026-12-25).
- **Sales tax goes on top of the listed price** (2026-12-25).
- **A full refund ends access** (2026-12-25).
- **Disputes** (2026-12-25): while one is open the customer keeps access, but the plan does not renew. Lost, it counts as a full refund. Won, the plan still ends when the paid period does.
- **Stripe Managed Payments is the choice** (2026-12-25), if Stripe approves the business. It stays off until everything in its section below is done.

The approved terms text, which the code must match:

> Accounts created on or before December 31, 2026 get 50% off any paid plan for as long as that subscription stays active. Founder pricing ends if the subscription is cancelled or lapses, and does not return if you subscribe again later. Founder pricing carries over if you switch plans or between monthly and yearly billing, as long as the subscription does not lapse.

**The first sentence is out of date since 2027-01-01** and needs new wording before paid plans go on sale. Draft, for Doyle: "Accounts created before our paid plans go on sale get 50% off any paid plan for as long as that subscription stays active." Once the moment is chosen, add its date and time.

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

**Founder cents: the page and the charge match (checked).** Every price ends in 99 cents, so half of it is always half a cent. The site shows the lower cent, as in the table.
- **Result:** on 2026-12-25 Claudia ran all six plans with FOUNDER50 in the Predictium sandbox (TEST mode). Stripe charged **$7.49, $59.99, $19.99, $174.99, $22.49 and $199.99**, exactly the founder column.
- **Still to check:** the first renewal, with a [test clock](https://docs.stripe.com/billing/testing/test-clocks), and the same six again once Managed Payments is on.
- **What Stripe documents:** a coupon's `percent_off` comes off the subtotal ([coupons](https://docs.stripe.com/billing/subscriptions/coupons)). Its docs do not say how a half cent is rounded.
- **What others report:** Stripe works out the *discount* in whole cents and rounds a half up, so $59.99 gets $30.00 off and pays $29.99 (a developer's test-mode result, [not Stripe's word](https://github.com/BurrowSoft/moodbow-web/pull/412)). That gives exactly our founder column. It is a good sign, not proof.
- **If one ever comes out a cent higher,** change the site's founder prices to what Stripe charges. Six separate founder prices are the other way out, but they cost more: the portal cannot offer two prices with the same product and interval ([portal limits](https://docs.stripe.com/customer-management#limitations)), so founders would need their own products and their own portal configuration.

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
    - 409: Stripe holds a **live subscription** for this user (active, trialing, past_due or unpaid). Send them to the portal. The answer comes from Stripe, not from our row, and the row has just been brought up to date, so **read `/billing/entitlements` again after a 409**: someone whose payment we had missed now has what they bought.
    - 503: the plan's price isn't configured, **or** Stripe is not answering, another checkout of theirs is still being opened, or we cannot tell right now whether founder pricing applies. `detail` holds a sentence that can be shown as it is. Nothing was charged, so the person can try again.
    - 401: not signed in, or the account was deleted while this was running.
    - 422: a request without `plan` (the old `{priceId, mode}` shape).
  - **What the session is built with:**
    - success URL `{FRONTEND_URL}/billing?success=true&session_id={CHECKOUT_SESSION_ID}`, cancel URL `{FRONTEND_URL}/billing?canceled=true`;
    - `client_reference_id` set to the user id, with plan metadata on the session and the subscription;
    - for founders, `discounts: [{coupon: STRIPE_FOUNDER_COUPON_ID}]`;
    - for everyone else, `allow_promotion_codes`. The two never stack.
    - no free trial: a `trial_days` sent by a client is ignored;
  - **Two tabs cannot both pay.** One checkout runs at a time per user, across all servers (a Postgres advisory lock). In order, it:
    1. closes every session the user could still pay;
    2. brings the user's row in line with Stripe, and stops with a 409 if anything is live. A session paid at the last moment shows up here;
    3. decides founder pricing, creates the Stripe customer if there is none (or it was deleted in Stripe), and opens the new session.
- **`POST /billing/create-portal-session`**
  - **Request:** no body; any body is ignored. It returns to `{FRONTEND_URL}/billing`.
  - **Response:** `{ url, portal_url }`.
  - **Refusals:** 400 when the user has no Stripe customer (never subscribed, or deleted in Stripe). 503 with a sentence when Stripe is not answering or does not know the customer we hold.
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
- **`past_due`** keeps access while Stripe retries the card (`PAST_DUE_GRANTS_ACCESS`, default true). It ends as soon as Stripe cancels the subscription or marks it unpaid.
  - **The cap is 21 days after the first unpaid invoice was made** (`PAST_DUE_ACCESS_DAYS`), in case that last event never reaches us. Stripe's default is up to 8 tries in 2 weeks ([Smart Retries](https://docs.stripe.com/billing/revenue-recovery/smart-retries)), and it redelivers a failed event for up to 3 days. That makes 17, and the rest is slack. **If the retry window in the Dashboard is longer than 2 weeks, raise the cap to at least 5 days more than it.**
  - It counts from the oldest invoice unpaid since the last one they paid, so a new invoice each month does not start it again.
  - It counts from the invoice, not from the period end. When a renewal fails, Stripe has already moved the period to the new one, so the period end would give away an unpaid month, or an unpaid year.
  - While `past_due`, `current_period_end` in the API answers is therefore the day the unpaid renewal was due.
  - **A first payment that never succeeds opens nothing.** A subscription that is past due and was never paid for is stored as `expired`.
- **`canceled` and `expired`** grant nothing. Stripe's `unpaid` (every retry failed) is stored as `expired` with its plan name kept. It opens nothing until it is paid.

**The NBA game detail** (`has_premium_access`) is part of the beta until Pro is on sale. **From the moment any Pro or bundle plan has a price id, it needs the `pro` product.** The same goes for `GET /predictions/latest`, the whole NBA prediction file: 403 without `pro`. The `premium` everyone got at sign-up stops opening it, for old accounts as well as new ones, and so does a `premium` coupon. Until then, someone who buys Tennis, or stops, keeps it, because everybody else still has it for free. A coupon trial past its `trial_ends_at` now reads as inactive, which is a bug fix.

## Webhooks (`POST /webhooks/stripe`)

**Events handled (fifteen):**
- `checkout.session.completed` (subscription mode)
- `customer.subscription.created`, `.updated` and `.deleted`
- `invoice.paid` and `invoice.payment_failed`
- `charge.refunded`, `refund.created`, `refund.updated` and `refund.failed`
- `charge.dispute.created`, `.updated`, `.closed`, `.funds_withdrawn` and `.funds_reinstated`

Not subscribed, on purpose: `radar.early_fraud_warning.created` (see "Disputes").

**How each event is applied:**
- Every handler re-reads the subscription from Stripe and writes its current state, so replays and out-of-order events converge. That is the idempotency; no event table is needed.
- The current period end is read from the subscription, or from its first item on API 2025-03-31 and later.
- The user's row is locked before the subscription is read, so two events handled at the same moment cannot leave the older answer behind.

**One row, many subscriptions.** A user can end up with more than one (an old one that ended, or a duplicate). When an event is not simply "the subscription this row follows is fine", the handler looks at all of the customer's subscriptions:
- One that is live and in good standing always wins, so neither a late `deleted` for an old one nor a duplicate whose card fails can lock out someone who pays.
- Between two good ones, the row follows the one that opens more products, whichever event came last.
- **Pro and Tennis bought as two subscriptions open both.** The row can hold one plan, so `plan` then reads `bundle_monthly` or `bundle_annual`, and the period end is the earlier of the two. When one ends or its card fails, the other stays. Checkout never sells a second subscription, so this only happens when one is made by hand in Stripe.
- **When you add a subscription by hand, add it to the Stripe customer already on the user's row** (`subscriptions.stripe_customer_id`), never to a new customer.
- **If one turns up live on another customer anyway,** the API logs an `ALERT` and keeps the user's own customer id. On a customer that is another user's, it is ignored. The end of founder pricing is not recorded while it runs. If the row says bundle, the subscription it follows ends and the other one cannot be found, access follows what Stripe shows, nothing is recorded about founder pricing, and an `ALERT` asks a person to look (see "Correcting founder pricing by hand").
- One that never started (an abandoned or declined first payment) changes nothing.
- Two or more live ones log an `ALERT`. Cancel or refund the extra by hand.

**Events that never arrive.** Checkout reads the truth from Stripe first. A lost `deleted` no longer refuses someone a checkout for good, and a lost `completed` is repaired when they press Subscribe again. Someone who has paid and does not press it stays without access until any later event for that subscription arrives, so watch for failed deliveries in the Stripe Dashboard.

**An id Stripe does not know proves nothing.** A valid key for the wrong mode or the wrong account answers "no such customer" for every id we hold. So when Stripe does not know a customer we stored, or a subscription our row says is live, checkout answers 503, logs an `ALERT` and changes nothing. A customer deleted in Stripe is different: Stripe still shows it, marked deleted, and only then does the user get a new one. The end of founder pricing is only ever recorded from a subscription Stripe shows as canceled and once paid. An event from the other mode is refused with a 500 and an `ALERT`.

**A slow Stripe.** Each call gives up after 10 seconds and is tried once more. At most 5 requests per server hold a database connection while they wait for Stripe (`app/services/billing_lock.py`), so the rest of the site keeps its connections. The others wait up to 10 seconds, then answer 503 or, for a webhook, 500.

**Deleting an account** (`DELETE /me`) takes the same per-user lock as checkout, closes any open Checkout Session, then sets the subscriptions to end. A checkout that was waiting finds the account gone.
- **Stripe does not know the customer** (or the subscription our row follows), and our row shows one that may still bill (active, trialing, past_due, or a paid plan still in its period): 503 with a sentence, an `ALERT`, and nothing is deleted. Otherwise a wrong key could remove the account and leave the subscription charging.
- **Stripe does not know them and our row shows nothing live:** the deletion goes ahead with an `ALERT`, so nobody is trapped.
- **Stripe shows the customer as deleted:** the deletion goes ahead.

**Finishing a refused deletion (support).** Watch the logs for `ALERT account deletion refused`. It names our user id and the Stripe id that was not found. The person was told nothing was deleted and to contact us.
1. Check the API's Stripe key: right account, right mode? If not, fix the key and ask them to delete again. Stop here.
2. If the key is right, search the Stripe Dashboard for the person by email and by our user id. Cancel anything that can still bill them.
3. Only when nothing can bill them, clear the row so the deletion can run:
   ```sql
   UPDATE subscriptions SET plan = 'free', status = 'canceled', current_period_end = NULL,
          stripe_customer_id = NULL, stripe_subscription_id = NULL
   WHERE user_id = '<user id from the ALERT>';
   ```
4. Ask them to delete the account again. It needs their own sign-in, so we cannot press it for them.

**A deleted account** that starts billing again, for example a checkout finished after the deletion, is canceled in Stripe at once. If Stripe will not cancel it, the route answers 503 and Stripe sends the event again.

**An event that matches no row** is acknowledged with a 200 and an `ALERT` log line. Retrying can never fix it.

**A body over 256 KiB** is refused with a 413 before the signature is checked. Real events are a few KB.

**When an event can't be applied,** the route answers **500** so Stripe sends it again. **In live mode it keeps trying for up to three days. In a sandbox it tries only three times over a few hours** ([Stripe](https://docs.stripe.com/billing/subscriptions/webhooks)), so in TEST a failure left overnight has to be resent by hand from the Dashboard. That covers an unknown price or a Stripe error. It never answers 200 and drops the event, and an unknown price is never a silent downgrade to free.

## Refunds

**A full refund ends access** (Doyle, 2026-12-25).
- **Full** means everything paid for the current period came back, tax included, in one refund or several that add up.
- **The API cancels only when that is beyond doubt.** If account credit had any part in the current period, it changes nothing and logs `ALERT refund on ...`, and a person decides. That covers an invoice partly or wholly paid from a balance, any credit or proration line (**so any plan or interval switch that has been invoiced**), a payment shared with an earlier period, and a refund in another currency. Example: someone pays $39.99 for a month, switches to annual on day 2 and pays $312.00, because the rest of the month was credited. Refunding the $312.00 is not refunding all they paid. To end such a subscription, cancel it in Stripe by hand.
- A partial refund changes nothing. Neither does a refund for an earlier period.
- **What happens:** the API cancels the subscription in Stripe at once, with no credit for unused time, so nobody is billed again without having access. The products close, and founder pricing ends as with any other cancellation.
- **Refunding a duplicate** cancels only that one. The other subscription and founder pricing stay.
- **Who issued it does not matter.** A refund made by Stripe or Link counts like one of ours.
- **Only money that went back counts** (`succeeded`). Stripe can hold a refund as pending, for example while our balance is too low, and access lasts until it goes through. Canceling cannot be undone, so it waits until the refund is certain.
- **Repeats and order do not matter:** each time, the API adds up what Stripe shows now. A refund event that never arrives is found at their next checkout.
- **A refund that bounces** after it ended access logs `ALERT refund ... did not reach user`. That person has neither the money nor the access. Refund them another way, or start a new subscription for them, with FOUNDER50 if they had founder pricing. A canceled subscription cannot be brought back.
- **To give money back and let someone keep access,** refund part of it, not all.

## Disputes

Doyle's rule (2026-12-25), in order:
1. **While a dispute is open, they keep access, but the plan does not renew.** The API sets the subscription to end with its paid period.
2. **If we lose, it is a full refund.** Access ends by exactly the rules above.
3. **If we win, the plan still ends when the paid period does.** Winning changes nothing.

**Doyle confirmed four consequences** (2026-12-25):
- A past-due customer who disputes an earlier payment: we stop charging the card for the unpaid renewal, their usual past-due access runs on, and they can pay it themselves.
- A won dispute still ends founder pricing, because the plan ends. Support can prevent it by hand (step 2 below).
- After a win, "renew" pressed in the portal is undone.
- A dispute on an old, ended subscription does not stop the person's newer one.

**How it works.** Any of the five dispute events makes the API read the disputes on that payment from Stripe and apply what it finds. It never goes by which event came, or by the status inside it, so repeated, late, missing and out-of-order events end in the same place. If every one is lost, the next checkout finds the dispute on the customer's payments. The API writes the dispute ids on the subscription in Stripe (metadata `stopped_by_dispute`), so it acts once for each. The `ALERT` is logged before the change, so a retry may repeat it but it is never lost. No database change is needed.

**What counts:**

| case | what happens |
|---|---|
| early fraud warning, or an inquiry (`warning_needs_response`, `warning_under_review`, `warning_closed`) | not a dispute: nothing changes. If the bank goes ahead, the status changes and the rule applies. |
| `prevented` | not a dispute: it never became one. If Stripe settled it with a refund, that refund counts like any other. |
| `needs_response`, `under_review`, `appeal_needs_response`, `appeal_under_review`, or a status we do not know | open |
| `lost` | the only one that counts as lost, also when a dispute opens that way. It is final here: an ended subscription cannot be brought back, so a later appeal or late win changes nothing. |
| `won` | the plan still ends with its period |
| a dispute for part of a payment | open: no renewal. Lost: a partial refund, so access goes on to the end of the period. It ends at once only if refunds and lost disputes together give back everything paid for the period. |
| two disputes at once | each is counted, on one payment or several. One lost and one open is a partial refund until the second is lost too. |
| an older payment of the same subscription, before or after a plan change | no renewal, because it is the same customer and card. Lost: like a refund for an earlier period, access goes on to the end of the paid one. |
| account credit or a plan change in the current period | lost: nothing is canceled automatically, as with refunds; a person decides |
| a subscription that has already ended | nothing to stop. A newer subscription of the same person is left alone. |
| a payment already refunded in full | the refund ended it already; the dispute adds nothing. A partial refund and a lost dispute add up. |
| a customer who is past due | the plan does not renew, **and we stop charging the card for the unpaid renewal** (`auto_advance: false` on the open invoice). Access runs as for anyone past due, at most 21 days. They can still pay the invoice themselves in the portal; the plan then ends with that period. If they do not, see "Nobody is stranded". |
| a duplicate subscription | only that one stops or ends |
| the customer presses "renew" in the portal | the API sets the plan to end again |

**Founder pricing** follows the rule it always had: it ends when a subscription that was really paid for is over. So it ends when a lost dispute cancels the subscription, and also after a won one, when the plan reaches its end. It stays while the dispute is open, and when the disputed one was a duplicate.

**When a dispute opens (support).** `ALERT dispute ...` names the dispute and the subscription.
1. Answer it in the Stripe Dashboard before its deadline. The API never does. You cannot refund that payment while the dispute is open.
2. **To let the plan renew after all**, for example after a mistake at the bank: in the Dashboard, set the subscription's `stopped_by_dispute` metadata to `keep`, then press "Don't cancel". In that order, or the API ends it again. Do it while the subscription is still running. A later dispute on it only logs an `ALERT`. `keep` also leaves card retries alone, but does not restart ones we already stopped: if a renewal is unpaid, turn on automatic collection on that invoice in the Dashboard as well.
3. **`ALERT lost dispute ...`** means we lost, but it was not clear that everything paid for this period went back, so access goes on until the period ends. If it should end now, cancel the subscription by hand. A bank's amount can also be a little lower than the payment because of exchange rates, so expect this for buyers who pay in another currency.

**Nobody is stranded.** With the retries stopped, Stripe would leave an unpaid annual renewal past due for up to a year, with no access and every checkout refused. So once the past-due allowance (21 days) is over, pressing Subscribe voids the unpaid invoices, ends the old plan and opens the new checkout.
- **Never charged twice:** the void comes first, and a voided invoice cannot be paid. If they paid it a moment earlier, Stripe refuses the void, the plan is theirs, and checkout answers 409.
- **Money on its way stops it.** If a payment for the old invoice is still processing, or its status cannot be read, checkout answers 503, sells nothing and changes nothing; trying again later works. If the invoice is partly paid, it answers 503 too and logs `ALERT invoice ... is partly paid`, because a person has to settle that: collect the rest, or refund it, cancel the subscription in Stripe and mark the invoice uncollectible.
- The new plan is at full price: the paid one has ended, by the usual rule.
- Within the allowance nothing is voided. Checkout answers 409 and the portal is where they pay.
- **The billing page must offer Subscribe** when `status` is `past_due` and `products` is empty, not only the portal.
- Do not void a disputed customer's unpaid renewal by hand unless the plan should end: with nothing left to pay for the period, the API ends it. To forgive the invoice, set `keep` first.

**Known: a dispute in the hour around a renewal.** Stripe moves the subscription to the new period first, makes a draft invoice, and charges it about an hour later. If the dispute arrives in that hour, the renewal is still charged, and the plan ends at the end of that new period. We do not stop the draft: Stripe already shows the new period as active, so the customer would have it, up to a year, without paying. To prevent the charge, cancel the subscription by hand within the hour, which also ends access. The same goes for a renewal charged just before the dispute.

**Stripe has a setting for this too:** "Manage disputed payments" in the billing settings ([docs](https://docs.stripe.com/billing/subscriptions/cancel#configure-automatic-cancellation-after-a-dispute)). Choose **cancel at the end of the period**, as a second safety net, or leave it off. **Never "cancel immediately",** which would take access away while a dispute is open. With the setting on, Stripe may set a kept plan to end again. It covers the whole account, so ask Doyle before changing it in live mode.

With Managed Payments, Stripe answers the dispute for us. Access stays ours, by the same rule.

**Try disputes in TEST,** with a test clock where time has to pass (nothing here has run against Stripe yet):
- one won, one lost, one inquiry, and "renew" pressed in the portal while one is open;
- a customer who is past due: `auto_advance: false` really stops the retries, and the invoice can still be paid in the portal;
- **an annual renewal unpaid for more than 21 days, with a dispute:** Subscribe voids the old invoice, ends the old subscription and opens a checkout, and the person is charged once;
- **confirm: an invoice from an ordinary failed renewal CAN be voided** (its payment shows `requires_payment_method`), after which the subscription can be canceled;
- **confirm: an invoice whose payment is still processing CANNOT be voided.** Our checkout must see `processing` on that payment first and answer 503. Then try the void by hand in the Dashboard: Stripe should refuse it as well.

## ALERT lines (for the Slack alarm)

**A log line that needs a person starts its message with `ALERT ` in capitals, at level ERROR.** Nothing else uses the word. A test keeps it so. The lines look like this:

```
2026-12-25 19:21:02,000 - app.services.stripe_service - ERROR - ALERT dispute dp_... on sub_...: it will not renew, ...
```

- **The alarm:** match lines that contain both `ERROR` and `ALERT`, for example the CloudWatch Logs filter pattern `"ERROR" "ALERT"`. Send the whole line to Slack: it says what happened, what was left unchanged and what to do.
- **One line, one matter.** Each line names our user id or the Stripe ids. No email, name or key, so it can go to a channel.
- **The same line can come more than once.** Stripe sends an event again, and people press Subscribe again. Alarm on the first and group the rest by the id.
- **`ERROR` without `ALERT`** is a failure that retries itself, for example `Error processing webhook`. One is fine. Many in a row, or failed deliveries in the Stripe Dashboard, need a look.
- **The kinds today:**

| starts with | about |
|---|---|
| `ALERT dispute`, `ALERT lost dispute` | see "Disputes" |
| `ALERT invoice` | a partly paid invoice keeps someone from buying again; see "Nobody is stranded" |
| `ALERT refund` | a refund we could not judge, or one that bounced |
| `ALERT live subscription`, `ALERT <n> live Stripe subscriptions` | a duplicate, or one on the wrong customer or price |
| `ALERT user` | the end of founder pricing needs a decision |
| `ALERT Stripe has no`, `ALERT Stripe mode mix-up` | probably the wrong key or mode |
| `ALERT founder checkout refused` | the founder coupon is not configured |
| `ALERT checkout refused` | live mode without `FOUNDER_CUTOFF_UTC`: nothing can be sold |
| `ALERT unmatched Stripe webhook` | an event for nobody we know |
| `ALERT account deletion` | see "Finishing a refused deletion" |

The alarm itself is not part of this repo; it has to be set up where the logs are kept.

## Replacing a price

Stripe prices cannot be edited, so changing an amount means a new price id. People already subscribed stay on the old one, and their renewals carry the old id. When you replace a price:
1. Put the new id in the plan's setting.
2. Add the old one to `STRIPE_RETIRED_PRICE_IDS`, as `plan:price_id`, comma separated: `pro_monthly:price_123,pro_annual:price_456`.
3. Archive the old price in Stripe, take it out of the portal, and run `app.launch_check`.

A retired price still opens its plan and is never sold. **Forget step 2 and every existing subscriber on that plan loses access after their next renewal.** Never remove an id from the list while anyone still pays it. A mistyped entry stops startup.

## Coupons

`/billing/redeem-coupon` counts uses in one conditional update, so parallel requests cannot pass `max_uses`. It answers 409 while a live Stripe subscription exists, so a coupon can never overwrite a paying row, not even one being activated at that moment (the row is locked). A coupon's plan is usually `premium`, which unlocks no paid product after launch. Doyle should confirm that is intended, or say which product a coupon should grant.

## Founders

`app.billing_catalog.founder_decision` is the rule. Two facts decide it, both stored on the `users` row:

| column | meaning |
|---|---|
| `signed_up_at` | when the Cognito account was created |
| `paid_subscription_ended_at` | when a paid subscription first really ended; set once, never cleared |

A founder's account was created before the cutoff, and no paid subscription of theirs has ended.

**The cutoff is the moment paid plans go on sale:** one setting, `FOUNDER_CUTOFF_UTC`, a full UTC time such as `2027-02-01T15:00:00Z`.

| `FOUNDER_CUTOFF_UTC` | who is a founder | checkout with a live key |
|---|---|---|
| unset or empty | every account that exists; Cognito is not asked | refused: 503, "This plan is not on sale yet", and `ALERT checkout refused` |
| set, still ahead | every account created so far (and until then) | refused: 503, the same sentence |
| set, reached | accounts created strictly before it | open |
| anything else (no `Z`, another time zone, a date alone, a typo) | | the API does not start |

- In TEST mode checkout works with or without it.
- In every row, an ended paid subscription means no founder pricing.
- **Choose a moment a little after the deploy will have finished,** so every server has it when it arrives. Checkout then opens by itself.
- **Never move it earlier, and never set one already past,** once people may have signed up after it: the site has told them they are founders.
- Before deploying this, check that production has no leftover `FOUNDER_CUTOFF_UTC`. The build before this one ignored it.

**Nothing in the database has to be changed.** The API stores when the account was created, never whether someone is a founder, and works the answer out on every request. Someone told "no" for signing up on or after January 1, 2027 is a founder as soon as this build runs. No migration is needed.

**The site keeps its own copy of the answer,** and that one does need fixing (see "What the site must mirror").

**When the account was created** comes from Cognito (`UserCreateDate`), not from `users.created_at`. That column is only the first signed-in request that worked, which can be weeks later: every Google sign-in was refused from December 11 to 18, 2026.
- This matters only once the cutoff is set.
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
- If a Stripe customer is deleted in Stripe, their next checkout makes a new one, and the end of the old subscription still counts.
- **Correcting founder pricing by hand.** The record is `users.paid_subscription_ended_at`: empty means it has not ended.
  - **An `ALERT` left it open and a person finds they really did stop paying:** set it to the day the last paid subscription ended in Stripe.
    ```sql
    UPDATE users SET paid_subscription_ended_at = '<date and time, UTC>'
    WHERE id = '<user id from the ALERT>' AND paid_subscription_ended_at IS NULL;
    ```
  - **It ended and should not have:** set it back to `NULL`. That only lasts if Stripe's record agrees, because checkout reads the ended subscriptions again and writes it back. If it comes back, or you simply want to make an exception, leave the column alone and add FOUNDER50 to their new subscription by hand in the Stripe Dashboard.

### What the site must mirror

1. **The price a signed-in person sees comes from this API's `founder`,** never from the site's own clock or profile. `true`: founder price. `false`: full price. `null`: say we are checking.
2. **One constant, the same instant** (`lib/founder-offer.ts`): `FOUNDER_CUTOFF_UTC: string | null = null`, in the format above. It replaces `FOUNDER_OFFER_CLOSES_AT_MS`.
3. **`founderEligible(createdAt, now)`:**
   - constant `null`: `true` for any account;
   - set, creation time known: `createdAt < cutoff`, strictly;
   - set, creation time unknown: `true` if `now < cutoff`; otherwise undecided. Do not store "no" on a guess.
4. **The launch guard** (`lib/launch-guards.ts::launchProblems`, run by `next.config.ts`): with `PAID_PLANS_ENABLED` true and anything in `PLANS_ON_SALE`, the build must fail while the constant is `null`, malformed or not UTC. A build cannot see the API's setting, so the two are compared by hand with `app.launch_check`. If the site opens before the API's cutoff, Subscribe answers 503.
5. **Stored answers to correct** (the site keeps some; this API keeps none):
   - founder profiles marked "no". The site's existing correction (`raiseFounderRows`) skips rows decided from the Cognito creation time, and those are exactly the people turned down for signing up after the old close. It must raise them too, by the new rule. It runs when an admin opens the Users page, so no separate job is needed;
   - welcome emails still queued as "not a founder". Whether to write again to people already sent the ordinary welcome is Doyle's call.
6. **Wording:** pages and Terms that say founder sign-ups closed on December 31, 2026 are wrong now.

## Launch gate

- **`PAID_LAUNCH=true`** makes startup refuse to run unless `STRIPE_FOUNDER_COUPON_ID` and `FOUNDER_CUTOFF_UTC` are set, and `BETA_AUTO_PREMIUM=false` once any Pro or bundle plan has a price. Without the coupon every founder's checkout is refused, and without the second new users would get for free what others pay for. With `APP_ENV=production` it also needs a live Stripe key.
- **Checkout has a guard of its own,** because price ids and a live key are enough to sell, whatever `PAID_LAUNCH` says: with a live key it sells nothing until `FOUNDER_CUTOFF_UTC` is set and reached (`Settings.sales_open_at`).
- **`python -m app.launch_check`** prints PASS/FAIL lines, ids only, and exits non-zero on any failure. It checks:
  - at least one plan is on sale, and each of Tennis, Pro and the bundle has both its monthly and annual price or neither. A plan with no price id is listed as NOT ON SALE, which is not a failure;
  - every configured price exists, is active and is in the key's mode, and once Managed Payments is on, has `tax_behavior` `exclusive`;
  - FOUNDER50 is 50% off with duration forever, has no redemption limit, end date or product limit, and has **no active customer-facing promotion code**;
  - every retired price is archived;
  - `FOUNDER_CUTOFF_UTC` is set. It prints the moment, to compare with the site's;
  - the Cognito account lookup works, tried on one account it does not name. **Run it with the API's own AWS role** (inside the deployed container), or this line says nothing about production;
  - the two settings above.

  Run it at P12 and again at launch.
- **Never put a Pro or bundle price id in production early, not even a TEST one.** A price id is what "on sale" means: the NBA game detail and `/predictions/latest` close for everyone without Pro at that moment, and startup then refuses the beta grant under `PAID_LAUNCH`.
- **Before deploying, run these read-only production counts.** Deploying changes two things:
  - coupon trials past `trial_ends_at` lose premium;
  - `active` rows more than 72 hours past `current_period_end` go inactive.

  Count both first:
  ```sql
  SELECT count(*) FROM subscriptions WHERE status='trialing' AND trial_ends_at < now();
  SELECT count(*) FROM subscriptions WHERE status='active' AND current_period_end < now() - interval '72 hours';
  SELECT stripe_customer_id, count(*) FROM subscriptions WHERE stripe_customer_id IS NOT NULL GROUP BY 1 HAVING count(*) > 1;
  ```

## Opening with Tennis only

A plan is on sale when its price id is set, and only then. For the Tennis launch:
1. Set `STRIPE_TENNIS_MONTHLY_PRICE_ID` and `STRIPE_TENNIS_ANNUAL_PRICE_ID`. **Leave the four Pro and bundle ids empty, with no TEST ids in them either:** those plans answer 503, "This plan is not on sale yet".
2. **Offer only the two Tennis prices in the Customer Portal.** The portal switches plans inside Stripe, so our settings do not limit it. A switch to a price we have not configured is refused by the webhook with a 500, and that person's access goes stale.
3. **Leave `BETA_AUTO_PREMIUM=true`.** Every other sport is still free. `PAID_LAUNCH=true` accepts this.
4. Set `FOUNDER_CUTOFF_UTC` to the moment Tennis goes on sale, and the site's cutoff to the same instant.
5. Run `app.launch_check`.

**Putting Pro on sale later does not move the cutoff.** It marks the first paid plan.

To put Pro on sale later: set its price ids, add them to the portal, and set `BETA_AUTO_PREMIUM=false`, all in one deployment. Startup refuses to run with Pro on sale and the beta grant still on.

## Sign-up

`BETA_AUTO_PREMIUM` defaults to `true`, which is today's behaviour: new users get `premium`, and that unlocks no paid product. Set it to `false` when Pro goes on sale so new users start on `free`.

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
  - **`tax_behavior: exclusive` on every price, set when it is created.** Once it is set Stripe does not let it change, so a price made as `inclusive` has to be replaced.
- **Coupon `FOUNDER50`:** percent_off 50, duration `forever`.
- **Webhook endpoint:** `https://<api>/webhooks/stripe`, subscribed to the fifteen events listed under Webhooks, with the **snapshot** payload style (not thin): the handler reads the object inside the event.
- **Customer Portal:**
  - cancellation on, **at the end of the billing period**; card updates on, invoices on;
  - plan switching between the six prices (Pro, Tennis and Bundle, monthly and annual);
  - **a plan change prorates and is invoiced immediately** (`proration_behavior: always_invoice`), so the difference is paid at the switch and never waits for the next renewal. A cancellation takes effect at the end of the period, with no credit;
  - pausing **off**, promotion codes on plan changes **off**, retention coupons **off** (each could stack on FOUNDER50 or leave a state the terms do not cover).
- **Failed payments:** Smart Retries on, up to 8 tries within **2 weeks** (Stripe's default; `PAST_DUE_ACCESS_DAYS` is built around it). After the last retry, **cancel the subscription** (not "mark as unpaid", not "leave past due"). This is one Dashboard setting for the whole account, so check with Doyle before changing it in live mode.
- **Payment methods:** leave delayed ones such as ACH bank debit off. Stripe can mark those subscriptions active before the money arrives.

**API environment variables:**
- the `STRIPE_*_PRICE_ID` values above;
- `STRIPE_FOUNDER_COUPON_ID=FOUNDER50`;
- `FOUNDER_CUTOFF_UTC`, only when the launch moment is chosen;
- `FRONTEND_URL`;
- `STRIPE_SECRET_KEY` and `STRIPE_WEBHOOK_SECRET`, in the same mode as the prices.

**The Stripe key** must be a normal secret key (`sk_`) or a restricted key (`rk_`) of the Predictium account. Not an organization key (`sk_org_`): those need an extra header naming the account, which the API does not send. A restricted key needs:

| resource | access | for |
|---|---|---|
| Customers | write | create, and check whether one was deleted |
| Subscriptions | write | read, list, stop the renewal, and cancel |
| Invoices (and invoice payments) | **write** | whether a subscription was ever paid, and for which period; stop retries on a disputed customer's unpaid renewal, and void it when they buy again |
| Charges and Refunds | read | whether that payment was refunded or disputed |
| **Payment Intents** | **read (new)** | whether a payment for an unpaid invoice is still processing, before voiding it |
| **Disputes** | **read (new)** | what became of a dispute; read for every refund too |
| Checkout Sessions | write | create, read, list and **expire** |
| Customer portal | write | open the portal |
| Prices, Coupons, Promotion Codes | read | `app.launch_check` |

Without one of these, checkout or account deletion answers 503, or refund and dispute events fail with a 500. Try the key in TEST mode with exactly these permissions first.

**One deployment serves one webhook endpoint.** There is one `STRIPE_WEBHOOK_SECRET`, so events from a second endpoint, or from the other mode, fail the signature check with a 400. TEST and live each need their own deployment.

**Test and live data must not mix.** A TEST subscription that ends would mark that user as lapsed for good, and TEST customer ids do not work in live mode. Run the TEST-mode end-to-end check against a non-production database.

**Database: run migration 012 BEFORE MERGING.** Merging to `main` builds and pushes the `:latest` image, so there may be no gap between merging and deploying. `database/migrations/012_paid_plans_and_founder_facts.sql`:
- lets `subscriptions.plan` and `coupons.plan` hold all six plan names. Migration 011 allowed only `pro_monthly`; a webhook writing any other would fail and the payer would stay locked out;
- adds the two founder columns to `users`. **This build reads them on every signed-in request, so without them every signed-in request fails.** The build before it does not mind them, so running 012 early is safe.

It works on the website's original schema and on that schema after 011, keeps every value either one allowed, and is safe to run twice. Do not run 011 again after it. Look first, read-only, for a value neither allows; one would make the last step of the migration fail:
```sql
SELECT plan, count(*) FROM subscriptions GROUP BY 1;
SELECT plan, count(*) FROM coupons GROUP BY 1;
```

**Before switching to live mode, clear the test ids.** TEST-mode customer and subscription ids mean nothing to a live key, and everyone who has one gets a 503 at checkout. Count them first, read-only:
```sql
SELECT count(*) FROM subscriptions WHERE stripe_customer_id IS NOT NULL OR stripe_subscription_id IS NOT NULL;
SELECT count(*) FROM users WHERE paid_subscription_ended_at IS NOT NULL;
```
Both should be 0 in production if the TEST run used its own database. If not, stop and look at each row: only ids confirmed to be from TEST mode may be cleared (both id columns, the plan and status that came with them, and a `paid_subscription_ended_at` that a TEST subscription wrote). Never clear a live one.

**Order:**
1. Doyle's word.
2. Run 012 on production and check it with the queries at the end of the file.
3. Merge. The image builds and is pushed as `:latest`.
4. **Add Disputes read, Payment Intents read and Invoices write to the Stripe key** (a restricted key; a normal secret key has them). Before the deploy, because the new build reads disputes for every refund and some checkouts.
5. Deploy, then try sign-in, `/billing/subscription` and `/billing/entitlements`.
6. **Only then add the five `charge.dispute` events** to the webhook endpoint, ten to fifteen. The build before this one acknowledges them and does nothing, so they would be lost.
7. Also try `DELETE /me` on a throwaway account made for this, because this build changes that path even while nothing is on sale. Expect a 202, the account gone, and the same token refused with a 401 afterwards.

**Rolling back:** redeploy the previous image. **Leave 012 in place and do not run 011:** the old build works with 012, and 011 would refuse the new plan names. **Once billing is live, fix forward instead.** The previous build cannot open a checkout, answers 200 to webhooks it failed to apply (so Stripe never sends them again), and reads an unknown price as `free`, which would lock out people who pay.

## Stripe Managed Payments (chosen 2026-12-25, still off)

Managed Payments makes Stripe the merchant of record: it sells to the customer, handles sales tax, VAT and GST in more than 80 countries, and takes fraud, disputes and payment support ([how it works](https://docs.stripe.com/payments/managed-payments/how-it-works)). **Doyle chose it on 2026-12-25, subject to Stripe approving the business.** Only the switch exists: `STRIPE_MANAGED_PAYMENTS`, default `false`. `true` adds `managed_payments: {enabled: true}` to a Checkout Session and nothing else. **Do not turn it on until the list below is done.** (From Stripe's docs, read 2026-12-25; nothing has been tried.)

**It must be on before the first live sale.** It works only for new subscriptions bought through a Managed Payments checkout and cannot be turned on for an existing one ([update a Checkout integration](https://docs.stripe.com/payments/managed-payments/update-checkout)). Moving someone later would mean canceling and buying again, which ends founder pricing.

**1. Get Stripe's answer first, in writing.**
- Describe the product plainly: a subscription to our own statistical sports predictions, no bets taken, no prizes.
- Stripe's list of prohibited businesses names "Sports forecasting or odds-making with a monetary or material prize" ([list](https://stripe.com/legal/restricted-businesses)). We offer no prize, so as written it is not us, but Stripe decides. The same list bars "prediction services relating to online gaming or gambling" in Japan. **It covers all of Stripe, not only Managed Payments,** so the answer matters even if we stay on ordinary Checkout.
- Managed Payments has its own review of the business type, and wants fully automated digital products ([eligibility](https://docs.stripe.com/payments/managed-payments/eligibility)).

**2. In Stripe, TEST then live.**
- Turn Managed Payments on in the Dashboard.
- Give every product an eligible tax code (see the table).
- Set `tax_behavior: exclusive` on every price: tax goes on top (Doyle, 2026-12-25). `app.launch_check` verifies it once the switch is on.
- Set the support email, the refund preference, the statement descriptor, and the terms and privacy links that Checkout shows. Stripe may refund on its own if we do not answer it within 48 hours.
- Make the portal configuration as in this contract.

**3. In this API.**
- Give the webhook endpoint API version `2025-03-31.basil` or later. (`requirements.txt` already asks for stripe-python 12, the first on it.)
- Teach `app.launch_check` to verify the tax code of every product on sale.
- Set `STRIPE_MANAGED_PAYMENTS=true`.

**4. On the site.**
- Prices: say "plus tax", and that buyers abroad may be charged in their own currency.
- Before Subscribe: say that the purchase is sold through Link, a Stripe company, and that receipts and the card statement (`LINK.COM*`) come from there.
- Billing help: payment questions go to Link support, product questions to us. A subscription can also be managed on link.com.

**5. Lines the Terms need** (drafts, for Doyle and a lawyer):
- Our order process is run by Link, a Stripe company, which is the merchant of record for your purchase. Link's terms apply to the payment.
- Prices do not include sales tax, VAT or GST. Link adds what applies where you live.
- Outside the United States you may be charged in your local currency at a rate shown at checkout.
- You can cancel on our billing page or on link.com. Either way you keep access to the end of the period you paid for.
- Refund requests may be made to Link, which can approve them under its own policy. If your current period is refunded in full, by us or by Link, your subscription and your access end right away, and founder pricing with them.
- If you dispute a payment with your bank, your subscription will not renew, and it ends when the period you paid for does. If the dispute is decided in your favor, it is treated as a refund. Either way founder pricing ends with the subscription.
- If a renewal payment fails, we keep your access while the payment is retried. If it still fails, your subscription ends, and founder pricing with it.
- If you ask Link to delete your data, your subscription is canceled, and founder pricing ends.
- The privacy policy must name Stripe and Link as receiving the buyer's name, email, billing address and purchase history.

**6. Try in TEST before live:** FOUNDER50 on a Managed Payments checkout (first charge and a renewal), a checkout for an existing customer, switching monthly to yearly in the portal with the discount kept, canceling on link.com, a failed renewal, a refund, a dispute (won, lost, and one for a customer who is past due), and `DELETE /me`.

What it means for each part of the design:

| part of our design | with Managed Payments |
|---|---|
| Checkout Session | We already send none of the parameters it refuses (`automatic_tax`, `payment_method_types`, `customer_update[name]`, `customer_update[address]`, `subscription_data.invoice_settings` and [others](https://docs.stripe.com/payments/managed-payments/update-checkout#remove-unsupported-parameters)). |
| API version | `2025-03-31.basil` or later. The tests run on stripe-python 17.2, which uses `2026-12-16.endive`. `requirements.txt` asks for 12.0 or later. |
| Products | Each needs an [eligible tax code](https://docs.stripe.com/payments/managed-payments/eligibility#eligible-tax-codes). Nearest by description: `txcd_10701401` (website information services, personal use) or `txcd_10103000` (SaaS, personal use). The choice is a tax question, not ours. |
| Being accepted | Stripe reviews the business and its type first ([eligibility](https://docs.stripe.com/payments/managed-payments/eligibility)). Its page does not mention sports predictions; see step 1. |
| FOUNDER50, forever | `discounts` is not on the refused list, and no page says coupons work or do not. Check in TEST. |
| Existing customer | Allowed. Checkout writes the buyer's name and billing address onto our Stripe customer. |
| Portal and plan switching | The portal [works with it](https://docs.stripe.com/customer-management#features). Customers can also cancel or change on link.com, outside our site; the same webhooks tell us. |
| Tax | Added **on top** of the price unless the price says `tax_behavior: inclusive`. The page must say "plus tax". |
| Prices shown | Adaptive Pricing is always on, so buyers abroad pay in their own currency, not the dollar amount on the page. |
| Webhooks | The same events. Delayed payment methods would add `checkout.session.async_payment_succeeded` and `async_payment_failed`, which we do not handle. |
| Refunds | Stripe may refund within 60 days without asking us. A full one ends access here, as if we had made it. |
| Data deletion | A buyer can ask Stripe to delete their data, which cancels the subscription and so ends founder pricing. |
| Statement and emails | Both come from Link: the card statement reads `LINK.COM*`. |

**If Stripe says no,** ordinary Checkout works as built, but it collects no tax at all: the session does not turn on Stripe Tax. That needs its own decision before the first live sale.

## Not in this change

These are tracked in the FE session's build plan:
- the frontend's `/billing` page and claims routes;
- the free pick and the redaction in each model repo;
- the copy and the terms page;
- the Data API product. Its self-serve tier is no longer sold through checkout.
