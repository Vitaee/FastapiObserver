"""Each request's SQLAlchemy queries, counted from SQLAlchemy's own events.

The request line's ``db`` totals and the ``db.n_plus_one`` warning then work
without tracing, and see every request instead of only sampled ones. Queries
other clients make, such as Redis or a driver used directly, are counted from
their OpenTelemetry spans when tracing is on.

The same events tell who holds a pool's connections, for the ``db.pool_exhausted``
warning.
"""

from __future__ import annotations

import time
from typing import Any
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass

from .core.recording import CallHandle
from .request_context import (
    UNMATCHED_ROUTE,
    RequestState,
    _app_code_location,
    get_request_state,
)

# SQLAlchemy's instrumentation for OpenTelemetry; its spans would count twice.
SQLALCHEMY_INSTRUMENTATION = "opentelemetry.instrumentation.sqlalchemy"
_STARTED = "_fastapiobserver_call"
_RELATIONSHIP = "fastapiobserver_relationship"
_QUERY_OBSERVERS: ContextVar[tuple[Callable[[Any], None], ...]] = ContextVar(
    "native_query_observers", default=(),
)
# A line with every holder of a large pool would be long, and the oldest matter most.
_MAX_REPORTED_HOLDERS = 10


@dataclass(slots=True, eq=False)
class _Checkout:
    """A connection that is out of its pool, and who took it."""

    pool: Any
    state: RequestState | None  # None outside a request
    origin: dict[str, str | int]
    started: float

    def holder(self) -> dict[str, str | int]:
        """The route and the application line that took the connection, if known."""
        route = UNMATCHED_ROUTE if self.state is None else self.state.route
        return self.origin if route == UNMATCHED_ROUTE else {"route": route, **self.origin}


_checkouts: dict[Any, _Checkout] = {}  # by SQLAlchemy's connection record


def _has_query_hooks(engine: Any) -> bool:
    from sqlalchemy import event
    return all(event.contains(engine, name, callback) for name, callback in _QUERY_HOOKS)


def count_queries(engine: Any) -> None:
    """Add each query a sync SQLAlchemy ``Engine`` runs to its request's ``db`` totals."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    if isinstance(engine, Engine):
        for name, callback in _QUERY_HOOKS:
            if not event.contains(engine, name, callback):
                event.listen(engine, name, callback)
        pool = getattr(engine, "pool", None)
        if pool is not None:
            for pool_event, pool_callback in _POOL_HOOKS:
                # event.contains() goes by the pool's address. Engine.dispose() moves the
                # hooks to a new pool and keeps the old address, which Python can reuse.
                if pool_callback not in getattr(pool.dispatch, pool_event):
                    event.listen(pool, pool_event, pool_callback)
        from sqlalchemy.orm import Session

        # Once for every session in the process: the ORM event has no engine.
        if not event.contains(Session, "do_orm_execute", _label_relationship_load):
            event.listen(Session, "do_orm_execute", _label_relationship_load)


def _label_relationship_load(orm_execute_state: Any) -> None:
    """Carry a relationship's name, such as ``Order.items``, to its query, so an
    N+1 warning can name a lazy load even when no application code is running."""
    try:
        if orm_execute_state.is_relationship_load:
            orm_execute_state.update_execution_options(
                **{_RELATIONSHIP: str(orm_execute_state.loader_strategy_path[-1])[:200]}
            )
    except Exception:
        # A diagnostic must never fail the query it describes.
        pass


def _before(
    conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
) -> None:
    for observer in _QUERY_OBSERVERS.get():
        observer(conn.engine)
    if context is not None:
        state = get_request_state()
        setattr(context, _STARTED,
                CallHandle(state, "db", source="sqlalchemy") if state is not None else None)


def _after(
    conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
) -> None:
    call = getattr(context, _STARTED, None)
    if call is not None:
        options = getattr(context, "execution_options", None) or {}
        call.finish(statement=statement, relationship=options.get(_RELATIONSHIP))


def _error(context: Any) -> None:
    """Observe failed cursor attempts without changing SQLAlchemy's exception chain."""
    call = getattr(context.execution_context, _STARTED, None)
    if call is not None:
        from sqlalchemy.exc import IntegrityError
        category = ("integrity_error" if isinstance(context.sqlalchemy_exception, IntegrityError)
                    else "disconnect" if context.is_disconnect else "execution_error")
        call.finish(error=category)


def _checkout(dbapi_conn: Any, connection_record: Any, connection_proxy: Any) -> None:
    state = get_request_state()
    _checkouts[connection_record] = _Checkout(
        # Private, and missing it must not fail the app's checkout.
        pool=getattr(connection_proxy, "_pool", None),
        state=state,
        origin=_app_code_location() or {},
        started=time.perf_counter(),
    )
    if state is not None:
        state.on_db_checkout()


def _checkin(dbapi_conn: Any, connection_record: Any) -> None:
    checkout = _checkouts.pop(connection_record, None)
    if checkout is not None and checkout.state is not None:
        checkout.state.on_db_checkin(time.perf_counter() - checkout.started)


def connection_holders(pool: Any) -> list[dict[str, str | int]]:
    """Who holds *pool*'s connections: an entry per route and line of code that took
    some, with how many and for how long, the longest held first. If there are too many,
    those with the most connections are kept, since they fill the pool."""
    now = time.perf_counter()
    # list() first: other threads check connections out and in meanwhile.
    held = [checkout for checkout in list(_checkouts.values()) if checkout.pool is pool]
    held.sort(key=lambda checkout: checkout.started)
    holders: dict[tuple[Any, ...], dict[str, Any]] = {}
    for checkout in held:
        holder = checkout.holder()
        entry = holders.setdefault(tuple(holder.items()), {
            **holder,
            "connections": 0,
            "longest_held_ms": round((now - checkout.started) * 1000),
        })
        entry["connections"] += 1
    by_connections = sorted(holders, key=lambda key: holders[key]["connections"], reverse=True)
    kept = set(by_connections[:_MAX_REPORTED_HOLDERS])
    return [entry for key, entry in holders.items() if key in kept]


_QUERY_HOOKS = (("before_cursor_execute", _before), ("after_cursor_execute", _after),
                ("handle_error", _error))
# A detached connection has left its pool for good. SQLAlchemy also detaches those of async
# sessions that were never closed, and then there is no checkin.
_POOL_HOOKS = (("checkout", _checkout), ("checkin", _checkin), ("detach", _checkin))


__all__ = ["SQLALCHEMY_INSTRUMENTATION", "connection_holders", "count_queries"]
