# Liquidity + Positioning Event Engine

Status: research only — **not approved for live capital**

## Objective

Test whether short-horizon equity moves become predictably different when an abnormal order-flow shock interacts with deteriorating liquidity at a pre-declared structural level, and whether the subsequent exhaustion/reversal can also be detected.

This is deliberately narrower than the 2007 Carlin–Lobo–Viswanathan predatory-trading model. We do **not** try to infer trader intent. We test only observable market consequences:

1. one-sided order-flow shock,
2. rising price impact / falling liquidity,
3. interaction with an objective price barrier,
4. continuation through an air pocket or absorption at the barrier,
5. impact decay / flow reversal after the shock.

The implementation must remain falsifiable. If the mechanism does not survive costs, latency, multiple-testing controls, and sealed holdouts, it is rejected.

---

## Evidence hierarchy

### Tier A — use as core features

**Order-flow imbalance and market depth.** Cont, Kukanov & Stoikov (Journal of Financial Econometrics, 2014) show that short-horizon price changes are strongly related to order-flow imbalance and that impact is larger when market depth is lower.

**Institutional metaorder impact and decay.** Large institutional-order studies (e.g. Bucci et al.; Bershova & Rakhlin; Zarinelli et al.) find large-order price impact during execution and partial reversion after execution ends. This directly supports testing both a continuation state and an exhaustion/fade state.

**Inventory/order-imbalance return effects.** Chordia/Subrahmanyam-style order-imbalance evidence shows that imbalances affect returns and can be followed by reversals, consistent with inventory pressure rather than pure information alone.

**Liquidity stress / resilience.** Limit-order-book studies show spread and depth respond measurably to aggressive order shocks and later replenish. This makes resilience itself a testable feature.

### Tier B — use only as interactions / context

**Support/resistance created by clustered orders.** Osler (Journal of Finance, 2003; JIMF, 2005) uses actual FX stop-loss / take-profit order data and finds orders cluster at round-number levels; moves accelerate after stop levels are crossed. This is strong evidence for the *mechanism*, but it is FX evidence, not direct proof that arbitrary equity chart levels work.

**Gamma-hedging effects.** Empirical work links gamma-hedging demand to intraday momentum and option gamma to future stock returns/volatility. Use gamma only as a secondary interaction unless dealer inventory can be inferred with defensible point-in-time data.

### Tier C — do not promote without independent proof

- hand-drawn support/resistance,
- raw volume-profile HVN/LVN,
- anchored VWAP as a predictive feature,
- naive OI-based dealer GEX sign assumptions,
- retrospective claims that a move was “predatory.”

These may be useful, but the research engine must show incremental out-of-sample value before they enter a live model.

---

## Critical correction to the existing GEX research

The current `models/poc_va_gex/GEX_GUIDE.md` is correct to state that LSE does not provide open interest, so classic OI-weighted GEX cannot be computed from that feed alone. Volume-weighted gamma is an activity proxy, **not dealer inventory**.

Therefore this engine must not rely on `gex_sign` as a core causal variable until dated historical OI / participant-side information is available. GEX enters only as an auxiliary feature and is ablated independently.

---

## Core state variables

All features are computed causally and normalized by symbol + time-of-day.

### 1. Signed order-flow imbalance

For interval t:

`OFI_t = buy_pressure_t - sell_pressure_t`

Preferred implementation uses quote/event OFI from changes at best bid/ask. A trades-only fallback may use Lee–Ready / quote test classification, but must be benchmarked against quote-event OFI where possible.

Normalize:

`z_ofi_t = robust_z(OFI_t | symbol, minute_of_day)`

Track multiple horizons: 1s, 5s, 15s, 30s, 60s, 300s.

### 2. Depth-adjusted impact / fragility

Estimate rolling impact coefficient:

`delta_mid_t = beta_t * OFI_t + epsilon_t`

`beta_t` is the local price-impact slope. Cont et al. imply beta should rise as depth falls.

Features:

- `impact_beta_30s`
- `impact_beta_5m`
- `z_impact_beta`
- `impact_acceleration = beta_short - beta_long`
- `effective_spread_z`
- `top_depth_z`
- `depth_depletion_rate`

### 3. Flow persistence

Detect a metaorder-like sequence rather than one print:

- fraction of subintervals with same-sign OFI,
- signed run length,
- cumulative OFI / ADV,
- participation rate,
- trade-size distribution shift.

### 4. Barrier map

