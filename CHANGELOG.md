# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### Changed
- A response now leaves before its log line is built, so the client no longer waits for that. With one Uvicorn worker on uvloop, the latency that the library adds fell from about 0.05 to 0.03 ms for a client that leaves 0.3 ms or more between requests. A client that sends its next request at once on the same connection waits about 0.02 ms longer than before. This needs asyncio or uvloop; under trio nothing changes.
- Redacting a log line takes about 3 µs less on the log thread.

## [2.8.0] - 2026-12-27

### Added
- `db_engine` also takes a function that returns the engine or a list of them, for engines created in the app's lifespan: `install_observability(app, db_engine=lambda: app.state.db)`. It is called each time the app has started. Before, such an engine could not be passed without creating it earlier.

### Fixed
- A burst of requests that fills a pool is now reported. Pools were only checked as a request started, so when all of them started before the pool filled, as in a login rush, requests could fail waiting for a connection with no warning, tag or count. Pools are now also checked as each request ends, which covers the thread pool too. A request that finds a pool full at both moments counts once.
- A `db.pool_exhausted` warning no longer hides the next one when other code is to blame. The limit of one warning a minute counted per pool, so after a harmless moment in which one route filled the pool, another route could fill it seconds later and make requests fail without being named. The warning is now written again as soon as another route or line of code holds most of the connections. While a pool of 15 is full, this costs about 9 µs for each check.
- `holders` in that warning always includes the code with the most connections. With more than ten places holding some, only the ten oldest were listed, so one that had just taken most of the pool could be missing.
- `db.connection_held_during_http` names the longest HTTP call made while the connection was held. It named the first one, such as a quick cache lookup before a slow API call.
- Routes that the app adds as it starts are now checked for duplicates and shadowing, and left out of metrics and traces if they are hidden. Routes were read before the app's own startup ran.

## [2.7.0] - 2026-12-27

### Added
- The `db.pool_exhausted` warning lists who holds the pool's connections in `holders`: the route, the line of code that took them, how many, and for how long the oldest has been out. Code outside a request, such as a job, is listed too, and so is a request that was already answered but still holds a connection. This costs about 1.5 µs each time a connection is taken from the pool.

### Fixed
- A connection that your code detaches from its pool no longer counts as held by the request.

## [2.6.2] - 2026-12-27

**Security update.** With Uvicorn, a request could inherit another user's context and trace ID. All earlier versions are affected. Upgrade with `python -m pip install --upgrade "fastapi-observer>=2.6.2"` or update your lockfile, then redeploy all workers. The minimum `pydantic-settings` version is now 2.13.0.

If your application uses `get_user_context()` to make access decisions, review those decisions against your authentication records. Check past logs for incorrect user attribution and exposed sensitive fields. Upgrading protects new requests and leaves historical logs unchanged.

### Fixed
- Finished requests are freed at once. In 2.6.1 they stayed in memory until the next garbage collection, together with what the app kept on `request.state`. With 1 MB uploads there, a server used about 870 MB more, and 100 MB without the library.
- Logging a database model no longer uses your app's session from another thread. After a commit, a model has to load its columns again for its `repr()`, and the log thread did that while the request went on. In a test with SQLite, some requests failed because of that. `event`, `user_context`, other `extra` fields that an output reads, and the text of an exception are now turned into plain values when you log them. Enrichers and `sanitize_payload` therefore get dicts, lists and text instead of your objects.
- A `requests` response with `stream=True` is freed once it is read or closed. With `instrument_requests_session()`, each one stayed in memory until the next garbage collection: 20 downloads of 5 MB took 100 MB instead of 10.
- A line also holds the values that a `Counter`, `defaultdict`, set, deque or object of your own had when it was logged. Only dicts and lists did.
- With OTLP logs on, a value whose `str()` fails no longer loses the line, and five of them no longer stop the export for 30 seconds. UUIDs, dates, decimals, numbers over 64 bits and broken Unicode in `event` are exported without a warning from OpenTelemetry for each.
- `OTEL_SDK_DISABLED=true` in an app that turns on `otlp` logs in code dropped every line. They now go to stdout.
- A request that is cancelled or fails after a timeout middleware has answered gets its log line and metrics, with the `504` that the client got.
- A stream that fails before its first chunk behind `GZipMiddleware` is logged and counted as the 500 that the client got, not as the 200 that never left.
- An empty `StreamingResponse` behind a `BaseHTTPMiddleware` added later is no longer logged as `request.client_disconnected`.
- If a middleware cancels a slow request and tries again, or runs two attempts at once, each is logged and counted as what became of it. The cancelled one got the `200` of the other, and the client got its request ID.
- An endpoint that waits for the client to leave after a timeout middleware has answered is logged as `request.server_error` with the `504`, not as `request.client_disconnected`. `response_completed` is `true` if the client got the whole `504`.
- An endpoint that calls its own app, as with `httpx.ASGITransport`, keeps its request ID, user and query count afterwards, and the calls that the inner request makes with the same client are counted.
- `response.elapsed` works again on streamed `httpx2` responses.
- On Python 3.11, children started by `multiprocessing` that set up logging themselves, or whose modules do, no longer lose their lines. A child that an `atexit` handler forks can log from all its threads.
- With `OBS_REDACTION_MODE=hash`, the body of an OTLP log has the same hashes as its attributes and the lines on stdout. It had a hash of the hash.
- `atexit` handlers that your app registered before the setup can log. Their lines were lost, or printed unmasked for warnings.
- With `OBS_LOG_QUEUE_OVERFLOW_POLICY=block` and a full queue, something that logs on the log thread, such as an enricher that fails, no longer makes that thread wait for itself.
- `db_engine` no longer ends the tracing of other engines that your app or `opentelemetry-instrument` set up.
- `OTelSettings`, `OTelLogsSettings` and `OTelMetricsSettings` in code read `OTEL_EXPORTER_OTLP_PROTOCOL`, `OTEL_TRACES_SAMPLER_ARG` and `OTEL_METRIC_EXPORT_INTERVAL` for what they leave open.
- Blank `OTEL_PYTHON_FASTAPI_EXCLUDED_URLS`, `OTEL_PYTHON_EXCLUDED_URLS` and `PROMETHEUS_MULTIPROC_DIR` count as unset. A blank folder made `prometheus_client` write its files to the working directory, and still does if your app imports `prometheus_client` before this library.
- An `event` that isn't a dict is written as `{"value": ...}`, and `stack_info=True` adds a `stack_info` field. Both were left out without a word.
- A long list or object as a message argument no longer gets past the 32 KiB limit for messages.
- `OBS_REDACTED_FIELDS=name` or `id` no longer masks the library's own `app_name` or `request_id`. Their exact names still do.
- The example alert rules also fire on the first event of a route. A new series starts at 1, which `increase()` doesn't count.

### Security
- With Uvicorn, a request could get the user of another one. After a request with a body over 64 KB, later requests on the same connection started with its `user_context` and trace ID, and behind a proxy those can be someone else's. Unless they set a user of their own, they were logged with the first one's, and `get_user_context()` returned it. Every version before this one is affected. Uvicorn now reads on outside the request, so an ASGI wrapper around the app that logs in its own `receive()`, or in `send()` for the last part of a response, no longer has the request ID there. The same goes for middleware added after a `RequestLoggingMiddleware` that you add yourself, and for an outer app's middleware and metric hooks if a mounted app has an installation of its own.
- Fields that a class leaves out of a `__repr__` or `__str__` of its own, or that `@dataclass(repr=False)` hides, stay out of the log. 2.6.1 wrote them. Such an object is logged as the fields that its text shows, masked by name, or as `{}` if it shows none.
- Objects that all refer to each other could fill the log. A line now holds at most 50,000 objects.
- Headers logged as pairs, such as `request.headers.items()` or a whole ASGI `scope`, are masked by name like `request.headers`.
- If your own `sanitize_payload` fails, the message it was meant to clean is withheld. It was written as it was.
- `OBS_EVENT_KEY_ALLOWLIST` also covers an `event` that isn't a dict in OTLP attributes.

### Changed
- A request costs about 88 µs of CPU with the default settings, measured on an Apple M1. On the same machine it was 81 µs with 2.6.1 and 63 µs with 2.4.0. The figures in the README and on the benchmarks page were still those of 2.4.0 from an earlier measurement, and are corrected.
- `pydantic-settings` 2.13.0 is the oldest supported version. With 2.10.1, an environment variable overrode the value given in code.

## [2.6.1] - 2026-12-24

### Fixed
- Two ways in which a worker could stop answering for good. Python may run a garbage collection, and with it the cleanup of an unclosed SQLAlchemy session, at almost any moment. If the library was counting a call or a log line right then, the cleanup waited for a lock that its own thread held. The log queue had the same problem when a background task failed while lines were waiting.
- One value that can't be turned into text no longer costs lines. Five in a row stopped all output to stdout for 30 seconds, errors included. Now the line is written without that value.
- An error in one log output no longer ends all logging when the circuit breaker is off.
- A line holds what `event` was when it was logged. If your code reused the dict for the next line, both lines got the second line's values.
- Requests that a middleware added after `install_observability()` answers by itself get a log line, metrics and a request ID: CORS preflights, a `401` from an authentication middleware, or an exception in the middleware. The `504` of a timeout middleware is logged as a `504`, not as the `200` that the endpoint finished with later. Expect more lines and a higher count in `http_requests_total` if your app has such a middleware.
- Hidden routes no longer switch off the metrics and traces of visible ones. A hidden `/{path:path}`, as single-page apps have, stopped all traces, and `GET /graphql` with `include_in_schema=False` stopped the telemetry of `POST /graphql`.
- `/metrics` and the runtime control endpoint answer while all threads of the thread pool are busy, which is when you need them. A scrape used to wait for a free thread.
- `db.connection_held_idle` no longer counts the time of a failed query as idle, for example one that waited for a lock until it timed out.
- After `engine.dispose()`, a new engine's connections are timed again. They could be missing from `conn_held_ms` and from the held-connection warnings.
- Worker processes forked while the parent was writing a log line can write theirs. If the parent's output was stuck at that moment, a worker stayed silent for good. Children started by `multiprocessing` no longer lose their last lines.
- An endpoint that fails with an exception whose `str()` fails too is logged, instead of only the second error.
- A `RequestValidationError` handler can be an object with an async `__call__()`. The response was a `500` instead of its `422`.
- `FastAPI(telemetry={"exclude": ...})` stays in effect next to the library's own exclusions, and those apply behind `uvicorn --root-path`, to a control endpoint with a path of its own, and to FastAPI's own metrics when only `OBS_OTEL_METRICS_ENABLED` is on.
- `OBS_BODY_CAPTURE_MEDIA_TYPES` ignores case and parameters such as `; charset=utf-8`. With either, no body was captured.
- Files under a mount are counted under the mount's path instead of an unrelated route that also matches, and `/api/1/users` and `/api/2/users` are no longer merged into `/api/:id/users`.
- If another library already registered `http_requests_total`, the error at startup says so and how to solve it.
- Smaller ones: a file that the server sends by itself, as Granian does, completes the response; `websocket.rejected` has the status of the response that rejected it; `event_loop.blocked` misses fewer stalls just over the threshold.
- The Loguru guide removes Loguru's own handler. Without that, every line was also written to stderr, unmasked.

