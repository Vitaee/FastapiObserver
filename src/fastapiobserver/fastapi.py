from __future__ import annotations

import logging
import os
import re
import weakref
import typing
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from fastapi import FastAPI

from .config import ObservabilitySettings, misspelled_env_vars, retired_env_vars
from .db_queries import count_queries
from .control_plane import (
    RuntimeControlSettings,
    mount_control_plane,
    mounted_control_paths,
)
from .logging import flush_logging, setup_logging
from .gc_pauses import watch_gc
from .loop_watchdog import EventLoopWatchdog
from .profiles import PROFILES, apply_profile_context, requested_profile
from .metrics import (
    MetricsBackend,
    build_metrics_backend,
    mount_backend_metrics_endpoint,
)
from .metrics.prometheus import copying_polled_metrics
from .middleware.request_logging import (
    RequestLoggingMiddleware,
    install_response_observer,
)
from .middleware.validation import install_validation_error_observer
from .otel import (
    OTelLogsSettings,
    OTelMetricsSettings,
    OTelSettings,
    install_otel,
    install_otel_logs,
    install_otel_metrics,
)
from .otel.exclusions import build_excluded_urls_csv
from .otel.native import exclude_natively, keep_native_logs_out
from .otel.settings import invalid_otel_env_vars
from .pools import watch_db_pool, watch_thread_pool
from .propagation import install_request_id_propagation
from .routes import check_routes, iter_routes
from .security import SecurityPolicy, TrustedProxyPolicy
from .security.proxies import invalid_trusted_cidrs
from .utils import endpoint_for_log as _endpoint_for_log
from .utils import with_and_without_slash

_LOGGER = logging.getLogger("fastapiobserver.fastapi")
_REGISTERED_APPS: weakref.WeakSet[FastAPI] = weakref.WeakSet()


@dataclass
class ObservabilityRuntimeState:
    settings: ObservabilitySettings
    configure_logging: bool = True
    excluded_urls: frozenset[str] = frozenset()
    lifespan_running: bool = False
    connect_databases: Callable[[], None] | None = None  # once the app has started
    reported_route_issues: set[tuple[str, str, str, tuple[str, ...]]] = field(
        default_factory=set
    )


