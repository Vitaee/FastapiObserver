from __future__ import annotations

import atexit
import logging
import logging.handlers
import queue
import sys
import threading
from collections.abc import Iterable
from contextlib import suppress
from typing import Literal, cast

from ..config import ObservabilitySettings
from ..security import SecurityPolicy
from ..sinks import build_sink_handlers, get_registered_sinks
from .circuit_breaker import SinkCircuitBreakerHandler
from .filters import PluginLogFilter, RequestIdFilter, TraceContextFilter
from .formatter import StructuredJsonFormatter
from .held import HeldLogFilter
from .queueing import (
    DrainingQueueListener,
    OverflowPolicyQueueHandler,
    ReentrantQueue,
    _LOG_QUEUE_TELEMETRY,
)

_LOGGER = logging.getLogger("fastapiobserver.logging")
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
# These log each call's full URL at INFO, and its path or query can hold a key.
_HTTP_CLIENT_LOGGERS = ("httpx", "httpx2")


def get_managed_output_handlers() -> list[logging.Handler]:
    """Return the currently managed output handlers."""
    import fastapiobserver.logging.state as state

    with state._LOGGING_LOCK:
        return list(state._MANAGED_OUTPUT_HANDLERS)


def shutdown_logging() -> None:
    """Flush and stop managed logging components.

    Safe to call multiple times.
    """
    import fastapiobserver.logging.state as state

    with state._LOGGING_LOCK:
        _teardown_handlers_locked(suppress_errors=True)
        if state._QUEUE_LISTENER is None:
            _LOG_QUEUE_TELEMETRY.reset(
                log_queue=None,
                queue_capacity=0,
                overflow_policy="drop_oldest",
            )


def flush_logging(timeout_seconds: float = 5.0) -> bool:
    """Wait until queued records are written, then flush the outputs.

    Logging keeps running, for other apps in the process and for this one if it
    starts again.
    Returns false on a deadline or output flush failure. Sink I/O stays on the
    listener thread, so a blocked flush does not extend the caller's deadline.
    """
    import fastapiobserver.logging.state as state

    listener = state._QUEUE_LISTENER
    if listener is None:
        return True
    return listener.flush(timeout_seconds)


def _teardown_handlers_locked(suppress_errors: bool = True) -> None:
    """Safely stop listeners, unregister managed handlers, and close outputs."""
    import fastapiobserver.logging.state as state

    errors: list[Exception] = []

    # Stop admissions before inserting the sentinel: nothing would write a record
    # that is queued after it.
    root_logger = logging.getLogger()
    for handler in list(state._MANAGED_HANDLERS):
        root_logger.removeHandler(handler)
        try:
            if isinstance(handler, OverflowPolicyQueueHandler):
                handler.stop_accepting()
            handler.close()
        except Exception as exc:
            if not suppress_errors:
                errors.append(exc)
            _LOGGER.debug(
                "logging.managed_handler.close_failed",
                exc_info=True,
                extra={"_skip_enrichers": True},
            )

    listener = state._QUEUE_LISTENER
    if listener is not None:
        try:
            listener.stop()
        except Exception:
            # A failed stop is not permission to close sinks still in use.
            # Keep the listener and its outputs available for a later retry.
            if not suppress_errors:
                raise
            _LOGGER.debug(
                "logging.queue_listener.stop_failed",
                exc_info=True,
                extra={"_skip_enrichers": True},
            )
            return
    state._QUEUE_LISTENER = None

    for output_handler in state._MANAGED_OUTPUT_HANDLERS:
        try:
            output_handler.close()
        except Exception as exc:
            if not suppress_errors:
                errors.append(exc)
            _LOGGER.debug(
                "logging.output_handler.close_failed",
                exc_info=True,
                extra={"_skip_enrichers": True},
            )
            
    state._MANAGED_OUTPUT_HANDLERS = []
    state._SINK_CIRCUIT_BREAKERS = []
    state._HELD_LOG_FILTER = None
    state._MANAGED_HANDLERS.clear()

    if errors and not suppress_errors:
        if len(errors) == 1:
            raise errors[0]
        error_details = "\n".join(f"  - {type(e).__name__}: {str(e)}" for e in errors)
        raise RuntimeError(
            f"Multiple errors during logging teardown:\n{error_details}"
        ) from errors[0]


