# GEX Hedging Errata

Research branch correction for `models/poc_va_gex/GEX_GUIDE.md`.

## Critical sign/direction correction

The current guide's §2.3 table reverses the stock-hedging direction for a delta-neutral **short-gamma** options dealer.

For a short-gamma position, the hedge is positive-feedback:

| Underlying move | Delta-neutral short-gamma hedge adjustment | Mechanical tendency |
|---|---|---|
| Price rises | **Buy underlying** | reinforces rise |
| Price falls | **Sell underlying** | reinforces decline |

For a long-gamma position, the hedge is negative-feedback:

| Underlying move | Delta-neutral long-gamma hedge adjustment | Mechanical tendency |
|---|---|---|
| Price rises | **Sell underlying** | fades rise |
| Price falls | **Buy underlying** | fades decline |

This follows directly from gamma: a short-gamma book's option delta moves against the dealer as spot moves, so maintaining delta neutrality requires buying after increases and selling after decreases. Empirical work such as Gao, Han, Li & Zhou (2021), *Hedging Demand and Market Intraday Momentum*, explicitly describes short-gamma hedging as trading in the direction of price movements.

## Consequence for the proposed liquidity engine

The high-level mnemonic in the existing guide (`+GEX` shock absorber / `-GEX` amplifier) may still be used only when the sign convention actually represents dealer gamma, but the current explanatory table must not be used as-is.

More importantly, the repo currently lacks historical participant-side inventory and the LSE feed lacks open interest. Therefore:

1. do not infer true dealer gamma from volume-weighted gamma alone;
2. do not permit a GEX proxy to create trade direction;
3. test several sign conventions as separate hypotheses;
4. require the core OFI/impact/liquidity model to pass without GEX;
5. add GEX only if it provides incremental sealed-OOS improvement.

This errata is intentionally separate on the research branch so the production/pinned model is untouched until the hypothesis is validated.