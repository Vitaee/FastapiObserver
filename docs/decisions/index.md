# Design decisions

Each record says what was decided, the evidence for it and what it cost. Read the matching one before changing that part of the library. To challenge a decision, open an issue that argues with its evidence.

| # | Decision | In one line |
|---|---|---|
| [0001](0001-pure-asgi-middleware.md) | Pure ASGI middleware | `BaseHTTPMiddleware` adds about 153 µs per request and hides context the endpoint sets. |
| [0002](0002-logs-leave-through-a-queue.md) | Logs leave through a bounded queue | With a slow handler, logging costs the caller about 19 µs per call instead of 1.3 to 1.5 ms. Under overload the oldest lines are dropped and counted. |
| [0003](0003-trust-only-known-peers.md) | Identity headers count only from known peers | Request ID, `traceparent` and client IP come only from addresses in `OBS_TRUSTED_CIDRS`. |
| [0004](0004-redact-before-anything-leaves.md) | Redact before anything leaves the process | No handler but ours on the root logger. Written after the 1.5.0 leak. |
| [0005](0005-route-templates-as-metric-labels.md) | Route templates as metric labels | One series per route, not per URL, and scanner 404s share one `<unmatched>` label. |
| [0006](0006-delegate-to-opentelemetry.md) | Hand work to OpenTelemetry and `prometheus_client` | Use them for what they already do, and accept that their changes reach us. |
| [0007](0007-new-destinations-are-opt-in.md) | New destinations and controls are opt-in | Sinks from other packages, the control plane, metrics and OTLP export stay off until configured. |
| [0008](0008-one-state-object-per-request.md) | One state object per request | Held log lines, user context, query totals and log bytes reach the middleware from sync endpoints and span processors. Costs about 2 µs per request. |
| [0009](0009-sample-logs-per-request-by-trace-id.md) | Sample logs per request, by trace ID | A request's `INFO` lines are kept or dropped together, the same way as its trace in every service. Failed and slow requests are always kept. |
| [0010](0010-trace-with-fastapis-own-opentelemetry.md) | Trace with FastAPI's own OpenTelemetry | On FastAPI 0.142+, FastAPI traces requests itself, and its own log export stays off so error logs go through redaction. |
| [0011](0011-every-unmatched-request-shares-one-label.md) | Every unmatched request shares one label | Preflights, rejected requests and scanners share `<unmatched>`, and made-up methods share `_OTHER`. |
| [0012](0012-no-sinks-from-installed-packages.md) | No sinks from installed packages | Custom sinks are registered in code with `register_sink()`. The entry-point loader and `OBS_LOG_SINKS` are gone. |
| [0013](0013-every-setting-has-one-name.md) | Every setting has one name | The library's own variables start with `OBS_`, OpenTelemetry's are the specification's, and nothing is read from a field's bare name. |
| [0014](0014-diagnosis-without-tracing.md) | Diagnosis works without tracing | SQLAlchemy queries and N+1 are counted from SQLAlchemy's events; the `production` profile turns the loop watchdog on, and held `DEBUG` logs stay opt-in. |
| [0015](0015-application-owned-logging.md) | Application-owned logging | Install diagnostics through an existing logging pipeline, retaining its sanitizer and exporters. |
| [0016](0016-experimental-python-operations.md) | Experimental Python operations | Reuse context, logging and client hooks for opt-in manual operations, preserving the FastAPI interface. |
| [0017](0017-record-calls-against-their-start-owner.md) | Completed-call ownership | Capture ownership at start, invalidate weak handles at closure and share recording across native/manual/span sources. |
| [0018](0018-additive-diagnostic-metadata.md) | Additive diagnostic metadata | Preserve existing counts while exposing native failures, coverage, sampling policy and scoped query budgets. |
| [0019](0019-stream-timing-and-diagnostic-events.md) | Stream timing and diagnostic events | Measure successful ASGI sends and annotate existing server spans with bounded, safe diagnostic facts. |
| [0020](0020-complete-failed-requests-outside-the-stack.md) | Complete failed requests outside the stack | An outer layer sees the response to an unhandled exception, and what other middleware answers by itself, so the request ID, log line and metrics match what the client got. Costs about 2 µs per request. |

## Writing a new record

- Use the next number, and the same four parts: Context, Decision, Evidence, What it cost.
- Keep it to about one screen.
- Link code and tests at a release tag once one contains them, and at `main` until then.
- Put any measurement script in `examples/benchmarks/`, so the numbers can be reproduced.
- When a decision changes, write a new record that supersedes the old one, and mark the old one superseded. Don't rewrite it.
