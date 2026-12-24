# Advanced Operations

The queue and sink settings below apply to the default logging pipeline. For
`configure_logging=False`, see [application-owned logging](logging.md#application-owned-logging).
Runnable examples are listed in
[`examples/`](https://github.com/Vitaee/FastapiObserver/tree/main/examples).

### Middleware ordering for body capture

If response bodies are logged, install observability before middleware that changes them.
After it, the log has the compressed body, which can't be read or redacted, so it is `***`:

```python
from fastapi.middleware.gzip import GZipMiddleware
from fastapiobserver import SecurityPolicy, install_observability

install_observability(app, settings, security_policy=SecurityPolicy(log_response_body=True))
app.add_middleware(GZipMiddleware)
```

### Bounded queue and overflow policy

```python
settings = ObservabilitySettings(
    app_name="orders-api",
    service="orders",
    environment="production",
    log_queue_max_size=20000,
    log_queue_overflow_policy="drop_oldest",  # "drop_oldest" | "drop_newest" | "block"
    log_queue_block_timeout_seconds=0.5,
)
```

When a full queue drops lines, a warning says how many:

```json
{"level": "WARNING", "logger": "fastapiobserver.logging", "message": "log_queue.dropped", "event": {"dropped": 481, "queue_capacity": 20000, "overflow_policy": "drop_oldest"}}
```

The first drop is reported at once, later ones at most once a minute and when the app stops.
The warning skips the queue, so it can't be dropped itself. A larger `OBS_LOG_QUEUE_MAX_SIZE`
helps against bursts. If lines are dropped all the time, log less or to a faster output.

### Sink circuit breaker

Every output sink (including custom sinks registered via `register_sink(MySink())`) is wrapped with a circuit breaker so a failing sink cannot stall the queue listener:

```python
settings = ObservabilitySettings(
    app_name="orders-api",
    service="orders",
    environment="production",
    sink_circuit_breaker_enabled=True,
    sink_circuit_breaker_failure_threshold=5,
    sink_circuit_breaker_recovery_timeout_seconds=30.0,
)
```

### Metrics

With `OBS_METRICS_ENABLED=true`, `/metrics` serves `http_requests_total` and
`http_request_duration_seconds` plus the library metrics below. With
`OBS_OTEL_METRICS_ENABLED=true`, the library metrics are also
[exported over OTLP](opentelemetry.md#metrics-over-otlp).

With several workers, use OTLP or [Prometheus multiprocess mode](servers.md#prometheus-multiprocess-mode).
Otherwise each scrape shows only one of them.

#### Diagnostics

Counters of the problems that the library noticed:

- `fastapiobserver_db_n_plus_one_total{route}`
- `fastapiobserver_db_slow_query_total{route}`
- `fastapiobserver_http_n_plus_one_total{route}`
- `fastapiobserver_db_connection_held_during_http_total{route}`
- `fastapiobserver_db_connection_held_idle_total{route}`
- `fastapiobserver_http_validation_errors_total{route, field}`
- `fastapiobserver_db_pool_exhausted_total{engine}`
- `fastapiobserver_threadpool_saturated_total`
- `fastapiobserver_event_loop_blocked_total`
- `fastapiobserver_gc_pause_total`

#### Thread and connection pools

Gauges of how full each pool is. When one is full, requests [wait while the CPU stays idle](logging.md#full-thread-and-database-pools):

- `fastapiobserver_threadpool_busy`: threads running sync endpoints and dependencies.
- `fastapiobserver_threadpool_limit`: threads that may run at once.
- `fastapiobserver_threadpool_waiting`: calls waiting for a thread.
- `fastapiobserver_db_pool_checked_out{engine}`: connections in use, for each engine passed as `db_engine`.
- `fastapiobserver_db_pool_limit{engine}`: connections that may be in use, `pool_size` plus `max_overflow`. Without a limit, it's `+Inf` on `/metrics` and left out of OTLP.

The share of each database pool that is in use:

```promql
sum by (job, engine) (fastapiobserver_db_pool_checked_out)
  / sum by (job, engine) (fastapiobserver_db_pool_limit)
```

#### Log pipeline

- `fastapiobserver_log_queue_size`: records waiting to be written. A gauge.
- `fastapiobserver_log_queue_capacity`: records that may wait. A gauge.
- `fastapiobserver_log_queue_overflow_policy_info{policy}`: 1 for the [policy](#bounded-queue-and-overflow-policy) in use. A gauge.
- `fastapiobserver_log_queue_enqueued_total`: records that entered the queue.
- `fastapiobserver_log_queue_dropped_total{reason}`: records lost to a full queue. The reason is `drop_oldest` or `drop_newest`.
- `fastapiobserver_log_queue_blocked_total`: times a thread waited for room, with the `block` policy.
- `fastapiobserver_log_queue_block_timeouts_total`: waits that ended without room.
- `fastapiobserver_log_bytes_total{route}`: bytes of JSON lines written. The route is `<none>` for lines from outside a request.
- `fastapiobserver_sink_circuit_breaker_state_info{sink, state}`: 1 for the current state of each output's [circuit breaker](#sink-circuit-breaker), which is `closed` (writing), `open` (skipping records) or `half_open` (trying again). A gauge.
- `fastapiobserver_sink_circuit_breaker_failures_total{sink}`: writes that failed.
- `fastapiobserver_sink_circuit_breaker_skipped_total{sink}`: records skipped while it was open.
- `fastapiobserver_sink_circuit_breaker_opens_total{sink}`: times it opened.
- `fastapiobserver_sink_circuit_breaker_half_open_total{sink}`: times it tried again.
- `fastapiobserver_sink_circuit_breaker_closes_total{sink}`: times it closed again.

#### WebSockets

- `fastapiobserver_websocket_active_sessions{route}`: accepted sessions that haven't ended. A gauge.
- `fastapiobserver_websocket_sessions_total{route, outcome}`: sessions that ended. The outcome is `closed`, `rejected` or `failed`, as in the name of the [log line](logging.md#what-gets-logged-on-requests-and-websockets).
- `fastapiobserver_websocket_messages_total{route, direction}`: messages `received` and `sent`, counted as they happen.

#### Latency buckets

The default buckets of `http_request_duration_seconds` are `0.005, 0.01, 0.025, 0.05, 0.1, 0.3, 0.5, 1, 3, 5, 10`.
A percentile can't read higher than the last one. If some requests take longer, such as
report exports, or your target falls between two buckets, set your own:

```bash
OBS_METRICS_LATENCY_BUCKETS_SECONDS=0.1,0.5,1,5,15,30,60
```

- They replace the default ones, and `+Inf` is always added.
- Each bucket is one more series for every combination of route, method and status code.
- They apply to the server's latency histogram over OTLP too, unless your application sets up its own `MeterProvider`, whose views decide.
- Apps in one process share the histogram, so the first app's buckets count.

### Lifespan and Loguru

Use `observability_lifespan(app)` directly only when calling `setup_logging()`
without `install_observability()`, which already wraps the app's lifespan in it.
What it does at shutdown is described under [the log pipeline](architecture.md#the-log-pipeline).

If your service uses `loguru`, route its records into the same pipeline via `install_loguru_bridge()`, and remove the handler with which Loguru writes unmasked lines to stderr; see [`loguru.md`](loguru.md).

For the runtime stress harness, see [contributing](contributing.md#runtime-stress-validation).
