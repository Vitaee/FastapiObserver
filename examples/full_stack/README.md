# Diagnose a slow API

One app runs as `app-a`, `app-b` and `app-c`, with Prometheus, Loki, Tempo and
Grafana. The failure lab creates bounded failures and shows how to find
and fix each one. It uses a local SQLite database, so no database service is needed.

## Run

Try every detector in one command without Docker (starts a temporary local server, runs the scenarios, and prints captured JSON diagnostics):

```bash
python3 examples/full_stack/failure_lab.py --local
```

Or run the full stack with Docker Compose and Python 3.11+ from the repository root:

```bash
docker compose -f examples/full_stack/docker-compose.yml up --build -d --wait
python3 examples/full_stack/failure_lab.py
python3 examples/full_stack/verify.py
```

Compose waits for the app health checks. The driver uses only Python's standard
library and exits with an error if the demo is unreachable or a scenario cannot
be triggered. It prints the warning to look for; the server emits the actual
warning. Logs can be inspected without Grafana:

```bash
docker compose -f examples/full_stack/docker-compose.yml logs --no-log-prefix app-a
```

`verify.py` checks actual responses and exported records in Loki, scraped metrics
in Prometheus, and a trace spanning all three services in Tempo, including two
HTTP client spans without duplicate call counts. It uses fresh request IDs,
bounded polling and only Python's standard library. It also checks timeout and
status errors, concurrent calls, normal and interrupted streaming, and background
failure after a completed 202 response.

Repeat with tracing disabled while keeping log export and metrics enabled:

```bash
OBS_OTEL_ENABLED=false docker compose -f examples/full_stack/docker-compose.yml up -d --wait
python3 examples/full_stack/verify.py --no-tracing
```

Run the first Compose command again to restore tracing.

