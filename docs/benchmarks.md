# Benchmarks

## Code you don't write

`examples/time_saved/` builds the same service twice: by hand (`the_hard_way.py`) and with `install_observability()` (`the_easy_way.py`). Both apps run in the test suite.

| | Hand-wired | `fastapi-observer` |
| :--- | :--- | :--- |
| Lines of code | 161 | 29 |
| Direct dependencies to pin | 6 (`prometheus-client`, `opentelemetry-sdk`, ...) | 1 |

The library also handles route-template metric labels (`/users/{user_id}` instead of `/users/123`), contextvar cleanup in `finally` blocks, and non-blocking log writes on a background `QueueListener` thread.

## CPU per request, in process

[`examples/benchmarks/request_cpu.py`](https://github.com/Vitaee/FastapiObserver/blob/main/examples/benchmarks/request_cpu.py) calls the ASGI app in-process without network I/O and measures process CPU per request, including background JSON formatting and redaction. Measured on an Apple M1 with Python 3.14, as the median of three runs. On the same machine, `default` mode takes 117 µs with 2.8.0. The event loop now runs between the requests, as it does in a server, so these figures are higher than earlier ones and can't be compared with them.

| Mode | Added process CPU per request |
|---|---:|
| `default` (library-owned JSON queue + redaction) | ~112 µs |
| `application` (`configure_logging=False`) | ~61 µs |
| `sampled` (`OBS_LOG_SAMPLE_RATE=0.1`) | ~48 µs |
| Each outbound call through `instrument_httpx_client` | +27 µs |
| ...plus OpenTelemetry's HTTPX instrumentation, when `[otel-httpx]` is installed, even with tracing off | +52 µs |

In `sampled` mode, a fast successful request whose line is dropped skips building and redacting it. Metrics, warnings and errors are still recorded for every request.

```bash
python examples/benchmarks/request_cpu.py default > /dev/null
# The HTTP rows are this run minus the same run with COUNT_HTTP_CALLS=0,
# without and with opentelemetry-instrumentation-httpx installed:
python examples/benchmarks/request_cpu.py http > /dev/null
```

## Latency a client sees

Measured with one Uvicorn worker (uvloop, httptools) on an Apple M1 with Python 3.14, for an endpoint that only returns a small model. An endpoint that does real work adds its own time to every row, and the library's part stays the same.

| | Added to the median, one request at a time | Requests per second, 32 at once |
|---|---:|---:|
| Without the library or an access log | | ~12,000 |
| Default settings | ~0.07 ms | ~5,000 |
| `OBS_LOG_SAMPLE_RATE=0.1` | ~0.04 ms | ~7,100 |

The first column was measured with `ab`, which leaves about 0.1 ms between requests. With 1 ms between them, the default settings add about 0.03 ms to the median and 0.08 ms to the slowest 1%. A client that sends its next request at once on the same connection waits about 0.11 ms, because the server is still writing the log line of the one before.

### Manual version comparison

```bash
python scripts/compare_overhead.py --baseline origin/main --output overhead.json
```

`scripts/compare_overhead.py` runs nine alternating baseline/candidate pairs across `default` and `application` modes on the same interpreter. The regression budget is 10% of baseline CPU overhead plus three robust standard errors (MAD) of paired differences; runs with relative spread above 10% fail as unreliable.