def install_observability(
    app: FastAPI,
    settings: ObservabilitySettings | None = None,
    *,
    configure_logging: bool = True,
    security_policy: SecurityPolicy | None = None,
    trusted_proxy_policy: TrustedProxyPolicy | None = None,
    metrics_enabled: bool | None = None,
    otel_settings: OTelSettings | None = None,
    otel_logs_settings: OTelLogsSettings | None = None,
    otel_metrics_settings: OTelMetricsSettings | None = None,
    runtime_control_settings: RuntimeControlSettings | None = None,
    db_engine: Any | Sequence[Any] | Callable[[], Any] | None = None,
    db_commenter_enabled: bool = True,
    db_commenter_options: dict[str, bool] | None = None,
) -> None:
    """Install request diagnostics, metrics and optional OpenTelemetry signals.

    With ``configure_logging=False``, the application keeps its handlers,
    filters, formatters, levels and log exporters, including Uvicorn's logging.
    Request diagnostics propagate through that pipeline with correlation fields
    attached. The application owns output redaction and logging shutdown;
    ``otel_logs_settings`` and the library's logging controls are not applied.

    ``db_engine`` takes a SQLAlchemy engine or a list of them. For engines created in
    the app's lifespan, pass a function that returns them, such as
    ``lambda: app.state.db``. It is called each time the app has started.
    """
    if _get_runtime_state(app) is not None:
        # A second run would replace logging and metrics but keep the first
        # middleware, leaving the app half on each call's settings.
        _warn(
            "observability.already_installed",
            "install_observability() already ran for this app, so this call changes nothing.",
        )
        return

    # --- 0. Zero-Glue Profile Application ---
    # Apply profile defaults via context manager so configure objects
    # pick them up, but environment reverts instantly after.
    with apply_profile_context():
        # Auto-instantiate any missing configuration objects
        settings = settings or ObservabilitySettings.from_env()
        security_policy = security_policy or SecurityPolicy.from_env()
        trusted_proxy_policy = trusted_proxy_policy or TrustedProxyPolicy.from_env()
        otel_settings = (otel_settings or OTelSettings.from_env()).with_standard_env()
        otel_logs_settings = (
            otel_logs_settings or OTelLogsSettings.from_env()
        ).with_standard_env()
        otel_metrics_settings = (
            otel_metrics_settings or OTelMetricsSettings.from_env()
        ).with_standard_env()
        runtime_control_settings = runtime_control_settings or RuntimeControlSettings.from_env()

    # Settings for the lifespan to read.
    app.state._observability_state = ObservabilityRuntimeState(
        settings=settings, configure_logging=configure_logging
    )

    # --- 1 & 2. Structured logging + OTLP Logs ---
    # Keep diagnostics' lifespan in both modes. Register before OTel's hooks,
    # so a library-owned queue drains before its log provider is flushed.
    _register_observability_lifespan(app)
    if configure_logging:
        _setup_structured_logging(
            app=app,
            settings=settings,
            otel_settings=otel_settings,
            otel_logs_settings=otel_logs_settings,
            security_policy=security_policy,
        )

    # --- 3. Metrics backend ---
    metrics_backend = _setup_metrics_backend(app, settings, metrics_enabled)

    # --- 4. OTel tracing and metrics ---
    if otel_settings and otel_settings.enabled:
        install_otel(app, settings, otel_settings, trusted_proxy_policy)
    # Before the database pools, which start their counters at zero.
    if otel_metrics_settings and otel_metrics_settings.enabled:
        meter_provider = install_otel_metrics(
            settings,
            otel_metrics_settings,
            app=app,
            otel_settings=otel_settings,
        )
        if meter_provider is not None:
            exclude_natively(app, build_excluded_urls_csv(settings), trusted_proxy_policy)

    # --- 5. Database pools, tracing + SQLCommenter ---
    def connect_databases(db_engine: Any | Sequence[Any]) -> None:
        engines = _as_engine_list(db_engine)
        for engine in engines:
            sync_engine = getattr(engine, "sync_engine", engine)
            watch_db_pool(sync_engine)
            count_queries(sync_engine)
        if otel_settings and otel_settings.enabled:
            _setup_database_tracing(engines, db_commenter_enabled, db_commenter_options)

    if callable(db_engine):
        app.state._observability_state.connect_databases = lambda: connect_databases(db_engine())
    elif db_engine is not None:
        connect_databases(db_engine)

    # --- 6. Middleware & Security Setup ---
    _setup_request_middleware(
        app,
        settings,
        security_policy,
        trusted_proxy_policy,
        metrics_backend,
        configure_logging=configure_logging,
    )
    install_request_id_propagation(settings.request_id_header)
    check_routes(app, app.state._observability_state.reported_route_issues)

    # --- 7. Uvicorn access log ---
    # The middleware's `request.completed` line carries the same fields, so drop
    # uvicorn's duplicate line the same way `uvicorn --no-access-log` does.
    if configure_logging:
        uvicorn_access_logger = logging.getLogger("uvicorn.access")
        uvicorn_access_logger.handlers = []
        uvicorn_access_logger.propagate = False

    # --- 8. Runtime control plane ---
    if runtime_control_settings and runtime_control_settings.enabled:
        mount_control_plane(app, runtime_control_settings, trusted_proxy_policy)

    _warn_about_environment(
        read_elsewhere=runtime_control_settings.token_env_var,
        otel_signals=(otel_settings, otel_logs_settings, otel_metrics_settings),
    )
    _warn_about_security(security_policy, trusted_proxy_policy)

    # --- 9. One line with the settings that took effect ---
    profile = requested_profile()
    _LOGGER.info(
        "observability.configured",
        extra={
            "event": {
                "profile": profile if profile in PROFILES else None,
                "configure_logging": configure_logging,
                "log_level": settings.log_level if configure_logging else None,
                "log_level_on_error": settings.log_level_on_error if configure_logging else None,
                "log_sample_rate": settings.log_sample_rate if configure_logging else None,
                "log_exclude_paths": settings.log_exclude_paths,
                "log_slow_request_ms": (
                    settings.log_slow_request_ms
                    if configure_logging or settings.log_exclude_paths
                    else None
                ),
                "loop_block_threshold_ms": settings.loop_block_threshold_ms,
                "slow_query_ms": settings.slow_query_ms,
                "metrics_path": (
                    settings.metrics_path
                    if (settings.metrics_enabled if metrics_enabled is None else metrics_enabled)
                    else None
                ),
                "tracing": otel_settings.enabled,
                "otlp_endpoint": _endpoint_for_log(
                    # The exporter reads the variables itself; these are what it uses.
                    otel_settings.otlp_endpoint
                    or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
                    or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
                ),
                "otlp_protocol": otel_settings.protocol,
                "trace_sampling_ratio": otel_settings.trace_sampling_ratio,
                "otel_logs_mode": (
                    otel_logs_settings.logs_mode
                    if configure_logging and otel_logs_settings.enabled
                    else None
                ),
                "otel_metrics": otel_metrics_settings.enabled,
                "redaction_mode": security_policy.redaction_mode,
                "body_capture": (
                    security_policy.log_request_body or security_policy.log_response_body
                ),
                "trusted_cidrs": (
                    list(trusted_proxy_policy.trusted_cidrs)
                    if trusted_proxy_policy.enabled
                    else None
                ),
                "honor_forwarded_headers": trusted_proxy_policy.honor_forwarded_headers,
                "request_id_header": settings.request_id_header,
                "control_plane": (
                    runtime_control_settings.path if runtime_control_settings.enabled else None
                ),
            },
            "_skip_enrichers": True,
        },
    )