def setup_logging(
    settings: ObservabilitySettings,
    *,
    force: bool = True,
    security_policy: SecurityPolicy | None = None,
    logs_mode: Literal["local_json", "otlp", "both"] = "local_json",
    extra_handlers: list[logging.Handler] | None = None,
) -> None:
    """Configure the root logger with structured JSON output."""
    import fastapiobserver.logging.state as state

    with state._LOGGING_LOCK:
        root_logger = logging.getLogger()
        managed_handlers = [
            handler
            for handler in root_logger.handlers
            if handler in state._MANAGED_HANDLERS
        ]

        if managed_handlers and not force:
            return

        _teardown_handlers_locked(suppress_errors=False)
        _LOG_QUEUE_TELEMETRY.reset(
            log_queue=None,
            queue_capacity=settings.log_queue_max_size,
            overflow_policy=settings.log_queue_overflow_policy,
        )

        formatter = StructuredJsonFormatter(settings=settings, security_policy=security_policy)

        # Build output handlers based on logs_mode
        output_handlers: list[tuple[logging.Handler, str]] = []
        if logs_mode in ("local_json", "both"):
            output_handlers = build_sink_handlers(settings, formatter)
            
        extra_output_handlers: list[tuple[logging.Handler, str]] = []
        if extra_handlers:
            for h in extra_handlers:
                extra_output_handlers.append((h, h.__class__.__name__.lower()))
                
        all_output_handlers = output_handlers + extra_output_handlers
        if not all_output_handlers:
            raise RuntimeError(
                "Logging setup resolved zero output handlers. "
                "Configure at least one local sink or OTLP handler."
            )
        for output_handler, _ in all_output_handlers:
            if output_handler.formatter is None:
                output_handler.setFormatter(formatter)

        managed_output_handlers, sink_breakers = _wrap_sink_handlers(
            all_output_handlers,
            failure_threshold=settings.sink_circuit_breaker_failure_threshold,
            recovery_timeout_seconds=settings.sink_circuit_breaker_recovery_timeout_seconds,
            enabled=settings.sink_circuit_breaker_enabled,
        )
        state._SINK_CIRCUIT_BREAKERS = sink_breakers

        log_queue = ReentrantQueue(settings.log_queue_max_size)
        _LOG_QUEUE_TELEMETRY.reset(
            log_queue=log_queue,
            queue_capacity=settings.log_queue_max_size,
            overflow_policy=settings.log_queue_overflow_policy,
        )
        queue_handler = OverflowPolicyQueueHandler(
            log_queue,
            overflow_policy=settings.log_queue_overflow_policy,
            block_timeout_seconds=settings.log_queue_block_timeout_seconds,
            telemetry=_LOG_QUEUE_TELEMETRY,
        )
        # OTLP, custom sinks and handlers may read any attribute of a record.
        queue_handler.keep_everything = bool(extra_handlers or get_registered_sinks())
        _configure_queue_handler(queue_handler)
        level = logging.getLevelName(settings.log_level)
        lowest_level = level
        if settings.log_level_on_error is not None:
            lowest_level = min(level, logging.getLevelName(settings.log_level_on_error))
        if lowest_level < level or settings.log_sample_rate < 1:
            held_filter = HeldLogFilter(
                queue_handler, level, lowest_level, settings.log_sample_rate
            )
            queue_handler.addFilter(held_filter)
            state._HELD_LOG_FILTER = held_filter
        set_log_level(level)
        root_logger.addHandler(queue_handler)

        listener = DrainingQueueListener(queue_handler, *managed_output_handlers)
        listener.start()
        state._QUEUE_LISTENER = listener
        state._MANAGED_OUTPUT_HANDLERS = managed_output_handlers
        _flush_when_multiprocessing_ends_a_child()
        _ensure_atexit_hook_locked()
        _ensure_fork_reinitialization_locked()

        for name in _UVICORN_LOGGERS:
            uvicorn_logger = logging.getLogger(name)
            uvicorn_logger.handlers = []
            uvicorn_logger.propagate = True
        for name in _HTTP_CLIENT_LOGGERS:
            client_logger = logging.getLogger(name)
            if client_logger.level == logging.NOTSET:  # a level the application set stays
                client_logger.setLevel(logging.WARNING)


