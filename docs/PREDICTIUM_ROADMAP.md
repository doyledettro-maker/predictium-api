# Predictium roadmap (cross-sport)

The plan for work that applies to every sport. Started 2026-12-06 at
Doyle's request: "Add this to a global predictium roadmap that would be
applied to all sports."

## How this file works

- **Scope.** Signals, data sources, venues, scoring and gate conventions
  that more than one sport will use. Work that belongs to one sport stays
  in that sport's `ROADMAP.md`.
- **Precedence.** Each repo's `CLAUDE.md` and `ROADMAP.md` still govern
  work inside that repo. An item here starts in one sport and spreads to
  the others only by each sport's own spec and gate.
- **Status words.** PROPOSED (a plan, nothing approved), AWAITING DOYLE
  (blocked on a decision of his), SPECCED, IN TEST, PASSED, FAILED,
  PARKED. A FAILED item stays here with its numbers.
- **Updates.** Update this file in the same change that ships, rules on,
  or tests a cross-sport item, as each sport does with its own ROADMAP.
- **Standing rules apply unchanged:** no vig anywhere; early line value,
  never "beating the close"; walk-forward only with pre-registered gates;
  nothing licensed, private or book-attributed on the public bucket;
  venue terms are a ratified verdict
  (`golf_prediction_model_2026/research/05_data_source_inventory.md`);
  no session touches any Novig domain.

## Items

| ID | Item | First sport | Status | Owner |
| --- | --- | --- | --- | --- |
| X1 | Sharp-money signals: prediction-market wallets and money vs tickets | NFL (Kalshi flow arm first) | PROPOSED, AWAITING DOYLE | NFL Planner (spec) |

## X1. Sharp-money signals

**Plan:** "Sharp-money signals: wallets and money vs tickets"
(claude.ai artifact, 2026-12-06), written for Doyle's request of the same
day. Nothing is approved. No code, spec or capture exists.

**The idea.** Two signals, plus a third found while researching them:

1. **Profitable prediction-market wallets.** Follow Polymarket wallets
   ranked by on-chain profit (the Sharp Flow product, sharpflowhq.com,
   about 2,100 wallets). Sharp Flow's posted record (1263-957-23,
   +270.95u, 4.7% ROI on 5,707.6u over 188 days, "V12 since June 1") is
   self-audited and graded at -110, so it is not evidence: a 57% hit
   rate is what 57-cent favourites at a fair price produce with no edge.
2. **Money vs tickets at the sportsbooks.** Share of bets against share
   of handle on each side.
3. **Kalshi flow split.** Kalshi's public trades carry size, price, time
   and taker side but no trader, so we cannot follow Kalshi accounts.
   Share of taker trades against share of contracts per side gives a
   money vs tickets split on the venue we trade. Kalshi is CLEAR in the
   register and already in production capture. No repo reads Kalshi
   trades yet.

**Sources and permission (read 2026-12-06).**

- Polymarket offshore: ToU §4.2 bars bots, scraping and monitoring; its
  Data clause bars fintech and proprietary trading firms from raw or
  derived data without written agreement, and binds API access. US
  persons cannot trade it. Doyle's 2026-09-26 ruling: no standalone
  Polymarket collector on either venue
  (`POLYMARKET_DATA_PERMISSION_REQUESTS.md`).
- Polygon chain data through an indexer (Dune, Goldsky): open question
  for Doyle whether this sits outside the 09-26 ruling. Not used until
  he rules.
- Polymarket US (QCX): no visible wallets; its §5 limits market data to
  personal, non-commercial use.
- DraftKings splits (and VSiN, which republishes them): DraftKings ToU
  bars automated collection. SharpAPI resells those pages and does not
  cure that.
- Sportradar Betting Splits: the licensed route. Quote only; 200 days of
  history; no tennis.
- The Odds API has no splits product.

**Recommended use (one per signal).**

| Signal | Use | Condition |
| --- | --- | --- |
| Kalshi flow split | Agreement filter on our own picks, internal | Test first; terms-clean today |
| Polymarket wallets | Agreement filter, internal only, never displayed | Only after Doyle clears a data path |
| Sportsbook splits | Display context only | Only with a licence (Sportradar) |

No signal becomes a model feature: too few seasons of history, and a
feature would make the pricing core part copy of another market.
Nothing reaches the site until its gate passes and Doyle says so.

**Test (to be pre-registered in the NFL spec).** One gate, three arms.

- Population: every 2024 and 2025 NFL game market (spread, total,
  moneyline) on the side the walk-forward model favours against the
  de-vigged market at T = kickoff minus 60 minutes. 2024 freezes every
  definition and threshold; 2025 is the one binding run. The live strike
  ledger from the Week 5 epoch is confirmation, never pooled.
- Signals read only data stamped at or before T minus 5 minutes. Wallets
  are ranked only on markets resolved before T, with a market-maker
  filter.
- Scoring: booked to win 1 unit at the de-vigged price of the side taken
  (risk p / (1 - p); Kalshi rows at ask plus fee); early line value in
  probability points. No -110.
- Gate: G1 at least 150 decided rows in Agree and in Not agree, else
  INCONCLUSIVE; G2 (binding) early line value of Agree minus Not agree
  at least +0.5 pp with the game-clustered bootstrap 95% lower bound
  above 0; G3 units per unit risked on Agree at or above the whole
  population's; G4 a placebo signal must fail G2; G5 results at 0, 5 and
  15 minutes of lag, gate at 5. Diagnostic: the signal followed alone at
  our executable price.
- A pass earns a paper cohort on the live ledger until 100 settled; then
  Doyle decides on staking or display.

**Why NFL first.** The only sport all three signals cover, with the
deepest Polymarket and Kalshi volume and walk-forward game probabilities
back to 2019. Tennis is second (most settled picks, but no splits
coverage). Other sports follow only by their own spec and gate, after
NFL's result is recorded here.

**Effort.** Spec: NFL Planner, 1 session. Kalshi trade backfill and
capture: Coder then Claudia, 2 to 3 sessions plus one long pull on the
Linux box. Flow scorer and binding run: 2 sessions. Review: 1 session.
Wallet arm: 3 to 4 sessions after a data path. Splits arm: 1 to 2
sessions after a licence.

**Pending decisions (Doyle; none answered as of 2026-12-06).**

1. Send the Polymarket permission letters drafted 2026-09-26
   (`POLYMARKET_DATA_PERMISSION_REQUESTS.md`). No record shows they were
   sent. Recommended: send them; no chain data until Polymarket answers.
2. Ask Sportradar for a Betting Splits quote and trial. Recommended.
3. Go for an NFL spec with the Kalshi flow arm only. Recommended.

**Risks.** Market makers and hedgers read as views; leaderboard
survivorship; the lag between their fill and ours; paying a worse price
for the same information; crowding from paid copy-trading feeds; splits
already reflected in the line; Polymarket's terms naming firms like us;
samples that resolve early line value, not realized ROI.

## Decision log

| Date | Decision | By |
| --- | --- | --- |
| 2026-12-06 | Start this cross-sport roadmap; record X1 | Doyle |

## Negative results

None yet.
