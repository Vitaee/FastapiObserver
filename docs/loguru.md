# Loguru Coexistence Guide

This guide shows how to keep existing `loguru` call sites while routing logs through `fastapi-observer` for:
- request/trace correlation
- redaction/sanitization
- bounded queue handling
- sink circuit-breaker protection

## Install

```bash
pip install "fastapi-observer[loguru]"
```

## Recommended Architecture

Use one logging pipeline:

`loguru` calls -> bridge -> stdlib root logger -> `fastapi-observer` queue/sinks

This avoids duplicated sink config and keeps security policy enforcement in one place.

## Minimal Setup

```python
from fastapi import FastAPI
from loguru import logger as loguru_logger

from fastapiobserver import (
    ObservabilitySettings,
    install_loguru_bridge,
    install_observability,
)

app = FastAPI()

settings = ObservabilitySettings(
    app_name="orders-api",
    service="orders",
    environment="production",
)
install_observability(app, settings)

# Stop Loguru from writing to stderr itself, which bypasses redaction.
loguru_logger.remove()
# Forward all Loguru records into fastapi-observer's stdlib pipeline.
bridge_id = install_loguru_bridge()

loguru_logger.bind(event={"component": "checkout"}).info("payment.started")
```

`remove()` drops every handler that Loguru has, by default one on stderr. Without it,
each line is also written there as Loguru formats it, with nothing masked and, in
tracebacks, the values of local variables. Add your own sinks after it.

## Structured Context

`loguru` bound fields are forwarded as stdlib `extra` fields.  
If you bind an `event` dict, it is preserved by `StructuredJsonFormatter`.

```python
loguru_logger.bind(
    request_id="req-123",
    event={"order_id": "ord-42", "phase": "validate"},
).info("order.validation")
```

Loguru's own levels keep their names, so `logger.success(...)` is written with
`"level": "SUCCESS"`.

## `enqueue=True`

You don't need it to keep logging off the request's thread, as `fastapi-observer` has a
queue of its own. It is for logging from several processes. With
`install_loguru_bridge(enqueue=True)`, a line keeps the request ID, user context and
trace IDs of its request, but `OBS_LOG_SAMPLE_RATE` and `OBS_LOG_LEVEL_ON_ERROR` treat
it as written outside a request.

## Removing the Bridge

```python
from fastapiobserver.loguru import remove_loguru_bridge

remove_loguru_bridge(bridge_id)
```

## Loop-Safety Rule

Do not install both directions at the same time:
- Loguru -> stdlib bridge (this guide)
- stdlib -> Loguru intercept

Running both in one process can create recursive log loops.
