"""Recovery and ownership invariants across the real funding application and SQLite."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import strategies.funding_rate.main as funding
from adapters.binance.gateways.order_event_stream import (
    StreamLifecycleKind,
    StreamLifecycleSignal,
)
from adapters.persistence import (
    SqliteAtomicOrderPersistence,
    SqliteFundingRepository,
    SqliteOrderEventRepository,
    SqliteOrderRepository,
)
from adapters.simulation import (
    SimulatedSubmitBehavior,
    SimulatedSubmitKind,
    SimulatedTradingGateway,
)
from app.settings import Settings
from engine.domain.account import AccountSnapshot, BalanceSnapshot
from engine.domain.instrument import InstrumentId
from engine.domain.order import OrderIntent, OrderState, OrderType, Side
from engine.domain.order_event import OrderEvent, OrderEventKind
from engine.domain.order_fill import OrderFill
from engine.domain.order_state_machine import OrderStateMachine
from engine.domain.position import PositionSnapshot
from engine.execution import OrderExecutionService
from engine.ports.trading_gateway import UnknownSubmissionState
from strategies.funding_rate.session import (
    FundingAction,
    FundingActionStatus,
    FundingSession,
    FundingSessionStatus,
)
from tests.funding_support import (
    FakeAccountGateway,
    FakeMarketDataGateway,
    FakeOrderEventStream,
    ready_plan,
)


MAKER_ID = "selected-maker"


class Account(FakeAccountGateway):
    def verify_configured_mode(self, mode):
        return mode

    def is_one_way_mode(self):
        return True

    def get_um_symbol_leverage(self, instrument):
        return 5


class Market(FakeMarketDataGateway):
    def get_symbol_rules(self, instrument):
        rules = super().get_symbol_rules(instrument)
        return replace(rules, base_asset=instrument.symbol.removesuffix("USDT"))


class Stream(FakeOrderEventStream):
    disconnect_immediately = False

    async def run_network(self):
        await asyncio.Event().wait()

    async def events(self):
        await asyncio.Event().wait()
        yield  # Only the lifecycle stream produces events in these tests.

    async def lifecycle_events(self):
        yield StreamLifecycleSignal(StreamLifecycleKind.CONNECTED, connection_sequence=1)
        if self.disconnect_immediately:
            yield StreamLifecycleSignal(StreamLifecycleKind.RECONNECTING, connection_sequence=1)
        await asyncio.Event().wait()


class Trial:
    """Each instance has independent services, including database connections."""

    def __init__(self, database, gateway):
        self.database = database
        self.settings = Settings("fake", "fake", live_trading_enabled=True)
        self.account_gateway = Account()
        self.market_data_gateway = Market()
        self.order_event_stream = Stream()
        self.trading_gateway = gateway
        self.order_repository = SqliteOrderRepository(database)
        self.order_event_repository = SqliteOrderEventRepository(database)
        self.atomic_order_persistence = SqliteAtomicOrderPersistence(database)
        self.funding_repository = SqliteFundingRepository(database)
        self.fill_gateway = SimpleNamespace(list_order_fills=lambda *args: ())
        self.execution_service = OrderExecutionService(
            gateway,
            self.order_repository,
            event_repository=self.order_event_repository,
            atomic_persistence=self.atomic_order_persistence,
        )

    def build(self, plan=None):
        with patch.object(funding, "build_binance_container", return_value=self):
            return funding.build_funding_rate_strategy_application(
                settings=self.settings,
                plan=plan,
                database_path=self.database,
                confirmed_symbol="BNBUSDT",
                execution_id="selected" if plan is None else None,
                submit_missing_maker=plan is not None,
            )

    def open_maker(self, execution_id="selected", symbol="BNBUSDT"):
        intent = OrderIntent(
            execution_id=execution_id,
            client_order_id=execution_id + "-maker",
            instrument=InstrumentId("binance", "USD_M_PERPETUAL", symbol),
            side=Side.SELL,
            quantity="0.4",
            order_type=OrderType.LIMIT,
            price="100",
            post_only=True,
        )
        self.execution_service.submit(intent)
        self.funding_repository.save_session(
            FundingSession(
                execution_id=execution_id,
                symbol=symbol,
                policy_name="PERPETUAL_MAKER_SPOT_TAKER",
                status=FundingSessionStatus.ENTERING,
                target_quantity="0.4",
                capital="50",
                maker_client_order_id=intent.client_order_id,
                delta_tolerance="0.001",
            )
        )

    def process(self, worker, event):
        self.execution_service.handle_event(event)
        worker.process_event(event)

    def terminate_unfilled(self, worker, client_id, kind):
        order = self.trading_gateway.orders[client_id]
        event = OrderEvent(
            kind,
            client_order_id=client_id,
            event_id=f"{kind.value}:{client_id}",
            cumulative_quantity="0",
            exchange_order_id=order.exchange_order_id,
        )
        OrderStateMachine().apply(order, event)
        self.process(worker, event)

    @property
    def status(self):
        return self.funding_repository.get_session("selected").status


@pytest.fixture
def trial(tmp_path):
    return Trial(tmp_path / "orders.sqlite3", SimulatedTradingGateway())


@pytest.fixture
def worker(trial):
    trial.open_maker()
    return trial.build().worker


async def run_until_idle(app):
    """Wait for startup plus the initial event batch, then request cancellation."""
    started = asyncio.Event()
    original = app.worker.run

    async def run_worker():
        started.set()
        await original()

    async def drain():
        await started.wait()
        await app.worker._queue.join()

    with patch.object(app.worker, "run", run_worker):
        application = asyncio.create_task(app.run())
        startup = asyncio.create_task(drain())
        try:
            done, _ = await asyncio.wait(
                (application, startup), timeout=3, return_when=asyncio.FIRST_COMPLETED
            )
            if application in done:
                await application
                pytest.fail("Application unexpectedly returned")
            assert startup in done, "Funding worker stalled before processing startup events"
            await startup
        finally:
            startup.cancel()
            await asyncio.gather(startup, return_exceptions=True)
            if not application.done():
                application.cancel()
                try:
                    await application  # surface shutdown errors, not the requested stop
                except asyncio.CancelledError:
                    pass


def test_selected_execution_does_not_trade_or_cancel_other_session(trial):
    trial.open_maker()
    trial.open_maker("other", "ETHUSDT")
    gateway = trial.trading_gateway
    gateway.fill("other-maker", "0.2", "100")  # happened while disconnected

    asyncio.run(run_until_idle(trial.build()))

    assert gateway.submit_calls == 2  # just the two original makers
    assert gateway.orders["other-maker"].state is OrderState.PARTIALLY_FILLED
    assert trial.funding_repository.list_actions("other") == ()


@pytest.mark.parametrize("symbol", ["BNBUSDT", "ETHUSDT"])
def test_other_execution_ignored_on_ws_and_pending_recovery(trial, worker, symbol):
    trial.open_maker("other", symbol)
    event = trial.trading_gateway.fill("other-maker", "0.2", "100")
    trial.process(worker, event)
    repo = trial.funding_repository
    assert repo.list_actions("other") == ()
    action = FundingAction(
        action_id="other-pending-action",
        execution_id="other",
        action_type="SUBMIT_HEDGE",
        client_order_id="other-spot",
        requested_quantity="0.2",
    )
    repo.save_action(action)

    worker.recover_pending_actions()
    worker.recover_pending_actions("other")
    assert repo.get_action(action.action_id) == action
    assert trial.trading_gateway.submit_calls == 2

    # Even a real prior fill missing fee history belongs to the other worker.
    gateway = trial.trading_gateway
    gateway.queue_submit(SimulatedSubmitBehavior(SimulatedSubmitKind.FULL_FILL, "100"))
    trial.execution_service.submit(
        OrderIntent(
            "other", action.client_order_id, InstrumentId("binance", "MARGIN", symbol),
            Side.BUY, "0.2", OrderType.MARKET,
        )
    )
    repo.update_session_status("other", FundingSessionStatus.HEDGING)
    with patch.object(trial.fill_gateway, "list_order_fills", return_value=()) as fetch:
        assert worker.reconcile_fills("other") == ()
        assert worker.retry_incomplete_fill_history() == ()
        fetch.assert_not_called()
    assert gateway.submit_calls == 3


@pytest.mark.parametrize("status", [FundingSessionStatus.PAUSED, FundingSessionStatus.RECOVERING])
def test_queued_hedge_cannot_buy_after_session_stops(trial, worker, status):
    gateway = trial.trading_gateway
    trial.execution_service.handle_event(gateway.fill(MAKER_ID, "0.1", "100"))
    repo = trial.funding_repository
    action = FundingAction(
        action_id="stale-action",
        execution_id="selected",
        action_type="SUBMIT_HEDGE",
        client_order_id="stale-spot",
        requested_quantity="0.1",
    )
    repo.save_action(action)
    repo.update_session_status("selected", status)

    worker.recover_pending_actions("selected")
    assert trial.status is status
    assert repo.get_action(action.action_id).status is FundingActionStatus.FAILED
    assert trial.order_repository.get(action.client_order_id) is None
    assert gateway.submit_calls == 1


def test_missing_exchange_order_blocks_hedge_from_persisted_fill(trial):
    trial.open_maker()
    gateway = trial.trading_gateway
    trial.execution_service.handle_event(gateway.fill(MAKER_ID, "0.1", "100"))
    gateway.orders.clear()  # simulate a lookup on an account with no such maker

    with pytest.raises(RuntimeError, match="unresolved"):
        asyncio.run(run_until_idle(trial.build()))

    assert gateway.submit_calls == 1
    assert not gateway.orders


def test_manually_flattened_position_cannot_trigger_hedge_from_old_terminal_fill(trial):
    trial.open_maker()
    gateway = trial.trading_gateway
    trial.execution_service.handle_event(gateway.fill(MAKER_ID, "0.4", "100"))
    # Account now reports a flat position while its original maker is FILLED.
    with pytest.raises(RuntimeError, match="unresolved position"):
        asyncio.run(run_until_idle(trial.build()))

    assert gateway.submit_calls == 1


def test_restart_with_unknown_spot_and_cancel_timeout_still_retires_maker(trial, worker):
    gateway = trial.trading_gateway
    gateway.queue_submit(SimulatedSubmitBehavior(SimulatedSubmitKind.TIMEOUT_BEFORE_ACCEPT))
    with patch.object(gateway, "cancel_order", side_effect=UnknownSubmissionState(MAKER_ID)):
        trial.process(worker, gateway.fill(MAKER_ID, "0.1", "100"))

    assert gateway.orders[MAKER_ID].state is OrderState.PARTIALLY_FILLED
    restarted = Trial(trial.database, gateway)
    restarted.account_gateway.get_position_snapshot = lambda inst: PositionSnapshot(inst, "-0.1")
    calls = []
    query, cancel = gateway.get_order, gateway.cancel_order

    def query_order(instrument, client_order_id):
        calls.append(("get", client_order_id))
        return query(instrument, client_order_id)

    def cancel_order(instrument, client_order_id):
        calls.append(("cancel", client_order_id))
        return cancel(instrument, client_order_id)

    with patch.object(gateway, "get_order", side_effect=query_order), patch.object(
        gateway, "cancel_order", side_effect=cancel_order
    ), pytest.raises(RuntimeError, match="unresolved"):
        asyncio.run(run_until_idle(restarted.build()))

    assert gateway.orders[MAKER_ID].state is OrderState.CANCELED
    assert calls.index(("get", MAKER_ID)) < calls.index(("cancel", MAKER_ID))
    assert gateway.submit_calls == 2
    pending = restarted.funding_repository.list_pending_actions("selected")
    assert any(action.action_type == "SUBMIT_HEDGE" for action in pending)


def test_new_fill_overtaking_position_read_on_restart_gets_one_hedge(trial):
    trial.open_maker()
    gateway = trial.trading_gateway
    gateway.queue_submit(SimulatedSubmitBehavior(SimulatedSubmitKind.FULL_FILL, "100"))
    trial.fill_gateway.list_order_fills = spot_history
    reads = []

    def late_fill(instrument):
        if not reads:
            gateway.fill(MAKER_ID, "0.1", "100")
        reads.append(instrument)
        return PositionSnapshot(instrument, "-0.1")

    with patch.object(trial.account_gateway, "get_position_snapshot", side_effect=late_fill):
        asyncio.run(run_until_idle(trial.build()))

    assert len(reads) >= 2
    assert gateway.submit_calls == 2
    hedge, = [order for order in gateway.orders.values() if order.intent.side is Side.BUY]
    assert hedge.cumulative_quantity == Decimal("0.1")
    assert trial.status is FundingSessionStatus.OPEN


def test_persistent_position_mismatch_only_cancels_owned_maker(trial, capsys):
    trial.open_maker()
    gateway = trial.trading_gateway
    gateway.fill(MAKER_ID, "0.1", "100")
    position = trial.account_gateway.get_position_snapshot  # reports flat
    with patch.object(trial.account_gateway, "get_position_snapshot", wraps=position) as reads:
        with pytest.raises(RuntimeError, match="unresolved position"):
            asyncio.run(run_until_idle(trial.build()))

    assert reads.call_count >= 2
    assert gateway.orders[MAKER_ID].state is OrderState.CANCELED
    assert gateway.submit_calls == 1
    assert "REVIEW_REQUIRED" in capsys.readouterr().out


def test_lost_synchronization_between_ready_and_submit_blocks_maker(trial):
    trial.order_event_stream.disconnect_immediately = True

    with pytest.raises(RuntimeError, match="synchronization"):
        asyncio.run(run_until_idle(trial.build(ready_plan())))

    assert trial.trading_gateway.submit_calls == 0


def test_disconnect_after_local_submit_reservation_blocks_gateway_post(trial):
    plan = ready_plan()
    app = trial.build(plan)
    persist = trial.atomic_order_persistence.commit

    def drop_after_commit(order, event):
        committed = persist(order, event)
        if event.kind is OrderEventKind.SUBMIT_REQUESTED and committed:
            app.runtime._synchronized.clear()
        return committed

    with patch.object(trial.atomic_order_persistence, "commit", side_effect=drop_after_commit):
        with pytest.raises(RuntimeError, match="synchronization"):
            asyncio.run(run_until_idle(app))

    events = trial.order_event_repository.list_for_order(plan.perpetual_client_order_id)
    assert events[0].kind is OrderEventKind.SUBMIT_REQUESTED
    assert trial.trading_gateway.submit_calls == 0


def test_shutdown_cancels_the_new_maker_and_commits_its_terminal_state(trial):
    plan = ready_plan()
    asyncio.run(run_until_idle(trial.build(plan)))

    assert trial.trading_gateway.submit_calls == 1
    assert not trial.trading_gateway.list_open_orders()
    maker = trial.order_repository.get(plan.perpetual_client_order_id)
    assert maker.state is OrderState.CANCELED


def test_shutdown_reports_unconfirmed_cancel_and_keeps_session_for_recovery(trial, capsys):
    plan = ready_plan()
    gateway = trial.trading_gateway
    with patch.object(
        gateway, "cancel_order", side_effect=UnknownSubmissionState(plan.perpetual_client_order_id)
    ) as cancel:
        asyncio.run(run_until_idle(trial.build(plan)))

    assert cancel.called
    assert gateway.orders[plan.perpetual_client_order_id].state is OrderState.NEW
    assert gateway.submit_calls == 1
    session = trial.funding_repository.get_session(plan.execution_id)
    assert session.status is FundingSessionStatus.RECOVERING
    pending = trial.funding_repository.list_pending_actions(plan.execution_id)
    assert any(action.action_type == "CANCEL_MAKER" for action in pending)
    assert "[FUNDING][SHUTDOWN] REVIEW_REQUIRED" in capsys.readouterr().out


def spot_history(instrument, exchange_order_id):
    return (
        OrderFill(
            instrument=instrument, trade_id="last-spot-trade",
            exchange_order_id=exchange_order_id, price="100",
            quantity="0.1", quote_quantity="10", commission="0.01",
            commission_asset="USDT", occurred_at=ready_plan().generated_at,
        ),
    )


def test_fill_during_shutdown_cancel_is_hedged_exactly_once(trial):
    plan = ready_plan()
    gateway = trial.trading_gateway
    cancel = gateway.cancel_order

    def fill_then_cancel(instrument, client_order_id):
        gateway.fill(client_order_id, "0.1", "100")
        gateway.queue_submit(SimulatedSubmitBehavior(SimulatedSubmitKind.FULL_FILL, "100"))
        return cancel(instrument, client_order_id)

    with patch.object(gateway, "cancel_order", side_effect=fill_then_cancel), patch.object(
        trial.fill_gateway, "list_order_fills", side_effect=spot_history
    ):
        asyncio.run(run_until_idle(trial.build(plan)))

    maker = trial.order_repository.get(plan.perpetual_client_order_id)
    assert maker.state is OrderState.CANCELED
    assert maker.cumulative_quantity == Decimal("0.1")
    assert gateway.submit_calls == 2
    hedge, = [order for order in gateway.orders.values() if order.intent.side is Side.BUY]
    assert hedge.cumulative_quantity == maker.cumulative_quantity
    assert trial.funding_repository.get_session(plan.execution_id).status is FundingSessionStatus.OPEN


def test_unfilled_cancel_does_not_mark_a_position_open(trial, worker):
    trial.terminate_unfilled(worker, MAKER_ID, OrderEventKind.CANCELED)

    assert trial.status is FundingSessionStatus.CLOSED
    assert trial.trading_gateway.submit_calls == 1


def test_unknown_spot_freezes_new_exposure_and_keeps_hedge_for_query(trial, worker):
    gateway = trial.trading_gateway
    gateway.queue_submit(SimulatedSubmitBehavior(SimulatedSubmitKind.TIMEOUT_BEFORE_ACCEPT))
    trial.process(worker, gateway.fill(MAKER_ID, "0.1", "100"))

    assert gateway.orders[MAKER_ID].state is OrderState.CANCELED
    assert trial.status is FundingSessionStatus.PAUSED
    pending = trial.funding_repository.list_pending_actions("selected")
    hedge, = [action for action in pending if action.action_type == "SUBMIT_HEDGE"]
    assert hedge.status is FundingActionStatus.IN_PROGRESS
    assert trial.order_repository.get(hedge.client_order_id).state is OrderState.UNKNOWN
    assert gateway.submit_calls == 2


def test_cancel_timeout_with_live_maker_keeps_durable_work_for_restart(trial, worker):
    gateway = trial.trading_gateway
    gateway.queue_submit(SimulatedSubmitBehavior(SimulatedSubmitKind.REJECT))
    with patch.object(gateway, "cancel_order", side_effect=UnknownSubmissionState(MAKER_ID)):
        trial.process(worker, gateway.fill(MAKER_ID, "0.1", "100"))

    assert gateway.orders[MAKER_ID].state is OrderState.PARTIALLY_FILLED
    pending = trial.funding_repository.list_pending_actions("selected")
    assert any(action.action_type == "CANCEL_MAKER" for action in pending)
    assert trial.status in (FundingSessionStatus.PAUSED, FundingSessionStatus.RECOVERING)

    restarted = Trial(trial.database, gateway).build()
    restarted.worker.recover_pending_actions("selected")
    assert gateway.orders[MAKER_ID].state is OrderState.CANCELED
    assert gateway.submit_calls == 2


def test_cancel_retries_query_only_the_selected_maker_and_stop_after_three(
    trial, worker, capsys
):
    repo = trial.funding_repository
    gateway = trial.trading_gateway
    trial.open_maker("other", "ETHUSDT")
    for execution_id in ("selected", "other"):
        repo.update_session_status(execution_id, FundingSessionStatus.PAUSED)
        repo.save_action(
            FundingAction(
                action_id=f"cancel-{execution_id}",
                execution_id=execution_id,
                client_order_id=f"{execution_id}-maker",
                action_type="CANCEL_MAKER",
                status=FundingActionStatus.IN_PROGRESS,
            )
        )

    calls = []
    query = gateway.get_order

    def get(instrument, client_order_id):
        calls.append(("get", client_order_id))
        return query(instrument, client_order_id)

    def timeout(instrument, client_order_id):
        calls.append(("cancel", client_order_id))
        raise UnknownSubmissionState(client_order_id)

    with patch.object(gateway, "get_order", side_effect=get), patch.object(
        gateway, "cancel_order", side_effect=timeout
    ):
        for _ in range(3):
            calls.clear()
            worker.retry_unconfirmed_cancels()
            assert calls[:2] == [("get", MAKER_ID), ("cancel", MAKER_ID)]
            assert calls.count(("cancel", MAKER_ID)) == 1
            assert all(client_id == MAKER_ID for _, client_id in calls)
        calls.clear()
        worker.retry_unconfirmed_cancels()
        assert calls == []

    assert "[FUNDING][RECOVERY] REVIEW_REQUIRED" in capsys.readouterr().out
    assert gateway.submit_calls == 2
    assert repo.get_action("cancel-selected").status is FundingActionStatus.IN_PROGRESS
    assert repo.get_action("cancel-other").status is FundingActionStatus.IN_PROGRESS


def test_fill_query_error_on_dispatch_response_also_cancels_maker(trial, worker):
    gateway = trial.trading_gateway
    gateway.queue_submit(SimulatedSubmitBehavior(SimulatedSubmitKind.FULL_FILL, "100"))
    with patch.object(
        trial.fill_gateway, "list_order_fills", side_effect=RuntimeError("history outage")
    ) as query:
        trial.process(worker, gateway.fill(MAKER_ID, "0.1", "100"))

    assert query.called
    assert trial.status in (FundingSessionStatus.PAUSED, FundingSessionStatus.RECOVERING)
    assert gateway.orders[MAKER_ID].state is OrderState.CANCELED
    assert gateway.submit_calls == 2


def test_empty_spot_history_exhausts_retries_and_freezes_exposure(trial, worker, capsys):
    gateway = trial.trading_gateway
    gateway.queue_submit(SimulatedSubmitBehavior(SimulatedSubmitKind.FULL_FILL, "100"))
    trial.process(worker, gateway.fill(MAKER_ID, "0.1", "100"))
    trial.process(worker, gateway.fill(MAKER_ID, "0.3", "100"))
    assert gateway.submit_calls == 2
    for _ in range(2):
        worker.retry_incomplete_fill_history()
        assert trial.status is FundingSessionStatus.HEDGING
        assert gateway.orders[MAKER_ID].state is OrderState.PARTIALLY_FILLED

    worker.retry_incomplete_fill_history()

    assert trial.status is FundingSessionStatus.PAUSED
    assert gateway.orders[MAKER_ID].state is OrderState.CANCELED
    assert "REVIEW_REQUIRED" in capsys.readouterr().out
    # Confirmed quantities and unresolved exposure must survive restart.
    restarted = Trial(trial.database, gateway)
    assert restarted.status is FundingSessionStatus.PAUSED
    actions = restarted.funding_repository.list_actions("selected")
    hedge, = [a for a in actions if a.action_type == "SUBMIT_HEDGE"]
    assert restarted.order_repository.get(hedge.client_order_id).cumulative_quantity == Decimal("0.1")
    assert restarted.order_repository.get(MAKER_ID).cumulative_quantity == Decimal("0.3")
    restarted.fill_gateway.list_order_fills = spot_history
    restarted.build().worker.retry_incomplete_fill_history()
    assert gateway.submit_calls == 2


def test_spot_history_on_second_retry_allows_only_remaining_delta(trial, worker, capsys):
    gateway = trial.trading_gateway
    gateway.queue_submit(SimulatedSubmitBehavior(SimulatedSubmitKind.FULL_FILL, "100"))
    trial.process(worker, gateway.fill(MAKER_ID, "0.1", "100"))
    trial.process(worker, gateway.fill(MAKER_ID, "0.3", "100"))
    worker.retry_incomplete_fill_history()
    assert gateway.submit_calls == 2  # waiting for fee details on the first hedge

    trial.fill_gateway.list_order_fills = spot_history
    worker.retry_incomplete_fill_history()
    worker.retry_incomplete_fill_history()

    assert trial.status is FundingSessionStatus.HEDGING
    assert gateway.orders[MAKER_ID].state is OrderState.PARTIALLY_FILLED
    buys = [o.intent.quantity for o in gateway.orders.values() if o.intent.side is Side.BUY]
    assert buys == [Decimal("0.1"), Decimal("0.2")]
    assert gateway.submit_calls == 3
    assert "REVIEW_REQUIRED" not in capsys.readouterr().out


@pytest.mark.parametrize("kind", [OrderEventKind.CANCELED, OrderEventKind.EXPIRED])
def test_stale_hedge_decision_does_not_escape_recovery(trial, worker, kind):
    gateway = trial.trading_gateway
    trial.process(worker, gateway.fill(MAKER_ID, "0.1", "100"))
    hedge, = trial.funding_repository.list_actions("selected")

    trial.terminate_unfilled(worker, hedge.client_order_id, kind)
    worker.recover_pending_actions("selected")

    assert trial.status in (FundingSessionStatus.PAUSED, FundingSessionStatus.RECOVERING)
    assert gateway.orders[MAKER_ID].state is OrderState.CANCELED
    assert gateway.submit_calls == 2  # exactly the original maker and the failed hedge


def test_concurrent_ws_and_startup_can_reserve_the_same_fill_only_once(trial, worker):
    other = Trial(trial.database, trial.trading_gateway)
    restarted = other.build().worker
    event = trial.trading_gateway.fill(MAKER_ID, "0.1", "100")
    trial.execution_service.handle_event(event)
    snapshot = funding._startup_event(other.execution_service.reconcile(MAKER_ID))
    assert snapshot.event_id != event.event_id
    barrier = Barrier(2, timeout=3)

    def race(instance, source):
        decide = instance._policy.decide

        def pause_after_decision(context):
            commands = decide(context)
            if context.source_event_id == source.event_id:
                barrier.wait()  # force both workers to plan before either reserves
            return commands

        with patch.object(instance._policy, "decide", side_effect=pause_after_decision):
            instance.process_event(source)

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = (pool.submit(race, worker, event), pool.submit(race, restarted, snapshot))
        for job in jobs:
            job.result(timeout=6)

    assert not barrier.broken
    gateway = trial.trading_gateway
    hedge, = [order for order in gateway.orders.values() if order.intent.side is Side.BUY]
    assert hedge.intent.quantity == Decimal("0.1")
    assert gateway.submit_calls == 2
    assert len(trial.funding_repository.list_actions("selected")) == 1


def test_concurrent_same_client_id_permits_only_one_exchange_post(trial):
    other = Trial(trial.database, trial.trading_gateway)
    intent = OrderIntent(
        "selected", MAKER_ID, InstrumentId("binance", "USD_M_PERPETUAL", "BNBUSDT"),
        Side.SELL, "0.4", OrderType.LIMIT, "100", post_only=True,
    )
    barrier = Barrier(2, timeout=3)

    def submit(instance):
        read = instance.order_repository.get

        def concurrent_first_read(client_order_id):
            existing = read(client_order_id)
            if existing is None:
                barrier.wait()
            return existing

        with patch.object(instance.order_repository, "get", side_effect=concurrent_first_read):
            return instance.execution_service.submit(intent)

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = (pool.submit(submit, trial), pool.submit(submit, other))
        for job in jobs:
            assert job.result(timeout=6).intent == intent

    assert trial.trading_gateway.submit_calls == 1
    assert trial.order_repository.get(MAKER_ID).state is OrderState.NEW
    journal = trial.order_event_repository.list_for_order(MAKER_ID)
    assert sum(e.kind is OrderEventKind.SUBMIT_REQUESTED for e in journal) == 1


def test_slow_rest_result_cannot_undo_a_committed_ws_fill(trial):
    trial.open_maker()
    gateway = trial.trading_gateway
    other = Trial(trial.database, gateway)
    trial.execution_service.handle_event(gateway.fill(MAKER_ID, "0.1", "100"))
    query = gateway.get_order
    final_trade = None

    def delayed_get(*args):
        nonlocal final_trade
        older_snapshot = query(*args)
        final_trade = gateway.fill(MAKER_ID, "0.4", "100")
        trial.execution_service.handle_event(final_trade)
        return older_snapshot

    with patch.object(gateway, "get_order", side_effect=delayed_get):
        observed = other.execution_service.reconcile(MAKER_ID)
    assert observed.state is OrderState.FILLED
    trial.execution_service.handle_event(final_trade)  # duplicate delivery
    current = trial.order_repository.get(MAKER_ID)
    assert current.state is OrderState.FILLED
    assert current.cumulative_quantity == Decimal("0.4")


def test_failed_session_write_prevents_any_exchange_submission(trial):
    with patch.object(
        trial.funding_repository, "save_session", side_effect=RuntimeError("write interrupted")
    ), pytest.raises(RuntimeError, match="write interrupted"):
        asyncio.run(run_until_idle(trial.build(ready_plan())))

    assert trial.trading_gateway.submit_calls == 0


def test_interrupted_plan_without_submitted_order_does_not_auto_submit(trial):
    plan = ready_plan()
    trial.funding_repository.save_session(
        FundingSession(
            execution_id="selected",
            symbol=plan.symbol,
            policy_name="PERPETUAL_MAKER_SPOT_TAKER",
            status=FundingSessionStatus.PLANNED,
            target_quantity=plan.perpetual_quantity,
            capital=plan.capital,
            maker_client_order_id=MAKER_ID,
        )
    )

    with pytest.raises(funding.FundingOrderPlanError, match="before maker submission"):
        trial.build()

    assert trial.status is FundingSessionStatus.FAILED
    assert trial.trading_gateway.submit_calls == 0


def test_interrupted_plan_with_accepted_maker_reuses_original_id(trial):
    trial.open_maker()
    trial.funding_repository.update_session_status("selected", FundingSessionStatus.PLANNED)
    restarted = Trial(trial.database, trial.trading_gateway)
    asyncio.run(run_until_idle(restarted.build()))

    assert trial.trading_gateway.submit_calls == 1
    assert trial.trading_gateway.orders[MAKER_ID].state is OrderState.CANCELED
    assert restarted.status is FundingSessionStatus.CLOSED


def test_negative_initial_net_balance_rejected_before_maker(trial):
    snapshot = AccountSnapshot(
        venue="binance",
        available_margin="100",
        balances=(
            BalanceSnapshot("USDT", "100", "100"),
            BalanceSnapshot("BNB", "0", "0", borrowed="1"),
        ),
    )
    with patch.object(trial.account_gateway, "get_account_snapshot", return_value=snapshot):
        with pytest.raises(ValueError, match="negative"):
            asyncio.run(run_until_idle(trial.build(ready_plan())))

    assert trial.trading_gateway.submit_calls == 0
