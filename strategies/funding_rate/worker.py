"""Durable event-driven orchestration for funding-rate entry."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import ParamSpec, TypeVar

from engine.domain.instrument import InstrumentId
from engine.domain.order import OrderRecord, OrderState, Side
from engine.domain.order_event import OrderEvent, OrderEventKind
from engine.execution import OrderExecutionService
from engine.ports.fill_gateway import OrderFillGateway
from engine.ports.market_data_gateway import MarketDataGateway
from engine.ports.repositories import OrderEventRepository, OrderRepository

from .execution_policy import (
    FundingCommandKind,
    FundingExecutionPolicy,
    FundingOrderRole,
    FundingPolicyCommand,
    FundingPolicyContext,
    PerpetualMakerSpotTakerPolicy,
)
from .hedge import FundingHedgeCalculator, HedgeCalculationInput
from .order import FundingOrderExecutor
from .session import (
    FundingAction,
    FundingActionRepository,
    FundingActionStatus,
    FundingSession,
    FundingSessionRepository,
    FundingSessionStatus,
)


LOGGER = logging.getLogger(__name__)
ZERO = Decimal("0")
_MAX_DISPATCH_CASCADE = 12
_DEFAULT_FILL_RETRY_INTERVAL_SECONDS = 5.0
_MAX_CANCEL_RETRIES = 3
_MAX_HISTORY_RETRIES = 3
_ENTERING = {FundingSessionStatus.ENTERING, FundingSessionStatus.HEDGING}
_UNKNOWN = {OrderState.UNKNOWN, OrderState.SUBMITTING}
_TERMINATED_HEDGES = {
    OrderState.CANCELED: OrderEventKind.CANCELED,
    OrderState.EXPIRED: OrderEventKind.EXPIRED,
    OrderState.REJECTED: OrderEventKind.REJECTED,
}
_P = ParamSpec("_P")
_T = TypeVar("_T")


async def run_blocking(
    func: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
) -> _T:
    """Join in-flight work before allowing shutdown to touch the same orders."""

    task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


def _trace(category: str, message: str, **fields: object) -> None:
    """Emit one compact, secret-free live execution trace."""

    details = " ".join(
        f"{name}={value.value if hasattr(value, 'value') else value}"
        for name, value in fields.items()
        if value is not None
    )
    suffix = f" {details}" if details else ""
    print(f"[FUNDING][{category}] {message}{suffix}", flush=True)


@dataclass(frozen=True)
class FundingDispatchOutcome:
    """Authoritative order snapshots produced by one durable action."""

    action: FundingAction
    orders: tuple[OrderRecord, ...] = ()


@dataclass(frozen=True)
class _ExecutionScope:
    execution_id: str | None
    symbol: str | None

    def allows(self, session: FundingSession) -> bool:
        return (
            (self.execution_id is None or session.execution_id == self.execution_id)
            and (self.symbol is None or session.symbol == self.symbol)
        )


def _owned_maker(
    session: FundingSession, orders: OrderRepository
) -> OrderRecord:
    if session.maker_client_order_id is None:
        raise RuntimeError("funding session has no maker order")
    maker = orders.get(session.maker_client_order_id)
    if maker is None:
        raise RuntimeError("funding session maker order is not persisted")
    intent = maker.intent
    if (
        intent.execution_id != session.execution_id
        or intent.instrument != InstrumentId("binance", "USD_M_PERPETUAL", session.symbol)
        or intent.side is not Side.SELL
        or intent.quantity != session.target_quantity
    ):
        raise RuntimeError("maker does not belong to the funding session")
    return maker


def _check_hedge(
    session: FundingSession, action: FundingAction, order: OrderRecord
) -> None:
    intent = order.intent
    if (
        intent.execution_id != session.execution_id
        or intent.instrument != InstrumentId("binance", "MARGIN", session.symbol)
        or intent.side is not Side.BUY
        or intent.quantity != action.requested_quantity
    ):
        raise RuntimeError("hedge does not belong to the funding session")


def _spot_hedge_progress(
    session: FundingSession,
    base_asset: str,
    actions: tuple[FundingAction, ...],
    orders: OrderRepository,
    order_events: OrderEventRepository | None,
    *,
    stopping_hedge_id: str | None = None,
) -> tuple[Decimal, Decimal, Decimal]:
    confirmed = ZERO
    base_commission = ZERO
    pending = ZERO
    for action in actions:
        if action.action_type != FundingCommandKind.SUBMIT_HEDGE.value:
            continue
        if action.client_order_id is None:
            continue
        order = orders.get(action.client_order_id)
        if order is None:
            if (
                action.status
                in {
                    FundingActionStatus.PENDING,
                    FundingActionStatus.IN_PROGRESS,
                }
                and action.requested_quantity is not None
            ):
                pending += action.requested_quantity
            continue

        _check_hedge(session, action, order)
        if action.client_order_id != stopping_hedge_id and (
            order.state in _TERMINATED_HEDGES or order.state in _UNKNOWN
        ):
            raise RuntimeError("a previous Spot hedge terminated unsuccessfully")
        confirmed += order.cumulative_quantity
        if not order.is_terminal:
            pending += order.leaves_quantity
        if order_events is None:
            continue
        seen_commission_fills: set[str] = set()
        for fill_event in order_events.list_for_order(
            action.client_order_id
        ):
            identity = fill_event.trade_id or fill_event.event_id
            if (
                fill_event.kind is OrderEventKind.TRADE
                and fill_event.commission is not None
                and fill_event.commission_asset is not None
                and fill_event.commission_asset.upper()
                == base_asset.upper()
                and identity is not None
                and identity not in seen_commission_fills
            ):
                base_commission += fill_event.commission
                seen_commission_fills.add(identity)
    return confirmed, base_commission, pending


class FundingActionDispatcher:
    """Execute persisted policy actions with stable exchange identities."""

    def __init__(
        self,
        *,
        session_repository: FundingSessionRepository,
        action_repository: FundingActionRepository,
        order_repository: OrderRepository,
        order_executor: FundingOrderExecutor,
        execution_service: OrderExecutionService,
        order_event_repository: OrderEventRepository | None = None,
        execution_id: str | None = None,
        confirmed_symbol: str | None = None,
    ) -> None:
        self._sessions = session_repository
        self._actions = action_repository
        self._orders = order_repository
        self._order_executor = order_executor
        self._execution = execution_service
        self._order_events = order_event_repository
        self._scope = _ExecutionScope(execution_id, confirmed_symbol)

    def dispatch(self, action: FundingAction) -> FundingDispatchOutcome:
        _trace(
            "ACTION",
            "dispatch requested",
            action_id=action.action_id,
            type=action.action_type,
            status=action.status,
        )
        current = self._actions.get_action(action.action_id)
        if current is None:
            _trace(
                "ACTION",
                "dispatch rejected",
                action_id=action.action_id,
                reason="action is not persisted",
            )
            raise KeyError(f"unknown funding action: {action.action_id}")
        if current.status is FundingActionStatus.COMPLETED:
            _trace(
                "ACTION",
                "dispatch skipped",
                action_id=current.action_id,
                reason="already completed",
            )
            return FundingDispatchOutcome(current)
        if current.status is FundingActionStatus.FAILED:
            _trace(
                "ACTION",
                "dispatch skipped",
                action_id=current.action_id,
                reason="already failed",
            )
            return FundingDispatchOutcome(current)

        session = self._require_session(current.execution_id)
        if session.status not in _ENTERING and (
            current.action_type in {
                FundingCommandKind.MARK_OPEN.value,
                FundingCommandKind.MARK_CLOSED.value,
            }
            or (
                current.action_type == FundingCommandKind.SUBMIT_HEDGE.value
                and self._orders.get(current.client_order_id or "") is None
            )
        ):
            _trace(
                "RECOVERY", "stale command blocked",
                action_id=current.action_id, session_status=session.status,
            )
            return FundingDispatchOutcome(self._actions.update_action_status(
                current.action_id, FundingActionStatus.FAILED,
                failure_reason=f"session is {session.status.value}",
            ))
        recovering_in_progress = current.status is FundingActionStatus.IN_PROGRESS
        current = self._actions.update_action_status(
            current.action_id,
            FundingActionStatus.IN_PROGRESS,
        )
        _trace(
            "ACTION",
            "action marked in progress",
            action_id=current.action_id,
            type=current.action_type,
        )
        try:
            orders = self._execute(current, retry=recovering_in_progress)
        except Exception as exc:
            _trace(
                "RECOVERY",
                "action execution failed",
                action_id=current.action_id,
                type=current.action_type,
                reason=str(exc),
            )
            LOGGER.exception(
                "funding action %s failed",
                current.action_id,
            )
            if current.action_type == FundingCommandKind.SUBMIT_HEDGE.value:
                existing = self._orders.get(current.client_order_id or "")
                failed, recovery_orders = self._stop_hedge(
                    current,
                    str(exc),
                    unresolved=existing is not None and existing.state in _UNKNOWN,
                )
                return FundingDispatchOutcome(failed, recovery_orders)
            if current.action_type == FundingCommandKind.CANCEL_MAKER.value:
                return self._cancel_unresolved(current, str(exc))
            failed = self._actions.update_action_status(
                current.action_id,
                FundingActionStatus.FAILED,
                failure_reason=str(exc),
            )
            self._set_session_status(
                current.execution_id,
                FundingSessionStatus.RECOVERING,
            )
            _trace(
                "RECOVERY",
                "non-hedge action failed; session recovering",
                action_id=failed.action_id,
                execution_id=failed.execution_id,
            )
            return FundingDispatchOutcome(failed)

        if current.action_type == FundingCommandKind.CANCEL_MAKER.value and (
            not orders or not orders[0].is_terminal
        ):
            return self._cancel_unresolved(current, "maker is not terminal", orders)
        if any(order.state in _UNKNOWN for order in orders):
            unknown_ids = ",".join(
                order.intent.client_order_id
                for order in orders
                if order.state in _UNKNOWN
            )
            _trace(
                "RECOVERY",
                "order outcome unknown; session paused",
                action_id=current.action_id,
                client_order_ids=unknown_ids,
                reason="reconcile the same client order id before retry",
            )
            if current.action_type == FundingCommandKind.SUBMIT_HEDGE.value:
                uncertain, recovery_orders = self._stop_hedge(
                    current, "Spot submission unresolved", unresolved=True
                )
                return FundingDispatchOutcome(uncertain, (*orders, *recovery_orders))
            self._set_session_status(current.execution_id, FundingSessionStatus.PAUSED)
            return FundingDispatchOutcome(current, orders)
        if (
            current.action_type == FundingCommandKind.SUBMIT_HEDGE.value
            and any(order.state in _TERMINATED_HEDGES for order in orders)
        ):
            _trace(
                "RECOVERY",
                "Spot hedge rejected",
                action_id=current.action_id,
                reason="cancel maker and reconcile atomically",
            )
            rejected, recovery_orders = self._stop_hedge(
                current,
                f"Spot hedge terminated: {orders[0].state.value}",
            )
            return FundingDispatchOutcome(
                rejected,
                (*orders, *recovery_orders),
            )

        completed = self._actions.update_action_status(
            current.action_id,
            FundingActionStatus.COMPLETED,
        )
        if (
            recovering_in_progress
            and current.action_type == FundingCommandKind.SUBMIT_HEDGE.value
        ):
            session = self._require_session(current.execution_id)
            if (
                session.status is FundingSessionStatus.PAUSED
                and _owned_maker(session, self._orders).is_terminal
            ):
                self._set_session_status(
                    current.execution_id,
                    FundingSessionStatus.HEDGING,
                )
                _trace(
                    "RECOVERY",
                    "same-id reconciliation succeeded; session resumed",
                    action_id=current.action_id,
                    execution_id=current.execution_id,
                )
        _trace(
            "ACTION",
            "dispatch completed",
            action_id=completed.action_id,
            type=completed.action_type,
            order_count=len(orders),
        )
        for order in orders:
            _trace(
                "ORDER",
                "authoritative order state",
                client_order_id=order.intent.client_order_id,
                state=order.state,
                cumulative_quantity=order.cumulative_quantity,
                leaves_quantity=order.leaves_quantity,
            )
        return FundingDispatchOutcome(completed, orders)

    def dispatch_pending(
        self,
        execution_id: str | None = None,
    ) -> tuple[FundingDispatchOutcome, ...]:
        if self._scope.execution_id is not None:
            if execution_id is not None and execution_id != self._scope.execution_id:
                return ()
            execution_id = self._scope.execution_id
        return tuple(
            self.dispatch(action)
            for action in self._actions.list_pending_actions(execution_id)
        )

    def _cancel_unresolved(
        self,
        action: FundingAction,
        reason: str,
        orders: tuple[OrderRecord, ...] = (),
    ) -> FundingDispatchOutcome:
        self._set_session_status(action.execution_id, FundingSessionStatus.PAUSED)
        _trace(
            "RECOVERY", "maker cancellation UNCONFIRMED; retry required",
            action_id=action.action_id, reason=reason,
        )
        pending = self._actions.update_action_status(
            action.action_id, FundingActionStatus.IN_PROGRESS, failure_reason=reason
        )
        return FundingDispatchOutcome(pending, orders)

    def _execute(
        self, action: FundingAction, *, retry: bool
    ) -> tuple[OrderRecord, ...]:
        kind = FundingCommandKind(action.action_type)
        session = self._require_session(action.execution_id)

        if kind is FundingCommandKind.SUBMIT_HEDGE:
            if action.client_order_id is None or action.requested_quantity is None:
                raise ValueError("SUBMIT_HEDGE action is missing order fields")
            existing = self._orders.get(action.client_order_id)
            if existing is not None:
                _check_hedge(session, action, existing)
                _trace(
                    "ORDER",
                    "existing Spot hedge found",
                    client_order_id=action.client_order_id,
                    state=existing.state,
                    cumulative_quantity=existing.cumulative_quantity,
                )
                if existing.state in _UNKNOWN:
                    _trace(
                        "RECOVERY",
                        "reconciling UNKNOWN Spot hedge with same id",
                        client_order_id=action.client_order_id,
                    )
                    existing = self._execution.reconcile(action.client_order_id)
                return (existing,)
            _trace(
                "ORDER",
                "preparing Spot MARKET hedge",
                client_order_id=action.client_order_id,
                symbol=session.symbol,
                quantity=action.requested_quantity,
                max_notional=session.capital,
            )
            prepared = self._order_executor.prepare_spot_hedge(
                execution_id=session.execution_id,
                client_order_id=action.client_order_id,
                symbol=session.symbol,
                quantity=action.requested_quantity,
                max_order_notional=session.capital,
            )
            # A persisted action can outlive both the decision and a restart.
            # Check the latest actual gap after all market/account I/O.
            session = self._require_session(action.execution_id)
            maker = _owned_maker(session, self._orders)
            if session.status not in _ENTERING or maker.state in _UNKNOWN:
                raise RuntimeError("session is not ready to submit a hedge")
            previous = tuple(
                candidate for candidate in self._actions.list_actions(action.execution_id)
                if candidate.action_id != action.action_id
            )
            confirmed, fee, pending = _spot_hedge_progress(
                session,
                prepared.market_order.request.symbol_rules.base_asset,
                previous,
                self._orders,
                self._order_events,
            )
            gap = maker.cumulative_quantity - (confirmed - fee)
            if pending > ZERO or action.requested_quantity > gap:
                raise RuntimeError("Spot hedge no longer matches the uncovered quantity")
            _trace(
                "ORDER",
                "Spot hedge approved; submitting",
                client_order_id=action.client_order_id,
                quantity=action.requested_quantity,
            )
            submitted = self._order_executor.submit_spot_hedge(prepared)
            _trace(
                "ORDER",
                "Spot hedge submit returned",
                client_order_id=submitted.intent.client_order_id,
                state=submitted.state,
                cumulative_quantity=submitted.cumulative_quantity,
            )
            return (submitted,)

        if kind is FundingCommandKind.CANCEL_MAKER:
            maker = _owned_maker(session, self._orders)
            if action.client_order_id != maker.intent.client_order_id:
                raise ValueError("cancel action references another maker")
            if not maker.is_terminal and (
                retry or maker.state in _UNKNOWN or maker.state is OrderState.PENDING_CANCEL
            ):
                maker = self._execution.reconcile(maker.intent.client_order_id)
                if maker.state in _UNKNOWN or maker.state is OrderState.PENDING_CANCEL:
                    return (maker,)
            _trace(
                "RECOVERY",
                "canceling remaining Perp maker",
                client_order_id=session.maker_client_order_id,
            )
            canceled = self._execution.cancel(maker.intent.client_order_id)
            _trace(
                "ORDER",
                "Perp maker cancel returned",
                client_order_id=canceled.intent.client_order_id,
                state=canceled.state,
                cumulative_quantity=canceled.cumulative_quantity,
            )
            return (canceled,)

        if kind is FundingCommandKind.RECONCILE:
            client_order_ids: list[str] = []
            if session.maker_client_order_id is not None:
                _owned_maker(session, self._orders)
                client_order_ids.append(session.maker_client_order_id)
            client_order_ids.extend(
                candidate.client_order_id
                for candidate in self._actions.list_actions(session.execution_id)
                if candidate.action_type == FundingCommandKind.SUBMIT_HEDGE.value
                and candidate.client_order_id is not None
            )
            reconciled: list[OrderRecord] = []
            for client_order_id in dict.fromkeys(client_order_ids):
                order = self._orders.get(client_order_id)
                if order is None:
                    continue
                if (
                    order.intent.execution_id != session.execution_id
                    or order.intent.instrument.symbol != session.symbol
                ):
                    raise RuntimeError("cannot reconcile a different funding session")
                _trace(
                    "RECOVERY",
                    "reconciling order through REST",
                    client_order_id=client_order_id,
                )
                reconciled.append(self._execution.reconcile(client_order_id))
            return tuple(reconciled)

        if kind in {FundingCommandKind.MARK_OPEN, FundingCommandKind.MARK_CLOSED}:
            maker = _owned_maker(session, self._orders)
            if not maker.is_terminal or session.status not in _ENTERING:
                raise RuntimeError("cannot settle an active maker or inactive session")
            status = (
                FundingSessionStatus.CLOSED
                if maker.cumulative_quantity == ZERO
                else FundingSessionStatus.OPEN
            )
            if (kind is FundingCommandKind.MARK_CLOSED) != (
                status is FundingSessionStatus.CLOSED
            ):
                raise RuntimeError("maker fills changed after settlement decision")
            _trace(
                "ACTION",
                f"marking funding session {status.value}",
                execution_id=session.execution_id,
            )
            self._set_session_status(session.execution_id, status)
            return ()

        if kind is FundingCommandKind.PAUSE:
            _trace(
                "RECOVERY",
                "pausing funding session",
                execution_id=session.execution_id,
            )
            self._set_session_status(
                session.execution_id,
                FundingSessionStatus.PAUSED,
            )
            return ()

        if kind is FundingCommandKind.RECOVER:
            _trace(
                "RECOVERY",
                "marking funding session RECOVERING",
                execution_id=session.execution_id,
            )
            self._set_session_status(
                session.execution_id,
                FundingSessionStatus.RECOVERING,
            )
            return ()

        raise ValueError(f"unsupported funding action: {kind.value}")

    def _require_session(self, execution_id: str) -> FundingSession:
        session = self._sessions.get_session(execution_id)
        if session is None:
            raise KeyError(f"unknown funding session: {execution_id}")
        if not self._scope.allows(session):
            raise PermissionError("action outside the confirmed funding execution")
        return session

    def _stop_hedge(
        self,
        failed_action: FundingAction,
        failure_reason: str,
        *,
        unresolved: bool = False,
    ) -> tuple[FundingAction, tuple[OrderRecord, ...]]:
        """Atomically pause/fail, then execute the durable stop outbox."""

        session = self._require_session(failed_action.execution_id)
        recovery_actions: list[FundingAction] = []
        if session.maker_client_order_id is not None:
            for kind in (
                FundingCommandKind.CANCEL_MAKER,
                FundingCommandKind.RECONCILE,
            ):
                digest = hashlib.sha256(
                    (
                        f"{failed_action.action_id}:emergency:{kind.value}"
                    ).encode("utf-8")
                ).hexdigest()[:24]
                recovery_actions.append(
                    FundingAction(
                        action_id=f"fra-{digest}",
                        execution_id=session.execution_id,
                        source_event_id=f"failure:{failed_action.action_id}",
                        action_type=kind.value,
                        client_order_id=session.maker_client_order_id,
                    )
                )
        failed, _, persisted_recovery = self._actions.fail_hedge_and_pause(
            failed_action.action_id,
            failure_reason=failure_reason,
            recovery_actions=tuple(recovery_actions),
            unresolved=unresolved,
        )
        _trace(
            "RECOVERY",
            "hedge unresolved and session paused atomically"
            if unresolved else "hedge failed and session paused atomically",
            action_id=failed_action.action_id,
            execution_id=session.execution_id,
            reason=failure_reason,
            recovery_actions=",".join(
                action.action_type for action in persisted_recovery
            ),
        )
        outcomes: list[OrderRecord] = []
        for recovery_action in persisted_recovery:
            _trace(
                "RECOVERY",
                "dispatching durable recovery action",
                action_id=recovery_action.action_id,
                type=recovery_action.action_type,
            )
            outcome = self.dispatch(
                self._actions.get_action(recovery_action.action_id)
                or recovery_action
            )
            outcomes.extend(outcome.orders)
        return failed, tuple(outcomes)

    def _set_session_status(
        self,
        execution_id: str,
        status: FundingSessionStatus,
    ) -> FundingSession:
        current = self._require_session(execution_id)
        if current.status is status:
            return current
        return self._sessions.update_session_status(execution_id, status)


class FundingStrategyWorker:
    """Turn committed order updates into policy actions and dispatch them."""

    def __init__(
        self,
        *,
        committed_event_queue: asyncio.Queue[OrderEvent],
        session_repository: FundingSessionRepository,
        action_repository: FundingActionRepository,
        order_repository: OrderRepository,
        order_event_repository: OrderEventRepository,
        market_data_gateway: MarketDataGateway,
        fill_gateway: OrderFillGateway | None = None,
        dispatcher: FundingActionDispatcher | None = None,
        policy: FundingExecutionPolicy | None = None,
        hedge_calculator: FundingHedgeCalculator | None = None,
        fill_retry_interval_seconds: float = (
            _DEFAULT_FILL_RETRY_INTERVAL_SECONDS
        ),
        execution_id: str | None = None,
        confirmed_symbol: str | None = None,
    ) -> None:
        self._queue = committed_event_queue
        self._sessions = session_repository
        self._actions = action_repository
        self._orders = order_repository
        self._order_events = order_event_repository
        self._market_data = market_data_gateway
        self._fill_gateway = fill_gateway
        self._dispatcher = dispatcher
        self._scope = _ExecutionScope(execution_id, confirmed_symbol)
        self._policy = policy or PerpetualMakerSpotTakerPolicy()
        self._hedge_calculator = hedge_calculator or FundingHedgeCalculator()
        if fill_retry_interval_seconds <= 0:
            raise ValueError("fill_retry_interval_seconds must be positive")
        self._fill_retry_interval_seconds = fill_retry_interval_seconds
        self._cancel_attempts: dict[str, int] = {}
        self._history_attempts: dict[str, int] = {}

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        next_retry = loop.time() + self._fill_retry_interval_seconds
        while True:
            # Do not let continuous account traffic starve protective cancels.
            remaining = next_retry - loop.time()
            if remaining <= 0:
                await run_blocking(self.retry_unconfirmed_cancels)
                if self._fill_gateway is not None:
                    await run_blocking(self.retry_incomplete_fill_history)
                next_retry = loop.time() + self._fill_retry_interval_seconds
                continue
            try:
                event = await asyncio.wait_for(self._queue.get(), timeout=remaining)
            except TimeoutError:
                continue
            try:
                await run_blocking(self.process_event, event)
            finally:
                self._queue.task_done()

    def retry_unconfirmed_cancels(self) -> None:
        """Only replay protective cancels, never submit a replacement hedge."""

        if self._dispatcher is None:
            return
        for action in self._actions.list_pending_actions(self._scope.execution_id):
            if action.action_type != FundingCommandKind.CANCEL_MAKER.value:
                continue
            session = self._sessions.get_session(action.execution_id)
            if (
                session is None
                or not self._scope.allows(session)
                or session.status not in {
                    FundingSessionStatus.PAUSED, FundingSessionStatus.RECOVERING,
                }
            ):
                continue
            attempts = self._cancel_attempts.get(action.action_id, 0)
            if attempts >= _MAX_CANCEL_RETRIES:
                continue
            self._cancel_attempts[action.action_id] = attempts + 1
            outcome = self._dispatcher.dispatch(action)
            if outcome.action.status is FundingActionStatus.COMPLETED:
                self._cancel_attempts.pop(action.action_id, None)
            elif attempts + 1 == _MAX_CANCEL_RETRIES:
                _trace(
                    "RECOVERY", "REVIEW_REQUIRED",
                    client_order_id=action.client_order_id,
                    reason="maker cancel retries exhausted; order may still be live",
                )

    def process_event(
        self,
        event: OrderEvent,
    ) -> tuple[FundingAction, ...]:
        _trace(
            "EVENT",
            "committed order event received",
            event_id=event.event_id or "(generated locally)",
            kind=event.kind,
            client_order_id=event.client_order_id or "(missing)",
            cumulative_quantity=event.cumulative_quantity,
            reconciled_state=event.reconciled_state,
        )
        actions = self._plan_or_stop(event)
        if self._dispatcher is None or not actions:
            return actions

        pending = list(actions)
        cascade_count = 0
        while pending:
            cascade_count += 1
            if cascade_count > _MAX_DISPATCH_CASCADE:
                raise RuntimeError("funding action cascade exceeded safety limit")
            action = pending.pop(0)
            outcome = self._dispatcher.dispatch(action)
            for order in outcome.orders:
                synthetic = self._event_from_dispatch(outcome.action, order)
                _trace(
                    "EVENT",
                    "planning from dispatch result",
                    source_action_id=outcome.action.action_id,
                    client_order_id=order.intent.client_order_id,
                    state=order.state,
                )
                pending.extend(self._plan_or_stop(synthetic))
        return actions

    def _plan_or_stop(self, event: OrderEvent) -> tuple[FundingAction, ...]:
        try:
            return self.plan_event(event)
        except Exception as exc:
            _trace(
                "RECOVERY",
                "planning failed",
                event_id=event.event_id or "(generated locally)",
                reason=str(exc),
            )
            actions = self._planning_failure_actions(event, exc)
            if not actions:
                raise
            return actions

    def _planning_failure_actions(
        self,
        event: OrderEvent,
        exc: Exception,
    ) -> tuple[FundingAction, ...]:
        """Durably stop entry when an active hedge decision cannot be made."""

        if not event.client_order_id:
            return ()
        source_order = self._orders.get(event.client_order_id)
        if source_order is None:
            return ()
        session = self._sessions.get_session(source_order.intent.execution_id)
        if (
            session is None
            or not self._scope.allows(session)
            or session.status not in _ENTERING
        ):
            return ()
        try:
            maker = _owned_maker(session, self._orders)
        except Exception:
            return ()

        source_event_id = (
            event.event_id or self._fallback_event_id(event)
        ) + ":planning-failure"
        commands: list[FundingPolicyCommand] = [
            FundingPolicyCommand(
                FundingCommandKind.PAUSE,
                reason=f"funding decision failed: {exc}",
            )
        ]
        if not maker.is_terminal and maker.leaves_quantity > ZERO:
            commands.append(
                FundingPolicyCommand(
                    FundingCommandKind.CANCEL_MAKER,
                    reason="stop maker after funding decision failure",
                )
            )
        commands.append(
            FundingPolicyCommand(
                FundingCommandKind.RECONCILE,
                reason="inspect orders after funding decision failure",
            )
        )
        actions = self._reserve(session, tuple(commands), source_event_id, ())
        _trace(
            "RECOVERY",
            "planning failure persisted stop sequence",
            execution_id=session.execution_id,
            reason=str(exc),
            actions=",".join(action.action_type for action in actions),
        )
        LOGGER.exception(
            "funding decision failed; session %s paused",
            session.execution_id,
            exc_info=exc,
        )
        return actions

    def plan_event(
        self,
        event: OrderEvent,
    ) -> tuple[FundingAction, ...]:
        if not event.client_order_id:
            _trace(
                "WAIT",
                "event ignored",
                reason="missing client_order_id",
            )
            return ()
        source_order = self._orders.get(event.client_order_id)
        if source_order is None:
            _trace(
                "WAIT",
                "event ignored",
                client_order_id=event.client_order_id,
                reason="order is not owned by this process",
            )
            return ()
        session = self._sessions.get_session(source_order.intent.execution_id)
        if session is None:
            _trace(
                "WAIT",
                "event ignored",
                client_order_id=event.client_order_id,
                reason="no funding session for order",
            )
            return ()
        if (
            not self._scope.allows(session)
            or source_order.intent.instrument.symbol != session.symbol
        ):
            _trace(
                "WAIT", "event ignored", execution_id=session.execution_id,
                reason="outside the confirmed execution and symbol",
            )
            return ()
        if session.status not in _ENTERING:
            _trace(
                "WAIT",
                "event ignored",
                execution_id=session.execution_id,
                status=session.status,
                reason="funding session is not active",
            )
            return ()
        role = self._order_role(session, source_order)
        if role is None:
            _trace(
                "WAIT",
                "event ignored",
                execution_id=session.execution_id,
                client_order_id=event.client_order_id,
                reason="order has no maker or hedge role",
            )
            return ()
        _trace(
            "EVENT",
            "funding order identified",
            execution_id=session.execution_id,
            role=role,
            kind=event.kind,
            client_order_id=event.client_order_id,
        )
        maker = _owned_maker(session, self._orders)
        event_kind = event.kind
        if source_order.state in _UNKNOWN:
            event_kind = OrderEventKind.REQUEST_TIMED_OUT
        elif role is FundingOrderRole.HEDGE:
            event_kind = _TERMINATED_HEDGES.get(source_order.state, event.kind)
        stopping = event_kind is OrderEventKind.REQUEST_TIMED_OUT or (
            role is FundingOrderRole.HEDGE
            and event_kind in _TERMINATED_HEDGES.values()
        )
        if self._fill_gateway is not None and not stopping:
            # A terminal MARKET REST response can arrive before its trade
            # commission is visible. Do not mark the session OPEN until either
            # WebSocket or REST fill history accounts for every Spot execution.
            # This guard also covers a maker startup event after a process or
            # WebSocket reconnect.
            self.reconcile_fills(session.execution_id)
            if not self._hedge_fill_history_is_complete(session):
                if self._history_attempts.get(session.execution_id, 0) >= _MAX_HISTORY_RETRIES:
                    _trace(
                        "RECOVERY", "REVIEW_REQUIRED", execution_id=session.execution_id,
                        reason="Spot fill history incomplete after three checks",
                    )
                    raise RuntimeError("Spot fill history remains incomplete")
                _trace(
                    "WAIT",
                    "decision deferred",
                    execution_id=session.execution_id,
                    reason="Spot fill quantity or commission history is incomplete",
                )
                return ()
            self._history_attempts.pop(session.execution_id, None)

        spot_instrument = InstrumentId("binance", "MARGIN", session.symbol)
        rules = self._market_data.get_symbol_rules(spot_instrument)
        order_book = self._market_data.get_order_book(spot_instrument, depth=20)
        if order_book.best_ask is None:
            raise RuntimeError("Spot hedge requires a visible best ask")
        reference_price = order_book.best_ask.price

        observed_actions = self._actions.list_actions(session.execution_id)
        spot_confirmed, spot_base_commission, spot_pending = _spot_hedge_progress(
            session, rules.base_asset, observed_actions, self._orders, self._order_events,
            stopping_hedge_id=event.client_order_id if stopping else None,
        )
        _trace(
            "CALC",
            "hedge inputs",
            execution_id=session.execution_id,
            perp_filled=maker.cumulative_quantity,
            spot_confirmed=spot_confirmed,
            spot_base_commission=spot_base_commission,
            spot_pending=spot_pending,
            reference_price=reference_price,
            quantity_step=rules.effective_market_quantity_increment,
            min_quantity=rules.effective_market_min_quantity,
            min_notional=rules.min_notional,
            delta_tolerance=session.delta_tolerance,
        )
        hedge = self._hedge_calculator.calculate(
            HedgeCalculationInput(
                perpetual_filled_quantity=maker.cumulative_quantity,
                spot_confirmed_quantity=spot_confirmed,
                spot_base_commission=spot_base_commission,
                spot_pending_quantity=spot_pending,
                reference_price=reference_price,
                quantity_step=rules.effective_market_quantity_increment,
                min_quantity=rules.effective_market_min_quantity,
                min_notional=rules.min_notional,
                delta_tolerance=session.delta_tolerance,
            )
        )
        _trace(
            "CALC",
            "hedge result",
            target_spot=hedge.target_spot_quantity,
            spot_net=hedge.spot_net_quantity,
            net_delta=hedge.net_delta,
            uncovered=hedge.uncovered_quantity,
            tradable=hedge.tradable_quantity,
            dust=hedge.dust_quantity,
            pending=hedge.pending_quantity,
            within_tolerance=hedge.within_tolerance,
        )
        source_event_id = event.event_id or self._fallback_event_id(event)
        context = FundingPolicyContext(
            event_role=role,
            event_kind=event_kind,
            maker_terminal=maker.is_terminal,
            maker_remaining_quantity=maker.leaves_quantity,
            hedge=hedge,
            reference_price=reference_price,
            max_unhedged_notional=session.capital,
            session_status=session.status.value,
            source_event_id=source_event_id,
        )
        commands = self._policy.decide(context)
        for command in commands:
            _trace(
                "DECISION",
                "policy command",
                execution_id=session.execution_id,
                command=command.kind,
                quantity=command.quantity,
                reason=command.reason or "(no reason provided)",
            )
        if not commands:
            _trace(
                "WAIT",
                "no policy action",
                execution_id=session.execution_id,
                reason=self._no_action_reason(context),
            )
            return ()
        return self._reserve(session, commands, source_event_id, observed_actions)

    def recover_pending_actions(
        self,
        execution_id: str | None = None,
    ) -> tuple[FundingDispatchOutcome, ...]:
        if self._dispatcher is None:
            _trace(
                "WAIT",
                "pending action recovery skipped",
                reason="dispatcher is not configured",
            )
            return ()
        _trace(
            "RECOVERY",
            "recovering persisted pending actions",
            execution_id=execution_id or "all",
        )
        if self._scope.execution_id is not None:
            if execution_id is not None and execution_id != self._scope.execution_id:
                return ()
            execution_id = self._scope.execution_id
        return self._dispatcher.dispatch_pending(execution_id)

    def retry_incomplete_fill_history(
        self,
    ) -> tuple[FundingAction, ...]:
        """Revisit terminal Spot fills whose fee history was not visible yet."""

        planned: list[FundingAction] = []
        if self._fill_gateway is None:
            return ()
        for session in self._sessions.list_active_sessions():
            if not self._scope.allows(session) or session.status not in _ENTERING:
                continue
            if self._hedge_fill_history_is_complete(session):
                self._history_attempts.pop(session.execution_id, None)
                continue
            self._history_attempts[session.execution_id] = (
                self._history_attempts.get(session.execution_id, 0) + 1
            )
            _trace(
                "FILL",
                "retrying incomplete Spot fill history",
                execution_id=session.execution_id,
                retry_interval_seconds=self._fill_retry_interval_seconds,
            )
            maker = _owned_maker(session, self._orders)
            planned.extend(
                self.process_event(
                    OrderEvent(
                        kind=OrderEventKind.RECONCILED,
                        client_order_id=maker.intent.client_order_id,
                        event_id=(
                            "fill-history-retry:"
                            f"{session.execution_id}:"
                            f"{maker.state.value}:"
                            f"{maker.cumulative_quantity}"
                        ),
                        cumulative_quantity=maker.cumulative_quantity,
                        average_price=maker.average_price,
                        exchange_order_id=maker.exchange_order_id,
                        reconciled_state=maker.state,
                        reason="retry incomplete Spot fill history",
                    )
                )
            )
        return tuple(planned)

    def reconcile_fills(
        self,
        execution_id: str,
    ) -> tuple[OrderEvent, ...]:
        """Backfill missing trade fees after WebSocket-gap reconciliation."""

        if self._fill_gateway is None:
            return ()
        session = self._sessions.get_session(execution_id)
        if session is None:
            raise KeyError(f"unknown funding session: {execution_id}")
        if not self._scope.allows(session):
            return ()

        appended: list[OrderEvent] = []
        for action in self._actions.list_actions(execution_id):
            if action.action_type != FundingCommandKind.SUBMIT_HEDGE.value:
                continue
            if action.client_order_id is None:
                continue
            order = self._orders.get(action.client_order_id)
            if order is None or order.exchange_order_id is None:
                continue
            _check_hedge(session, action, order)
            if order.is_terminal and self._fill_history_is_complete(order):
                continue
            existing_trade_ids = {
                event.trade_id
                for event in self._order_events.list_for_order(
                    action.client_order_id
                )
                if event.kind is OrderEventKind.TRADE
                and event.trade_id is not None
                and event.commission is not None
                and event.commission_asset is not None
            }
            fills = self._fill_gateway.list_order_fills(
                order.intent.instrument,
                order.exchange_order_id,
            )
            if fills or not self._fill_history_is_complete(order):
                _trace(
                    "FILL",
                    "REST Spot fills fetched",
                    client_order_id=action.client_order_id,
                    exchange_order_id=order.exchange_order_id,
                    fill_count=len(fills),
                    cumulative_quantity=order.cumulative_quantity,
                )
            for fill in fills:
                if fill.trade_id in existing_trade_ids:
                    continue
                event = OrderEvent(
                    kind=OrderEventKind.TRADE,
                    client_order_id=action.client_order_id,
                    event_id=(
                        "rest-fill:"
                        f"{fill.instrument.venue}:"
                        f"{fill.instrument.market}:"
                        f"{fill.instrument.symbol}:"
                        f"{fill.exchange_order_id}:"
                        f"{fill.trade_id}"
                    ),
                    last_executed_quantity=fill.quantity,
                    last_executed_price=fill.price,
                    trade_id=fill.trade_id,
                    commission=fill.commission,
                    commission_asset=fill.commission_asset,
                    exchange_order_id=fill.exchange_order_id,
                    occurred_at=fill.occurred_at,
                )
                if not self._order_events.contains(event.event_id or ""):
                    self._order_events.append(event)
                    appended.append(event)
                    _trace(
                        "FILL",
                        "REST fill backfilled",
                        client_order_id=action.client_order_id,
                        trade_id=fill.trade_id,
                        quantity=fill.quantity,
                        commission=fill.commission,
                        commission_asset=fill.commission_asset,
                    )
                existing_trade_ids.add(fill.trade_id)
        return tuple(appended)

    def _fill_history_is_complete(self, order: OrderRecord) -> bool:
        if order.cumulative_quantity <= ZERO:
            return True
        fills: dict[str, tuple[Decimal, bool]] = {}
        accounted_quantity = ZERO
        for event in self._order_events.list_for_order(
            order.intent.client_order_id
        ):
            if (
                event.kind is not OrderEventKind.TRADE
                or event.last_executed_quantity is None
            ):
                continue
            identity = event.trade_id or event.event_id
            if identity is None:
                continue
            previous_quantity, previous_has_fee = fills.get(
                identity,
                (ZERO, False),
            )
            fills[identity] = (
                max(previous_quantity, event.last_executed_quantity),
                previous_has_fee
                or (
                    event.commission is not None
                    and event.commission_asset is not None
                ),
            )
        for quantity, has_fee in fills.values():
            if not has_fee:
                return False
            accounted_quantity += quantity
        return accounted_quantity >= order.cumulative_quantity

    def _hedge_fill_history_is_complete(
        self,
        session: FundingSession,
    ) -> bool:
        for action in self._actions.list_actions(session.execution_id):
            if (
                action.action_type
                != FundingCommandKind.SUBMIT_HEDGE.value
                or action.client_order_id is None
            ):
                continue
            order = self._orders.get(action.client_order_id)
            if (
                order is not None
                and order.cumulative_quantity > ZERO
                and not self._fill_history_is_complete(order)
            ):
                return False
        return True

    def _order_role(
        self,
        session: FundingSession,
        order: OrderRecord,
    ) -> FundingOrderRole | None:
        if order.intent.client_order_id == session.maker_client_order_id:
            return FundingOrderRole.MAKER
        if any(
            action.action_type == FundingCommandKind.SUBMIT_HEDGE.value
            and action.client_order_id == order.intent.client_order_id
            for action in self._actions.list_actions(session.execution_id)
        ):
            return FundingOrderRole.HEDGE
        return None

    def _reserve(
        self,
        session: FundingSession,
        commands: tuple[FundingPolicyCommand, ...],
        source_event_id: str,
        observed_actions: tuple[FundingAction, ...],
    ) -> tuple[FundingAction, ...]:
        actions = tuple(
            self._make_action(session, command, source_event_id)
            for command in commands
        )
        kinds = {command.kind for command in commands}
        next_status = session.status
        if FundingCommandKind.PAUSE in kinds:
            next_status = FundingSessionStatus.PAUSED
        elif FundingCommandKind.RECOVER in kinds:
            next_status = FundingSessionStatus.RECOVERING
        elif FundingCommandKind.SUBMIT_HEDGE in kinds:
            next_status = FundingSessionStatus.HEDGING
        # Persist stop status before dispatching cancellation. Its synthetic
        # response must never plan a fresh hedge during recovery.
        if not self._actions.save_decision(
            session, actions,
            expected_actions=observed_actions if next_status in _ENTERING else None,
            next_status=next_status,
        ):
            _trace(
                "WAIT", "concurrent decision already reserved",
                execution_id=session.execution_id,
            )
            return ()
        persisted = tuple(
            self._actions.get_action(action.action_id) or action for action in actions
        )
        for action in persisted:
            _trace(
                "ACTION", "durable action persisted",
                action_id=action.action_id,
                type=action.action_type,
                status=action.status,
                client_order_id=action.client_order_id,
                quantity=action.requested_quantity,
                source_event_id=source_event_id,
            )
        return persisted

    @staticmethod
    def _make_action(
        session: FundingSession,
        command: FundingPolicyCommand,
        source_event_id: str,
    ) -> FundingAction:
        quantity_key = (
            format(command.quantity, "f")
            if command.quantity is not None
            else ""
        )
        digest = hashlib.sha256(
            (
                f"{session.execution_id}:{source_event_id}:"
                f"{command.kind.value}:{quantity_key}"
            ).encode("utf-8")
        ).hexdigest()[:24]
        action_id = f"fra-{digest}"
        client_order_id = (
            f"frh-{digest}"
            if command.kind is FundingCommandKind.SUBMIT_HEDGE
            else session.maker_client_order_id
        )
        return FundingAction(
            action_id=action_id,
            execution_id=session.execution_id,
            source_event_id=source_event_id,
            action_type=command.kind.value,
            client_order_id=client_order_id,
            requested_quantity=command.quantity,
        )

    @staticmethod
    def _no_action_reason(context: FundingPolicyContext) -> str:
        if context.hedge.pending_quantity > ZERO:
            return "an existing Spot hedge is still pending"
        if context.hedge.uncovered_quantity == ZERO:
            return "no confirmed unhedged Perp quantity"
        if context.hedge.tradable_quantity == ZERO:
            return "residual quantity is below Spot trading minimums"
        return "event does not require an action under the current policy"

    @staticmethod
    def _fallback_event_id(event: OrderEvent) -> str:
        digest = hashlib.sha256(
            (
                f"{event.client_order_id}:{event.kind.value}:"
                f"{event.cumulative_quantity}:{event.reconciled_state}:"
                f"{event.occurred_at.isoformat()}"
            ).encode("utf-8")
        ).hexdigest()[:24]
        return f"local-{digest}"

    @staticmethod
    def _event_from_dispatch(
        action: FundingAction,
        order: OrderRecord,
    ) -> OrderEvent:
        if order.state is OrderState.REJECTED:
            kind = OrderEventKind.REJECTED
        elif order.state is OrderState.CANCELED:
            kind = OrderEventKind.CANCELED
        elif order.state is OrderState.EXPIRED:
            kind = OrderEventKind.EXPIRED
        elif order.state is OrderState.UNKNOWN:
            kind = OrderEventKind.REQUEST_TIMED_OUT
        else:
            kind = OrderEventKind.RECONCILED
        return OrderEvent(
            kind=kind,
            client_order_id=order.intent.client_order_id,
            event_id=(
                f"dispatch:{action.action_id}:{order.state.value}:"
                f"{order.cumulative_quantity}"
            ),
            cumulative_quantity=order.cumulative_quantity,
            average_price=order.average_price,
            exchange_order_id=order.exchange_order_id,
            reconciled_state=order.state,
            reason=order.rejection_reason,
        )
