"""Reusable funding-plan and market doubles for unit and integration tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from engine.domain.account import AccountSnapshot, BalanceSnapshot
from engine.domain.instrument import InstrumentId, OrderBookLevel, OrderBookSnapshot, SymbolRules
from engine.domain.position import PositionSnapshot
from strategies.funding_rate.order import ReadyFundingOrderPlan


class FakeMarketDataGateway:
    def get_symbol_rules(self, instrument: InstrumentId) -> SymbolRules:
        return SymbolRules(
            instrument=instrument,
            base_asset="BNB",
            quote_asset="USDT",
            price_increment="0.01",
            quantity_increment="0.001",
            min_quantity="0.001",
            min_notional="5",
            market_quantity_increment="0.001",
            market_min_quantity="0.001",
        )

    def get_order_book(
        self,
        instrument: InstrumentId,
        depth: int | None = None,
    ) -> OrderBookSnapshot:
        return OrderBookSnapshot(
            instrument,
            bids=(OrderBookLevel("99", "10"),),
            asks=(OrderBookLevel("100", "10"),),
        )


class FakeAccountGateway:
    def get_position_snapshot(self, instrument: InstrumentId) -> PositionSnapshot:
        return PositionSnapshot(instrument=instrument, quantity="0")

    def get_account_snapshot(self) -> AccountSnapshot:
        return AccountSnapshot(
            venue="binance",
            balances=(
                BalanceSnapshot("USDT", "100", "100"),
                BalanceSnapshot("BNB", "1.5", "1.5"),
            ),
            available_margin="100",
        )


class FakeOrderEventStream:
    def request_stop(self) -> None:
        pass

    async def events(self):
        if False:
            yield


def ready_plan() -> ReadyFundingOrderPlan:
    now = datetime.now(timezone.utc)
    return ReadyFundingOrderPlan(
        generated_at=now,
        next_funding_at=now + timedelta(hours=8),
        symbol="BNBUSDT",
        capital=Decimal("50"),
        leverage=5,
        spot_reference_price=Decimal("100"),
        spot_quantity=Decimal("0.4"),
        spot_notional=Decimal("40"),
        perpetual_reference_price=Decimal("100"),
        perpetual_quantity=Decimal("0.4"),
        perpetual_notional=Decimal("40"),
        perpetual_margin=Decimal("8"),
    )
