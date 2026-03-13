#!/usr/bin/env python3
"""
Demo: Cross-Margin Perpetual Risk Engine (v2)
==============================================
Three scenarios:
  1. Healthy portfolio → partial liquidation after crash
  2. Trade rejected due to portfolio-level margin constraints
  3. Deterministic replay (same log → identical state hash)

Run:  python demo.py
"""

import json
from decimal import Decimal

from models import MarketConfig, AccountStatus
from events import (
    EventType,
    DepositEvent, WithdrawalEvent, TradeRequestEvent,
    MarkPriceEvent, FundingUpdateEvent, LiquidationEvent,
)
from engine import RiskEngine

D = Decimal


def sep(title: str) -> None:
    print(f"\n{'='*72}")
    print(f"  {title}")
    print(f"{'='*72}\n")


def show_risk(engine: RiskEngine, account_id: str, label: str = "") -> None:
    risk = engine.compute_risk(account_id)
    tag = f" [{label}]" if label else ""
    print(f"  --- Risk: {account_id}{tag} ---")
    print(f"    collateral          : {risk.collateral}")
    print(f"    unrealised PnL      : {risk.total_unrealised_pnl}")
    print(f"    pending funding     : {risk.total_pending_funding}")
    print(f"    equity              : {risk.equity}")
    print(f"    initial margin (IM) : {risk.total_initial_margin}")
    print(f"    maint. margin (MM)  : {risk.total_maintenance_margin}")
    print(f"    margin health       : {risk.margin_health}")
    print(f"    free collateral     : {risk.free_collateral}")
    print(f"    liquidatable        : {risk.is_liquidatable}")
    print()


def build_event_log() -> list:
    """
    Scenario walkthrough:

    Alice deposits 10,000 USDC.
    Markets: BTC-PERP, ETH-PERP (both IMF=10%, MMF=5%).

    Opens:
      - 1.5 BTC long @ 50,000   → notional 75,000,  IM=7,500,  MM=3,750
      - 2.0 ETH long @ 3,000    → notional  6,000,  IM=  600,  MM=  300
      Total IM=8,100,  total MM=4,050.  Equity≈9,990 (after fees) → healthy.

    Funding tick: longs pay 0.01% on BTC.

    Rejected trade: +0.5 BTC → total BTC notional=100,000, total IM=10,600 > equity.

    Crash: BTC→44,000, ETH→2,200 → uPnL≈-10,600 → equity < 0 → LIQUIDATABLE.

    Liquidation: ranked by MM contribution, penalty pricing, insurance fund.
    """
    seq = 0
    ts = 1_700_000_000_000

    def evt(cls, **kw):
        nonlocal seq, ts
        e = cls(sequence=seq, timestamp_ms=ts, **kw)
        seq += 1; ts += 1000
        return e

    events = []

    # Setup
    events.append(evt(DepositEvent, event_type=EventType.DEPOSIT,
                      account_id="alice", amount=D("10000")))
    events.append(evt(MarkPriceEvent, event_type=EventType.MARK_PRICE,
                      symbol="BTC-PERP", price=D("50000")))
    events.append(evt(MarkPriceEvent, event_type=EventType.MARK_PRICE,
                      symbol="ETH-PERP", price=D("3000")))

    # Open positions (high leverage)
    events.append(evt(TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
                      account_id="alice", symbol="BTC-PERP",
                      size=D("1.5"), price=D("50000")))
    events.append(evt(TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
                      account_id="alice", symbol="ETH-PERP",
                      size=D("2.0"), price=D("3000")))

    # Funding tick
    events.append(evt(FundingUpdateEvent, event_type=EventType.FUNDING_UPDATE,
                      symbol="BTC-PERP", rate=D("0.0001")))

    # Rejected trade: +0.5 BTC would push total IM to ~10,600 > equity ~9,990
    events.append(evt(TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
                      account_id="alice", symbol="BTC-PERP",
                      size=D("0.5"), price=D("50000")))

    # Crash: BTC→44,000 (-12%), ETH→2,200 (-27%)
    events.append(evt(MarkPriceEvent, event_type=EventType.MARK_PRICE,
                      symbol="BTC-PERP", price=D("44000")))
    events.append(evt(MarkPriceEvent, event_type=EventType.MARK_PRICE,
                      symbol="ETH-PERP", price=D("2200")))

    # Liquidation check
    events.append(evt(LiquidationEvent, event_type=EventType.LIQUIDATION,
                      account_id="alice"))

    return events