def _warn(name: str, message: str, **details: Any) -> None:
    _LOGGER.warning(
        name, extra={"event": {"message": message, **details}, "_skip_enrichers": True}
    )


def _warn_about_environment(
    *,
    read_elsewhere: str,
    otel_signals: tuple[OTelSettings, OTelLogsSettings, OTelMetricsSettings],
) -> None:
    """Name the variables that would otherwise silently do nothing."""
    profile = requested_profile()
    if profile is not None and profile not in PROFILES:
        _warn(
            "observability.profile_unknown",
            "OBS_PROFILE names no known profile, so no profile defaults were applied.",
            profile=profile,
            known_profiles=list(PROFILES),
        )

    retired = retired_env_vars()
    if retired:
        _warn(
            "observability.settings_retired",
            "These variables are no longer read; use the replacements.",
            replacements=retired,
        )

    misspelled = misspelled_env_vars(read_elsewhere)
    if misspelled:
        _warn(
            "observability.settings_misspelled",
            "Nothing reads these variables. Each is listed with the setting it resembles.",
            did_you_mean=misspelled,
        )

    invalid = invalid_otel_env_vars(*otel_signals)
    if invalid:
        _warn(
            "observability.settings_invalid",
            "These variables have a value that can't be used, so they count as unset.",
            variables=invalid,
        )


def _warn_about_security(
    security_policy: SecurityPolicy, trusted_proxy_policy: TrustedProxyPolicy
) -> None:
    """Name the settings that protect less, or trust less, than they seem to."""
    if security_policy.redaction_mode == "hash" and security_policy.hash_key is None:
        _warn(
            "observability.redaction.hash_key_missing",
            "Hashed values use a random key picked at startup, so they differ between "
            "processes and after a restart. Set OBS_REDACTION_HASH_KEY to keep them stable.",
        )

    invalid_cidrs = invalid_trusted_cidrs(trusted_proxy_policy)
    if invalid_cidrs:
        _warn(
            "observability.trusted_cidrs_invalid",
            "These trusted networks aren't IP addresses or networks, so they match no proxy.",
            invalid=invalid_cidrs,
        )