### Security
- Fields of Pydantic models, dataclasses, named tuples and database rows in `event` are masked by name. They were logged as text, so `extra={"event": {"user": user}}` showed a password that would have been masked in a dict. These values, and sets, are now objects and lists in the log line instead of text.
- With tracing on, only senders in `OBS_TRUSTED_CIDRS` can continue a trace. Anyone could choose the trace ID of their request, attach it to someone else's trace, or have every request sampled. If callers outside those networks should continue their traces, add their addresses. A proxy that connects over a Unix socket now counts as local, for request IDs too.
- `event.validation_errors` and the `field` label of `fastapiobserver_http_validation_errors_total` no longer contain keys that the client chose, such as an email address used as a key. They show `<key>`. A client could also use up the 256 values of that label.
- An exception logged as a value in `event` is masked like exception text elsewhere.
- Fields named `passwords`, `secrets`, `cookies`, `api_keys`, `access_tokens` or `refresh_tokens` are masked by default, and so are names that hold one of these, such as `client_secrets`. Only the singular names were. `tokens` by itself stays visible, because it is usually a count.

## [2.6.0] - 2026-12-24

### Added
- `OBS_LOG_EXCLUDE_PATHS` (`ObservabilitySettings.log_exclude_paths`): requests to these paths or route templates, such as `/health,/metrics`, write no `request.completed` line. A request that fails or takes `OBS_LOG_SLOW_REQUEST_MS` or longer still writes its line. It also applies with `configure_logging=False`.
- `OBS_OTEL_METRICS_ENABLED=true` also exports the diagnostic counters, such as N+1 and slow queries, held connections and full pools. `fastapiobserver_db_n_plus_one_total` on `/metrics` is `fastapiobserver.db.n_plus_one` over OTLP, with the same labels. Prometheus turns it back into the first name by default, so the same queries and alerts match.
- `OBS_METRICS_LATENCY_BUCKETS_SECONDS` (`ObservabilitySettings.metrics_latency_buckets_seconds`): your own buckets for the request latency histogram, on `/metrics` and over OTLP. The default ones end at 10 seconds, and a percentile can't read higher than that.
- WebSocket metrics, on `/metrics` and over OTLP: `fastapiobserver_websocket_active_sessions{route}`, `fastapiobserver_websocket_sessions_total{route, outcome}` with the outcome `closed`, `rejected` or `failed`, and `fastapiobserver_websocket_messages_total{route, direction}`. The bundled alert rules warn when more than 5% of a route's sessions fail.
- The thread pool, database pool, log queue, log volume and circuit breaker metrics are also exported over OTLP, and with several workers. In Prometheus multiprocess mode, every worker writes its own every 5 seconds, and `/metrics` adds them up. Before, a single worker's `/metrics` was the only place that had them. The bundled alert rules warn when a database pool has been more than 90% full for 5 minutes, and the bundled dashboard shows pool usage and log volume by route.
- `log_queue.dropped`: a warning that says how many lines a full log queue dropped. It is written at the first drop, then at most once a minute and when the app stops. Before, only `/metrics` told, and not in Prometheus multiprocess mode.
- Startup warnings for settings that would silently do nothing. `observability.settings_misspelled` names an `OBS_*` variable that nothing reads and the setting it resembles, such as `OBS_LOG_LEVEL` for `OBS_LOG_LEVL`. `observability.trusted_cidrs_invalid` names the entries of `OBS_TRUSTED_CIDRS` that aren't networks. `observability.otel_logs_not_exported` says that `OBS_OTEL_LOGS_ENABLED=true` exports nothing, because `OBS_OTEL_LOGS_MODE` is still `local_json` or the `[otel]` extra is missing.
- `observability.profile_unknown`: a startup warning when `OBS_PROFILE` names no known profile. `OBS_PROFILE=prod` used to apply nothing, not even the `strict` redaction preset, without a word.

### Changed
- `OBS_REDACTED_FIELDS` and `OBS_REDACTED_HEADERS` add names to the built-in or preset list instead of replacing it. Before, `OBS_REDACTED_FIELDS=ssn` left passwords and tokens visible. `SecurityPolicy(redacted_fields=...)` in code still sets the exact list.
- The default logging pipeline sets the `httpx` and `httpx2` loggers to `WARNING`, unless the application gave them a level. They log the full URL of every call at `INFO`, and its path or query can hold a key. `logging.getLogger("httpx").setLevel(logging.INFO)` brings the lines back.
- An empty environment variable counts as unset, as the OpenTelemetry specification asks. Before, an empty number, switch or choice such as `OBS_LOG_SAMPLE_RATE=` stopped the app at startup, and an empty `OBS_SERVICE_NAME` hid `OTEL_SERVICE_NAME`. The profile's default applies too, so an empty `OBS_REDACTION_PRESET` no longer turns off the `strict` preset of `OBS_PROFILE=production`. Five lists where empty means an empty list keep that meaning; the configuration guide names them.
- `request.failed` reports `response_completed: true` once the client got the error response. It was always `false` for an exception raised before the response started.
- `client_ip` is logged without a port, and as `203.0.113.7` instead of `::ffff:203.0.113.7` when an IPv4 client reaches a server that listens on IPv6.
- `OTelLogsSettings` and `OTelMetricsSettings` reject an unknown `protocol` in code, as `OTelSettings` does. They used gRPC instead, without a word.
- In Prometheus multiprocess mode, `/metrics` drops the gauges of workers that no longer run, so Gunicorn's `child_exit` hook is no longer needed for it. The startup warning `metrics.multiprocess.process_stats_unavailable` is gone.
- Log records that an OpenTelemetry export causes, and those logged inside `suppress_instrumentation()`, are no longer exported over OTLP. They stay in the local JSON logs, or go to stderr when `OBS_OTEL_LOGS_MODE=otlp`.

### Fixed
- `db.n_plus_one` works with tracing on. SQLCommenter ends each statement with its trace ID, so no two runs of one statement looked the same. The same query run 25 times got no warning, and `db.slow_query` warned about one slow statement on every request instead of once.
- An exception message or stack trace longer than 32 KiB loses its middle, with `... [N characters cut] ...` in its place. A failed response with 5,000 items wrote a 1.5 MB line; Loki discards lines over 256 KB by default.
- The app stops when the OpenTelemetry Collector is unreachable. All providers are flushed at the same time, for at most 5 seconds in total, and `otel.provider.flush.timed_out` says when that was not enough. Before, each provider retried every batch it held, and a small app with default timeouts was still running 40 seconds after `SIGTERM`.
- With OTLP log export on and the log level at `DEBUG`, one request no longer keeps the exporter busy forever. Each export logged `DEBUG` lines of its own, which were exported in turn.
- The response to an unhandled exception carries the request ID, and the request's log line and metrics describe it: when the app's `Exception` handler, or a middleware added after `install_observability()`, answers with a 503, they say 503 and not 500. The handler's own log lines have the request ID too, and behind a `BaseHTTPMiddleware`, Sentry gets one event for the exception instead of two.
- A task that outlives its request logs the request ID and user context again. From 2.3.0 on, both were gone once the request ended.
- An app with an `AUTH_MODE` variable of its own starts. The library read it as a control plane setting, and any value but `token` stopped the app, even with the control plane off.
- Routes with `include_in_schema=False` in an included router are left out of metrics and traces under their full path. Plain Starlette routes in an included router are labelled by their path instead of `<unmatched>`, and the startup checks for duplicate and shadowed routes see them.
- Loguru bridge: a line logged with a `message=` or `asctime=` argument, or with a field that the application's log record factory also sets, is written instead of lost. With `enqueue=True`, lines keep the request ID, user context and trace IDs. Records carry the file, line and function of the Loguru call, and levels that only Loguru has, such as `SUCCESS`, keep their name.
- `OBS_METRICS_EXCLUDE_PATHS` covers routes declared with a trailing slash. The setting drops the slash, so `/health/` could not be left out of metrics and traces.
- An `OTEL_*` variable with a value the library can't use no longer stops the app. `OTEL_METRIC_EXPORT_INTERVAL=30s`, a malformed pair in `OTEL_RESOURCE_ATTRIBUTES` or the argument of a sampler that the library doesn't have was enough, even with all export off. Such a value counts as unset, as the OpenTelemetry specification asks, and `observability.settings_invalid` names it when it matters. Export intervals under a second are used, and `OTEL_EXPORTER_OTLP_PROTOCOL=http/json` is sent as `http/protobuf` instead of over gRPC.
- The request ID of a proxy on the same host is accepted with Uvicorn's default flags. Uvicorn puts the client's address in place of the proxy's, so the library took the request for one from an unknown address and made up another ID.
- Trusted proxies are recognized when the server listens on IPv6, where `10.0.0.5` arrives as `::ffff:10.0.0.5`. Before, their request IDs were dropped and `client_ip` was the proxy's address. They are also recognized in an `X-Forwarded-For` with ports, as Azure Application Gateway sends it, where `client_ip` could be the proxy's address too.
- Worker processes can share `OBS_LOG_DIR`. Each one used to rotate the file once it was full, so backups were deleted long before their time: with four Uvicorn workers, 1,019 of 4,500 lines were gone before the files had reached their total limit. On Windows, processes still can't share a file.
- In Prometheus multiprocess mode, a worker no longer crashes at startup when another one is creating its metric files at that moment, and a scrape no longer fails then. With six workers starting at once, 4 of 102 crashed.
- `/metrics?name[]=…` finds the pool, log queue and circuit breaker metrics. It returned nothing for them.
- With several apps in one process, `/metrics` lists each database and thread pool once. Every app added another copy.
- The plugin guide's example log filter works. It looked for the path in the message, which is `request.completed` for every request.
- OTLP log export uses the names that OpenTelemetry 1.46 gave its logs modules. The former ones warn on import and will be removed, which would have turned the export off.
- A `NaN` or infinite number in a log line is written as `null`. JSON has neither, so the line could not be parsed.

