"""
Cross-Margin Perpetual Risk Engine (v2 — unified design)
=========================================================
Synthesises the best approaches from four independent design reviews:

  - Event-sourced, pure state-machine architecture (LMAX-inspired)
  - Cumulative funding index for O(1) funding settlement (GPT Pro design)
  - Partial liquidation ranked by maintenance-margin contribution (Deribit-inspired)
  - Penalty-adjusted liquidation execution price + insurance fund
  - Fee accounting on trade fills
  - Three-state account lifecycle: ACTIVE → LIQUIDATING → BANKRUPT
"""

from __future__ import annotations

import json
import hashlib
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN

from models import (
    Account, AccountStatus, MarketConfig, Position,
    ZERO, ONE, PRICE_SCALE, USDC_SCALE,
)
from events import (
    Event, EventType,
    DepositEvent, WithdrawalEvent, TradeRequestEvent,
    MarkPriceEvent, FundingUpdateEvent, LiquidationEvent,
)


# ---------------------------------------------------------------------------
# Risk metrics
# ---------------------------------------------------------------------------
@dataclass
class PortfolioRisk:
    account_id: str
    collateral: Decimal
    total_unrealised_pnl: Decimal
    total_pending_funding: Decimal
    equity: Decimal
    total_initial_margin: Decimal
    total_maintenance_margin: Decimal
    margin_health: Decimal         # equity − MM  (< 0 ⇒ liquidatable)
    free_collateral: Decimal       # equity − IM
    is_liquidatable: bool

    def to_dict(self) -> dict:
        return {k: str(v) if isinstance(v, Decimal) else v
                for k, v in self.__dict__.items()}


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------
class RiskEngine:
    def __init__(self) -> None:
        self.accounts: dict[str, Account] = {}
        self.markets: dict[str, MarketConfig] = {}
        self.mark_prices: dict[str, Decimal] = {}
        self.insurance_fund: Decimal = ZERO

        self.event_log: list[Event] = []
        self.last_sequence: int = -1

    # ---- Market registration ----
    def register_market(self, config: MarketConfig) -> None:
        self.markets[config.symbol] = config
        self.mark_prices.setdefault(config.symbol, ZERO)

    # ---- Account helpers ----
    def _get_or_create_account(self, account_id: str) -> Account:
        if account_id not in self.accounts:
            self.accounts[account_id] = Account(account_id=account_id)
        return self.accounts[account_id]

    # -------------------------------------------------------------------
    # Funding settlement (lazy, per-position)
    # -------------------------------------------------------------------
    def _settle_funding_for_position(self, acct: Account, symbol: str) -> None:
        """
        Settle any pending funding for a single position before mutating it.
        Uses the cumulative funding index model: the position records the
        index at which it was last settled; the market tracks the global index.
        Settlement is O(1) per position, not O(accounts).
        """
        pos = acct.positions.get(symbol)
        if pos is None or not pos.is_open:
            return
        mkt = self.markets[symbol]
        cashflow = pos.settle_funding(mkt.cumulative_funding_index)
        acct.collateral += cashflow

    # -------------------------------------------------------------------
    # Risk computation (pure — no side effects on real state)
    # -------------------------------------------------------------------
    def compute_risk(self, account_id: str) -> PortfolioRisk:
        acct = self.accounts.get(account_id)
        if acct is None:
            return PortfolioRisk(
                account_id=account_id, collateral=ZERO,
                total_unrealised_pnl=ZERO, total_pending_funding=ZERO,
                equity=ZERO, total_initial_margin=ZERO,
                total_maintenance_margin=ZERO, margin_ratio=ZERO,
                free_collateral=ZERO, is_liquidatable=False,
            )

        total_upnl = ZERO
        total_funding = ZERO
        total_im = ZERO
        total_mm = ZERO

        for symbol in sorted(acct.positions.keys()):
            pos = acct.positions[symbol]
            if not pos.is_open:
                continue
            mark = self.mark_prices.get(symbol, ZERO)
            mkt = self.markets[symbol]

            total_upnl += pos.unrealised_pnl(mark)
            total_funding += pos.pending_funding(mkt.cumulative_funding_index)
            notional = pos.notional(mark)
            total_im += notional * mkt.initial_margin_fraction
            total_mm += notional * mkt.maintenance_margin_fraction

        equity = acct.collateral + total_upnl + total_funding

        margin_health = equity - total_mm   # < 0 means liquidatable
        is_liquidatable = total_mm > ZERO and equity < total_mm

        return PortfolioRisk(
            account_id=account_id,
            collateral=acct.collateral,
            total_unrealised_pnl=total_upnl,
            total_pending_funding=total_funding,
            equity=equity,
            total_initial_margin=total_im,
            total_maintenance_margin=total_mm,
            margin_health=margin_health,
            free_collateral=equity - total_im,
            is_liquidatable=is_liquidatable,
        )

    # -------------------------------------------------------------------
    # Pre-trade risk check (simulate post-trade state)
    # -------------------------------------------------------------------
    def check_trade(self, account_id: str, symbol: str,
                    size: Decimal, price: Decimal) -> tuple[bool, str]:
        acct = self.accounts.get(account_id)
        if acct is None:
            return False, "account does not exist"
        if acct.status != AccountStatus.ACTIVE:
            return False, f"account status is {acct.status.value}"
        if symbol not in self.markets:
            return False, f"unknown market {symbol}"

        mkt = self.markets[symbol]
        mark = self.mark_prices.get(symbol, price)

        # Simulate: clone positions, settle funding, apply fill + fee
        sim_collateral = acct.collateral
        sim_positions: dict[str, Position] = {}
        for sym in sorted(acct.positions.keys()):
            p = acct.positions[sym]
            sim_positions[sym] = Position(
                symbol=p.symbol, size=p.size,
                entry_price=p.entry_price,
                last_funding_index=p.last_funding_index,
            )

        # Settle funding for the touched market in simulation
        if symbol in sim_positions and sim_positions[symbol].is_open:
            cashflow = sim_positions[symbol].settle_funding(
                mkt.cumulative_funding_index)
            sim_collateral += cashflow

        if symbol not in sim_positions:
            sim_positions[symbol] = Position(
                symbol=symbol,
                last_funding_index=mkt.cumulative_funding_index,
            )

        # Fee
        fee = abs(size * price) * mkt.taker_fee_rate
        sim_collateral -= fee

        # Fill
        realised = sim_positions[symbol].update_entry(size, price)
        sim_collateral += realised

        # Recompute risk
        total_im = ZERO
        total_upnl = ZERO
        total_pending = ZERO
        for sym in sorted(sim_positions.keys()):
            pos = sim_positions[sym]
            if not pos.is_open:
                continue
            m = self.mark_prices.get(sym, ZERO)
            mc = self.markets[sym]
            total_upnl += pos.unrealised_pnl(m)
            total_pending += pos.pending_funding(mc.cumulative_funding_index)
            total_im += pos.notional(m) * mc.initial_margin_fraction

        equity = sim_collateral + total_upnl + total_pending
        free = equity - total_im

        if free < ZERO:
            return False, (
                f"insufficient margin: post-trade equity={equity}, "
                f"IM={total_im}, free={free}"
            )
        return True, "ok"

    # -------------------------------------------------------------------
    # Event processing
    # -------------------------------------------------------------------
    def process_event(self, event: Event) -> dict:
        if event.sequence != self.last_sequence + 1:
            raise RuntimeError(
                f"Sequence gap: expected {self.last_sequence + 1}, "
                f"got {event.sequence}"
            )
        self.last_sequence = event.sequence
        self.event_log.append(event)

        handler = {
            EventType.DEPOSIT:       self._handle_deposit,
            EventType.WITHDRAWAL:    self._handle_withdrawal,
            EventType.TRADE_REQUEST: self._handle_trade_request,
            EventType.MARK_PRICE:    self._handle_mark_price,
            EventType.FUNDING_UPDATE: self._handle_funding_update,
            EventType.LIQUIDATION:   self._handle_liquidation,
        }.get(event.event_type)

        if handler is None:
            return {"ok": False, "detail": f"unknown event type {event.event_type}"}
        return handler(event)

    # ---- Handlers ----

    def _handle_deposit(self, e: DepositEvent) -> dict:
        acct = self._get_or_create_account(e.account_id)
        acct.collateral += e.amount
        return {"ok": True, "detail": f"deposited {e.amount}",
                "collateral": str(acct.collateral)}

    def _handle_withdrawal(self, e: WithdrawalEvent) -> dict:
        acct = self._get_or_create_account(e.account_id)
        risk = self.compute_risk(e.account_id)
        if risk.free_collateral < e.amount:
            return {"ok": False, "detail": "insufficient free collateral"}
        acct.collateral -= e.amount
        return {"ok": True, "detail": f"withdrew {e.amount}"}

    def _handle_trade_request(self, e: TradeRequestEvent) -> dict:
        allowed, reason = self.check_trade(
            e.account_id, e.symbol, e.size, e.price)
        if not allowed:
            return {"ok": False, "detail": reason}

        acct = self._get_or_create_account(e.account_id)
        mkt = self.markets[e.symbol]

        # Settle funding before mutating position
        self._settle_funding_for_position(acct, e.symbol)

        pos = acct.get_or_create_position(
            e.symbol, mkt.cumulative_funding_index)

        # Apply fee
        fee = abs(e.size * e.price) * mkt.taker_fee_rate
        acct.collateral -= fee

        # Apply fill
        realised = pos.update_entry(e.size, e.price)
        acct.collateral += realised

        # Clean up
        acct.clean_closed_positions()

        return {"ok": True, "detail": f"filled {e.size} {e.symbol} @ {e.price}",
                "fee": str(fee)}

    def _handle_mark_price(self, e: MarkPriceEvent) -> dict:
        self.mark_prices[e.symbol] = e.price
        return {"ok": True, "detail": f"{e.symbol} mark -> {e.price}"}

    def _handle_funding_update(self, e: FundingUpdateEvent) -> dict:
        """
        Update the cumulative funding index for the market.

        We do NOT iterate over all accounts here.  Instead we update a single
        index.  Individual positions settle lazily when they are next *mutated*
        (trade fill or liquidation).  Read-only risk queries compute
        pending_funding without mutating state — this preserves the pure
        state-machine property required for deterministic replay.

        delta_index = mark_price × rate
        cumulative_funding_index += delta_index
        """
        mkt = self.markets.get(e.symbol)
        if mkt is None:
            return {"ok": False, "detail": f"unknown market {e.symbol}"}

        mark = self.mark_prices.get(e.symbol, ZERO)
        delta = mark * e.rate
        mkt.cumulative_funding_index += delta

        return {"ok": True,
                "detail": f"funding {e.symbol} rate={e.rate}, delta_index={delta}",
                "cumulative_index": str(mkt.cumulative_funding_index)}

    def _handle_liquidation(self, e: LiquidationEvent) -> dict:
        """
        Partial liquidation ranked by maintenance margin contribution.

        Algorithm (fully specified for determinism):
          1. Rank positions by (MM contribution DESC, symbol ASC) for
             a complete deterministic tie-breaker.
          2. Close each position entirely at mark price.
             (Partial position closing within a single market is not
             implemented — the minimum clip is the full position.)
          3. Charge a liquidation fee (notional × liquidation_fee_rate)
             which is deducted from the account and sent to the insurance fund.
          4. After each position close, re-check: if equity ≥ MM, stop.
             Otherwise continue to the next position.

        The liquidation engine "takes over" the position at mark price.
        The liquidation fee is the sole penalty — there is no additional
        slippage/penalty-adjusted execution price.  This avoids the
        double-penalty problem where penalty price + explicit fee would
        both reduce equity, making recovery impossible.
        """
        acct = self.accounts.get(e.account_id)
        if acct is None:
            return {"ok": False, "detail": "account not found"}

        risk = self.compute_risk(e.account_id)
        if not risk.is_liquidatable:
            return {"ok": False, "detail": "not liquidatable",
                    "margin_health": str(risk.margin_health)}

        acct.status = AccountStatus.LIQUIDATING
        closed = []

        # Step 1: Rank by (MM contribution DESC, symbol ASC) — deterministic tie-breaker
        ranked = []
        for symbol in sorted(acct.positions.keys()):
            pos = acct.positions[symbol]
            if not pos.is_open:
                continue
            mark = self.mark_prices[symbol]
            mkt = self.markets[symbol]
            mm_contribution = pos.notional(mark) * mkt.maintenance_margin_fraction
            ranked.append((mm_contribution, symbol))
        ranked.sort(key=lambda x: (-x[0], x[1]))  # desc MM, asc symbol

        for _, symbol in ranked:
            pos = acct.positions[symbol]
            if not pos.is_open:
                continue
            mark = self.mark_prices[symbol]
            mkt = self.markets[symbol]

            # Settle pending funding before closing
            self._settle_funding_for_position(acct, symbol)

            # Step 2: Close at mark price (engine takes over the position)
            pnl = pos.unrealised_pnl(mark)

            # Step 3: Liquidation fee → insurance fund
            liq_fee = pos.notional(mark) * mkt.liquidation_fee_rate
            acct.collateral += pnl - liq_fee
            self.insurance_fund += liq_fee

            closed.append({
                "symbol": symbol,
                "size": str(pos.size),
                "mark_price": str(mark),
                "pnl": str(pnl),
                "liq_fee": str(liq_fee),
            })

            pos.size = ZERO
            pos.entry_price = ZERO

            # Step 4: Re-check — stop if account restored above maintenance
            acct.clean_closed_positions()
            check = self.compute_risk(e.account_id)
            if not check.is_liquidatable:
                break  # Partial liquidation sufficient

        acct.clean_closed_positions()

        # Final status
        if acct.collateral < ZERO:
            deficit = -acct.collateral
            # Insurance fund absorbs if possible
            absorbed = min(self.insurance_fund, deficit)
            self.insurance_fund -= absorbed
            acct.collateral += absorbed
            if acct.collateral < ZERO:
                acct.status = AccountStatus.BANKRUPT
                acct.collateral = ZERO  # unrecoverable debt
            else:
                acct.status = AccountStatus.ACTIVE
        else:
            acct.status = AccountStatus.ACTIVE

        return {
            "ok": True,
            "detail": "liquidation executed",
            "closed": closed,
            "remaining_collateral": str(acct.collateral),
            "insurance_fund": str(self.insurance_fund),
            "account_status": acct.status.value,
        }

    # -------------------------------------------------------------------
    # State hashing (determinism verification)
    # -------------------------------------------------------------------
    def state_hash(self) -> str:
        state = {
            "last_sequence": self.last_sequence,
            "mark_prices": {k: str(v) for k, v in sorted(self.mark_prices.items())},
            "markets": {
                k: str(m.cumulative_funding_index)
                for k, m in sorted(self.markets.items())
            },
            "insurance_fund": str(self.insurance_fund),
            "accounts": {
                aid: self.accounts[aid].snapshot()
                for aid in sorted(self.accounts.keys())
            },
        }
        blob = json.dumps(state, sort_keys=True, ensure_ascii=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def full_state_snapshot(self) -> dict:
        return {
            "last_sequence": self.last_sequence,
            "mark_prices": {k: str(v) for k, v in sorted(self.mark_prices.items())},
            "funding_indices": {
                k: str(m.cumulative_funding_index)
                for k, m in sorted(self.markets.items())
            },
            "insurance_fund": str(self.insurance_fund),
            "accounts": {
                aid: self.accounts[aid].snapshot()
                for aid in sorted(self.accounts.keys())
            },
        }