def _setup_structured_logging(
    app: FastAPI,
    settings: ObservabilitySettings,
    otel_settings: OTelSettings | None,
    otel_logs_settings: OTelLogsSettings | None,
    security_policy: SecurityPolicy,
) -> None:
    otel_log_handler = None
    logs_mode: Literal["local_json", "otlp", "both"] = "local_json"
    if otel_logs_settings and otel_logs_settings.enabled:
        logs_mode = otel_logs_settings.logs_mode
        otel_log_handler = install_otel_logs(
            settings,
            otel_logs_settings,
            app=app,
            otel_settings=otel_settings,
            security_policy=security_policy,
        )
        if otel_log_handler is not None:
            keep_native_logs_out(app)
        if logs_mode == "otlp" and otel_log_handler is None:
            raise RuntimeError(
                "OTLP log mode requires a configured OTLP log handler. "
                "Install `fastapi-observer[otel]` and verify OTLP settings, "
                "or use logs_mode='both' for local fallback."
            )

    extra_handlers = [otel_log_handler] if otel_log_handler else None
    setup_logging(
        settings,
        security_policy=security_policy,
        logs_mode=logs_mode,
        extra_handlers=extra_handlers,
    )
    if otel_logs_settings and otel_logs_settings.enabled and otel_log_handler is None:
        _warn(
            "observability.otel_logs_not_exported",
            "OTLP log export is on, but no logs are exported. Set OBS_OTEL_LOGS_MODE to "
            "`both` or `otlp`, and install `fastapi-observer[otel]`.",
            logs_mode=logs_mode,
        )


def _setup_metrics_backend(
    app: FastAPI,
    settings: ObservabilitySettings,
    metrics_enabled: bool | None,
) -> MetricsBackend:
    enable_metrics = (
        settings.metrics_enabled if metrics_enabled is None else metrics_enabled
    )
    metrics_backend = build_metrics_backend(
        enable_metrics,
        service=settings.service,
        environment=settings.environment,
        exemplars_enabled=settings.exemplars_enabled,
        backend=settings.metrics_backend,
        latency_buckets_seconds=settings.metrics_latency_buckets_seconds,
    )

    mount_backend_metrics_endpoint(
        app,
        metrics_backend,
        path=settings.metrics_path,
        metrics_format=settings.metrics_format,
    )
    return metrics_backend


def _as_engine_list(db_engine: Any | Sequence[Any]) -> list[Any]:
    if db_engine is None or isinstance(db_engine, (str, bytes, bytearray)):
        raise TypeError(
            f"db_engine must be an SQLAlchemy Engine or sequence of Engines, "
            f"not {type(db_engine).__name__}"
        )
    return list(db_engine) if isinstance(db_engine, Sequence) else [db_engine]


def _setup_database_tracing(
    engines: list[Any],
    db_commenter_enabled: bool,
    db_commenter_options: dict[str, bool] | None,
) -> None:
    from .db_tracing import (
        instrument_sqlalchemy,
        instrument_sqlalchemy_async,
    )

    for engine in engines:
        if hasattr(engine, "sync_engine"):
            instrument_sqlalchemy_async(
                engine,
                enable_commenter=db_commenter_enabled,
                commenter_options=db_commenter_options,
            )
        else:
            instrument_sqlalchemy(
                engine,
                enable_commenter=db_commenter_enabled,
                commenter_options=db_commenter_options,
            )


def _setup_request_middleware(
    app: FastAPI,
    settings: ObservabilitySettings,
    security_policy: SecurityPolicy,
    trusted_proxy_policy: TrustedProxyPolicy,
    metrics_backend: MetricsBackend,
    *, configure_logging: bool = True,
) -> None:
    if security_policy.log_response_body and app.user_middleware:
        _warn(
            "observability.body_capture.middleware_order",
            "Response bodies are logged as this middleware leaves them, for example "
            "compressed. Call install_observability() before you add it.",
            existing_middleware=[
                getattr(middleware.cls, "__name__", str(middleware.cls))
                for middleware in app.user_middleware
            ],
        )

    for middleware in app.user_middleware:
        # Starlette types `cls` as a middleware factory protocol, which mypy can't compare.
        if cast(object, middleware.cls) is RequestLoggingMiddleware:
            return

    install_validation_error_observer(app)
    observer = install_response_observer(app)
    app.add_middleware(
        RequestLoggingMiddleware,
        settings=settings,
        security_policy=security_policy,
        trusted_proxy_policy=trusted_proxy_policy,
        metrics_backend=metrics_backend,
        configure_logging=configure_logging,
        observer=observer,
    )


def _get_runtime_state(app: FastAPI) -> ObservabilityRuntimeState | None:
    return getattr(app.state, "_observability_state", None)