def set_log_level(level: int) -> None:
    """Set the log level, at startup and from the runtime control plane.

    With ``OBS_LOG_LEVEL_ON_ERROR`` below *level*, the root logger stays at that
    lower level so the records are created, and the held-log filter applies
    *level* instead.
    """
    import fastapiobserver.logging.state as state

    root_level = level
    held_filter = state._HELD_LOG_FILTER
    if held_filter is not None:
        held_filter.level = level
        root_level = min(level, held_filter.lowest_level)
    logging.getLogger().setLevel(root_level)
    for name in _UVICORN_LOGGERS:
        logging.getLogger(name).setLevel(level)


def get_log_level() -> str:
    """The level records are written at, as set by :func:`set_log_level`."""
    import fastapiobserver.logging.state as state

    held_filter = state._HELD_LOG_FILTER
    level = (
        held_filter.level
        if held_filter is not None
        else logging.getLogger().getEffectiveLevel()
    )
    return logging.getLevelName(level)


def _configure_queue_handler(handler: logging.Handler) -> None:
    import fastapiobserver.logging.state as state
    handler.addFilter(RequestIdFilter())
    handler.addFilter(TraceContextFilter())
    handler.addFilter(PluginLogFilter())
    state._MANAGED_HANDLERS.add(handler)


def _ensure_atexit_hook_locked() -> None:
    import fastapiobserver.logging.state as state
    if state._ATEXIT_HOOK_REGISTERED:
        return
    atexit.register(_write_directly_at_exit)
    state._ATEXIT_HOOK_REGISTERED = True


def _write_directly_at_exit() -> None:
    """Write what is queued, and keep logging for the ``atexit`` handlers that follow.

    What the application registered before its setup runs after this. ``logging`` closes
    the outputs at the very end.
    """
    import fastapiobserver.logging.state as state

    with state._LOGGING_LOCK, suppress(TimeoutError):  # an output is stuck
        if state._QUEUE_LISTENER is not None:
            state._QUEUE_LISTENER.write_directly()


def _ensure_fork_reinitialization_locked() -> None:
    import os
    import fastapiobserver.logging.state as state
    if getattr(state, "_FORK_HOOK_REGISTERED", False):
        return
    if hasattr(os, "register_at_fork"):
        os.register_at_fork(
            before=_pause_queue_listener,
            after_in_parent=_resume_queue_listener,
            after_in_child=_restart_queue_listener_in_child,
        )
    setattr(state, "_FORK_HOOK_REGISTERED", True)


def _pause_queue_listener() -> None:
    import fastapiobserver.logging.state as state

    if state._QUEUE_LISTENER is not None:
        state._QUEUE_LISTENER.pause_for_fork()


def _resume_queue_listener() -> None:
    import fastapiobserver.logging.state as state

    if state._QUEUE_LISTENER is not None:
        state._QUEUE_LISTENER.resume_after_fork()


def _replace_stuck_streams(handlers: Iterable[logging.Handler]) -> None:
    """Open the outputs' files again. The parent was writing to the streams at the fork, and
    their locks stay taken in this child."""
    import fastapiobserver.logging.state as state

    for handler in handlers:
        output = getattr(handler, "_delegate", handler)  # inside its circuit breaker
        if isinstance(output, logging.StreamHandler):
            stuck = output.stream
            state._STUCK_STREAMS.append(stuck)  # to garbage collect it is to wait for its lock
            with suppress(Exception):  # not a file
                output.stream = open(
                    stuck.fileno(), "w", encoding=stuck.encoding, errors=stuck.errors, closefd=False
                )


