# Design Document: Deterministic Cross-Margin Perpetual Risk Engine

**Date**: [Date]  
**Status**: Take-home submission — Proof Trading, Risk Manager

---

## Table of Contents

1. [Overview & Scope](#1-overview--scope)
2. [Language Choice](#2-language-choice)
3. [Architecture](#3-architecture)
4. [State Model](#4-state-model)
5. [Arithmetic & Determinism](#5-arithmetic--determinism)
6. [Equity Model](#6-equity-model)
7. [Margin Model](#7-margin-model)
8. [Pre-Trade Risk Check](#8-pre-trade-risk-check)
9. [Funding Model](#9-funding-model)
10. [Position Update Logic](#10-position-update-logic)
11. [Withdrawal Check](#11-withdrawal-check)
12. [Liquidation](#12-liquidation)
13. [Replay Architecture](#13-replay-architecture)
14. [Demo Scenarios](#14-demo-scenarios)
15. [Assumptions](#15-assumptions)
16. [Key Architectural Tradeoffs](#16-key-architectural-tradeoffs)
17. [Simplifications & What Is Not Implemented](#17-simplifications--what-is-not-implemented)
18. [References](#18-references)

---

## 1. Overview & Scope

This project implements a minimal off-chain cross-margin risk engine for linear USDC-settled perpetual futures. The engine maintains account collateral and positions across multiple markets, computes portfolio-level equity and margin requirements, evaluates trade admissibility, detects liquidation conditions, performs a simplified liquidation procedure, and supports deterministic replay from an ordered event log.

**What this engine is:** the "risk brain" that answers three questions at every moment:

- Is this account still healthy?
- Should this new trade be allowed?
- Does this account need to be liquidated?

**What this engine is not:** a matching engine, an order book, a trading strategy, or a price prediction system. It is a *state transition machine* that consumes events and produces deterministic risk decisions.

---

## 2. Language Choice

**Python 3.12** with `decimal.Decimal` for all monetary arithmetic.

**Why Python:** Fastest development cycle for a time-constrained take-home. The `decimal` module provides exact decimal representation with controllable rounding — the Python documentation describes it as suitable for financial applications that require exact decimal representation.

**Why not Rust/Go/C++:** In production, Rust would be the right choice for a hot-path risk engine — compile-time safety, deterministic memory, no GC pauses. For a 5–10 hour prototype where the evaluator reads and reasons about design, Python is the right tradeoff.

**Why `Decimal` over `float`:** IEEE 754 binary floating point cannot represent `0.1` exactly (`0.1 + 0.2 != 0.3`). Accumulated rounding across thousands of funding ticks will cause state divergence across platforms. In a production Rust implementation, I would use fixed-point integers (e.g., all values as `i128` with 18 decimal places), similar to how dYdX v4 uses `atomic_resolution` per market.

---

## 3. Architecture

The engine follows an **event-sourced** architecture inspired by the LMAX Exchange design (Fowler, 2011), where the Business Logic Processor runs entirely in-memory and state is fully derivable from the input event stream.

```
Event Log  →  [ Risk Engine (pure state machine) ]  →  State
```

**Core principle:** `state_(n+1) = reduce(state_n, event_n)` — a pure reducer with no external I/O, no randomness, no wall-clock dependency.

### 3.1 Event Types

| Event | Effect |
|---|---|
| `Deposit` | Increase account collateral |
| `Withdrawal` | Decrease collateral (if sufficient free collateral) |
| `TradeRequest` | Simulate post-trade state → accept or reject → apply if accepted |
| `MarkPrice` | Update oracle/index price for a market |
| `FundingUpdate` | Update the market's cumulative funding index |
| `Liquidation` | Check and execute liquidation on an account |

Each event carries a **monotonic, gap-free sequence number**. The engine rejects any event that arrives out of order:
```python
if event.sequence != self.last_sequence + 1:
    raise RuntimeError("Sequence gap")
```

### 3.2 On `TradeRequest` vs `TradeFill`

The assignment lists "trade fills" as an event type. In this simplified engine, `TradeRequest` acts as both: the engine performs a risk check and, if accepted, applies the fill atomically. This is a simplification — in production, request and fill would be separate events (see §15.1). `TradeRequest` is chosen over `TradeFill` because logging the request means replay reproduces the engine's accept/reject *decision*, not just the outcome, which strengthens audit capability.

---

## 4. State Model

### 4.1 MarketConfig (per-market)

```
MarketConfig {
    symbol                        # "BTC-PERP"
    initial_margin_fraction       # e.g. 0.10 (10%) → 10× max leverage
    maintenance_margin_fraction   # e.g. 0.05 (5%)
    taker_fee_rate                # e.g. 0.0005 (5 bps)
    liquidation_fee_rate          # e.g. 0.01 (100 bps — the sole liquidation penalty)
    cumulative_funding_index      # running sum of funding deltas
}
```

**Initial Margin Fraction (IMF)** determines the maximum leverage. An IMF of 10% means at least $10,000 in equity to hold $100,000 in notional.

**Maintenance Margin Fraction (MMF)** is the threshold below which the account is subject to liquidation. It is always less than IMF, creating a buffer. dYdX documentation defines MMF as "the minimum collateral required to maintain positions and avoid liquidation."

### 4.2 Position (per-account, per-market)

```
Position {
    symbol
    size                 # positive = long, negative = short
    entry_price          # weighted-average entry
    last_funding_index   # snapshot of market index at last settlement
}
```

### 4.3 Account (portfolio level)

```
Account {
    account_id
    collateral           # USDC balance (single collateral pool)
    positions            # {symbol → Position}
    status               # ACTIVE | LIQUIDATING | BANKRUPT
}
```

This is the **cross-margin** model: one collateral pool backs all positions. Unrealised gains on one position can offset losses on another.

The three-state lifecycle:
- `ACTIVE` — normal operations, trades allowed
- `LIQUIDATING` — positions being closed, no new trades
- `BANKRUPT` — all positions closed, negative equity (unrecoverable debt)

---

## 5. Arithmetic & Determinism

### 5.1 Numeric Policy

```python
getcontext().prec = 28                   # 28 significant digits
getcontext().rounding = ROUND_HALF_EVEN  # banker's rounding
```

`ROUND_HALF_EVEN` eliminates systematic rounding bias. Explicit quantisation scales are applied after every operation:
- Prices: 8 decimal places
- Quantities: 8 decimal places
- USDC balances: 6 decimal places
- Funding rates: 10 decimal places

### 5.2 Determinism Guarantees

| Hazard | Mitigation |
|---|---|
| Binary floats (`0.1 + 0.2 ≠ 0.3`) | `decimal.Decimal` exclusively |
| Dict iteration order | Always `sorted()` before iterating |
| Timestamps as ordering keys | Sequence numbers; timestamps are advisory |
| Platform-specific rounding | Fixed decimal context at startup |
| External state / side effects | Engine is a pure state machine |
| Python hash seed randomisation | `json.dumps(sort_keys=True)` for hashing |

### 5.3 Canonical State Representation

The engine's **canonical state** keeps funding in the *lazy* (unsettled) form. Each position records `last_funding_index`; each market tracks `cumulative_funding_index`. This means two runs that processed the same event log will have identical `(collateral, last_funding_index)` pairs — the serialised state is deterministic regardless of when funding was last settled.

State hashing uses SHA-256 over `json.dumps(state, sort_keys=True)` with all Decimal values stringified.

---

## 6. Equity Model

For each position *i*:

```
unrealised_pnl_i = size_i × (mark_price_i − entry_price_i)
pending_funding_i = −(size_i × (cumulative_index_i − last_index_i))
```

Portfolio equity:

```
equity = collateral + Σ unrealised_pnl_i + Σ pending_funding_i
```

Realised PnL and previously settled funding are already in `collateral`, so they are not double-counted. `pending_funding` is computed as a **pure read** — it does not mutate position or account state (see §9.2).

---

## 7. Margin Model

For each position *i*:

```
notional_i              = |size_i| × mark_price_i
initial_margin_i        = notional_i × IMF_i
maintenance_margin_i    = notional_i × MMF_i
```

Portfolio-level:

```
total_IM = Σ initial_margin_i
total_MM = Σ maintenance_margin_i
```

**Trade admissibility:** `post_trade_equity ≥ post_trade_IM`

**Liquidation condition:** `equity < total_MM`

**Health metric:** `margin_health = equity − total_MM`

When `margin_health < 0`, the account is liquidatable. This is a direct subtraction — no division is involved, which avoids the division-by-zero and negative-equity sign-flip issues that arise with a ratio-based metric like `MM / equity`.

### 7.1 Why Additive Margin (Not Portfolio Offsets)

This engine sums margin requirements independently across markets. More sophisticated approaches exist — for example, CME SPAN evaluates portfolios under multiple stress scenarios, and correlated positions (long BTC + short ETH) have lower true risk than the sum of individual margins.

I use a simplified additive IM/MM framework inspired by account-level margin systems used on venues such as dYdX, Drift, and Hyperliquid, while intentionally omitting their tiered and dynamic risk parameter logic (dYdX scales IMF by open interest; Drift uses an `imfFactor`; Hyperliquid uses margin tiers). Additive margining is simpler to implement, audit, and replay deterministically without scenario calibration.

---

## 8. Pre-Trade Risk Check

When a `TradeRequest` arrives:

1. Clone the account's positions
2. Settle pending funding for the touched market *in the clone only*
3. Deduct the trading fee: `fee = |size × price| × taker_fee_rate`
4. Apply the fill (realise PnL on the closing portion)
5. Recompute equity and total IM with the simulated state
6. Accept only if `post_trade_equity ≥ post_trade_IM`

If rejected, the real account state is unchanged.

**Why full simulation?** An incremental check ("does the marginal IM fit?") is fragile — it ignores that the fill changes the PnL profile, fees reduce equity, and a position flip can release margin while shifting PnL. Full simulation is safer.

### 8.1 Conservatism Note

In this engine, unrealised profits are fully available as collateral for new positions. A more conservative approach would apply a **haircut** to unrealised PnL when computing free collateral for new position opening — discounting unrealised gains by, say, 20% to guard against volatility-induced cascading liquidations. This is omitted for simplicity but would be important in production.

---

## 9. Funding Model

Perpetual futures use a **funding rate mechanism** to anchor the perp price to the spot index. dYdX describes funding as a periodic payment between longs and shorts.

### 9.1 Cumulative Funding Index

On `FundingUpdate(symbol, rate)`:
```
delta_index = mark_price × rate
market.cumulative_funding_index += delta_index
```

No account is touched. This is O(1) per funding event.

### 9.2 Settlement: Mutating vs Read-Only

This distinction is critical for the event-sourcing guarantee:

**Mutating settlement** (changes state): happens only on state-changing events — trade fills and liquidations. Before mutating a position, the engine settles pending funding by moving the cashflow into `collateral` and updating `last_funding_index`.

**Read-only computation** (no state change): `compute_risk()` calculates `pending_funding` using `−(size × (current_index − last_index))` without mutating any state. This means calling `compute_risk()` ten times produces the same result and leaves the state unchanged.

This separation is essential: if a read-only risk query mutated state, the number and timing of queries would become a hidden input, breaking deterministic replay.

---

## 10. Position Update Logic

### 10.1 Fee Application

```
trading_fee = |fill_size × fill_price| × taker_fee_rate
collateral -= trading_fee
```

### 10.2 Same-Direction Fill

Weighted-average entry:
```
new_entry = (|old_size| × old_entry + |fill_size| × fill_price) / |new_size|
```

### 10.3 Opposite-Direction Fill

Realise PnL on the closed portion:
```
closed_qty = min(|old_size|, |fill_size|)
realised_pnl = sign(old_size) × closed_qty × (fill_price − old_entry)
collateral += realised_pnl
```

If the fill flips the position, the residual opens at `fill_price`.

---

## 11. Withdrawal Check

Withdrawals are allowed only if:

```
post_withdraw_equity ≥ current_total_IM
```

---

## 12. Liquidation

### 12.1 Trigger

```
equity < total_maintenance_margin
```

Equivalently: `margin_health < 0`.

### 12.2 Algorithm (Fully Specified)

The liquidation algorithm is fully defined to ensure deterministic outcomes:

**Ranking:** Positions are sorted by `(MM contribution DESC, symbol ASC)`. The secondary sort on symbol provides a deterministic tie-breaker when two positions contribute equally to maintenance margin.

**Clip size:** Each position is closed entirely — the minimum liquidation unit is the full position in a single market. (Partial position closing within a market is not implemented.)

**Execution price:** The liquidation engine takes over the position at **mark price**. There is no penalty-adjusted execution price. The sole penalty is an explicit liquidation fee.

**Liquidation fee:** `notional × liquidation_fee_rate`, deducted from the account and sent to the insurance fund. This is the only cost of liquidation — there is no additional slippage model.

**Iteration:** After closing each position, the engine re-evaluates the account. If `equity ≥ total_MM`, liquidation stops (partial liquidation). Otherwise, the next-highest-MM position is closed.

**Why no penalty price?** An earlier design applied both a penalty-adjusted execution price and a separate liquidation fee. This creates a double-penalty problem: the penalty price reduces equity faster than it reduces maintenance margin, making it mathematically impossible for the account to recover to a healthy state through partial liquidation — it would always proceed directly to bankruptcy. Using mark-price execution with an explicit fee as the sole penalty avoids this issue and keeps the accounting clear.

### 12.3 Insurance Fund

The liquidation fee is the insurance fund's income. If the account has negative equity after all positions are closed, the insurance fund absorbs what it can. Any remaining deficit is unrecoverable debt (account marked `BANKRUPT`, collateral clamped to zero).

### 12.4 What Production Systems Do Differently

- **Liquidation orders on the book:** Positions are submitted as orders rather than closed at mark.
- **Auto-deleveraging (ADL):** When the insurance fund is depleted, profitable opposing traders are forcibly reduced.
- **Partial clip within a single market:** Close only enough notional to restore the account, using a calculated minimum amount plus a safety buffer.
- **Bankruptcy price:** The price at which equity hits exactly zero, providing a floor for liquidation order pricing.

---

## 13. Replay Architecture

The replay engine is a pure reducer:

```
state_(n+1) = reduce(state_n, event_n)
```

Given identical initial state, market configs, event sequence, and precision rules, the output state is guaranteed identical — verified by SHA-256 hash comparison.

### 13.1 Side-Effect Separation

The engine only makes *decisions*. It does not send external orders, call APIs, or mutate external state. This means replay cannot trigger real-world side effects. Following the gateway pattern described by Fowler (2005), any interaction with external systems would be wrapped in a gateway that can be disabled during replay.

### 13.2 What Is and Is Not Part of the Canonical State

| Included in state hash | Not included |
|---|---|
| Account collateral, positions, status | Event log itself |
| Position size, entry price, last_funding_index | Computed metrics (equity, IM, MM) |
| Market cumulative_funding_index | Timestamps |
| Mark prices | |
| Insurance fund balance | |

Computed metrics are derived from the canonical state and need not be stored. Two runs with the same canonical state will always compute the same equity, margin, and liquidation decisions.

---

## 14. Demo Scenarios

### Scenario 1: Healthy → Liquidatable

Alice deposits 10,000 USDC. Opens 1.5 BTC long @ $50,000 (notional $75,000, IM $7,500) and 2.0 ETH long @ $3,000 (notional $6,000, IM $600). Total IM $8,100, equity $9,960 after fees — healthy.

After a market crash (BTC → $44,000, ETH → $2,200), unrealised PnL reaches −$10,600, pushing equity to −$648. Since equity < MM ($3,520), the account is liquidated. BTC is closed first (higher MM contribution), then ETH. The account ends as BANKRUPT.

### Scenario 2: Trade Rejected

After opening positions, Alice attempts to buy 0.5 more BTC. Post-trade simulation: IM would be $10,600 against equity $9,940 → rejected.

### Scenario 3: Deterministic Replay

Same event log replayed on a fresh engine → identical SHA-256 state hashes.

---

## 15. Assumptions

The following assumptions are made explicitly. Each narrows the problem scope to keep the engine minimal while remaining logically consistent.

| # | Assumption | Why It Matters |
|---|---|---|
| A1 | All contracts are **linear, USDC-settled perpetuals**. No inverse contracts. | Inverse contracts compute PnL in the base asset (e.g., BTC), which changes the margin formula. Linear USDC perps keep PnL and collateral in the same unit. |
| A2 | **Single collateral currency (USDC)**. No multi-asset collateral. | Eliminates FX conversion rates, haircut schedules, and collateral priority rules. |
| A3 | **Mark price comes from events**, not from an external oracle feed. | The engine never calls an external API. All market data arrives as `MarkPriceEvent`s in the event log, making replay self-contained. |
| A4 | **Funding rate comes from events**, not computed internally. | The engine does not calculate the funding rate (which would require order book imbalance data). It receives the rate as a `FundingUpdateEvent`. |
| A5 | **No order book**. Trades are submitted as `TradeRequest` at a specific price and are either accepted or rejected atomically. | There are no partial fills, no limit orders, no maker/taker distinction beyond a flat fee rate. |
| A6 | **Flat margin fractions per market** (not tiered by position size). | A single IMF and MMF per market. Real exchanges scale margin requirements upward for larger positions. |
| A7 | **No position limits** per account or per market. | The only constraint on position size is available margin. |
| A8 | **Liquidation is triggered by an explicit event**, not implicitly after every price update. | A separate process (or the demo script) is responsible for emitting `LiquidationEvent`s. This keeps the event log self-contained. |
| A9 | **Insurance fund starts at zero** and is only funded by liquidation fees within the simulation. | No pre-seeded insurance fund balance. |

---

## 16. Key Architectural Tradeoffs

These are deliberate choices where a reasonable alternative exists. Each is a tradeoff, not a simplification.

### 16.1 `TradeRequest` (combined) vs separate `TradeRequest` + `TradeFill`

**Chosen:** `TradeRequest` performs the risk check and, if passed, applies the fill atomically.

**Alternative:** Separate request (risk decision) and fill (state mutation) events, as in production systems where the matching engine and risk engine are different processes.

**Tradeoff:** The combined approach is simpler and sufficient for this engine (no matching engine exists). But it cannot model partial fills, multiple fill prices, or "matched but not yet confirmed" states. §17.2 lists this as the #1 production priority.

### 16.2 `margin_health = equity − MM` vs `margin_ratio = MM / equity`

**Chosen:** Subtraction-based health metric.

**Alternative:** Ratio-based metric (common in exchange UIs, e.g., "margin ratio 85%").

**Tradeoff:** A ratio is more intuitive for traders but is mathematically undefined when equity = 0 and inverts sign when equity < 0, creating edge cases in the liquidation trigger. Subtraction is always well-defined: `margin_health < 0` means liquidatable, regardless of the sign of equity.

### 16.3 Additive margin vs portfolio margin (SPAN / scenario-based)

**Chosen:** Sum margin requirements independently across markets.

**Alternative:** CME SPAN evaluates portfolios under stress scenarios; correlated positions get lower margin.

**Tradeoff:** Additive margin is conservative (over-margins hedged portfolios) but is deterministic without scenario calibration, simpler to audit, and what most crypto perpetual venues use as their baseline. dYdX, Drift, and Hyperliquid all use account-level IM/MM summation as their core model (though each adds tiered scaling on top).

### 16.4 Mark-price liquidation + explicit fee vs penalty-price liquidation

**Chosen:** Close positions at mark price; charge a separate liquidation fee.

**Alternative:** Close at a penalty-adjusted price (e.g., mark × 0.995 for longs).

**Tradeoff:** Penalty pricing creates a double-penalty problem when combined with an explicit fee — equity drops faster than maintenance margin, making partial liquidation mathematically unable to restore account health. A single explicit fee keeps the accounting transparent and allows partial liquidation to actually work.

### 16.5 Lazy funding settlement vs eager settlement

**Chosen:** Cumulative funding index per market; positions settle lazily on mutation.

**Alternative:** Iterate all accounts on every funding tick and settle immediately.

**Tradeoff:** Lazy settlement is O(1) per funding event vs O(accounts). The cost is complexity in ensuring read-only queries don't mutate state (§9.2). The canonical state representation must be defined clearly (§5.3) — this engine uses the lazy (unsettled) form as canonical.

### 16.6 Full position close per market vs partial clip

**Chosen:** Liquidation closes an entire position in one market before moving to the next.

**Alternative:** Compute the minimum notional to close to restore above maintenance + safety buffer.

**Tradeoff:** Full-position close is simpler and fully deterministic. Partial clip requires defining a minimum step size, a safety buffer formula, and handling rounding — all of which add implementation complexity without changing the fundamental liquidation logic.

---

## 17. Simplifications & What Is Not Implemented

### 17.1 What I Simplified

| Simplification | Rationale | Production Approach |
|---|---|---|
| Single collateral (USDC) | Avoids FX and haircuts | Multi-asset collateral with per-asset haircuts |
| Linear USDC perps only | Inverse contracts complicate PnL | Support both |
| Flat margin fraction per market | Simple and sufficient | Tiered by position size (Binance, dYdX both tier IM by notional) |
| Full position close per market | Avoids clip-size complexity | Partial close: minimum notional to restore above MM + safety buffer |
| No order margin | Only market-order fills | `locked_collateral` field for pending limit orders |
| Full UPNL as collateral | Simplicity | Haircut unrealised profits (e.g., 80% credit) to prevent cascade liquidation |
| No config versioning | Params are static | Config changes recorded as events for replayable parameter history |
| In-memory only | No persistence | Durable event log (Kafka / append-only DB) + periodic snapshots |
| Single-threaded | Correctness first | Core logic single-threaded; I/O layer parallelised (LMAX Disruptor) |
| No ADL | Scope | Auto-deleveraging when insurance fund is depleted |

### 17.2 What I Would Prioritise Next

1. **TradeRequest / TradeFill separation** — Essential for production where matching and risk are separate systems.
2. **Tiered margin** — Position-size-dependent rates reflecting real liquidation impact.
3. **UPNL haircut on IM calculation** — Prevents volatility-induced cascading liquidations.
4. **Order margin (locked collateral)** — Limit orders must reserve margin before matching.
5. **Snapshots** — Periodic state checkpoints for fast recovery without replaying from genesis.
6. **ADL mechanism** — Auto-deleveraging when the insurance fund is depleted.

### 17.3 Why This Design Fits a Risk Manager Role

The core questions are risk questions:

- **What risk do we accept?** → Margin model (§7)
- **When do we refuse new risk?** → Pre-trade check (§8)
- **When do we force-close risk?** → Liquidation (§12)
- **Can we audit every decision?** → Deterministic replay (§13)

---

## 18. References

1. **Martin Fowler, "The LMAX Architecture"** (2011)  
   https://martinfowler.com/articles/lmax.html  
   Event-sourced, single-threaded Business Logic Processor. Directly inspired the replay-based design.

2. **Martin Fowler, "Event Sourcing"** (2005)  
   https://martinfowler.com/eaaDev/EventSourcing.html  
   Foundational event sourcing pattern. Gateway pattern for side-effect separation during replay.

3. **dYdX Documentation — Margining**  
   https://docs.dydx.xyz/concepts/trading/margin  
   IMF/MMF definitions, account-level margin aggregation, equity-based trade admissibility.

4. **dYdX Help Center — Liquidations on dYdX Chain**  
   https://help.dydx.trade/en/articles/166991-liquidations-on-dydx-chain  
   Liquidation penalties, insurance fund collection, partial/full liquidation.

5. **Deribit — Liquidations**  
   https://support.deribit.com/hc/en-us/articles/25944769313309-Liquidations  
   Cross-margin liquidation approach: positions with highest maintenance margin are liquidated first.

6. **Drift Protocol — Margin Requirements**  
   https://docs.drift.trade/protocol/trading/margin  
   Margin ratios, `imfFactor`, maintenance margin framework.

7. **Hyperliquid — Margining**  
   https://hyperliquid.gitbook.io/hyperliquid-docs/trading/margining  
   Margin tiers and tiered leverage formula.

8. **CME Group — SPAN Margin**  
   https://www.cmegroup.com/clearing/risk-management/span-overview.html  
   Scenario-based portfolio margin methodology. Referenced as comparison point.

9. **Python Documentation — `decimal` module**  
   https://docs.python.org/3/library/decimal.html  
   Exact decimal arithmetic with controllable rounding for financial computation.

---

## AI Usage Disclosure

Multiple AI assistants (Claude/Anthropic, Gemini/Google, GPT/OpenAI, Perplexity) were used as research and design aids:

- **Architecture exploration**: Event-sourcing patterns, cumulative-funding-index vs naive-iteration, partial vs full liquidation.
- **Design review**: AI-generated drafts were cross-reviewed by other AI systems. Critical feedback (liquidation double-penalty issue, margin-ratio division-by-zero, read-only mutation hazard) was incorporated.
- **Code scaffolding**: Boilerplate (dataclasses, event definitions). All domain logic was reviewed and validated by hand.
- **Reference verification**: All cited references were confirmed to exist and checked against source content.
