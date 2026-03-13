"""
Event definitions for the cross-margin risk engine.

Design note (from GPT Pro review): We model trade *requests* as input events
rather than confirmed fills.  The engine deterministically accepts or rejects
each request.  This means replay of the same request log reproduces the same
accept/reject decisions — stronger auditability than logging fills only.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum, auto


class EventType(Enum):
    DEPOSIT          = auto()
    WITHDRAWAL       = auto()
    TRADE_REQUEST    = auto()   # request, not confirmed fill
    MARK_PRICE       = auto()
    FUNDING_UPDATE   = auto()
    LIQUIDATION      = auto()


@dataclass(frozen=True)
class Event:
    sequence: int
    event_type: EventType
    timestamp_ms: int


@dataclass(frozen=True)
class DepositEvent(Event):
    account_id: str
    amount: Decimal


@dataclass(frozen=True)
class WithdrawalEvent(Event):
    account_id: str
    amount: Decimal


@dataclass(frozen=True)
class TradeRequestEvent(Event):
    """
    A trade request.  The engine will simulate post-trade state and
    accept or reject deterministically.
    """
    account_id: str
    symbol: str
    size: Decimal       # positive = buy, negative = sell
    price: Decimal


@dataclass(frozen=True)
class MarkPriceEvent(Event):
    symbol: str
    price: Decimal


@dataclass(frozen=True)
class FundingUpdateEvent(Event):
    """
    Funding rate for the period.  Engine computes:
        delta_index = mark_price × funding_rate
    and adds it to the market's cumulative_funding_index.

    Positive rate => longs pay shorts.
    """
    symbol: str
    rate: Decimal


@dataclass(frozen=True)
class LiquidationEvent(Event):
    """Trigger a liquidation check on an account."""
    account_id: str