Only levels declared using information available before the event are permitted.

Baseline levels:

- prior day high/low,
- overnight high/low,
- opening-range high/low once finalized,
- round numbers scaled to price,
- prior-session high-volume node / low-volume node,
- dated option strikes / OI concentrations when true point-in-time OI exists.

AVWAP and historical reaction levels begin as Tier-C candidates and must prove incremental value.

For nearest level L:

- `distance_to_level_atr`
- `signed_pressure_toward_level`
- `replenishment_near_level`
- `air_pocket_atr_to_next_level`

### 5. Cross-asset context

For each stock, build a contemporaneous peer/ETF flow factor and residualize:

`residual_ofi_i = OFI_i - beta_i * OFI_peer_factor`

`residual_return_i = r_i - beta_sector*r_sector - beta_index*r_index`

This distinguishes systemic liquidation from single-name weakness/strength.

### 6. Optional options interaction

Only point-in-time fields. Run each independently:

- net option premium flow,
- call/put delta-weighted flow,
- near-expiry gamma-weighted flow,
- distance to high-OI strikes,
- GEX proxy under several dealer-sign conventions.

No option feature may be required for the core strategy to pass.

---

## Event states

The research engine outputs probabilities, not a direct buy/sell bit.

`NORMAL -> PRESSURE -> LIQUIDITY_SHOCK -> TEST_LEVEL`

From `TEST_LEVEL`:

- `ABSORB/HOLD`
- `BREAK/CASCADE`

From `CASCADE`:

- `CONTINUE`
- `EXHAUSTION -> FADE`

### Cascade hypothesis

A level break has higher continuation probability when:

- same-side OFI is extreme and persistent,
- impact beta is rising,
- spread widens / depth falls,
- replenishment at the barrier is weak,
- next liquidity/volume node is distant,
- peers confirm or residual weakness is extreme.

### Exhaustion/fade hypothesis

After a cascade, reversal probability rises when:

- sell/buy pressure remains high but marginal price impact falls,
- depth replenishes,
- spread normalizes,
- OFI persistence decays or flips,
- price reclaims the broken barrier or a newly formed micro-price level,
- residual return improves relative to peers.

This is the preferred candidate for non-colocated live trading because it should occur on slower seconds-to-minutes horizons than the initial race.

---

## Falsification design

### Stage 0 — no ML

Run an event study first.

Event seed:

- `abs(z_ofi) >= threshold`,
- and/or `z_impact_beta >= threshold`,
- within `0.5 ATR` of a pre-declared barrier.

Record forward mid-price returns at 1s, 5s, 15s, 30s, 1m, 2m, 5m, 15m, 30m, plus MFE/MAE and realized spread/slippage.

Matched controls:

A. flow shock + liquidity deterioration + level,
B. flow shock + no level,
C. level + ordinary flow,
D. matched random observations,
E. simple momentum baseline,
F. pure OFI baseline.

The proposed mechanism must beat E/F after costs; beating random is not enough.

### Stage 1 — deterministic state machine

Freeze thresholds on train folds only. Do not optimize against the final event set.

### Stage 2 — two separate classifiers

**Cascade model:** `P(cascade | state at barrier)`

**Fade model:** `P(fade | post-cascade state)`

Start with logistic regression and gradient-boosted trees. Neural nets are forbidden until simpler models show stable OOS edge.

### Labels

Use event-specific triple barriers rather than fixed-next-bar direction.

For a downside cascade seed at t0, for example:

- cascade success if downside barrier is hit before recovery barrier,
- fade success only after a confirmed cascade if recovery barrier is hit before renewed downside barrier,
- otherwise neutral/timeout.

All barriers are volatility-normalized and fixed before opening the test fold.

---

## Validation contract

The strategy is not “proven” by one backtest. It earns permission for small live capital only if all gates pass.

### Data split

- chronological walk-forward only,
- symbol/day grouped to prevent leakage,
- purge + embargo overlapping labels,
- final sealed holdout never used for feature/threshold selection,
- leave-one-symbol-out and leave-one-sector-out stress tests.

### Minimum evidence before promotion

Target gates (may only be made stricter, not loosened after viewing holdout):

