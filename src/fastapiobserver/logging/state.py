from __future__ import annotations

import logging
import threading
import weakref
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .circuit_breaker import SinkCircuitBreakerHandler
    from .held import HeldLogFilter
    from .queueing import DrainingQueueListener

_LOGGING_LOCK = threading.Lock()
_QUEUE_LISTENER: "DrainingQueueListener | None" = None
_MANAGED_OUTPUT_HANDLERS: list[logging.Handler] = []
_SINK_CIRCUIT_BREAKERS: list["SinkCircuitBreakerHandler"] = []
_MANAGED_HANDLERS: weakref.WeakSet[logging.Handler] = weakref.WeakSet()
_HELD_LOG_FILTER: "HeldLogFilter | None" = None
_ATEXIT_SHUTDOWN_REGISTERED = False
_FLUSHES_BEFORE_MULTIPROCESSING_EXIT = False
_STUCK_STREAMS: list[object] = []  # only in a child, see _replace_stuck_streams()