### Security
- The library no longer uses `orjson`, and the `[fast-json]` and `[all]` extras no longer install it. Versions up to 3.13.0, the newest one, can write past their buffer when they encode lists ([CVE-2026-111186](https://osv.dev/vulnerability/CVE-2026-111186), [CVE-2026-120506](https://osv.dev/vulnerability/CVE-2026-120506)), and log lines can hold lists that a client sent. Upgrading doesn't uninstall it, so remove it yourself if nothing else needs it. If you had it installed, log lines now hold `datetime` objects with a space instead of a `T`, enum members as `Color.RED` instead of their value, and dataclasses as text; formatting a line takes about 4 µs longer.
- The query string of a database URL, which can hold a password, as SQL Server's `odbc_connect` does, is no longer in the `engine` label of the pool metrics, the `db.pool_exhausted` warning or the `db_tracing.instrumented` line. Engines whose URLs are otherwise the same now share one series, which adds up their pools. Two engines with the same URL used to give two conflicting series.
- Database and validation errors no longer put data into the logs. SQLAlchemy's bound parameters, the conflicting key or refused row in PostgreSQL errors, the duplicate value in MySQL and SQL Server errors, and the input that Pydantic or FastAPI's response validation rejected are masked in exception messages, stack traces and the library's OTLP exception attributes.
- The startup lines about OTLP metric and log export leave out credentials in the endpoint's URL, as the one about traces already did.

## [2.5.1] - 2026-11-22

### Added
- `OBS_SLOW_QUERY_MS` (`ObservabilitySettings.slow_query_ms`, default `1000.0`): configures the `db.slow_query` duration threshold in milliseconds.
- `examples/full_stack/config/alerts.yml`: ready-to-import Prometheus alert rules covering all ten diagnostic counters (`db_n_plus_one`, `db_slow_query`, `http_n_plus_one`, `db_connection_held_during_http`, `db_connection_held_idle`, `db_pool_exhausted`, `threadpool_saturated`, `event_loop_blocked`, `gc_pause`, `http_validation_errors`), 5xx rate, log queue drops and sink circuit breakers, wired into the full-stack Compose setup.
- Updated the Grafana dashboard (`examples/full_stack/config/grafana/dashboards/api-overview.json`) with panels for all ten diagnostic counters, including slow SQL, idle/HTTP-held DB connections, HTTP N+1, GC pauses and 422 validation errors by route and field.
- Added `--local` standalone mode and `slow-query`, `db-during-http`, `http-n-plus-one` and `validation` scenarios to `examples/full_stack/failure_lab.py` so every detector can be exercised in one command without Docker.

### Changed
- Updated `README.md` to lead with a diagnostic `request.completed` + `db.n_plus_one` warning example and a 1-command 60-second demo, updated `ROADMAP.md` for `2.5.0`, and promoted the package trove classifier in `pyproject.toml` to `Production/Stable`.

### Fixed
- `gc.pause` is skipped on WebSocket sessions because cumulative process GC time spans a long-lived connection's entire lifetime rather than a single request.
- Custom camelCase names in `OBS_REDACTED_FIELDS` / `OBS_REDACTED_HEADERS` (such as `userSecret`) preserve their word boundaries for whole-word matching, and `_SensitiveNames` uses bounded LRU eviction at 4,096 keys instead of stopping caching after 4,096 distinct keys.

## [2.5.0] - 2026-11-20

### Added
- `db.slow_query`: when one SQL statement takes 1 second or longer, the request line lists it in `event.diagnostics`, `fastapiobserver_db_slow_query_total{route}` counts the request, and a warning names the request's slowest statement by fingerprint, duration and the application line that ran it, once per method, route and statement. It works without tracing, like `db.n_plus_one`.
- The OpenTelemetry guide shows how to get latency per downstream host without tracing, from OpenTelemetry's HTTPX histogram: the settings it needs, including `OTEL_SEMCONV_STABILITY_OPT_IN=http` for the `server.address` label, a p95 query, and that calls which raise are not in it.
- `gc.pause`: the library times each garbage collection from the app's lifespan on. A request that collections stopped for 100 ms or more in total gets `gc.pause` in `event.diagnostics` and the time in `gc_pause_ms`, and `fastapiobserver_gc_pause_total` counts it. Python reports no collection durations, and an old-generation collection on a large heap can pause every thread for hundreds of milliseconds.
- `db.connection_held_idle`: a request that held SQLAlchemy connections at least ten times as long as its queries ran, and 100 ms or more beyond them, without an outbound HTTP call to explain it, gets the tag, a warning once per method and route with `conn_held_ms` and `db_ms`, and a count in `fastapiobserver_db_connection_held_idle_total{route}`. It catches a session kept open through CPU work, a sleep or an LLM call made through a client the library doesn't instrument.

### Changed
- A field or header name is masked when it holds a configured name as whole words, not only when it equals one. `new_password`, `passwordConfirmation`, `password2`, `accessToken`, `id_token`, `X-Auth-Token`, `secret_key` and `x_api_key` are now masked by the default list, and the `gdpr` preset covers `user_email` and `phone_number`. Part of a word does not match, so `max_tokens`, `tokenizer` and `passwordless` stay visible. Some harmless fields are masked too, such as `token_type` and `password_changed_at`. The default list itself is unchanged.
- A log message longer than 32 KiB is cut to that length, with `... [N characters cut]` at the end, before it is held for its request or queued. A request's held records and the log queue were bounded by count only, so one large payload logged at `DEBUG` could hold a lot of memory.
- Outbound HTTP counting costs about 16 µs per call instead of 18 µs. The request ID check reads header containers case-insensitively instead of lowercasing every header name, and path IDs are collapsed in one regular expression instead of three. OpenTelemetry's own HTTPX instrumentation, installed with `[otel-httpx]`, adds about 37 µs per call even with tracing off; the benchmarks page lists both.

### Fixed
- In a WebSocket session, `db.n_plus_one` and `http.n_plus_one` count repeats within one message, not across the session. In 2.4.0 a handler that ran one query per message was reported after ten messages.
- `OBS_LOG_SAMPLE_RATE` no longer applies to WebSocket sessions. In 2.4.0 the `INFO` lines of an unsampled session were held until it closed, up to 200 per open connection, and then dropped; 2.3.0 wrote them as they happened.
- With `orjson` installed (the `[fast-json]` and `[all]` extras), a log line holding a value orjson can't encode, such as a `Decimal`, `set`, `bytes`, `Path`, a custom object or an integer past 64 bits, is written as the standard-library encoder writes it. Before, the line was lost, and five in a row opened the stdout circuit breaker, which dropped every line for 30 seconds.
- With body capture on, a captured body is read as a URL-encoded form only when it holds nothing but URL query characters. Multipart, XML and other text containing an `=` used to be logged as one unredacted form field; they are now masked as a whole, as the security guide says. A body with a raw `;` is masked too.
- `OBS_LOG_SAMPLE_RATE` follows the trace ID again for a trace this service starts. In 2.4.0, a request with no incoming `traceparent` was sampled by a hash of its request ID, so its log line and its trace were kept or dropped independently.
- The `http.n_plus_one` and `db.connection_held_during_http` warnings show an outbound call's `target` as its method and host, such as `POST hooks.slack.com`. In 2.4.0 they included the path, which holds the secret in webhook URLs and bot tokens. `target_fingerprint` still tells paths apart.
- A client closing a WebSocket is logged as `websocket.closed` at `INFO` with its close code when the handler does not catch `WebSocketDisconnect`, as the usual receive loop doesn't. In 2.4.0 it was logged as `websocket.failed` at `ERROR` with a traceback. The exception still reaches the server.
- The database guide said the `db.connection_held_during_http` warning carried `conn_held_ms` and `http_ms` and was written once per method and route. It carries the HTTP `target` and the application line that made the call, once per method, route and target.
- The `http.n_plus_one` row of the request diagnostics page said calls were grouped by method and host. They are grouped by method, host and path, with ID segments collapsed.
- Docs that did not match 2.4.0:
  - CPU figures in the README and on the benchmarks page are re-measured for 2.4.0, next to 2.3.0 on the same machine: about 42 µs per request by default and 26 µs with application-owned logging. An outbound call through `instrument_httpx_client` cost about 55 µs in 2.4.0, not the 12 µs the page stated. The end-to-end latency table is removed because no script in the repository produces it.
  - `http.timeout_missing` is documented in the OpenTelemetry guide.
  - The `db.n_plus_one` and `threadpool.saturated` triggers, the compatibility probe's excluded fields, and the backends page's screenshot link match the code.

### Maintenance
- The docs are about 1,270 lines shorter:
  - ROADMAP.md is rewritten around 2.4.0, from 792 lines to 58.
  - `spec/README.md` is the one source for operation-event rules. `operation-contract.md` and `tuning.md` are removed, and the URL-exclusion note moved to the configuration guide.
  - Content that appeared on several pages now lives on one and is linked from the others.
- The test suite is about 1,600 lines shorter and runs in about 25s instead of 47s, with the same coverage. Shared helpers are in `tests/helpers.py`, the full-stack example tests share one server, repeated tests are parametrized, and tests that repeated others are removed.

### Testing
- Three tests could not fail: the forwarded-headers warning test looked for text the warning never has, a content-type check compared a value with itself, and the metrics-extra test passed whether or not the extra was installed.

## [2.4.0] - 2026-11-16

### Added
- The `db.n_plus_one` warning and its span event name the application code that ran the repeated statement: `code.file.path`, `code.line.number` and `code.function.name`, for sync and async SQLAlchemy engines. The stack is read once per repeated statement, when it reaches the threshold. SQL text is still not logged.
- The warning also names the ORM relationship being loaded, as `relationship`, such as `Order.items`. That identifies lazy loads that run while FastAPI serializes the response, where no application code is on the stack. It uses SQLAlchemy's `do_orm_execute` event for every `Session` in the process.
- Prometheus counters for the diagnostics, so they can be graphed and alerted on: `fastapiobserver_db_n_plus_one_total{route}`, `fastapiobserver_http_n_plus_one_total{route}`, `fastapiobserver_db_connection_held_during_http_total{route}`, `fastapiobserver_http_validation_errors_total{route,field}`, `fastapiobserver_db_pool_exhausted_total{engine}`, `fastapiobserver_threadpool_saturated_total` and `fastapiobserver_event_loop_blocked_total`. They count every occurrence, not only the rate-limited warnings, and are exported in multiprocess mode.
- WebSocket session diagnostics (`websocket.closed`, `websocket.rejected`, `websocket.failed`) with `close_code`, `messages_sent`, `messages_received`, `bytes_sent`, `bytes_received`, `db`/`http` totals, and per-session `diagnostics`.
- Zero-tracing request diagnostics: `event.diagnostics` list on affected requests, `422` `validation_errors` field locations and types (never raw input values), startup route checks (`route.shadowed`, `route.duplicate`), `http.timeout_missing` and `http.n_plus_one` warnings, `db.connection_held_during_http` (when a connection overlaps an outbound HTTP call and `conn_held_ms >= 10 * db.ms`), `response_bytes` and `after_disconnect_calls`.
- A request whose line the log level or `OBS_LOG_SAMPLE_RATE` would drop no longer builds and redacts that line first.

### Fixed
- Logs are no longer lost after another logging configuration runs. `logging.config.dictConfig()` and `fileConfig()` close every existing handler, and this library's queue handler then refused every later record without counting it. That happened with `uvicorn.run(app)`, which configures uvicorn's logging after the app is imported: request lines and warnings stopped after startup. The [server guide](https://vitaee.github.io/FastapiObserver/servers/#uvicorn) shows how to keep uvicorn's own lines as JSON in that case.
- Docs that no longer matched 2.3.0 are corrected:
  - the README's CPU cost and the benchmarks page;
  - the supported versions in `SECURITY.md`;
  - the logging guide's list of request events and fields, which lacked `request.client_disconnected` and the fields added in 2.3.0, and its sample line;
  - the README's claim that request IDs reach every service you call: they're forwarded through the client helpers, `inject_trace_headers()` and OpenTelemetry-instrumented clients;
  - pages that still described a CPU comparison gating releases;
  - the request diagram and package map in the architecture page, and a roadmap link that broke on the published site.

### Maintenance
- CPU comparisons are manual profiling tools rather than required CI/release gates. Shared-runner timing noise no longer blocks publication; correctness, installed-wheel, runtime stress and backend validation remain required.

## [2.3.0] - 2026-11-05

This stable release includes the diagnostic improvements and fixes developed in
the 2.3 prereleases. The opt-in `fastapiobserver.experimental` operation API and
its `0.1.0` event schema remain experimental; this does not promote the broader
generic-core or portable-contract roadmap.

### Added
- Request summaries include the matched `http.route`, separate native SQLAlchemy attempt/success/failure detail, and honest observation/sampling metadata. Existing successful-SQL contributions to `db.count/ms` and metric meanings are preserved.
- `fastapiobserver.testing.assert_query_budget(engine, max_queries)` checks native cursor-entry attempts, including failures and nested scopes, independently of logs or tracing.
- Experimental sync/async Python operations reuse existing logging, SQLAlchemy and HTTP helpers. Custom clients can report completed calls or use exactly-once completion handles; nested operations restore their outer context.
- Request events add `response_start_ms`, `first_body_ms` and `stream_duration_ms`, measured at successful ASGI sends. Empty/unfinished timings remain unknown; completed response and application/background durations retain their existing meanings.
- Existing recording server spans receive bounded N+1 and pool diagnostic events, independently of log warning rate limits. No providers or spans are created, and attributes exclude raw SQL and engine URLs. Pool events are capacity snapshots, not measured request waits.

### Fixed
- SQL, native HTTP and sampled client-span completions retain their original request/operation across nesting and callbacks in unrelated threads. Late completions cannot move to another owner or double-count native HTTP calls.
- Closed requests and operations invalidate outstanding weak recording handles and release detailed state. Span ownership tracking is bounded and fork-safe.

### Testing
- Generated redaction cases cover nested, encoded, malformed and truncated bodies across JSON, real OTLP records and safe stderr failure paths. Frozen 2.2.1 fields retain their compatibility checks, with separate contracts for additive diagnostics.
- Installed-wheel validation covers Python 3.11–3.15, minimum dependencies, real sync/async SQL tracing, streaming/shutdown cases and the full backend stack with tracing enabled and disabled.

### Maintenance
- Profiling identified redundant nested-mapping copies and runtime typing checks in log formatting. Sanitization now reuses its existing copy step and standard-library mapping checks without bypassing policy or application sanitizers.
- Request helpers reuse the captured state and completed single-body timing. Disabled metrics avoid route/hook work; late-registered hooks still run at response completion. Shared CI retains paired comparisons against both its rolling reference and stable 2.2.1.
- SQLite integration tests close connections on the TestClient thread that opened them and assert closure instead of suppressing resource warnings.
- Resource-owning sink tests close their handlers, and the multiprocess cleanup test imports the Prometheus client before changing its temporary directory to avoid selecting a different process-wide metrics mode.
- Roadmap and baseline documentation distinguish released alpha 3 capabilities from unfinished lifecycle, payload bounds and portable-contract work.

## [2.3.0a3] - 2026-11-05

### Added
- Request summaries include `http.route` for matched routes. Route resolution is reused by response metrics, request logging and N+1 diagnostics; requests that never reached routing avoid a fallback scan.
- Native SQLAlchemy detail distinguishes attempted, successful, failed and unfinished cursor executions, with bounded error categories and failed duration. Existing `db.count` and `db.ms` retain successful SQL execution contributions; connection acquisition, compilation and result fetching are separate layers.
- Terminal request/operation records describe observation sources, partial or unknown coverage, unfinished calls and dropped span tracking. Sampling metadata reports the policy's inclusion probability and retention reason before queues; application-owned logging has an unknown probability.
- `fastapiobserver.testing.assert_query_budget(engine, max_queries)` checks native cursor-entry attempts independently of logs/tracing, including failures and nested scopes. It requires attached native counting and preserves application exceptions.

### Testing
- Hypothesis generates nested, encoded, malformed and truncated body cases across all redaction modes for JSON output, real in-memory OTLP records and safe stderr failure paths. Hypothesis is a development-only dependency.
- The 2.2.1 compatibility probe compares every frozen field while projecting out the three explicitly additive diagnostics; their new contracts are tested separately.

## [2.3.0a2] - 2026-11-04

### Fixed
- SQL and sampled client-span completions retain their originating request/operation across nested contexts and unrelated threads. Late completions cannot move to another operation. Native HTTP/span deduplication uses start ownership rather than the completion context.
- Request cleanup invalidates outstanding recording handles. Weak ownership tracking releases closed payloads and span slots immediately; tracking is bounded and inherited handles cannot deadlock on a parent-process lock.

### Added
- Experimental operations expose `record_call()` and exactly-once `start_call().finish()` for custom clients and callbacks, sharing the native aggregation path. Invalid durations/categories and aggregate overflow cannot corrupt totals; error details are bounded.
- A standard-library callback example, draft operation-event schema and fixtures document the implemented capabilities and remaining portability work. The stable root API and FastAPI output remain unchanged.

## [2.3.0a1] - 2026-11-04

### Added
- Experimental `fastapiobserver.experimental.observe_operation()` supports sync/async Python operations, nested context restoration and existing SQLAlchemy/HTTP diagnostics. It borrows logging and providers; the stable FastAPI interface and request output remain unchanged.
- A tagged 2.2.1 compatibility fixture, ownership/claim inventory and Python-only SQLite/HTTP example establish the extraction baseline. Framework-free imports are tested; normal installation retains existing framework dependencies.

### Maintenance
- Alpha, beta, release-candidate and development versions are marked as GitHub prereleases without replacing the latest stable release. Existing immutable-artifact validation and publication gates remain required.
- Dependency-floor validation passes the selected project requirements directly to the resolver alongside the built wheel; the previous wheel-only command treated those requirements as transitive and selected newer versions.

## [2.2.1] - 2026-11-04

### Security
- Existing OpenTelemetry-provider warnings strip endpoint credentials, query strings and fragments. Sink and queue error fallbacks report a safe summary instead of dumping original log messages, arguments or exceptions to stderr.
- N+1 diagnostics retain and emit SHA-256 statement fingerprints instead of SQL text, avoiding incomplete SQL literal scrubbing. Each request tracks at most 128 distinct fingerprints; each middleware instance retains at most 1,024 warning keys. Total query counts remain complete.

### Fixed
- Forked workers rebind queue statistics to their fresh queue and reset package locks. Statistics no longer touch an inherited queue mutex or reuse parent counters.
- Queue flushes, including output flush hooks, run on the listener thread. `flush_logging()` reports completion with a boolean and respects its timeout. Listener stop waits at most five seconds, retaining live outputs on timeout so shutdown can be retried safely.

### Added
- Observed disconnects before response completion produce `request.client_disconnected` and `after_disconnect_ms`, without consuming extra ASGI messages. Cancellation remains distinct; a disconnect received after response completion is ignored for abandonment diagnostics.
- Shared PR/release validation builds distributions once and tests the wheel across Python/dependency variants. Production gates cover disconnects, concurrent SIGTERM draining/cancellation, blocked sinks, unavailable Collectors, bounded warm-worker memory, worker recycling, actual sync/async SQL tracing and the Compose backend chain with tracing on/off.
- The CPU regression gate pairs baseline/candidate runs on the same runner for default and application-owned logging, retaining samples, variance and environment metadata.
- Publication verifies the requested tag's commit, downloads the validated artifact by ID and checks its hashes. Retries reject files whose bytes differ from existing PyPI distributions.

### Compatibility
- The SQL tracing extras constrain SQLAlchemy to `>=2.0,<2.1`, the supported range of the instrumentor. Core query counting still works with 2.1.

### Breaking Changes
- Consumers of `db.n_plus_one.event.statement` must use `statement_fingerprint`. Raw SQL is no longer present in that warning. Fingerprints represent the full statement; parameterized statements group consistently, while literal changes produce different fingerprints. Old warning keys may be evicted.

### Maintenance
- Real-server tests wait for newline-terminated log records instead of parsing a partially written final line. Malformed complete records still fail. This test-only fix was merged after the v2.2.0 tag.

## [2.2.0] - 2026-11-04

### Added
- `install_observability(..., configure_logging=False)` installs request diagnostics through application-owned logging without changing its handlers, filters, formatters, levels or log export. Correlation is captured before application queues and redaction filters, including when a custom record factory defines the same fields. Runtime log-level changes are refused in this mode.
- A runnable example retains an existing JSON logger and custom redaction filter. Regression tests cover preserved configuration, one event per destination, queued correlation, existing OpenTelemetry providers, failures and concurrent real-server requests.

### Documentation
- Redaction is explicitly field/header-name based, with URL user/password masking in exception fields and no general free-text secret or personal-data detection. Existing organisation sanitizers and shared test contracts can be retained.
- Worker diagnostics remain deferred until a real workload demonstrates value beyond structured context in existing logs; any initial job scope leaves retries, acknowledgements and scheduling with worker code.

## [2.1.0] - 2026-11-04

### Fixed
- HTTP request metrics and `event.duration_ms` stop after the final successful response body or trailers send, excluding background tasks and later cleanup. Interrupted responses measure time until interruption. Metrics are recorded once, before later work finishes.
- Exceptions and cancellations after response headers keep the actual sent status instead of rewriting it to 500. The final correlated request line still reports the failure, with `app_duration_ms` for total application lifetime and `response_completed` to distinguish completed responses from interrupted streams.

### Added
- `instrument_httpx_client()` counts HTTPX and HTTPX2 calls, and `instrument_requests_session()` counts Requests calls, without requiring tracing or OpenTelemetry extras. Counts include failed sends and streamed transfers, with bounded timeout, network, status and cancellation categories in `http.errors`. Client spans do not count the same operation twice.
- The full-stack lab demonstrates slow and concurrent downstream calls, read timeouts, interrupted streams, and failures in background work after a successful response. Real-server regression tests cover these cases. The request CPU benchmark includes HTTP workloads with and without call instrumentation.

## [2.0.3] - 2026-11-03

### Added
- The full-stack example includes a failure-lab driver for blocked event loops, database-pool exhaustion and N+1 queries, plus a one-query alternative. Real-server tests assert the diagnostic warnings and query counts.

### Fixed
- The examples use the current setup APIs and dependencies, forward request IDs and trace context between demo services, and bound traffic-generator readiness waits. Standalone examples have smoke tests; the async database example closes its engine on shutdown and keeps SQL output in the structured logging pipeline.

## [2.0.2] - 2026-11-03

### Security
- Body capture could expose sensitive values when JSON field names used Unicode escapes or form names were percent-encoded. Bodies are now decoded before redaction, including nested JSON values and repeated form fields. Malformed or cut-off JSON, invalid forms and unsupported body formats are masked as a whole instead of logging unchecked fragments. Body capture remains off by default.
- A password in a URL in an exception's message, such as `postgresql://admin:secret@db/app` in a connection error, was written as is to the line's `error.message` and `error.stacktrace`, and to the `exception.message` and `exception.stacktrace` attributes of OTLP-exported logs, though `event.exception_message` already masked it. The user and password of every URL in an exception are now masked as `***:***` there too, including URLs with no user, such as `redis://:secret@cache`. Affected: OTLP log export in every earlier release, and JSON lines since 0.3.0.

### Fixed
- Stopping or reconfiguring logging with a slow sink and a full queue could close the sinks and forget a listener that was still running. Teardown now stops new records, waits for room for the stop signal and drains the listener before closing outputs. If stopping fails, the listener and its sinks are retained for a later retry.
- With `observability_lifespan()` entered in the app's own lifespan, as the advanced guide recommended, every blocked event loop was reported twice: `install_observability()` already wraps the lifespan in it, so two watchdogs ran. Entered again inside that one, it now does nothing, and the guide no longer recommends it. Affected: every release since 1.10.0 with the watchdog on.
- With an event-key allowlist set (`OBS_EVENT_KEY_ALLOWLIST` or `SecurityPolicy(event_key_allowlist=...)`), every log line was written as `{}`, and OTLP-exported records lost their `event` and `request_id`. The allowlist was applied to the line's own fields as well as to its event. It now filters the event only. Affected: every release since 0.2.0 with the allowlist set.

### Added
- Queries on the SQLAlchemy engines passed as `db_engine` are counted on the request line (`db`) and checked for N+1 (`db.n_plus_one`) without tracing, on every request instead of only sampled ones. They're counted from SQLAlchemy's own events, so it also works on SQLAlchemy 2.1, which OpenTelemetry's SQLAlchemy instrumentation doesn't support yet. See decision record 0014.

### Breaking Changes
- SQLAlchemy's OpenTelemetry spans no longer add to the request's `db` totals, so a query counts once. **An engine traced with `SQLAlchemyInstrumentor` directly, and not passed as `db_engine` or through `instrument_sqlalchemy()`, is no longer counted.**
- A line with an exception no longer repeats its stack trace in a top-level `exc_info` field, which nearly doubled its size. The stack trace is in `error.stacktrace`. **A dashboard or alert that reads `exc_info` needs to read `error.stacktrace` instead.**

### Changed
- The `production` profile turns the event-loop watchdog on (`OBS_LOOP_BLOCK_THRESHOLD_MS=250`). It costs nothing measurable per request and about 0.25% of one core per worker while idle. `OBS_LOG_LEVEL_ON_ERROR` stays opt-in, since each held `DEBUG` record costs about 4 µs of CPU.
- The library adds 13% less CPU per request: 52 to 45 µs on an Apple M1, and 38 to 32 µs on the request's own thread. The request line is redacted once, where it's written, instead of also on the request's thread, and log records without arguments are no longer copied before they're queued. Log output is unchanged.
- CI fails when branch coverage drops below 90%. It's 91% with both the newest and the oldest supported dependencies.

## [2.0.1] - 2026-11-01

### Fixed
- On FastAPI 0.142+, the Strawberry extension named FastAPI's endpoint span after the GraphQL operation instead of the request's server span, so trace lists still showed `POST /graphql`. It now names and tags the server span, with FastAPI's own tracing and with OpenTelemetry's instrumentation. Affected: 1.12.0 to 2.0.0.
- `.env.example` still used the 1.x variable names and listed the removed Logtail sink. It now uses the 2.0 names and shows the settings for finding slow and failing requests.
- The Kubernetes demo installed fastapi-observer 0.1.1 while setting 2.0 variables, so it traced nothing. It now installs 2.x.
- Docs that no longer matched the code are corrected: `OTEL_TRACES_SAMPLER` and `OTEL_PYTHON_FASTAPI_EXCLUDED_URLS` advice in the tuning guide, what multiprocess mode leaves out of `/metrics`, provider and logging shutdown, gunicorn's `--preload` flag, the supported versions in `SECURITY.md`, and the version the benchmarks were measured with.

## [2.0.0] - 2026-11-01

### Breaking Changes
- Every environment variable the library owns now starts with `OBS_`: `LOG_LEVEL` is `OBS_LOG_LEVEL`, `METRICS_ENABLED` is `OBS_METRICS_ENABLED`, `OTEL_ENABLED` is `OBS_OTEL_ENABLED`, and so on. For OpenTelemetry the library reads the specification's variables instead of its own: `OTEL_TRACES_SAMPLER_ARG`, `OTEL_RESOURCE_ATTRIBUTES`, `OTEL_METRIC_EXPORT_INTERVAL`, and `OTEL_EXPORTER_OTLP_*` for every signal's endpoint and protocol. `OTEL_SERVICE_NAME` now names the service on logs and metrics too, unless `OBS_SERVICE_NAME` is set, and `OTEL_SDK_DISABLED=true` turns all OpenTelemetry export off. At startup, `observability.settings_retired` lists any 1.x variable still set with its replacement. **Every deployment needs its variables renamed**; see the upgrade table in the configuration guide and decision record 0013.
- The top-level `fastapiobserver` package exports 27 names instead of 77. The rest are still importable from their submodules, such as `fastapiobserver.security.sanitize_event` or `fastapiobserver.db_tracing.instrument_sqlalchemy`, without the same promise of stability. **Imports of a removed name need the submodule's path.**
- `OTelSettings` no longer reads `OTEL_SERVICE_VERSION` or `OTEL_ENVIRONMENT`, and `OTelSettings.from_env()` takes no arguments. Traces use `OBS_APP_VERSION` and `OBS_ENVIRONMENT`, which `OTEL_RESOURCE_ATTRIBUTES` can override.
- Calling `install_observability()` a second time on the same app now changes nothing and logs `observability.already_installed`. It used to replace logging and metrics but keep the first call's middleware.

### Security
- A variable named like a settings field was read as that setting: `ENABLED=true` turned on the runtime control plane and OTLP export, and the control plane's path came from `PATH`. Settings are now read only from their documented names. Affected: every earlier release.

### Fixed
- Trace exclusions matched anywhere in the URL, so excluding `/health` also stopped tracing `/healthcare`, and `/metrics` stopped `/api/metrics/x`. They now match whole paths, and hidden routes with path parameters, such as `/items/{item_id}`, are excluded from traces too, as they already were from metrics.
- Exclusions set explicitly, with `OBS_OTEL_EXCLUDED_URLS` or OpenTelemetry's `OTEL_PYTHON_*_EXCLUDED_URLS`, were extended with the discovered routes when the app started. They're now used as given. An empty `OBS_METRICS_EXCLUDE_PATHS` excludes nothing instead of falling back to the defaults.
- OTLP log and metric export ignored `OTEL_EXPORTER_OTLP_PROTOCOL` and always used gRPC unless their own variables were set.
- Exemplars carried the trace ID of requests whose trace wasn't sampled, so they linked to traces that were never exported. Only sampled traces get one now.
- Metric labels collapsed a path segment that only started with digits: `/auth/2fa` was labelled `/auth/:idfa`. Only whole numeric, hex and UUID segments become `:id`.
- In Prometheus multiprocess mode, the log queue, log volume, sink, thread pool and database pool metrics were left out without a word. Startup now logs `metrics.multiprocess.process_stats_unavailable`.
- `OBS_PROFILE` cleared and restored the whole process environment while settings were read, so changes other threads made meanwhile were lost. It now adds and removes only its own defaults.

### Removed
- The tamper-evident audit log: `AuditChainFormatter`, `AuditKeyProvider`, `LocalHMACProvider`, `verify_audit_chain`, `AuditVerificationResult`, the `audit` extra, the `audit_key_provider` argument, the `OBS_AUDIT_*` settings and `scripts/verify_audit_chain.py`.
- The Logtail sink and its dead-letter queue: `LogtailSink`, the `LOGTAIL_*` settings, the `fastapiobserver_dlq_*` metrics and `scripts/replay_dlq.py`. To keep sending logs to Better Stack, register a handler of your own with `register_sink()`.
- `scripts/deploy_pypi.sh`, which uploaded with a token. Releases use Trusted Publishing.

### Changed
- The package is marked `Development Status :: 4 - Beta` until every claim in the README has a test behind it.
- CI also tests the oldest dependency versions `pyproject.toml` allows and the `orjson` encoder, and builds and installs the wheel on every pull request. It no longer generates an SBOM that was never kept.

## [1.16.0] - 2026-11-01

### Fixed
- The Strawberry extension made every GraphQL request fail with a 500 on current Strawberry (0.339.1). It didn't subclass Strawberry's `SchemaExtension`, and Strawberry calls methods it lacked. It now subclasses it, works with both sync and async execution, and reads the operation name after the query is parsed, so an operation named only in the query text is found. Its tests now run against real Strawberry instead of mocks.
- The runtime control plane answered an `Authorization` header with non-ASCII characters with a 500 instead of a 401.
- The runtime control plane accepted a `trace_sampling_ratio` and reported it applied even when nothing used it: with tracing off, or with a tracer provider the app set up itself. It now answers `409`, and `GET` returns `null` for the ratio.

### Added
- The runtime control plane logs every change as `control_plane.settings_changed`, with what was requested, the settings it replaced, the caller's IP address and the process ID. It's written before the change, so raising the log level can't drop it. Responses include `process_id`, since a change applies to the process that served the request.

### Removed
- Log sinks from installed packages: the `fastapiobserver.log_sinks` entry-point group, the `OBS_LOG_SINKS` setting (`ObservabilitySettings.log_sinks`) and `fastapiobserver.sinks.discover_entry_point_sinks`. No package is known to provide one. Register a custom sink in code with `register_sink()`. If `OBS_LOG_SINKS` is still set, startup logs `observability.log_sinks_removed`. **Apps that loaded a sink this way need one `register_sink()` call.** See decision record 0012.

### Changed
- Importing `fastapiobserver.integrations.strawberry` without Strawberry installed now raises `ImportError`. The extension couldn't work without Strawberry before either.

## [1.15.0] - 2026-11-01

### Security
- With body capture on (`OBS_LOG_REQUEST_BODY` or `OBS_LOG_RESPONSE_BODY`), captured bodies were written without redaction, so a login request's `password` or a returned `token` appeared in plain text. Values of sensitive keys are now redacted in JSON and form bodies, including a value the length limit cut off. Affected: every earlier release with body capture on.

### Fixed
- Requests that matched no route kept their raw path as the metrics `path` label unless they were 404s, and the `method` label was copied from the request. Any anonymous client could add time series without limit, with CORS preflights to random paths, requests an auth middleware rejects, or made-up methods. Every unmatched request is now `<unmatched>`, and methods outside the nine standard ones are `_OTHER`. Plain Starlette routes are labelled by their template instead of their path. **Dashboards that filter on plain routes' old labels need updating.** See decision record 0011.
- When one app's lifespan ended, it removed the root log handlers and shut down the global OpenTelemetry providers. Other apps in the process, and the same app started again by a reused `TestClient`, then wrote no logs and exported no spans, with no error. The lifespan now writes out what's queued and flushes the providers, and leaves both running; process exit stops them. It also no longer removes SQLAlchemy instrumentation you set up yourself.
- An explicit `OTelSettings(enabled=True)` sent traces as service `api`, version `0.0.0` and environment `development`, while logs and metrics used the values from `ObservabilitySettings`. Its `service_name`, `service_version` and `environment` now default to those values.
- OTLP-exported log records had no trace ID, so backends couldn't link them to traces: they're exported on the log queue's listener thread, where no span is current. They now carry the trace and span of the code that wrote them.
- The gunicorn docs said workers drop logs under `--preload-app`, and suggested calling `install_observability()` in the lifespan, which fails with `Cannot add middleware after an application has started`. Logs work with `--preload-app`. The docs now say so, and recommend OTLP over HTTP with it, since gRPC channels don't survive a fork.
- The weekly runtime stress harness imported `httpx`, which the dev dependencies no longer install, so its next run would have failed.

### Changed
- Releases run the test suite before publishing, and only the publish job can write to the repository.

## [1.14.0] - 2026-11-01

### Security
- `hash` redaction, used by the `gdpr` preset, hashed values with plain SHA-256. Emails, phone numbers and IP addresses hashed that way can be recovered by hashing candidates until one matches. Values are now HMAC-SHA256 with the key in `OBS_REDACTION_HASH_KEY` or `SecurityPolicy(hash_key=...)`, written as `hmac-sha256:<hex>` instead of `sha256:<hex>`. Without a key, a random one is picked at startup and `observability.redaction.hash_key_missing` is logged. **Hashes change once on upgrade; queries that match `sha256:` need updating.** Affected: every earlier release that used the `gdpr` preset or `OBS_REDACTION_MODE=hash`.

### Fixed
- A request cancelled before it finished, because the client left, the server shut down or a timeout fired, was logged as `request.server_error` with status 500 and counted as a 500 in metrics. It is now `request.cancelled` at `WARNING`, with status 499 when no response had started.
- `error.fingerprint` included the exception message, so the same bug with different IDs in its message got a different fingerprint each time. It now hashes the exception type and each frame's file, function and source line. **Fingerprints change once on upgrade.**
- After a fork, the child could deadlock writing logs: restarting the log listener drained the inherited queue, whose lock another thread of the parent could have held at the moment of the fork, and the queue-statistics and sink circuit-breaker locks were inherited the same way. The child now gets fresh locks and a fresh queue without touching the old one.

## [1.13.0] - 2026-11-01

### Added
- A `threadpool.saturated` warning when every thread in AnyIO's pool, which runs sync endpoints and dependencies, is busy and calls are waiting. A `db.pool_exhausted` warning when every connection in a SQLAlchemy `QueuePool` passed as `db_engine` is checked out. Both are checked as each request starts and written at most once a minute per pool, so a deadlock between the two pools is reported too. With metrics on, `/metrics` has `fastapiobserver_threadpool_busy`, `_limit` and `_waiting`, and `fastapiobserver_db_pool_checked_out{engine}` and `fastapiobserver_db_pool_limit{engine}`. The check costs about 0.3 µs per request, plus 0.2 µs per database pool.

### Changed
- `db_engine` is used without tracing too, to watch connection pools. A string passed as `db_engine` now raises `TypeError` even with tracing off.

## [1.12.0] - 2026-10-31

### Security
- With FastAPI 0.142 or later, OTLP log export on and tracing off, FastAPI's own OpenTelemetry support exported validation failures and unhandled exceptions, with exception messages and stack traces, through the logger provider fastapi-observer set up. Those records skipped fastapi-observer's redaction and duplicated its `request.failed` lines. FastAPI's own log export is now turned off whenever fastapi-observer exports OTLP logs. Affected: every earlier release used with FastAPI 0.142.0 (2026-09-29) or later, `OTEL_LOGS_ENABLED=true` and `OTEL_ENABLED=false`.

### Changed
- On FastAPI 0.142 and later, request tracing uses FastAPI's own OpenTelemetry support instead of OpenTelemetry's FastAPI instrumentation. Traces gain spans for dependency resolution, the endpoint and serialization. Excluded URLs still apply. CPU added per traced request went from 187 to 175 µs in `examples/benchmarks/request_cpu.py`. Older FastAPI versions are unchanged, and `FastAPI(telemetry={"tracing": False})` keeps the instrumentation.
- A failed request's server span has `error.type` and an `ERROR` status instead of an exception event. The exception message and stack trace are in the redacted `request.failed` log line, which carries the same `trace_id`.
- With OTLP metrics on, HTTP server metrics come from FastAPI: `http.server.request.duration` (seconds) and `http.server.active_requests`. The instrumentation's `http.server.duration` (milliseconds) and `http.server.response.size` are gone. **Dashboards and alerts on those names need updating.**

### Added
- Decision record 0010, on tracing with FastAPI's own OpenTelemetry.

## [1.11.1] - 2026-10-31

### Fixed
- Metric `path` labels, `fastapiobserver_log_bytes_total` routes and `db.n_plus_one` routes keep the prefixes of routers added with `include_router(router, prefix=...)` and of outer routers. Since FastAPI 0.137, `scope["route"].path` leaves them out ([fastapi/fastapi#16051](https://github.com/fastapi/fastapi/discussions/16051)), so `/v1/items/{item_id}` and `/v2/items/{item_id}` shared the label `/items/{item_id}`. **Dashboards and alerts that filter on the shortened paths need updating.**

## [1.11.0] - 2026-10-31

### Added
- `LOG_SAMPLE_RATE`: the `INFO` and lower lines of only this share of requests are written, `request.completed` included. Requests are chosen by trace ID with the rule OpenTelemetry's `TraceIdRatioBased` sampler uses, so at the same ratio a request's lines are kept exactly when its trace is, in every service. Without a trace ID, the request ID is hashed. Failed requests, requests that take `LOG_SLOW_REQUEST_MS` (default 1000) or longer, `WARNING` and higher lines, and lines outside a request are always written. Metrics still count every request. At 0.1, CPU per request in `examples/benchmarks/request_cpu.py` went from 51 to 38 µs.
- Decision record 0009, on sampling per request by trace ID.

## [1.10.0] - 2026-10-31

### Added
- `OBS_LOOP_BLOCK_THRESHOLD_MS`: when the event loop doesn't run for this long, a background thread writes `event_loop.blocked` with the stack of the call that's blocking it, such as `requests.get` or `time.sleep` inside `async def`. One line per block. The thread runs during the app's lifespan.
- `LOG_LEVEL_ON_ERROR`: a request's lines from this level up to `LOG_LEVEL` are held in memory, at most 200, and written before its `request.failed` or `request.server_error` line only if it ends in a 5xx or an unhandled exception. With it set, the root logger runs at the lower level, so those records are created.
- With tracing on, request lines have `db` and `http` fields, `{"count", "ms"}`, for the request's database queries and outbound HTTP calls, taken from OpenTelemetry client spans. Sync endpoints included; unsampled requests have neither.
- A `db.n_plus_one` warning when one statement runs 10 or more times in a request, once per method, route and statement in each process. Quoted strings and numbers in the statement are replaced with `?`.
- `fastapiobserver_log_bytes_total{route}` on `/metrics`: bytes of JSON log lines written, by the route template of the request that wrote them. A line written to several sinks counts once.
- Decision record 0008, on the per-request state object behind these, and `examples/benchmarks/request_cpu.py`, which measures CPU per request. These features add about 2 µs per request with all of them off.

### Fixed
- `set_user_context()` called in a sync (`def`) endpoint or dependency now appears on the request's `request.completed` line. It used to be set only in the thread pool's copy of the context, which the middleware never sees.

## [1.9.0] - 2026-10-31

### Added
- Design decision records in the docs, each with its evidence and what it cost, and the two benchmark scripts behind them: `examples/benchmarks/middleware_overhead.py` and `slow_sink.py`.
- A postmortem of the unredacted OTLP log export fixed in 1.5.0. Releases 0.2.1 to 1.4.1 were affected from 2026-03-04. The upstream change came in 0.61b0, not 0.66 as the 1.5.0 entry said; that entry is corrected.

### Fixed
- 404s for paths that no route matches share one `path="<unmatched>"` metrics label instead of adding a series per URL. Request logs keep the real path. Dashboards that filter on a specific 404 path need updating.
- `METRICS_EXCLUDE_PATHS` applies when the app runs without a lifespan (`uvicorn --lifespan off`). Before, `/metrics` scrapes and health probes were counted.

## [1.8.0] - 2026-10-31

### Security
- Log sinks from installed packages load only when named in the new `OBS_LOG_SINKS` setting. Before, any installed package that declared a `fastapiobserver.log_sinks` entry point was imported at startup and received every log line. Entry points that aren't listed are never imported, and a `sinks.entry_point.not_enabled` warning names them. **If you use such a sink, add its entry-point name to `OBS_LOG_SINKS`.**
- The runtime control plane only accepts callers whose address is in `OBS_TRUSTED_CIDRS`, checked before the token. A request that arrives through a proxy (it has `X-Forwarded-For`) is refused unless `OBS_HONOR_FORWARDED_HEADERS=true` resolves it to a trusted address, so the endpoint can't be reached, or its token guessed, through a public ingress. `mount_control_plane()` takes an optional `trusted_proxy_policy`. Tests that call the endpoint through Starlette's `TestClient` need `TestClient(app, client=("127.0.0.1", 50000))`, since its default caller, `testclient`, isn't an address.
- The Logtail dead-letter directory is created with mode `0700` and its files, including compressed rotations, with `0600`. They used to follow the process umask, usually world-readable. Existing files and directories keep their permissions.

### Added
- Outbound calls carry the request ID, so a request keeps one ID across services, with or without tracing. `inject_trace_headers()` adds it as `REQUEST_ID_HEADER`, and with the `[otel]` extra `install_observability()` adds it to OpenTelemetry's global propagator, so instrumented `httpx` and `requests` clients send it next to `traceparent`. A request ID header already set on the call is kept. The next service accepts it only from `OBS_TRUSTED_CIDRS`, which by default includes private networks.
- `install_observability()` writes one `observability.configured` line at startup with the settings that took effect: profile, log level, metrics path, OpenTelemetry endpoint, protocol and sampling, OTLP logs and metrics, redaction mode, body capture, trusted networks, request ID header, control plane path and enabled sinks. Endpoint credentials, query strings and tokens are left out.

### Changed
- `instrument_httpx_client()` raises `RuntimeError` when the `httpx` package isn't installed, for example in apps that only use `httpx2`. OpenTelemetry's instrumentor used to log an error and instrument nothing. The OpenTelemetry guide shows the one-line request hook for `httpx2` and other clients.

### Fixed
- `METRICS_EXCLUDE_PATHS` set as a comma-separated list, as the configuration guide shows, no longer stops the app from starting with a `SettingsError`. A JSON array still works.

## [1.7.0] - 2026-10-31

### Fixed
- Database tracing now covers every engine. OpenTelemetry's SQLAlchemy instrumentor is a singleton that ignores a second `instrument()` call, so `install_observability(db_engine=[a, b])` or repeated `instrument_sqlalchemy()` calls traced only the first engine. All engines are now instrumented together.
- When OpenTelemetry's SQLAlchemy instrumentation refuses the installed SQLAlchemy version (it currently supports versions below 2.1), fastapi-observer logs a `db_tracing.not_instrumented` warning instead of reporting `db_tracing.instrumented`.
- The sink circuit breaker now opens when a sink fails to write. Standard library handlers catch their own write errors and only report them through `handleError()`, so the breaker counted every failed write as a success and never opened.
- OTLP metrics are exported. `install_otel_metrics()` looked for a provider class named `ProxyMeterProvider`, but OpenTelemetry's is `_ProxyMeterProvider`, so the SDK `MeterProvider` was never installed and nothing was exported.
- Logs written while the app shuts down reach the OTLP exporter. The log provider was shut down before the log queue had drained.
- With `http/protobuf`, `OTEL_LOGS_ENDPOINT` gets `/v1/logs` appended to a bare host, as trace and metric endpoints already did. Logs were posted to `/`.
- Failed requests record one exception event on the server span instead of two; OpenTelemetry's FastAPI instrumentation already records it.
- `METRICS_FORMAT=prometheus` always serves the classic text format; it used to negotiate OpenMetrics. In `prometheus` and multiprocess modes, `/metrics` no longer redirects to `/metrics/`, and the redirect target is no longer counted in the request metrics. Multiprocess mode now honours `METRICS_FORMAT`.

### Changed
- `/metrics` uses `prometheus_client`'s own format negotiation, gzip compression and `name[]` filtering instead of a hand-written copy. Rendering still runs in the thread pool, so large metric sets don't block the event loop. Differences from the old negotiation: `q=0` in `Accept` is no longer honoured, OpenMetrics responses carry `prometheus_client`'s `escaping` parameter, and media types are matched case-sensitively.
- OTLP log export uses the `LoggingHandler` from `opentelemetry-instrumentation-logging` instead of the SDK's deprecated one. Records are still redacted before export, and no handler is attached to the root logger.
- With gRPC, an `OTEL_LOGS_ENDPOINT` ending in `/v1/logs` is rejected, as trace and metric endpoints already were.
- Providers fastapi-observer creates are flushed when the app's lifespan ends; at process exit the OpenTelemetry SDK's own hook takes over. Providers configured by the application are no longer force-flushed by fastapi-observer at exit.
- An existing tracer provider that is not an SDK provider is reused instead of replaced.
- If you wrap the app in OpenTelemetry's raw ASGI middleware instead of `FastAPIInstrumentor`, failed requests no longer get an exception event from fastapi-observer; the span status is still `ERROR`.
- Internals of `otel/` and `metrics/` now lean on the OpenTelemetry SDK and `prometheus_client`; the public API is unchanged.

### Removed
- The `route` SQLCommenter option. OpenTelemetry's SQLCommenter never supported it, so it had no effect; the docs no longer show it.

## [1.6.0] - 2026-10-31

### Added
- `StructuredJsonFormatter()` without arguments reads its settings and security policy from the environment, like `install_observability()`. Server log configs (gunicorn's `logconfig_dict`, Granian's `--log-config`) can now build it by name, so the servers' own startup and worker lines come out as the same JSON.
- Documentation pages for running with uvicorn, gunicorn and Granian, sending data to backends, and using fastapi-observer alongside Sentry.
- `SECURITY.md` with the private reporting process, and GitHub issue templates.

### Changed
- README rewritten: the one-call quick start and a real log line come first, followed by a comparison with structlog, loguru, OpenTelemetry and Logfire, and when not to use the library. The docs home page is generated from it.
- `NEXT_STEPS.md` is now `ROADMAP.md`, listing only open work. The scratch files `main.py` and `test_middleware.py` were removed from the repository root.

## [1.5.0] - 2026-10-31

### Security
- With `honor_forwarded_headers` on (`OBS_HONOR_FORWARDED_HEADERS=true`, off by default), the logged `client_ip` was the leftmost `X-Forwarded-For` entry, which the client controls: proxies such as nginx (`$proxy_add_x_forwarded_for`), AWS ALB and Traefik append to the header the client sent. Clients could log any IP they chose. The client IP is now the rightmost address that is not in `trusted_cidrs`, and repeated `X-Forwarded-For` lines are read as one list. Request ID and `traceparent` trust were not affected; they check the direct peer.

### Fixed
- With tracing enabled, the library no longer calls OpenTelemetry's `LoggingInstrumentor`. Since `opentelemetry-instrumentation-logging` 0.61 it attaches its own handler to the root logger, which bypassed the queue and redaction: with OTLP logs enabled, every record was exported a second time without redaction.
- Exceptions logged through the queue keep the structured `error` field (type, message, stack trace, fingerprint). The stdlib `QueueHandler.prepare()` dropped `exc_info` and appended the traceback to `message`.
- `user_context` set with `set_user_context()` now appears in JSON logs. It was read on the queue listener thread, where the request's context variables are not visible.
- The log `timestamp` is the time the record was created, not the time the background thread formatted it.

### Changed
- `install_observability()` drops uvicorn's access log line, as `uvicorn --no-access-log` does. The middleware's `request.completed` line carries the same fields, so every request was logged twice. To keep uvicorn's line, set `logging.getLogger("uvicorn.access").propagate = True` after `install_observability()`.
- Lower per-request overhead. Redaction builds its key sets once per policy instead of once per record and skips scalar values sooner. The request event is not built when the log level would drop it. Without the `otel` extra, the trace-context filter no longer retries a failing `import opentelemetry` on every record. Metric hooks no longer build a `Request` and `Response` when none are registered. Body-capture wrappers, metrics bookkeeping, log filters and enrichers are skipped when they are off or empty. Together with dropping the duplicate access line, throughput in the benchmark with default settings went from 3,541 to 4,393 requests/s.
- The benchmark harness uses ApacheBench (`ab`) instead of `hey`, takes scenario names as arguments, needs Docker only for tracing scenarios, and adds a hand-wired comparison scenario (`H4`). `docs/benchmarks.md` was rewritten with the new results.
- `requires-python` no longer has an upper bound (was `<3.16`). With a cap, installers on a newer Python fall back to an old release without one instead of the current version.
- Development and CI tooling run on Python 3.14: `.python-version`, the CI quality job and the runtime stress workflow (previously 3.12 or 3.13). The test matrix covers 3.11 to 3.15.

### Removed
- Python 3.10 support. Python 3.10 reached end of life in October 2026; on 3.10, installers keep resolving fastapi-observer 1.4.1.

## [1.4.1] - 2026-10-31

### Added
- Documentation site at https://vitaee.github.io/FastapiObserver/, built from `docs/` with Zensical and deployed to GitHub Pages by a new `Docs` workflow (strict build on pull requests that touch the docs).

### Fixed
- README documentation links are now absolute links to the docs site. The relative `docs/*.md` links returned 404 on the PyPI project page, and the `Documentation` project URL now points to the site.

## [1.4.0] - 2026-10-31

### Added
- Python 3.15 support (`requires-python` now `<3.16`, added to the CI matrix).

### Changed
- Raised minimum versions past releases with known vulnerabilities: `starlette>=1.3.1` (and `fastapi>=0.133.0`, the first release allowing Starlette 1.x), `opentelemetry-*>=1.45.1` / instrumentations `>=0.66b1`, and `cryptography>=50.0.0` for the `audit` extra.
- Refreshed `uv.lock` to the latest releases and raised dev tooling minimums (mypy 2.x, ruff 0.17, pytest 9.2, pytest-randomly 5). Dev tests use `httpx2` on Python 3.11+, as Starlette's test client now expects.
- Updated GitHub Actions to `actions/checkout@v7`, `actions/setup-python@v7` and `softprops/action-gh-release@v3`.

### Removed
- Unused `mkdocs-material` dependency group (the repository has no MkDocs config).

### Fixed
- Starlette 1.0 compatibility: OTel provider shutdown hooks now wrap the app lifespan instead of calling the removed `add_event_handler`, which crashed `install_observability` at startup when OTel was enabled on FastAPI with Starlette 1.x. Hooks now also run when the app defines its own `lifespan`.
- `sanitize_event` now masks containers nested beyond `MAX_SANITIZE_DEPTH` instead of returning them unredacted, and the limit now also applies to nested lists and tuples.

## [1.3.2] - 2026-02-27

### Fixed
- Request metrics exclusions now always include the configured `metrics_path`, so custom scrape endpoints are not recorded as application traffic.
- Logging queue listener fork reinitialization now rewires queue handlers correctly in child processes and avoids dead listener queue buildup after `fork()`.
- Route auto-discovery no longer raises startup errors when a middleware named `OpenTelemetryMiddleware` is present but `opentelemetry.util.http` is unavailable.
- Auto lifespan wrapper now reuses `observability_lifespan` to avoid duplicated setup/teardown logic.

## [1.3.1] - 2026-02-27

### Fixed
- Prometheus multiprocess compatibility on environments where `prometheus_client.multiprocess`
  is not attached to the root module until explicitly imported.
- Added internal multiprocess preloading shim so `mark_process_dead(...)` and metrics endpoint
  mounting work without client-side monkey patches when `PROMETHEUS_MULTIPROC_DIR` is enabled.

## [1.3.0] - 2026-02-27

### Added
- Zero-glue installation path via `install_observability(app)` with environment-driven auto-loading for settings, security policy, trusted proxy policy, OTel settings, and runtime control settings.
- Environment profile support (`OBS_PROFILE`) with built-in `development` and `production` defaults through `fastapiobserver.profiles.apply_profile_context`.
- Public FastAPI lifespan helper `observability_lifespan` for explicit lifecycle integration.
- Route exclusion auto-discovery for utility endpoints and `include_in_schema=False` routes, including dynamic path normalization variants for telemetry filters.
- New tests for profiles and teardown behavior:
  - `tests/test_profiles.py`
  - `tests/test_lifespan_teardown.py`

### Changed
- `install_observability` now accepts optional `settings` and resolves defaults from env when omitted.
- Teardown flow is now centralized and idempotent via `_teardown_observability(...)`, and runs with `try/finally` semantics in lifespan wrappers.
- Metrics exclusion checks now support both raw and collapsed route paths and can read discovered exclusions from app state.
- Active OTel middleware exclusions are updated at lifespan-time route discovery so hidden routes are consistently excluded from tracing.
- Documentation was reorganized into the `docs/` directory with expanded zero-glue, profiles, architecture, and operations guidance.

## [1.2.0] - 2026-02-21

### Added
- Tamper-evident audit logging support with hash-chain formatter, pluggable key providers, and verification helpers under `fastapiobserver.audit`.
- SQLAlchemy tracing helpers with optional SQLCommenter enrichment via `fastapiobserver.db_tracing` for sync and async engines.
- New optional dependency groups:
  - `fastapi-observer[audit]` for local HMAC audit-chain signing.
  - `fastapi-observer[otel-sqlalchemy]` for SQLAlchemy OpenTelemetry instrumentation.
- New runnable examples and utilities:
  - `examples/audit_app.py`
  - `examples/db_tracing_app.py`
  - `scripts/verify_audit_chain.py`

### Changed
- `install_observability()` now accepts `audit_key_provider`, `db_engine`, `db_commenter_enabled`, and `db_commenter_options` for one-call audit + DB tracing setup.
- `all` extra now includes both `cryptography` and SQLAlchemy OTel instrumentation dependencies.

## [1.0.0] - 2026-02-21

### Added
- Stable `1.0.0` release milestone with the existing extension surfaces (`LogSink`, log filters, and pluggable metrics backends) promoted for long-term use.

### Changed
- Promoted package metadata classifier from alpha to `Production/Stable`.
- Consolidated the hardened `0.4.x` line into the first stable contract, including package modularization, lock-safe sink registry/discovery behavior, and runtime control token rotation handling.

## [0.4.1] - 2026-02-21

### Fixed
- Patch release cut for new PyPI artifacts (0.4.0 artifacts are immutable once published).

## [0.4.0] - 2026-02-21

### Added
- README contributor map documenting the new internal package layout (`logging/`, `middleware/`, `sinks/`, `metrics/`, `security/`, `otel/`).

### Changed
- Split monolithic modules into focused subpackages for logging, middleware, sinks, metrics, and security while preserving public imports through package facades.
- Metrics builder now uses registry accessors instead of importing registry private state directly.
- Sink registry operations are now lock-protected and factory assembly now reads from registry snapshots.
- Sink discovery now uses lock-protected double-checked initialization for thread-safe entry-point discovery.
- Logtail handler now accounts for high-contention requeue drops and routes those dropped records to DLQ when enabled.
- Logtail DLQ now exposes `get_stats()` to avoid direct private-state access from handler code.
- Runtime control-plane token authorization now re-reads the configured token env var on each request to support token rotation.

## [0.3.2] - 2026-02-20

### Added
- Added advanced benchmark applications and a benchmark runner mode for realistic request-body + OTLP measurement.
- Added `.env.example` with a production-focused observability settings template.

### Changed
- Reduced header decoding overhead in middleware by reading needed headers directly from raw ASGI header bytes.
- Cached trusted CIDR resolution decisions in `is_trusted_client_ip()` for faster repeated proxy checks.
- Expanded README and benchmark documentation with high-throughput tuning and Gunicorn preload safety guidance.


## [0.3.1] - 2026-02-19

### Fixed
- CI compatibility for async tests on Python 3.14+ by removing reliance on `pytest-asyncio` markers in test files.
- Converted async-marked tests to synchronous wrappers using `asyncio.run(...)` so test execution no longer depends on optional pytest async plugins.
- Removed `asyncio_mode` from `pyproject.toml` pytest config to avoid plugin-specific warnings in environments without `pytest-asyncio`.

## [0.3.0] - 2026-02-19

### Added
- **AST Error Fingerprinting**: Exception pipelines now sanitize transient data (memory addresses like `0x10a2b...` and exact line numbers) to generate a stable `error.fingerprint` hash. This allows zero-dependency grouping of identical server errors directly in external dashboards.
- **Native GraphQL Observability (Strawberry)**: Ships with a zero-dependency duck-typed `StrawberryObservabilityExtension`. Add this to your `strawberry.Schema` to automatically extract `operationName` from `POST /graphql` queries and record it in JSON logs and OTel traces.
- **Logtail Dead Letter Queue (DLQ)**: Implemented best-effort local durability for the Logtail sink. Under queue overflow (`queue.Full`) or network partitions (HTTP backoff exhaustion), dropped messages are now transparently archived to rotating, gzipped local files (`.dlq/logtail/*.ndjson.gz`) with specific Prometheus annotations (`fastapiobserver_dlq_written_total`). Includes a `scripts/replay_dlq.py` utility for operational data recovery.

## [0.2.5] - 2026-02-19

### Changed
- Packaging version source now uses PEP 621 dynamic metadata from `fastapiobserver._version.__version__` to avoid dual-source drift.
- Added explicit Ruff configuration (`target-version`, `line-length`, and selected rules) in `pyproject.toml` for consistent lint behavior across contributors/CI.
- Logging queue listener lifecycle is now closed gracefully via both FastAPI shutdown hook registration and `atexit` fallback.

### Added
- Public `shutdown_logging()` helper for explicit logging pipeline teardown in application lifecycle hooks and tests.

## [0.2.4] - 2026-02-19

### Added
- OTel typing protocols for optional integrations (`otel/types.py`) to improve IDE support without hard runtime OTel imports.

### Changed
- OTel helper return annotations in `otel/resource.py` now use protocol-based types instead of broad `Any` where practical.
- Exception swallow paths now emit debug diagnostics with `exc_info=True` in:
  - `TraceContextFilter` OTel span lookup fallback
  - sink entry-point discovery outer fallback
  - Logtail retryable send failure path

## [0.2.3] - 2026-02-19

### Added
- Structured top-level `error` payload in exception logs with `error.type`, `error.message`, and `error.stacktrace`.
- OTel HTTP semantic-convention aliases in middleware events:
  - `http.request.method`
  - `url.path`
  - `http.response.status_code`
- Loguru coexistence bridge helpers:
  - `install_loguru_bridge()`
  - `remove_loguru_bridge()`
  - `build_loguru_to_stdlib_sink()`
- Optional `loguru` dependency extra (`fastapi-observer[loguru]`).
- Loguru coexistence guide (`loguru.md`) and benchmark guide (`benchmarks.md`) with runnable benchmark harness under `examples/benchmarks/`.

### Changed
- README now includes a CI badge, compatibility matrix, Loguru coexistence section, and benchmarking links.

## [0.2.2] - 2026-02-19

### Added
- Optional OTLP metrics signal support via `OTelMetricsSettings` and `install_otel_metrics()`.
- Graceful OTel provider lifecycle hooks for flush/shutdown on application exit.
- Middleware span error enrichment for unhandled exceptions (`record_exception` + `StatusCode.ERROR`).
- Documentation and tests for baggage propagation behavior.

## [0.2.1] - 2026-02-19

### Added
- OTel package split with focused modules under `fastapiobserver/otel/`:
  - `settings.py` (OTel settings + env wrappers + runtime sampling state)
  - `resource.py` (resource/excluded URL/exporter helpers)
  - `tracing.py` (`install_otel`)
  - `logs.py` (`install_otel_logs`)
- Backward-compatible private aliases on `fastapiobserver.otel` for pre-split internal symbols used by existing tests/integrations.

### Changed
- Replaced monolithic `src/fastapiobserver/otel.py` with `src/fastapiobserver/otel/` subpackage while preserving public imports from `fastapiobserver.otel`.
- Updated OTel integration tests to patch the new focused submodules directly.

## [0.2.0] - 2026-02-19

### Sprint A: Baseline Hardening

### Added
- Explicit log schema version (`log_schema_version`) and package version metadata in every JSON log.
- Public package version export (`fastapiobserver.__version__`).
- Prometheus metric labels now include `service` and `environment` for better cross-instance aggregation.
- Gunicorn helper `mark_prometheus_process_dead()` to support Prometheus multiprocess cleanup.
- Prometheus multiprocess directory validation when `PROMETHEUS_MULTIPROC_DIR` is enabled.
- Environment-based constructors:
  - `SecurityPolicy.from_env()`
  - `TrustedProxyPolicy.from_env()`
  - `OTelSettings.from_env()`
  - `RuntimeControlSettings.from_env()`
- Validation/normalization for settings and policy inputs:
  - log level validation
  - header/path normalization
  - OTel protocol and sampling validation
  - security redaction mode and body length checks
- New tests for configuration and environment loading.

### Changed
- Project version advanced to the `0.2.x` line.
- Distribution name changed from `fastapiobserver` to `fastapi-observer` (import path remains `fastapiobserver`).
- Dependency minimums refreshed to currently tested releases (FastAPI/Starlette/OTel/Prometheus/tooling).
- Python compatibility range changed to `>=3.10,<3.15`.
- CI matrix expanded to run tests on Python `3.10` through `3.14`.
- Removed deprecated license classifier to comply with modern setuptools/PEP 639 validation.
- OTel installation now coexists safely with host applications that already configured a global tracer provider.
- Logging pipeline moved to queue-based handlers to reduce request-path blocking from synchronous I/O.

### Sprint B: OTel & Security Test Depth

### Added
- Security policy presets: `strict`, `pci`, and `gdpr`.
- Allowlist-only sanitization options (`header_allowlist`, `event_key_allowlist`).
- Body capture media type allowlist support (`body_capture_media_types`).
- OTel custom resource attribute support (`extra_resource_attributes` and `OTEL_EXTRA_RESOURCE_ATTRIBUTES`).
- Middleware error classification fields (`error_type`, `exception_class`).
- OTel log-correlation integration test (`tests/test_otel_log_correlation.py`).
- OTLP collector fixture and OTLP export integration test (`tests/conftest_otlp.py`, `tests/test_otlp_export_integration.py`).
- Public exports for security preset constants (`SECURITY_POLICY_PRESETS`, `PCI_REDACTED_FIELDS`, `GDPR_REDACTED_FIELDS`, `STRICT_HEADER_ALLOWLIST`).

### Changed
- Security env override behavior now checks actual env var presence before applying overrides.
- Optional preset fields can be explicitly unset via `none|null|unset` values.
- OTel integration tests reset global tracer provider state between tests to avoid cross-test exporter leakage.

### Sprint C: OTel/Logs/Metrics Production Hardening

### Added
- Pluggable logging sink architecture with `LogSink` protocol and built-in sinks (`StdoutSink`, `RotatingFileSink`, `LogtailSink`), plus entry-point discovery.
- Outbound trace propagation helpers:
  - `inject_trace_headers()`
  - `instrument_httpx_client()`
  - `instrument_requests_session()`
- OTLP logs environment loader: `OTelLogsSettings.from_env()` with `OTEL_LOGS_*` variables.
- Route-template cardinality tests, excluded-URL precedence tests, OTLP logs pipeline tests, and Accept negotiation tests.
- README production collector pipeline section with processors, sampling, and TLS guidance.

### Changed
- `setup_logging()` now supports `logs_mode` (`local_json`/`otlp`/`both`) and `extra_handlers` routed through a single queue pipeline.
- OTLP log export now reuses provider-scoped idempotency keys instead of global one-time flags.
- OTLP log handler is wrapped in a sanitizing adapter so OTLP attributes align with local redaction policy.
- Excluded URL precedence is now explicit:
  1. `OTEL_EXCLUDED_URLS` setting
  2. OTel env vars (`OTEL_PYTHON_FASTAPI_EXCLUDED_URLS`, `OTEL_PYTHON_EXCLUDED_URLS`)
  3. package defaults
- `OTEL_EXCLUDED_URLS=""` is now treated as an explicit "no exclusions" configuration.
- Metrics middleware now prefers Starlette route templates (`/users/{user_id}`) over raw paths to prevent cardinality explosion.
- `metrics_format="negotiate"` now performs real Accept-based format negotiation between OpenMetrics and Prometheus.

### Fixed
- OTLP-only mode now fails fast when no OTLP log handler can be created, preventing silent log loss.
- Accept header parsing now handles quoted quality factors (for example `q="0"`).
- Prometheus negotiation tests now assert content-type behavior for both positive and negative cases.
- Optional `orjson` import now uses `importlib.import_module` fallback to avoid mypy `import-not-found` CI failures.

### Developer Experience
- Added repo-managed pre-push hook (`.githooks/pre-push`) to run `ruff`, `mypy`, and `pytest` before push.

### Sprint D: Sink Reliability + DRY Utilities

### Added
- Sink circuit-breaker wrapper for all configured output handlers with open/half-open/closed state transitions.
- Prometheus circuit-breaker metrics per sink:
  - `fastapiobserver_sink_circuit_breaker_state_info`
  - `fastapiobserver_sink_circuit_breaker_failures_total`
  - `fastapiobserver_sink_circuit_breaker_skipped_total`
  - `fastapiobserver_sink_circuit_breaker_opens_total`
  - `fastapiobserver_sink_circuit_breaker_half_open_total`
  - `fastapiobserver_sink_circuit_breaker_closes_total`
- Shared utility helpers:
  - `EnvLoadable` mixin for `from_env` boilerplate reduction
  - `parse_csv(...)` for CSV tuple parsing
  - `normalize_protocol(...)` for protocol normalization
  - `lazy_import(...)` for optional dependency guards

### Changed
- `RuntimeControlSettings`, `TrustedProxyPolicy`, and `OTelLogsSettings` now use shared env-loading mixin flow.
- OTel and metrics optional dependency loading now routes through a shared lazy import helper.
- Sink handlers are tagged with stable sink names for metrics and circuit-breaker visibility.

### Sprint E: SOLID Extensibility

### Added
- Log filtering extension point with `LogFilter` protocol plus `register_log_filter()` / `unregister_log_filter()`.
- Metrics backend registry APIs:
  - `register_metrics_backend()`
  - `unregister_metrics_backend()`
  - `get_registered_metrics_backends()`
  - `mount_backend_metrics_endpoint()`
- `METRICS_BACKEND` setting to choose registered backends through `install_observability()`.
- New tests for log filter isolation, custom metrics backend registration, and backend mounting.

### Changed
- Logging queue pipeline now applies a plugin filter stage (`PluginLogFilter`) after request/trace context filters.
- `StructuredJsonFormatter` now supports dependency injection for enrichment and sanitization callables while keeping defaults unchanged.
- `install_observability()` now mounts metrics endpoints through backend capability checks instead of concrete Prometheus type checks.

## [0.1.2] - 2026-02-19

### Added
- Bounded core logging queue controls:
  - `LOG_QUEUE_MAX_SIZE`
  - `LOG_QUEUE_OVERFLOW_POLICY` (`drop_oldest`, `drop_newest`, `block`)
  - `LOG_QUEUE_BLOCK_TIMEOUT_SECONDS`
- Queue pressure observability via `get_log_queue_stats()`.
- Prometheus queue pressure metrics:
  - `fastapiobserver_log_queue_size`
  - `fastapiobserver_log_queue_capacity`
  - `fastapiobserver_log_queue_overflow_policy_info`
  - `fastapiobserver_log_queue_enqueued_total`
  - `fastapiobserver_log_queue_dropped_total{reason=...}`
  - `fastapiobserver_log_queue_blocked_total`
  - `fastapiobserver_log_queue_block_timeouts_total`
- Targeted tests for queue overflow policies and queue metrics registration.

### Changed
- Structured logging pipeline now uses a bounded queue with explicit overflow behavior instead of an unbounded queue.
- README now documents bounded queue controls and queue pressure metrics.

## [0.1.0] - 2026-02-18

### Added
- Secure-by-default structured logging middleware for FastAPI.
- Request ID propagation with trust-boundary controls.
- Optional Prometheus metrics backend and `/metrics` endpoint mounting.
- Optional OpenTelemetry install helpers and dynamic trace sampling controls.
- Runtime control plane with token authentication.
- Plugin hooks for custom log enrichers and metric hooks.

### Breaking Changes
- None.
