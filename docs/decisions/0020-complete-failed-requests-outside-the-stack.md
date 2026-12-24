# 0020: Complete failed requests outside the middleware stack

**Status:** accepted · **Reviewed:** 2026-12-24

## Context

An exception that no route handles passes through the request logging middleware before anything has answered the client. The answer comes from outside: from Starlette's `ServerErrorMiddleware`, always the outermost, as a plain 500, a debug page or the response of the app's own `Exception` handler, or from a middleware added after `install_observability()`.

The library never saw that response. It had no `X-Request-ID` header, the log line said `response_completed: false`, and when the app's handler returned a 503, the log line and the metrics still said 500.

A middleware added later can also answer without an exception. A CORS preflight or a `401` that never got to the library's middleware left no line and no metrics at all, and the `504` of a timeout middleware was logged as the `200` that the endpoint finished with later.

## Decision

- `install_observability()` wraps `app.build_middleware_stack`, so a `ResponseObserver` surrounds the whole stack ([`request_logging.py`](https://github.com/Vitaee/FastapiObserver/blob/main/src/fastapiobserver/middleware/request_logging.py)).
- The middleware leaves a request that failed or was cancelled without a response open, with a copy of its context. The observer passes the response that follows through the middleware's own `send` step, then has the middleware write the log line and metrics in that context.
- When a response starts for a request that the middleware never saw, the observer has the middleware observe it from there, with the time the request came in.
- Once the client has an answer, its status is the one that counts, whatever the endpoint sends later.
- The middleware stays where `install_observability()` added it. Moving it outside all others was tried and is simpler, but then an exception that another middleware turns into a response is logged without its stack trace, a tracing middleware added later has ended its span before the line is written, and captured bodies are compressed.
- Context variables that log handlers set while that line is written are kept. Sentry's handler remembers the exception in one, and would otherwise report it a second time at the server.
- The app's `Exception` handler still runs once, where Starlette runs it. Calling it from the middleware would have run it twice, since `ServerErrorMiddleware` calls it for every exception, even after a response has started.
- The stack trace and `error.fingerprint` are taken where the middleware caught the exception, so neither changed.
- The outermost object is a second `ServerErrorMiddleware`, because OpenTelemetry's FastAPI instrumentation doesn't trace an app that has anything else there.

## Evidence

- [`test_error_responses.py`](https://github.com/Vitaee/FastapiObserver/blob/main/tests/test_error_responses.py) covers the default response, debug mode, an `Exception` handler and an outer middleware that catches the error, a retry outside the middleware, preflights and rejections that never reach it, two kinds of timeout middleware, a handler that fails, a log handler that sets a context variable, and OpenTelemetry's instrumentation applied before and after `install_observability()`.
- CPU per request, log line included, from [`examples/benchmarks/request_cpu.py`](https://github.com/Vitaee/FastapiObserver/blob/main/examples/benchmarks/request_cpu.py) on an Apple M1, median of two paired runs:

| | 2.5.1 | With this change |
|---|---:|---:|
| Default settings | 68.8 µs | 70.9 µs (+2.1) |
| Prometheus metrics on | 76.4 µs | 77.9 µs (+1.5) |
| Tracing on | 197.8 µs | 199.1 µs (+1.3) |

## What it cost

- **About 2 µs per request**, failed or not.
- **`request.failed` reports `response_completed: true`** once the error response is sent. It was always `false` before.
- **A middleware that replaces a finished response isn't noticed.** If one added later turns a `404` into a page of its own, the line has the `404`. The line would have to wait for the whole stack each time.
- **A WebSocket that a middleware added later rejects isn't logged.** Only HTTP requests are observed from outside.
- **A handler that raises gets no request ID on its response.** The server answers then, outside the app.
- **Behind a `BaseHTTPMiddleware`, the handler's own log lines have no request ID.** That class runs the inner app in another task, so what the middleware sets isn't seen outside. The response and the request line do have it.
