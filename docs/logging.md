# Structured Logging Guide

`fastapi-observer` emits structured request and WebSocket diagnostics and provides an optional
non-blocking JSON logging pipeline. By default it configures logging; established applications
can keep their own pipeline with `configure_logging=False`.

## Application-owned logging

Configure your application logger first, then install diagnostics:

```python
from fastapiobserver import install_observability

# Your existing logging configuration, including your redaction, is in place.
install_observability(app, configure_logging=False)
```

This option preserves root, application and Uvicorn handlers, filters, formatters,
levels and propagation settings. It adds no output handler, queue, log processor
or log exporter. Each diagnostic follows the application's existing routing and
level rules. Uvicorn access logs stay enabled when your application has enabled them.

The `fastapiobserver.middleware` logger captures `request_id`, `user_context` and
available `trace_id` / `span_id` before existing logger filters and handlers run.
This also works with application-owned queues: formatting on another thread
does not lose the request context. Request fields remain on `LogRecord.event`;
your formatter must serialize `event` and the correlation attributes to include
them in output.

The application owns output sanitization, including free text, captured context
and exceptions. Body-capture controls and captured-body masking still apply,
but `SecurityPolicy` does not sanitize the application's output handlers.
`OBS_LOG_*` pipeline controls (levels, sampling, held logs, files, queues and
sinks), registered log filters/enrichers and `otel_logs_settings` do not configure
the application pipeline. `OBS_LOG_EXCLUDE_PATHS` does apply, because it decides which
request lines are logged at all. Runtime-control requests to change log levels return `409`.
Request metrics, database/HTTP diagnostics, the event-loop watchdog and optional
tracing and metric export remain available; see
[OpenTelemetry ownership](opentelemetry.md#application-owned-logging-and-opentelemetry).

For correlation on your application's own records, you can attach `RequestIdFilter`
and `TraceContextFilter` from `fastapiobserver.logging` to your producer-side handlers.
See [`examples/existing_logging_app.py`](https://github.com/Vitaee/FastapiObserver/blob/main/examples/existing_logging_app.py)
for a runnable stdlib JSON integration. The rest of this page describes the default
library-owned pipeline.

## What Gets Logged on Requests and WebSockets

Request middleware emits one primary event per HTTP request or WebSocket session:

| Message | Level | Trigger |
|---|---|---|
| `request.completed` | `INFO` | Successful HTTP response (`< 400`) |
| `request.client_error` | `WARNING` | Client-side HTTP errors (`4xx`) |
| `request.server_error` | `ERROR` | Server-side HTTP errors (`5xx` without exception) |
| `request.failed` | `ERROR` + traceback | Unhandled exception in HTTP request path. `status_code` is what the client got, also from your app's own `Exception` handler |
| `request.cancelled` | `WARNING` | Cancelled before completion (`status_code` is `499` if no response started) |
| `request.client_disconnected` | `WARNING` | Application received `http.disconnect` before response completion and ran on (`after_disconnect_ms` and `after_disconnect_calls` report wasted work). See [servers](servers.md) |
| `websocket.closed` | `INFO` | Accepted WebSocket closed by either side, including a client disconnect the handler does not catch (`close_code`, `messages_sent`, `messages_received`, `bytes_sent`, `bytes_received`) |
| `websocket.rejected` | `WARNING` | WebSocket closed before `websocket.accept` |
| `websocket.failed` | `ERROR` + traceback | Unhandled exception during WebSocket session, other than `WebSocketDisconnect` |

Standard request event fields include:
- `method`, `path`, `status_code`, `client_ip`, `error_type`, and OTel aliases (`http.request.method`, `url.path`, `http.response.status_code`)
- `http.route`: the matched route template, omitted when no route matched, or when a middleware answered before routing
- `duration_ms` and `app_duration_ms`
- `response_start_ms`, `first_body_ms`, `stream_duration_ms`, and `response_bytes` (total response body bytes sent). See [route and timing](request-diagnostics.md#route-and-timing)
- `response_completed`, `cancelled`, `client_disconnected`, `after_disconnect_ms` and `after_disconnect_calls`. See [client disconnects](servers.md#client-disconnects-and-shutdown)
- `diagnostics` and, on `422` responses, `validation_errors`. See [per-request diagnostics](request-diagnostics.md#per-request-diagnostics-and-422-validation-errors)
- `observation` and `log_sampling`: see [observation coverage](request-diagnostics.md#observation-coverage) and [sampling policy](request-diagnostics.md#sampling-policy-and-delivery)
- `db` and `http`: count and total duration of completed database queries and outbound HTTP calls. See [database tracing](db-tracing.md#query-count-and-time-on-the-request-line) and [HTTP diagnostics](opentelemetry.md#outbound-http-diagnostics).

A request that a middleware answers by itself, such as a CORS preflight, a `401` or a `504`,
gets its line, metrics and request ID too, wherever that middleware was added. If a middleware
added after `install_observability()` replaces a finished response, for example a `404` with
a page of its own, the line describes the original one. Add such a middleware first.

Install the library on the outermost app only. A mounted app with an installation of its own
logs and counts each of its requests a second time.

### What the durations mean

`duration_ms` and the HTTP duration histogram start at middleware entry and stop
after the final response body has been passed to ASGI `send` (or after final
trailers). They include handler work, serialization and streaming, and exclude
work performed after the response.

`app_duration_ms` stops when the ASGI application returns or raises, including
background tasks and dependency cleanup. The request line is written then, while
HTTP metrics are recorded once when the response finishes.

`response_completed=false` means no final send was observed (`duration_ms`
measures time until interruption). Database and HTTP totals cover work completed
before the application ends, including background tasks, so their summed durations
can exceed `duration_ms` when calls overlap or run after the response.

## Debug logs for failed requests

Set `OBS_LOG_LEVEL_ON_ERROR` below `OBS_LOG_LEVEL` to buffer a request's lower-level lines in memory while it runs:

```bash
OBS_LOG_LEVEL=INFO
OBS_LOG_LEVEL_ON_ERROR=DEBUG
```

- If the request ends in a `5xx` or an unhandled exception, up to the last 200 held lines are flushed just before `request.failed` or `request.server_error` with the same `request_id` and `trace_id`.
- Otherwise they are dropped. Their values were copied when they were logged, but nothing was formatted or queued.
- A message longer than 32 KiB, held or not, is cut to that length and ends with `... [N characters cut]`.
- A level set through the [runtime control plane](runtime-control.md) replaces `OBS_LOG_LEVEL`, and holding stays active.

## Sampling request logs

To sample successful `INFO` requests while retaining all warnings, errors, and slow requests:

```bash
OBS_LOG_SAMPLE_RATE=0.1         # Keep 10% of fast 2xx/3xx request logs
OBS_LOG_SLOW_REQUEST_MS=1000    # Always keep requests >= 1000 ms
```

- A request is kept or dropped as a whole, including its terminal `request.completed` line. Unsampled `INFO` requests skip terminal event dictionary construction and sanitization entirely.
- Any request that fails (`5xx` or unhandled exception) or takes `OBS_LOG_SLOW_REQUEST_MS` or longer is written in full. Lines at `WARNING` or higher are always written, but don't bring the request's other lines with them.
- Prometheus metrics still count every request.
- WebSocket sessions are not sampled. A session can stay open for hours, so its lines are written as they happen.
- Decisions use OpenTelemetry's `TraceIdRatioBased` rule when a `trace_id` is present, or a hash of `request_id` otherwise, keeping whole requests aligned across services.

## Leaving out health checks

Probes and metric scrapes can write most of an app's request lines. To leave them out:

```bash
OBS_LOG_EXCLUDE_PATHS=/health,/metrics
```

- Requests to these paths write no `request.completed` line. A request that ends with a `4xx`, a `5xx` or an exception, or takes `OBS_LOG_SLOW_REQUEST_MS` or longer, still writes its line.
- An entry is a full path or a route template, such as `/jobs/{job_id}`, with or without a trailing slash. `/health` does not match `/healthcare`.
- Lines your own code logs during these requests are still written.
- Metrics and traces have lists of their own: [`OBS_METRICS_EXCLUDE_PATHS`](configuration.md#metrics) and `OBS_OTEL_EXCLUDED_URLS`.

## Calls that block the event loop

A synchronous call inside `async def` (`requests.get`, `time.sleep`, sync DB driver) stalls every concurrent request on that worker. Enable the watchdog via the `production` profile (`250 ms`) or explicitly:

```bash
OBS_LOOP_BLOCK_THRESHOLD_MS=200
```

When the loop stalls past the threshold, the watchdog thread logs one warning per block with the offending call stack and tags in-flight requests with `"event_loop.blocked"` in their `diagnostics` array. It checks four times per threshold, so a stall less than a quarter over it can go unnoticed:

```json
{"level": "WARNING", "logger": "fastapiobserver.event_loop", "message": "event_loop.blocked", "event": {"blocked_ms": 212, "stack": "...  File \"/app/orders.py\", line 41, in get_order\n    rates = requests.get(RATES_URL).json()\n"}}
```

## Garbage-collection pauses

A garbage collection stops every thread until it ends. An old-generation collection
on a large heap can take hundreds of milliseconds, and Python reports no duration
for it. From the app's lifespan on, the library times each collection. An HTTP request
that collections stopped for 100 ms or more in total gets `"gc.pause"` in its
`diagnostics` and the time in `gc_pause_ms`, and `fastapiobserver_gc_pause_total`
counts it (skipped on WebSocket sessions):

```json
{"message": "request.completed", "event": {"http.route": "/orders", "duration_ms": 912.4, "diagnostics": ["gc.pause"], "gc_pause_ms": 847}}
```

Collections that often pause long usually come from many long-lived objects;
`gc.freeze()` after startup keeps the objects created at import out of later
collections.

## Full thread and database pools

Two pools make requests wait without using CPU:
- AnyIO's thread pool runs sync (`def`) endpoints and dependencies (40 threads by default).
- SQLAlchemy's `QueuePool` hands out at most `pool_size + max_overflow` connections.

`fastapi-observer` checks both as each request starts and ends, tags affected requests in `event.diagnostics`, and warns at most once a minute per pool. A full connection pool is reported again within that minute if other code now holds most of its connections, since the first warning named someone else:

```json
{"level": "WARNING", "logger": "fastapiobserver.pools", "message": "threadpool.saturated", "event": {"busy": 40, "limit": 40, "waiting": 12}}
{"level": "WARNING", "logger": "fastapiobserver.pools", "message": "db.pool_exhausted", "event": {"engine": "postgresql://app@db/orders", "checked_out": 15, "limit": 15, "holders": [{"route": "/reports/{report_id}", "code.file.path": "/app/reports.py", "code.line.number": 82, "code.function.name": "reports.build", "connections": 14, "longest_held_ms": 48210}, {"code.file.path": "/app/jobs.py", "code.line.number": 17, "code.function.name": "jobs.sync_prices", "connections": 1, "longest_held_ms": 950}]}}
```

`holders` says who has the connections at that moment, since the request that finds
the pool full is rarely the one that filled it:

- There is one entry per route and line of code, the longest held first, and at most 10: those with the most connections. `connections` counts the entry's connections, and `longest_held_ms` is the age of its oldest.
- `code.*` is the application line that took the connection. With an ORM session that is its first query, not where the session was made.
- `route` is missing for code outside a request, such as the job above, and for a connection taken before routing, as in a middleware, until the route is known.
- A request that has already been answered is still listed while it holds a connection, such as a sync endpoint that runs on after a timeout.
- Connections that are still being opened, or were taken before the library knew the engine, are only in `checked_out`.

To see how full they are before that happens, use the [pool metrics](advanced.md#thread-and-connection-pools).

## JSON Schema Contract

| Field | Purpose |
|---|---|
| `timestamp`, `level`, `logger`, `message` | UTC time, severity, logger name, and event name |
| `app_name`, `service`, `environment`, `version` | Service identity |
| `log_schema_version`, `library`, `library_version` | Schema and producer identity |
| `request_id`, `trace_id`, `span_id`, `user_context` | Correlation and plugin context |
| `event` | Structured request/diagnostic payload. An `event` that isn't a dict is written as `{"value": ...}` |
| `error` | Structured exception payload (`type`, `message`, `stacktrace`, `fingerprint`) |
| `stack_info` | The stack of a line logged with `stack_info=True` |

Exception payloads include `error.fingerprint` (a 128-bit digest of the exception type and normalized call frames, excluding dynamic message text and line numbers) and mask URL credentials and the values that database and validation errors repeat in `error.message` and `error.stacktrace`. See [what redaction covers](security.md#what-redaction-covers). Either text loses its middle when it is longer than 32 KiB.

## Output, Queue, and Shutdown Behavior

- A line holds what `event`, `user_context` and your other `extra` fields were when you logged it. They become dicts, lists, text and numbers right then, on the thread that logs, and so does an exception's text. So your code can go on changing its objects, and the log thread never uses your database session. Enrichers get these values, not your objects.
- A database model with a `__repr__` that reads expired columns loads them again when you log it, like any other use of the model after a commit. That starts a transaction, so the session has a connection until you end it.
- A `__str__()`, `__repr__()` or mapping of your own runs while you log. If it takes a lock that the logging code already holds, use an `RLock`, or both wait forever.
- A value that can't be logged doesn't cost the line. One whose `str()` fails becomes `<unprintable Order object>`, arguments that don't fit the message are left out of it with `[arguments not formatted: TypeError]`, and if an enricher or `event` itself fails, the line has `"event": {"log_format_error": "<ExceptionType>"}` instead. If your own `sanitize_payload` fails on that line too, its message is withheld.
- JSON logs go to `stdout`. `OBS_LOG_DIR` also writes them to a rotating `app.log` there, which worker processes can share, except on Windows. For OTLP, set `OBS_OTEL_LOGS_ENABLED=true` and `OBS_OTEL_LOGS_MODE` to `both`, or to `otlp` to drop the local logs.
- Uvicorn logs route through the same queue, and duplicate `uvicorn.access` lines are suppressed automatically.
- HTTPX's `INFO` line for each call is off, because [its URL can hold a key](security.md#what-redaction-covers). `logging.getLogger("httpx").setLevel(logging.INFO)` turns it on.
- The bounded in-memory queue supports `drop_oldest` (default), `drop_newest`, and `block`, with per-sink circuit breakers. When it is full and drops lines, a `log_queue.dropped` warning says how many. See [bounded queue](advanced.md#bounded-queue-and-overflow-policy) and [sink circuit breaker](advanced.md#sink-circuit-breaker).
- `flush_logging(timeout_seconds=5.0)` and `shutdown_logging()` drain queued records cleanly when the FastAPI lifespan ends. At process exit the queue is drained too, and what your own `atexit` handlers log after that is written directly. Only with `OBS_OTEL_LOGS_MODE=otlp` are such lines lost, because OpenTelemetry has stopped its export by then.