def _auto_discover_excluded_routes(app: FastAPI, settings: ObservabilitySettings) -> None:
    """Exclude the routes with ``include_in_schema=False``, such as /docs, from metrics
    and traces, except where that would exclude a visible route too.
    """
    hidden, visible = set[str](), set[str]()
    for route in iter_routes(app.routes):
        if path := getattr(route, "path", None):
            (visible if getattr(route, "include_in_schema", True) else hidden).add(path)
    # A GraphQL endpoint, for example, can hide its GET route and show its POST route.
    hidden -= visible
    if settings.metrics_path:
        hidden.add(settings.metrics_path)

    excluded = set(with_and_without_slash(settings.metrics_exclude_paths))
    # Save into runtime state, do not mutate settings
    state = _get_runtime_state(app)
    if state:
        state.excluded_urls = frozenset(excluded | hidden)

    # Extend the trace exclusions too, unless they were set explicitly.
    try:
        from .otel.exclusions import (
            path_pattern,
            update_otel_middleware_exclusions,
            uses_default_trace_exclusions,
        )

        if uses_default_trace_exclusions(settings):
            # Decided before routing, so a hidden /{path:path} would exclude everything.
            untraced = {
                path
                for path in hidden
                if not any(re.search(path_pattern(path), other) for other in visible)
            }
            update_otel_middleware_exclusions(app, untraced | mounted_control_paths(app))
    except ImportError:
        pass
    except Exception:
        _LOGGER.warning(
            "observability.fastapi.otel_exclusion_update_failed",
            exc_info=True,
            extra={"_skip_enrichers": True},
        )


@asynccontextmanager
async def observability_lifespan(app: FastAPI) -> typing.AsyncGenerator[typing.Any, None]:
    """Manage diagnostics' lifespan and flush library-owned logging on exit.

    ``install_observability()`` already runs it around the app's own lifespan, and
    entered again inside that one, it does nothing. Enter it yourself only for an
    app whose logging comes from ``setup_logging()`` alone:

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with observability_lifespan(app):
            yield
    """
    state = _get_runtime_state(app)
    if state is not None and state.lifespan_running:
        # A second watchdog would report each blocked loop twice.
        yield {}
        return
    watchdog = None
    if state:
        state.lifespan_running = True
        watch_thread_pool()
        watch_gc()
        if state.settings.loop_block_threshold_ms:
            watchdog = EventLoopWatchdog(state.settings.loop_block_threshold_ms / 1000)
            watchdog.start()

    with copying_polled_metrics():  # around the teardown, which writes the last log lines
        try:
            yield {}
        finally:
            if watchdog:
                watchdog.stop()
            if state:
                state.lifespan_running = False  # a reused TestClient starts the app again
            _teardown_observability(app)


def _register_observability_lifespan(app: FastAPI) -> None:
    if app in _REGISTERED_APPS:
        return

    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def auto_observability_lifespan(
        app_inst: FastAPI,
    ) -> typing.AsyncGenerator[typing.Any, None]:
        async with observability_lifespan(app_inst):
            if original_lifespan:
                # If the user also enters observability_lifespan in their own
                # lifespan, that inner one does nothing.
                async with original_lifespan(app_inst) as state:
                    _finish_installation(app_inst)
                    yield state
            else:
                _finish_installation(app_inst)
                yield {}

    app.router.lifespan_context = auto_observability_lifespan
    _REGISTERED_APPS.add(app)


def _finish_installation(app: FastAPI) -> None:
    """Do what waits for the app's own startup, which can add routes and create engines."""
    state = _get_runtime_state(app)
    if state is None:
        return
    _auto_discover_excluded_routes(app, state.settings)
    check_routes(app, state.reported_route_issues)
    if state.connect_databases is not None:
        state.connect_databases()


def _teardown_observability(app: FastAPI) -> None:
    # Logging and SQLAlchemy instrumentation are shared by every app in the
    # process, and this app may start again, as a reused TestClient does. So
    # write out what's queued and leave them running; atexit stops logging.
    state = _get_runtime_state(app)
    if state is None or state.configure_logging:
        flush_logging()

__all__ = ["install_observability", "observability_lifespan"]
