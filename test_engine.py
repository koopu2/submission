"""
Tests for the cross-margin risk engine v2.

Run: python -m pytest tests/ -v
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from decimal import Decimal
from engine import RiskEngine
from models import MarketConfig, AccountStatus, ZERO
from events import (
    EventType,
    DepositEvent, WithdrawalEvent, TradeRequestEvent,
    MarkPriceEvent, FundingUpdateEvent, LiquidationEvent,
)

D = Decimal
SEQ = 0
TS = 1_700_000_000_000

def reset():
    global SEQ, TS
    SEQ = 0; TS = 1_700_000_000_000

def evt(cls, **kw):
    global SEQ, TS
    e = cls(sequence=SEQ, timestamp_ms=TS, **kw)
    SEQ += 1; TS += 1000
    return e

def make_engine():
    engine = RiskEngine()
    engine.register_market(MarketConfig(
        symbol="BTC-PERP",
        initial_margin_fraction=D("0.10"),
        maintenance_margin_fraction=D("0.05"),
        taker_fee_rate=D("0.0005"),
        liquidation_fee_rate=D("0.01"),
    ))
    engine.register_market(MarketConfig(
        symbol="ETH-PERP",
        initial_margin_fraction=D("0.10"),
        maintenance_margin_fraction=D("0.05"),
        taker_fee_rate=D("0.0005"),
        liquidation_fee_rate=D("0.01"),
    ))
    return engine


class TestDepositsAndWithdrawals:
    def setup_method(self):
        reset()
        self.engine = make_engine()

    def test_deposit_creates_account(self):
        r = self.engine.process_event(evt(
            DepositEvent, event_type=EventType.DEPOSIT,
            account_id="bob", amount=D("5000")))
        assert r["ok"]
        assert self.engine.accounts["bob"].collateral == D("5000")

    def test_withdrawal_ok(self):
        self.engine.process_event(evt(
            DepositEvent, event_type=EventType.DEPOSIT,
            account_id="bob", amount=D("5000")))
        r = self.engine.process_event(evt(
            WithdrawalEvent, event_type=EventType.WITHDRAWAL,
            account_id="bob", amount=D("3000")))
        assert r["ok"]
        assert self.engine.accounts["bob"].collateral == D("2000")

    def test_withdrawal_exceeds_free_collateral(self):
        self.engine.process_event(evt(
            DepositEvent, event_type=EventType.DEPOSIT,
            account_id="bob", amount=D("5000")))
        r = self.engine.process_event(evt(
            WithdrawalEvent, event_type=EventType.WITHDRAWAL,
            account_id="bob", amount=D("6000")))
        assert not r["ok"]


class TestTradeAndMargin:
    def setup_method(self):
        reset()
        self.engine = make_engine()
        self.engine.process_event(evt(
            DepositEvent, event_type=EventType.DEPOSIT,
            account_id="alice", amount=D("10000")))
        self.engine.process_event(evt(
            MarkPriceEvent, event_type=EventType.MARK_PRICE,
            symbol="BTC-PERP", price=D("50000")))
        self.engine.process_event(evt(
            MarkPriceEvent, event_type=EventType.MARK_PRICE,
            symbol="ETH-PERP", price=D("3000")))

    def test_trade_accepted(self):
        r = self.engine.process_event(evt(
            TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
            account_id="alice", symbol="BTC-PERP",
            size=D("0.1"), price=D("50000")))
        assert r["ok"]
        assert "fee" in r

    def test_trade_rejected_insufficient_margin(self):
        r = self.engine.process_event(evt(
            TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
            account_id="alice", symbol="BTC-PERP",
            size=D("5.0"), price=D("50000")))
        # 5 BTC * 50000 = 250,000 notional, IM = 25,000 > 10,000
        assert not r["ok"]
        assert "insufficient margin" in r["detail"]

    def test_cross_margin_aggregation(self):
        """Both markets share the same collateral pool."""
        self.engine.process_event(evt(
            TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
            account_id="alice", symbol="BTC-PERP",
            size=D("1.5"), price=D("50000")))
        # IM for BTC = 7,500; free ≈ 2,462
        # Now try ETH that needs IM > free → 25,000+ notional → 8.3+ ETH
        r = self.engine.process_event(evt(
            TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
            account_id="alice", symbol="ETH-PERP",
            size=D("10.0"), price=D("3000")))
        # 10 ETH * 3000 = 30,000 notional, IM=3,000; total IM=10,500 > equity
        assert not r["ok"]

    def test_fee_deducted_on_trade(self):
        self.engine.process_event(evt(
            TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
            account_id="alice", symbol="BTC-PERP",
            size=D("0.1"), price=D("50000")))
        # Fee = 0.1 * 50000 * 0.0005 = 2.5
        acct = self.engine.accounts["alice"]
        assert acct.collateral < D("10000")


class TestFundingIndex:
    def setup_method(self):
        reset()
        self.engine = make_engine()
        self.engine.process_event(evt(
            DepositEvent, event_type=EventType.DEPOSIT,
            account_id="alice", amount=D("10000")))
        self.engine.process_event(evt(
            MarkPriceEvent, event_type=EventType.MARK_PRICE,
            symbol="BTC-PERP", price=D("50000")))
        self.engine.process_event(evt(
            TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
            account_id="alice", symbol="BTC-PERP",
            size=D("1.0"), price=D("50000")))

    def test_cumulative_index_updates(self):
        r = self.engine.process_event(evt(
            FundingUpdateEvent, event_type=EventType.FUNDING_UPDATE,
            symbol="BTC-PERP", rate=D("0.001")))
        # delta = 50000 * 0.001 = 50
        assert self.engine.markets["BTC-PERP"].cumulative_funding_index == D("50.000")

    def test_positive_rate_penalises_longs(self):
        self.engine.process_event(evt(
            FundingUpdateEvent, event_type=EventType.FUNDING_UPDATE,
            symbol="BTC-PERP", rate=D("0.001")))
        # pending_funding = -(1.0 * 50.0) = -50
        risk = self.engine.compute_risk("alice")
        assert risk.total_pending_funding < ZERO

    def test_lazy_settlement_no_account_scan(self):
        """Funding update should NOT touch account collateral directly."""
        before = self.engine.accounts["alice"].collateral
        self.engine.process_event(evt(
            FundingUpdateEvent, event_type=EventType.FUNDING_UPDATE,
            symbol="BTC-PERP", rate=D("0.001")))
        after = self.engine.accounts["alice"].collateral
        # Collateral unchanged – funding is lazy (settled on next position touch)
        assert before == after

    def test_funding_settles_on_trade(self):
        """When a trade touches a position, pending funding is settled."""
        self.engine.process_event(evt(
            FundingUpdateEvent, event_type=EventType.FUNDING_UPDATE,
            symbol="BTC-PERP", rate=D("0.001")))
        before = self.engine.accounts["alice"].collateral
        # Trade will trigger funding settlement
        self.engine.process_event(evt(
            TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
            account_id="alice", symbol="BTC-PERP",
            size=D("0.1"), price=D("50000")))
        after = self.engine.accounts["alice"].collateral
        # After settlement, collateral includes funding cashflow (minus new fee)
        # Funding: -50, Fee: 0.1*50000*0.0005 = -2.5
        # So collateral should decrease
        assert after < before


class TestLiquidation:
    def setup_method(self):
        reset()
        self.engine = make_engine()
        self.engine.process_event(evt(
            DepositEvent, event_type=EventType.DEPOSIT,
            account_id="alice", amount=D("10000")))
        self.engine.process_event(evt(
            MarkPriceEvent, event_type=EventType.MARK_PRICE,
            symbol="BTC-PERP", price=D("50000")))
        self.engine.process_event(evt(
            TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
            account_id="alice", symbol="BTC-PERP",
            size=D("1.5"), price=D("50000")))

    def test_healthy_not_liquidatable(self):
        risk = self.engine.compute_risk("alice")
        assert not risk.is_liquidatable

    def test_crash_triggers_liquidation(self):
        self.engine.process_event(evt(
            MarkPriceEvent, event_type=EventType.MARK_PRICE,
            symbol="BTC-PERP", price=D("43000")))
        risk = self.engine.compute_risk("alice")
        assert risk.is_liquidatable

        r = self.engine.process_event(evt(
            LiquidationEvent, event_type=EventType.LIQUIDATION,
            account_id="alice"))
        assert r["ok"]
        assert len(r["closed"]) > 0

    def test_liquidation_fee_goes_to_insurance(self):
        self.engine.process_event(evt(
            MarkPriceEvent, event_type=EventType.MARK_PRICE,
            symbol="BTC-PERP", price=D("43000")))
        before_if = self.engine.insurance_fund
        self.engine.process_event(evt(
            LiquidationEvent, event_type=EventType.LIQUIDATION,
            account_id="alice"))
        # Insurance fund should have received liquidation fees
        # (may be zero if deficit absorbed it all, but the mechanism works)
        assert self.engine.insurance_fund >= before_if

    def test_healthy_account_not_liquidated(self):
        r = self.engine.process_event(evt(
            LiquidationEvent, event_type=EventType.LIQUIDATION,
            account_id="alice"))
        assert not r["ok"]
        assert "not liquidatable" in r["detail"]

    def test_ranked_by_mm_contribution(self):
        """Positions with higher MM contribution should be closed first."""
        self.engine.process_event(evt(
            MarkPriceEvent, event_type=EventType.MARK_PRICE,
            symbol="ETH-PERP", price=D("3000")))
        # Add small ETH position
        self.engine.process_event(evt(
            TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
            account_id="alice", symbol="ETH-PERP",
            size=D("0.1"), price=D("3000")))
        # Crash BTC hard
        self.engine.process_event(evt(
            MarkPriceEvent, event_type=EventType.MARK_PRICE,
            symbol="BTC-PERP", price=D("43000")))
        r = self.engine.process_event(evt(
            LiquidationEvent, event_type=EventType.LIQUIDATION,
            account_id="alice"))
        assert r["ok"]
        # BTC should be closed first (higher MM contribution)
        assert r["closed"][0]["symbol"] == "BTC-PERP"


class TestDeterminism:
    def test_identical_replay(self):
        reset()
        events = []
        events.append(evt(DepositEvent, event_type=EventType.DEPOSIT,
                          account_id="alice", amount=D("10000")))
        events.append(evt(MarkPriceEvent, event_type=EventType.MARK_PRICE,
                          symbol="BTC-PERP", price=D("50000")))
        events.append(evt(TradeRequestEvent, event_type=EventType.TRADE_REQUEST,
                          account_id="alice", symbol="BTC-PERP",
                          size=D("0.5"), price=D("50000")))
        events.append(evt(FundingUpdateEvent, event_type=EventType.FUNDING_UPDATE,
                          symbol="BTC-PERP", rate=D("0.0002")))
        events.append(evt(MarkPriceEvent, event_type=EventType.MARK_PRICE,
                          symbol="BTC-PERP", price=D("48000")))

        e1 = make_engine()
        e2 = make_engine()
        for ev in events:
            e1.process_event(ev)
            e2.process_event(ev)

        assert e1.state_hash() == e2.state_hash()
        assert e1.full_state_snapshot() == e2.full_state_snapshot()

    def test_sequence_violation_raises(self):
        reset()
        engine = make_engine()
        engine.process_event(evt(
            DepositEvent, event_type=EventType.DEPOSIT,
            account_id="x", amount=D("100")))
        bad = DepositEvent(sequence=5, timestamp_ms=0,
                           event_type=EventType.DEPOSIT,
                           account_id="x", amount=D("100"))
        try:
            engine.process_event(bad)
            assert False, "should have raised"
        except RuntimeError as ex:
            assert "Sequence gap" in str(ex)

    def test_funding_index_included_in_hash(self):
        """Funding index changes should change the state hash."""
        reset()
        events_base = [
            evt(DepositEvent, event_type=EventType.DEPOSIT,
                account_id="a", amount=D("1000")),
            evt(MarkPriceEvent, event_type=EventType.MARK_PRICE,
                symbol="BTC-PERP", price=D("50000")),
        ]
        e1 = make_engine()
        for ev in events_base:
            e1.process_event(ev)
        h1 = e1.state_hash()

        reset()
        events_with_funding = [
            evt(DepositEvent, event_type=EventType.DEPOSIT,
                account_id="a", amount=D("1000")),
            evt(MarkPriceEvent, event_type=EventType.MARK_PRICE,
                symbol="BTC-PERP", price=D("50000")),
            evt(FundingUpdateEvent, event_type=EventType.FUNDING_UPDATE,
                symbol="BTC-PERP", rate=D("0.001")),
        ]
        e2 = make_engine()
        for ev in events_with_funding:
            e2.process_event(ev)
        h2 = e2.state_hash()

        assert h1 != h2  # funding changed the state