def main():
    btc = MarketConfig(
        symbol="BTC-PERP",
        initial_margin_fraction=D("0.10"),      # 10% → 10× max leverage
        maintenance_margin_fraction=D("0.05"),   # 5%
        taker_fee_rate=D("0.0005"),              # 5 bps
        liquidation_fee_rate=D("0.01"),          # 100 bps (sole penalty)
    )
    eth = MarketConfig(
        symbol="ETH-PERP",
        initial_margin_fraction=D("0.10"),
        maintenance_margin_fraction=D("0.05"),
        taker_fee_rate=D("0.0005"),
        liquidation_fee_rate=D("0.01"),
    )

    event_log = build_event_log()

    # ==================================================================
    # Forward pass
    # ==================================================================
    sep("RUNNING EVENT LOG")

    engine = RiskEngine()
    engine.register_market(btc)
    engine.register_market(eth)

    for event in event_log:
        result = engine.process_event(event)
        seq = event.sequence

        if event.event_type == EventType.DEPOSIT:
            print(f"[{seq:>2}] DEPOSIT   : alice +{event.amount} USDC")
            print()

        elif event.event_type == EventType.MARK_PRICE:
            print(f"[{seq:>2}] MARK      : {event.symbol} -> ${event.price}")
            if event.symbol == "ETH-PERP":
                show_risk(engine, "alice", "current")

        elif event.event_type == EventType.TRADE_REQUEST:
            direction = "BUY" if event.size > 0 else "SELL"
            print(f"[{seq:>2}] TRADE REQ : {direction} {abs(event.size)} "
                  f"{event.symbol} @ ${event.price}")
            if result["ok"]:
                print(f"       -> ACCEPTED (fee: {result.get('fee', '0')})")
                show_risk(engine, "alice", "post-trade")
            else:
                print(f"       -> *** REJECTED ***: {result['detail']}")
                show_risk(engine, "alice", "unchanged")

        elif event.event_type == EventType.FUNDING_UPDATE:
            print(f"[{seq:>2}] FUNDING   : {event.symbol} rate={event.rate}")
            print(f"       cumulative index: "
                  f"{result.get('cumulative_index', 'n/a')}")
            show_risk(engine, "alice", "post-funding")

        elif event.event_type == EventType.LIQUIDATION:
            print(f"[{seq:>2}] LIQUIDATION CHECK: alice")
            if result["ok"]:
                print(f"       -> LIQUIDATED ({len(result['closed'])} positions closed)")
                for cp in result["closed"]:
                    print(f"         {cp['symbol']}: size={cp['size']}, "
                          f"mark=${cp['mark_price']}, "
                          f"pnl={cp['pnl']}, fee={cp['liq_fee']}")
                print(f"       remaining: ${result['remaining_collateral']}")
                print(f"       insurance fund: ${result['insurance_fund']}")
                print(f"       account status: {result['account_status']}")
            else:
                print(f"       -> NOT liquidatable ({result['detail']})")
            show_risk(engine, "alice", "post-liquidation")

    hash_1 = engine.state_hash()
    state_1 = engine.full_state_snapshot()

    # ==================================================================
    # Deterministic replay
    # ==================================================================
    sep("DETERMINISTIC REPLAY VERIFICATION")

    # Re-register markets with fresh state (funding index back to 0)
    btc2 = MarketConfig(
        symbol="BTC-PERP",
        initial_margin_fraction=D("0.10"),
        maintenance_margin_fraction=D("0.05"),
        taker_fee_rate=D("0.0005"),
        liquidation_fee_rate=D("0.01"),
    )
    eth2 = MarketConfig(
        symbol="ETH-PERP",
        initial_margin_fraction=D("0.10"),
        maintenance_margin_fraction=D("0.05"),
        taker_fee_rate=D("0.0005"),
        liquidation_fee_rate=D("0.01"),
    )

    engine2 = RiskEngine()
    engine2.register_market(btc2)
    engine2.register_market(eth2)

    for event in event_log:
        engine2.process_event(event)

    hash_2 = engine2.state_hash()
    state_2 = engine2.full_state_snapshot()

    print(f"  Run 1 hash : {hash_1}")
    print(f"  Run 2 hash : {hash_2}")
    print(f"  Match      : {hash_1 == hash_2}")
    assert hash_1 == hash_2, "DETERMINISM VIOLATION — hashes differ!"
    assert state_1 == state_2, "DETERMINISM VIOLATION — states differ!"
    print(f"\n  Deterministic replay verified.\n")

    print("Final engine state:")
    print(json.dumps(state_1, indent=2))


if __name__ == "__main__":
    main()
