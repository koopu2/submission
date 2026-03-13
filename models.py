"""
Data models for the cross-margin perpetual risk engine.

All monetary values use Python's `decimal.Decimal` to guarantee deterministic
arithmetic.  We fix the decimal context once at import time so every module
shares the same rounding rule and precision.

Key design choices incorporated from multiple design reviews:
  - Cumulative funding index per market (lazy settlement, avoids O(N) account scan)
  - Three-state account lifecycle: ACTIVE → LIQUIDATING → BANKRUPT
  - Fee rate support on trade fills
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, getcontext, ROUND_HALF_EVEN
from enum import Enum

# ---------------------------------------------------------------------------
# Global decimal context – set once, used everywhere
# ---------------------------------------------------------------------------
getcontext().prec = 28                    # 28 significant digits
getcontext().rounding = ROUND_HALF_EVEN   # banker's rounding – minimises bias

ZERO = Decimal("0")
ONE  = Decimal("1")

# Quantization scales (explicit rounding after every operation)
PRICE_SCALE = Decimal("0.00000001")     # 8 decimal places
QTY_SCALE   = Decimal("0.00000001")
USDC_SCALE  = Decimal("0.000001")       # 6 decimal places (USDC precision)
RATE_SCALE  = Decimal("0.0000000001")   # 10 decimal places for funding rates


# ---------------------------------------------------------------------------
# Account status
# ---------------------------------------------------------------------------
class AccountStatus(Enum):
    ACTIVE      = "ACTIVE"
    LIQUIDATING = "LIQUIDATING"
    BANKRUPT    = "BANKRUPT"


# ---------------------------------------------------------------------------
# Market configuration (per-perp)
# ---------------------------------------------------------------------------
@dataclass
class MarketConfig:
    """Static + dynamic parameters for a single perpetual market."""
    symbol: str
    tick_size: Decimal = Decimal("0.01")
    lot_size: Decimal  = Decimal("0.001")

    # Margin fractions
    initial_margin_fraction: Decimal    = Decimal("0.10")   # 10% → 10× max leverage
    maintenance_margin_fraction: Decimal = Decimal("0.05")  # 5%

    # Fee and liquidation parameters
    taker_fee_rate: Decimal        = Decimal("0.0005")      # 5 bps
    liquidation_fee_rate: Decimal  = Decimal("0.01")        # 100 bps (sole penalty)

    # Cumulative funding index – updated on each FundingUpdate event
    # Positions record their last_funding_index to compute owed funding lazily
    cumulative_funding_index: Decimal = ZERO


# ---------------------------------------------------------------------------
# Position
# ---------------------------------------------------------------------------
@dataclass
class Position:
    """A single perp position inside an account."""
    symbol: str
    size: Decimal            = ZERO   # positive = long, negative = short
    entry_price: Decimal     = ZERO   # average entry (weighted)
    last_funding_index: Decimal = ZERO  # snapshot of market's cumulative_funding_index

    @property
    def is_open(self) -> bool:
        return self.size != ZERO

    def notional(self, mark_price: Decimal) -> Decimal:
        return abs(self.size) * mark_price

    def unrealised_pnl(self, mark_price: Decimal) -> Decimal:
        return self.size * (mark_price - self.entry_price)

    def pending_funding(self, current_funding_index: Decimal) -> Decimal:
        """
        Funding owed since last settlement.

        Convention: positive rate => longs pay shorts.
        funding_payment = size × (current_index - last_index)
        For longs (size > 0), positive delta => negative PnL (they pay).
        So: funding_pnl = -payment = -(size × delta)
        """
        delta = current_funding_index - self.last_funding_index
        return -(self.size * delta)

    def settle_funding(self, current_funding_index: Decimal) -> Decimal:
        """Settle funding and return cashflow to add to collateral."""
        cashflow = self.pending_funding(current_funding_index)
        self.last_funding_index = current_funding_index
        return cashflow

    def update_entry(self, fill_size: Decimal, fill_price: Decimal) -> Decimal:
        """
        Adjust average entry after a fill.  Returns realised PnL on the
        closing portion (if any).
        """
        realised_pnl = ZERO

        if self.size == ZERO:
            self.size = fill_size
            self.entry_price = fill_price
            return realised_pnl

        same_direction = (self.size > ZERO and fill_size > ZERO) or \
                         (self.size < ZERO and fill_size < ZERO)

        if same_direction:
            total = self.size + fill_size
            self.entry_price = (
                (abs(self.size) * self.entry_price + abs(fill_size) * fill_price)
                / abs(total)
            ).quantize(PRICE_SCALE, rounding=ROUND_HALF_EVEN)
            self.size = total
        else:
            # Reducing / flipping
            closed_qty = min(abs(self.size), abs(fill_size))
            direction = ONE if self.size > ZERO else -ONE
            realised_pnl = direction * closed_qty * (fill_price - self.entry_price)

            new_size = self.size + fill_size
            if new_size != ZERO and (
                (self.size > ZERO and new_size < ZERO) or
                (self.size < ZERO and new_size > ZERO)
            ):
                # Flipped – remainder gets fill price as new entry
                self.entry_price = fill_price
            # If partial close (no flip), entry stays the same

            self.size = new_size

        if self.size == ZERO:
            self.entry_price = ZERO

        return realised_pnl


# ---------------------------------------------------------------------------
# Account (portfolio)
# ---------------------------------------------------------------------------
@dataclass
class Account:
    account_id: str
    collateral: Decimal = ZERO
    positions: dict[str, Position] = field(default_factory=dict)
    status: AccountStatus = AccountStatus.ACTIVE

    def get_or_create_position(self, symbol: str, funding_index: Decimal = ZERO) -> Position:
        if symbol not in self.positions:
            self.positions[symbol] = Position(
                symbol=symbol, last_funding_index=funding_index
            )
        return self.positions[symbol]

    def clean_closed_positions(self) -> None:
        self.positions = {s: p for s, p in self.positions.items() if p.is_open}

    def snapshot(self) -> dict:
        return {
            "account_id": self.account_id,
            "collateral": str(self.collateral),
            "status": self.status.value,
            "positions": {
                sym: {
                    "size": str(p.size),
                    "entry_price": str(p.entry_price),
                    "last_funding_index": str(p.last_funding_index),
                }
                for sym, p in sorted(self.positions.items())
                if p.is_open
            },
        }
