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
- Once the client has an answer, its status is the one that counts, whatever the endpoint or a middleware sends later. That includes an endpoint that fails or is cancelled after a timeout middleware has answered: its line has the `504` and its own error. If a middleware makes several attempts, only the one whose response the client got has its status.
- A response counts as sent when it leaves the outermost middleware. `GZipMiddleware` holds back the start of a response until it has a part of the body, so if the stream fails before that, the client gets a 500, and so does the line.
- The observer restores the context variables that were set when the request came in. An endpoint that calls its own app, as with `httpx.ASGITransport`, keeps its request ID, user and query count.
- The server's `receive()`, and its `send()` for the last part of a response, run without the request's context variables. Uvicorn stops reading while a large body waits, goes on from inside these calls, and starts the connection's next requests in a copy of their context. Clearing the variables when the next request starts would be too late: a wrapper around the app may have set that request's user by then.
- When the request is over, nothing that is left in the scope leads to it any more, so its memory is free without waiting for the garbage collector. A large upload on `request.state` would otherwise stay for a while.
- The middleware stays where `install_observability()` added it. Moving it outside all others was tried and is simpler, but then an exception that another middleware turns into a response is logged without its stack trace, a tracing middleware added later has ended its span before the line is written, and captured bodies are compressed.
- Context variables that log handlers set while that line is written are kept. Sentry's handler remembers the exception in one, and would otherwise report it a second time at the server.
- The app's `Exception` handler still runs once, where Starlette runs it. Calling it from the middleware would have run it twice, since `ServerErrorMiddleware` calls it for every exception, even after a response has started.
- The stack trace and `error.fingerprint` are taken where the middleware caught the exception, so neither changed.
- The outermost object is a second `ServerErrorMiddleware`, because OpenTelemetry's FastAPI instrumentation doesn't trace an app that has anything else there.

## Evidence

- [`test_error_responses.py`](https://github.com/Vitaee/FastapiObserver/blob/main/tests/test_error_responses.py) covers the default response, debug mode, an `Exception` handler and an outer middleware that catches the error, a retry outside the middleware, preflights and rejections that never reach it, two kinds of timeout middleware, a handler that fails, a stream that fails before its first chunk, the memory of finished requests, a log handler that sets a context variable, and OpenTelemetry's instrumentation applied before and after `install_observability()`.
- [`test_context_isolation.py`](https://github.com/Vitaee/FastapiObserver/blob/main/tests/test_context_isolation.py) sends requests of several users over one Uvicorn connection, and covers an app that calls itself and one mounted in another.
- CPU per request, log line included, from [`examples/benchmarks/request_cpu.py`](https://github.com/Vitaee/FastapiObserver/blob/main/examples/benchmarks/request_cpu.py) on an Apple M1, median of two paired runs:

| | 2.5.1 | With this change |
|---|---:|---:|
| Default settings | 68.8 µs | 70.9 µs (+2.1) |
| Prometheus metrics on | 76.4 µs | 77.9 µs (+1.5) |
| Tracing on | 197.8 µs | 199.1 µs (+1.3) |

## What it cost

- **About 2 µs per request**, failed or not.
- **`request.failed` reports `response_completed: true`** once the error response is sent. It was always `false` before.
- **A middleware that replaces a finished response isn't noticed.** If one added later turns a `404` into a page of its own, the line has the `404`. The line would have to wait for the whole stack each time. In the same way, if a middleware holds back the whole response and a background task then fails, the client gets a 500 without a request ID, and the line has the 200.
- **A WebSocket that a middleware added later rejects isn't logged.** Only HTTP requests are observed from outside.
- **A wrapper around the app loses the request ID in some places.** That is in its own `receive()`, and in `send()` for the last part of a response, where the server may go on to the next request. If `RequestLoggingMiddleware` is added by hand, without the observer, that also goes for middleware added after it. If a mounted app has an installation of its own, it goes for the outer app's middleware and metric hooks. Leaving the inner observer's part out was tried: when a wrapper cancels a request and starts it again, two of them run at once, and the next request on the connection had the user of this one.
- **Two attempts at once that a middleware both buffers can't be told apart.** If it takes the second one after the first has started its response, the first one's line has the status of the answer too, although it was cancelled.
- **An app that calls itself through a wrapper that sets a user gets that user.** The wrapper runs before the inner request reaches the app, so nothing tells it from the endpoint that made the call. The outer request's line then has the inner one's user.
- **A handler that raises gets no request ID on its response.** The outer `ServerErrorMiddleware` answers then, outside the observer.
- **Behind a `BaseHTTPMiddleware`, the handler's own log lines have no request ID.** That class runs the inner app in another task, so what the middleware sets isn't seen outside. The response and the request line do have it.