Open [Grafana](http://localhost:3000) and select **Explore → Loki**. This local demo
has anonymous access enabled. Paste:

```logql
{service_name="app-a"} | json | level="WARNING"
```

Warnings are rate-limited: the same pool warning appears at most once a minute, and an N+1
statement fingerprint is reported once per route while retained in the bounded
per-process warning cache. Raw SQL is not logged. Restart `app-a` for fresh warnings
when repeating the lab:

```bash
docker compose -f examples/full_stack/docker-compose.yml restart app-a
```

## Failures and their fixes

| Scenario | Trigger | Signal | Fix to try |
|---|---|---|---|
| Blocked event loop | `GET /lab/block` calls synchronous `time.sleep` inside `async def` | `event_loop.blocked`, with the blocking stack | `GET /slow` awaits `asyncio.sleep`, leaving the worker responsive |
| Exhausted database pool & idle hold | `GET /lab/db-pool` holds the only connection idle while another request arrives | `db.pool_exhausted`, with the route and line in `holders`, and `db.connection_held_idle` (`conn_held_ms`) | Release connections before unrelated I/O; size pools for actual concurrency |
| N+1 queries | `GET /lab/n-plus-one` fetches IDs, then reads each item separately | `db.n_plus_one`, with the file, line and function that ran the query; the request line has `event.db.count=11` | `GET /lab/batched` returns the same ten items in one query |
| Slow SQL query | `GET /lab/slow-query` runs a `>= 1s` statement | `db.slow_query`, with `duration_ms`, `statement_fingerprint` and calling line | Index or rewrite the slow query |
| DB held during HTTP | `GET /lab/db-during-http` awaits `GET /slow` while a connection is open | `db.connection_held_during_http`, with HTTP `target` and calling line | Fetch DB rows first, close the connection, then call HTTP |
| HTTP N+1 | `GET /lab/http-n-plus-one` calls `GET /items/{id}` ten times in a loop | `http.n_plus_one`, with `target` (`METHOD host`) and calling line | Batch downstream calls or cache responses |
| Slow downstream | `GET /lab/downstream?seconds=0.3&calls=2` makes two concurrent HTTP calls | `event.http.count=2`; `http.ms` sums both calls, while `duration_ms` measures the response | Set explicit downstream timeouts; check the downstream service |
| Validation errors | `GET /items/not-an-int` fails FastAPI path validation | `event.validation_errors` with field locations/types (no raw input values) | Return clear client errors and alert on `fastapiobserver_http_validation_errors_total` |
| Failure after response | `GET /lab/background?seconds=0.3&fail=true` sends 202 before failing | `request.failed` keeps status 202 and `response_completed=true`; `app_duration_ms` includes later work | Monitor background failures separately from HTTP response errors |

Run one scenario:

```bash
python3 examples/full_stack/failure_lab.py --scenario event-loop
python3 examples/full_stack/failure_lab.py --scenario db-pool
python3 examples/full_stack/failure_lab.py --scenario n-plus-one
python3 examples/full_stack/failure_lab.py --scenario slow-query
python3 examples/full_stack/failure_lab.py --scenario db-during-http
python3 examples/full_stack/failure_lab.py --scenario http-n-plus-one
python3 examples/full_stack/failure_lab.py --scenario downstream
python3 examples/full_stack/failure_lab.py --scenario validation
python3 examples/full_stack/failure_lab.py --scenario background
```

The pool driver checks `/metrics` to confirm the connection is occupied before
sending another request. Sleep durations are bounded to three seconds. The lab
routes deliberately contain bad application code and belong only in this demo.
The watchdog is enabled at 100 ms in Compose; SQL and HTTP counts do not require traces.

Try a read timeout, a downstream 503, and streaming (including a timeout after the first chunk):

```bash
curl 'http://localhost:8000/lab/downstream?seconds=0.3&timeout=0.05'
curl 'http://localhost:8000/lab/downstream?failure=true'
curl -N 'http://localhost:8000/lab/downstream-stream?seconds=0.3'
curl -N 'http://localhost:8000/lab/downstream-stream?seconds=0.3&timeout=0.05'
```

A timeout records `http.errors.read_timeout`; a downstream 503 records
`http.errors.http_5xx`. A broken stream keeps the already-sent 200 status and
reports `request.failed` with `response_completed=false`. HTTP latency includes
the stream until its final body send, or until interruption if it never finishes.

In **Explore → Prometheus**, inspect:

```promql
# Share of each database pool in use:
sum(fastapiobserver_db_pool_checked_out) by (job, engine)
  / sum(fastapiobserver_db_pool_limit) by (job, engine)

# Which routes write the most logs, in bytes per second:
topk(5, sum(rate(fastapiobserver_log_bytes_total[5m])) by (job, route))

# How often each diagnostic fired:
fastapiobserver_db_n_plus_one_total
fastapiobserver_db_slow_query_total
fastapiobserver_http_n_plus_one_total
fastapiobserver_db_connection_held_during_http_total
fastapiobserver_db_connection_held_idle_total
fastapiobserver_http_validation_errors_total
fastapiobserver_event_loop_blocked_total
fastapiobserver_gc_pause_total
fastapiobserver_db_pool_exhausted_total
fastapiobserver_threadpool_saturated_total

histogram_quantile(
  0.95,
  sum(rate(http_request_duration_seconds_bucket[5m])) by (le, service)
)
```

Ready-to-import Prometheus alert rules for these metrics live in `config/alerts.yml` (loaded by `config/prometheus.yml`). The **API Overview** dashboard (`config/grafana/dashboards/api-overview.json`) displays request rates, latency, errors, CPU, memory, all ten diagnostic counters across database/HTTP, runtime stalls, 422 validation errors, pool and log queue usage, and log volume by route, plus Loki logs. Use its service dropdown to compare the three app instances.

## Cross-service correlation

```bash
curl -H 'X-Request-ID: demo-chain' http://localhost:8000/chain
```

`/chain` forwards the request ID and current W3C trace context to `app-b` and
`app-c` using an instrumented shared HTTPX2 client and `inject_trace_headers()`.
Their server spans share the same trace; installing `[otel-httpx]` adds client
spans too. Find the request's `trace_id` on its
JSON log line, then follow the link from Loki to Tempo. Search logs by request ID:

```logql
{service_name=~"app-[abc]"} | json | request_id="demo-chain"
```

The containers call each other over their Compose network. When running outside
Docker, `TARGET_B` and `TARGET_C` default to `http://localhost:8001` and
`http://localhost:8002`.

## Other routes and traffic

| Route | Purpose |
|---|---|
| `GET /health` | Readiness; excluded from request metrics |
| `GET /items/42`, `GET /users/1` | Normal requests with a request ID |
| `GET /slow?seconds=0.5` | A predictable nonblocking delay |
| `GET /error?status=400` or `status=500` | A deliberate HTTP error; 400, 404, 500 and 503 are supported |
| `GET /metrics` | Prometheus request, queue and pool metrics |

Generate ordinary traffic for the dashboard:

```bash
./examples/full_stack/generate_traffic.sh 60
# One service, with a bounded readiness wait:
APPS=http://localhost:8000 READY_TIMEOUT=10 ./examples/full_stack/generate_traffic.sh 10
```

`app-a`, `app-b` and `app-c` listen on ports 8000, 8001 and 8002. Grafana uses 3000,
Prometheus 9090, Loki 3100 and Tempo 3200. The collector accepts OTLP on 4317/4318.
Configuration lives in `docker-compose.yml` and `config/`. The image uses SQLAlchemy
2.0 for SQL tracing compatibility and copies only package inputs into the build.
SQL comments are disabled so repeated statements remain comparable.

## Without Docker

After the [example dependency setup](../README.md), start one app:

```bash
TARGET_B=http://localhost:8000 OBS_METRICS_ENABLED=true OBS_LOOP_BLOCK_THRESHOLD_MS=100 \
  uv run uvicorn examples.full_stack.app:app --host 127.0.0.1 --port 8000
```

Run `python3 examples/full_stack/failure_lab.py` from another terminal. The local
app calls its own `/slow` route for the downstream example. Diagnostics are
written to stdout; no collector or Grafana is required. Set
`--base-url http://localhost:8001` to use another running instance.

## Cleanup

```bash
docker compose -f examples/full_stack/docker-compose.yml down
# Also discard this demo's stored logs and traces when they are no longer needed:
docker compose -f examples/full_stack/docker-compose.yml down --volumes
```