1. >= 500 independent qualifying events total.
2. >= 100 independent sealed-holdout events.
3. Positive net expectancy after bid/ask, commissions, borrow, and modeled slippage.
4. Positive expectancy under 2x modeled transaction costs.
5. Positive expectancy with 1-second and 2-second additional decision latency.
6. OOS profit factor >= 1.25 on both cascade and fade sleeves separately, or reject that sleeve.
7. OOS Sharpe >= 1.0 with 95% block-bootstrap lower confidence bound > 0.
8. Deflated Sharpe Ratio >= 0.95 after counting **all** tried variants.
9. Estimated Probability of Backtest Overfitting <= 10% using CSCV/PBO.
10. Multiple-testing-adjusted evidence: White Reality Check / Hansen SPA or equivalent bootstrap must reject the best-no-skill benchmark at 5%.
11. Performance positive in >= 70% of walk-forward folds.
12. No single ticker contributes > 25% of gross PnL.
13. Removing the top 5 events must not destroy profitability.
14. Score deciles must be monotonic: higher predicted probability -> higher realized net expectancy.
15. Live shadow distribution for at least several weeks must match historical feature/latency assumptions before capital is enabled.

If any key gate fails, the engine remains research-only.

---

## Multiple-testing ledger

Every experiment must append to a machine-readable trial ledger with:

- experiment id,
- git SHA,
- exact feature set,
- thresholds,
- train/validation/holdout dates,
- symbols,
- cost assumptions,
- latency assumptions,
- outcome metrics.

Discarded models still count as trials for DSR/PBO. This is required because repeated tuning can manufacture excellent-looking backtests from noise.

---

## What would make this worth real money?

Not the theory alone.

A live-capital decision requires three layers of evidence:

1. **Mechanism:** OFI/depth/impact/large-order decay are independently documented in market-microstructure literature.
2. **Our implementation:** the event study shows that the exact interaction we use has incremental predictive value over pure OFI/momentum.
3. **Economic proof:** sealed OOS and live-shadow tests remain profitable after costs, latency, multiple-testing corrections, and perturbation stress.

Until layer 3 is satisfied, position size is zero.

Once all promotion gates pass, the first live deployment is intentionally tiny and governed by existing fail-closed deployment controls. Capital is increased only if live residuals, fill quality, calibration, and feature distributions remain inside pre-registered tolerances.

---

## Implementation milestones

### M1 — data contract

Add a quote/trade event schema and adapter supporting point-in-time NBBO + trades. Historical L2 is optional for the first proof; NBBO/event OFI is enough to start.

### M2 — microstructure feature engine

Implement OFI, rolling impact beta, spread/depth, flow persistence, replenishment, and cross-asset residuals.

### M3 — barrier engine

Generate pre-declared levels and air-pocket metrics without hindsight.

### M4 — event replay + matched-control study

Produce an auditable parquet/JSON event table and plots/reports.

### M5 — cascade/fade models

Only after M4 passes the falsification tests.

### M6 — integration

Expose probabilities to `services/market_runtime` as a meta/risk layer. It must never silently replace the currently pinned primary model.

### M7 — shadow/live gate

Run exact production code with no orders. Compare feature distributions, event rates, predicted probabilities, latency, and simulated fills against historical assumptions.

---

## References to reproduce first

- Carlin, Lobo & Viswanathan (2007), *Episodic Liquidity Crises: Cooperative and Predatory Trading*, Journal of Finance.
- Brunnermeier & Pedersen (2005), *Predatory Trading*, Journal of Finance.
- Cont, Kukanov & Stoikov (2014), *The Price Impact of Order Book Events*, Journal of Financial Econometrics.
- Osler (2003), *Currency Orders and Exchange Rate Dynamics*, Journal of Finance.
- Osler (2005), *Stop-Loss Orders and Price Cascades in Currency Markets*, Journal of International Money and Finance.
- Bucci, Benzaquen, Lillo & Bouchaud, *Slow Decay of Impact in Equity Markets: Insights from the ANcerno Database*.
- Gao, Han, Li & Zhou (2021), *Hedging Demand and Market Intraday Momentum*, Journal of Financial Economics.
- Soebhag (2023), *Option Gamma and Stock Returns*, Journal of Empirical Finance.
- White (2000), *A Reality Check for Data Snooping*, Econometrica.
- Sullivan, Timmermann & White (1999), *Data-Snooping, Technical Trading Rule Performance, and the Bootstrap*, Journal of Finance.
- Bailey et al. (2017), *The Probability of Backtest Overfitting*, Journal of Computational Finance.
- Harvey, Liu & Zhu (2016), *… and the Cross-Section of Expected Returns*, Review of Financial Studies.