def _flush_when_multiprocessing_ends_a_child() -> None:
    """A child of ``multiprocessing`` skips ``atexit`` and only runs finalizers of its own."""
    import fastapiobserver.logging.state as state

    util = sys.modules.get("multiprocessing.util")
    if util is None:
        return
    if not state._WATCHES_MULTIPROCESSING_CHILDREN:
        # A child may first clear its finalizers, those it inherited and those of the
        # modules it imported so far, and then calls what is registered here.
        util.register_after_fork(state, lambda _: _flush_when_multiprocessing_ends_a_child())
        state._WATCHES_MULTIPROCESSING_CHILDREN = True
    if sys.modules["multiprocessing.process"].parent_process() is None:
        return
    flush = state._MULTIPROCESSING_FLUSH
    if flush is None or not flush.still_active():
        # The low priority puts this after the application's finalizers, which may log.
        state._MULTIPROCESSING_FLUSH = util.Finalize(None, flush_logging, exitpriority=-1000)


def _restart_queue_listener_in_child() -> None:
    import fastapiobserver.logging.state as state

    # No thread in the child can release a vanished parent's module locks.
    state._LOGGING_LOCK = threading.Lock()
    for module_name, attribute, factory in (
        ("fastapiobserver.logging.volume", "_LOCK", threading.RLock),
        # The parent's lines aren't the child's, and every worker would count them.
        ("fastapiobserver.logging.volume", "_BYTES_BY_ROUTE", dict),
        ("fastapiobserver.request_context", "_CALLS_LOCK", threading.RLock),
        ("fastapiobserver.otel.settings", "_RUNTIME_LOCK", threading.RLock),
        ("fastapiobserver.plugins", "_LOCK", threading.RLock),
        ("fastapiobserver.sinks.registry", "_SINK_REGISTRY_LOCK", threading.RLock),
    ):
        module = sys.modules.get(module_name)
        if module is not None:
            setattr(module, attribute, factory())
    listener = state._QUEUE_LISTENER
    if listener is not None:
        # Another thread of the parent may have held any lock at the moment of
        # the fork, and no thread in the child will release it. So don't touch
        # the inherited queue, not even to drain it: its records are the
        # parent's to write. Give the child fresh locks and a fresh queue.
        _LOG_QUEUE_TELEMETRY._lock = threading.RLock()
        for breaker in state._SINK_CIRCUIT_BREAKERS:
            breaker._lock = threading.Lock()
        # Taken for the fork, by a thread that can have another ID here. If the parent was
        # exiting, records are still written under it, see write_directly().
        listener._writing = threading.RLock()
        queue_handler = listener.queue_handler
        old_queue = cast(queue.Queue[logging.LogRecord], queue_handler.queue)
        new_queue = ReentrantQueue(old_queue.maxsize)
        _LOG_QUEUE_TELEMETRY.reset(
            log_queue=new_queue,
            queue_capacity=new_queue.maxsize,
            overflow_policy=_LOG_QUEUE_TELEMETRY._overflow_policy,
        )
        queue_handler.queue = new_queue
        if listener.stuck_at_fork:
            _replace_stuck_streams(listener.handlers)
        new_listener = DrainingQueueListener(queue_handler, *listener.handlers)
        state._QUEUE_LISTENER = new_listener
        new_listener.start()
        _flush_when_multiprocessing_ends_a_child()


def _wrap_sink_handlers(
    handlers_with_names: list[tuple[logging.Handler, str]],
    *,
    failure_threshold: int,
    recovery_timeout_seconds: float,
    enabled: bool,
) -> tuple[list[logging.Handler], list[SinkCircuitBreakerHandler]]:
    if not enabled:
        return [h for h, _ in handlers_with_names], []

    wrapped_handlers: list[logging.Handler] = []
    breakers: list[SinkCircuitBreakerHandler] = []
    seen_names: dict[str, int] = {}

    for delegate, base_name in handlers_with_names:
        normalized_name = base_name.strip().lower()
        if normalized_name in seen_names:
            seen_names[normalized_name] += 1
            sink_name = f"{normalized_name}_{seen_names[normalized_name]}"
        else:
            seen_names[normalized_name] = 1
            sink_name = normalized_name

        breaker = SinkCircuitBreakerHandler(
            sink_name=sink_name,
            delegate=delegate,
            failure_threshold=failure_threshold,
            recovery_timeout_seconds=recovery_timeout_seconds,
        )
        wrapped_handlers.append(breaker)
        breakers.append(breaker)

    return wrapped_handlers, breakers
