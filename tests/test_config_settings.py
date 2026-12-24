from __future__ import annotations

import logging
from typing import Any, Literal

import pytest
from fastapi import FastAPI
from pydantic import AliasChoices, ValidationError

from fastapiobserver import install_observability
from fastapiobserver.config import ObservabilitySettings, misspelled_env_vars
from fastapiobserver.control_plane import RuntimeControlSettings
from fastapiobserver.logging import shutdown_logging
from fastapiobserver.otel import OTelLogsSettings, OTelMetricsSettings, OTelSettings
from fastapiobserver.security import SecurityPolicy, TrustedProxyPolicy

_READ_FROM_ENV = (
    ObservabilitySettings, SecurityPolicy, TrustedProxyPolicy, RuntimeControlSettings,
    OTelSettings, OTelLogsSettings, OTelMetricsSettings,
)
_EMPTY_LISTS = {
    "OBS_METRICS_EXCLUDE_PATHS": (ObservabilitySettings, "metrics_exclude_paths"),
    "OBS_OTEL_EXCLUDED_URLS": (ObservabilitySettings, "otel_excluded_urls"),
    "OBS_HEADER_ALLOWLIST": (SecurityPolicy, "header_allowlist"),
    "OBS_EVENT_KEY_ALLOWLIST": (SecurityPolicy, "event_key_allowlist"),
    "OBS_BODY_CAPTURE_MEDIA_TYPES": (SecurityPolicy, "body_capture_media_types"),
}


def _variables_read() -> set[str]:
    names: set[str] = set()
    for model in _READ_FROM_ENV:
        env_model = (
            model if model is ObservabilitySettings else model._env_settings_class()
        )
        for field in env_model.model_fields.values():
            alias = field.validation_alias
            names.update(alias.choices if isinstance(alias, AliasChoices) else [alias])
    return names


def test_an_empty_variable_counts_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    variables = _variables_read()
    for name in variables:
        monkeypatch.delenv(name, raising=False)
    unset = [model.from_env() for model in _READ_FROM_ENV]

    for name in variables - _EMPTY_LISTS.keys():
        monkeypatch.setenv(name, "")
    assert [model.from_env() for model in _READ_FROM_ENV] == unset


@pytest.mark.parametrize("name", _EMPTY_LISTS)
def test_an_empty_list_variable_is_an_empty_list(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    model, field = _EMPTY_LISTS[name]
    monkeypatch.setenv(name, "")
    assert getattr(model.from_env(), field) == ()


def test_an_empty_variable_leaves_its_alternative_in_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OBS_SERVICE_NAME", "")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "payments-api")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")

    assert ObservabilitySettings.from_env().service == "payments-api"
    assert OTelSettings.from_env().protocol == "http/protobuf"


def test_a_value_given_in_code_wins_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBS_SERVICE_NAME", "from-env")
    monkeypatch.setenv("OBS_METRICS_ENABLED", "true")
    settings = ObservabilitySettings(service="from-code", metrics_enabled=False)
    assert (settings.service, settings.metrics_enabled) == ("from-code", False)


def test_observability_settings_normalize_values() -> None:
    settings = ObservabilitySettings(
        log_level="debug",
        log_queue_overflow_policy="DROP_NEWEST",  # type: ignore[arg-type]
        sink_circuit_breaker_enabled=True,
        sink_circuit_breaker_failure_threshold=3,
        sink_circuit_breaker_recovery_timeout_seconds=15.0,
        request_id_header="X-Request-ID",
        response_request_id_header="X-Request-ID",
        metrics_backend=" CUSTOM_BACKEND ",
        metrics_path="metrics/",
        metrics_exclude_paths=("health", "/docs/", "/openapi.json"),
        log_exclude_paths={"health/"},
    )

    assert settings.log_level == "DEBUG"
    assert settings.log_queue_overflow_policy == "drop_newest"
    assert settings.sink_circuit_breaker_enabled is True
    assert settings.sink_circuit_breaker_failure_threshold == 3
    assert settings.sink_circuit_breaker_recovery_timeout_seconds == 15.0
    assert settings.request_id_header == "x-request-id"
    assert settings.response_request_id_header == "x-request-id"
    assert settings.metrics_backend == "custom_backend"
    assert settings.metrics_path == "/metrics"
    assert settings.metrics_exclude_paths == ("/health", "/docs", "/openapi.json")
    assert settings.log_exclude_paths == ("/health",)


def test_observability_settings_reject_invalid_header() -> None:
    with pytest.raises(ValidationError, match="Invalid header value"):
        ObservabilitySettings(request_id_header="invalid header")


def test_observability_settings_reject_invalid_log_queue_policy() -> None:
    with pytest.raises(ValidationError, match="log_queue_overflow_policy"):
        ObservabilitySettings(log_queue_overflow_policy="evict_random")  # type: ignore[arg-type]


def test_observability_settings_reject_empty_metrics_backend() -> None:
    with pytest.raises(ValidationError, match="metrics_backend"):
        ObservabilitySettings(metrics_backend="   ")


def test_observability_settings_reject_invalid_sink_circuit_breaker_threshold() -> None:
    with pytest.raises(ValidationError, match="sink_circuit_breaker_failure_threshold"):
        ObservabilitySettings(sink_circuit_breaker_failure_threshold=0)


def test_security_policy_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBS_REDACTION_MODE", "hash")
    monkeypatch.setenv("OBS_LOG_REQUEST_BODY", "true")
    monkeypatch.setenv("OBS_MAX_BODY_LENGTH", "512")

    policy = SecurityPolicy.from_env()

    assert policy.redaction_mode == "hash"
    assert policy.log_request_body is True
    assert policy.max_body_length == 512


def test_media_types_from_the_environment_are_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBS_BODY_CAPTURE_MEDIA_TYPES", "Application/JSON; charset=utf-8,Text/Plain")

    assert SecurityPolicy.from_env().body_capture_media_types == ("application/json", "text/plain")


def test_security_policy_rejects_invalid_max_body_length() -> None:
    with pytest.raises(ValidationError, match="max_body_length"):
        SecurityPolicy(max_body_length=0)


def test_security_policy_can_unset_preset_optional_fields_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OBS_REDACTION_PRESET", "strict")
    monkeypatch.setenv("OBS_HEADER_ALLOWLIST", "none")

    policy = SecurityPolicy.from_env()

    assert policy.header_allowlist is None


def test_trusted_proxy_policy_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBS_TRUSTED_PROXY_ENABLED", "false")
    monkeypatch.setenv("OBS_TRUSTED_CIDRS", "10.0.0.0/8, 127.0.0.1/32")
    monkeypatch.setenv("OBS_HONOR_FORWARDED_HEADERS", "true")

    policy = TrustedProxyPolicy.from_env()

    assert policy.enabled is False
    assert policy.trusted_cidrs == ("10.0.0.0/8", "127.0.0.1/32")
    assert policy.honor_forwarded_headers is True


def test_otel_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBS_OTEL_ENABLED", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "0.25")

    settings = OTelSettings.from_env()

    assert settings.enabled is True
    assert settings.protocol == "http/protobuf"
    assert settings.trace_sampling_ratio == 0.25


def test_otel_service_name_names_the_service_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OBS_SERVICE_NAME", raising=False)
    monkeypatch.setenv("OTEL_SERVICE_NAME", "payments-api")
    assert ObservabilitySettings().service == "payments-api"

    monkeypatch.setenv("OBS_SERVICE_NAME", "orders-api")
    assert ObservabilitySettings().service == "orders-api"


@pytest.fixture
def clean_otel_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "OBS_OTEL_LOGS_ENABLED", "OBS_OTEL_LOGS_MODE", "OBS_OTEL_METRICS_ENABLED",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL", "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL",
        "OTEL_EXPORTER_OTLP_PROTOCOL", "OTEL_METRIC_EXPORT_INTERVAL", "OTEL_SDK_DISABLED",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("settings_class", "enabled_variable"),
    [
        (OTelSettings, "OBS_OTEL_ENABLED"),
        (OTelLogsSettings, "OBS_OTEL_LOGS_ENABLED"),
        (OTelMetricsSettings, "OBS_OTEL_METRICS_ENABLED"),
    ],
)
def test_sdk_disabled_turns_export_off(
    monkeypatch: pytest.MonkeyPatch, settings_class, enabled_variable: str
) -> None:
    monkeypatch.setenv(enabled_variable, "true")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert settings_class.from_env().enabled is False


def test_sdk_disabled_keeps_the_logs_of_an_app_that_exports_them_in_code(
    clean_otel_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    install_observability(
        FastAPI(),
        metrics_enabled=False,
        otel_logs_settings=OTelLogsSettings(enabled=True, logs_mode="otlp"),
    )
    logging.getLogger("tests").info("order.paid")
    shutdown_logging()
    assert '"message": "order.paid"' in capsys.readouterr().out


def test_settings_in_code_leave_the_rest_to_opentelemetrys_variables(
    clean_otel_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "0.25")
    monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", "5000")

    traces = OTelSettings(enabled=True).with_standard_env()
    assert (traces.enabled, traces.protocol, traces.trace_sampling_ratio) == (
        True, "http/protobuf", 0.25,
    )
    metrics = OTelMetricsSettings(protocol="grpc").with_standard_env()
    assert (metrics.enabled, metrics.protocol, metrics.export_interval_millis) == (
        False, "grpc", 5000,
    )


def test_settings_in_code_keep_what_the_environment_says_nothing_about(
    clean_otel_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    class CompanySettings(OTelSettings):
        protocol: Literal["grpc", "http/protobuf"] = "http/protobuf"
        trace_sampling_ratio: float = 0.5

    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "2")  # can't be used
    monkeypatch.setenv("OBS_OTEL_ENABLED", "maybe")  # not asked for by settings in code

    settings = CompanySettings(enabled=True).with_standard_env()

    assert (settings.enabled, settings.protocol, settings.trace_sampling_ratio) == (
        True, "http/protobuf", 0.5,
    )
    assert list(settings._invalid_env_vars) == ["OTEL_TRACES_SAMPLER_ARG"]


@pytest.mark.parametrize(
    ("settings_class", "signal_variable"),
    [
        (OTelLogsSettings, "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL"),
        (OTelMetricsSettings, "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL"),
    ],
)
def test_signal_protocol_falls_back_to_the_shared_one(
    clean_otel_env: None, monkeypatch: pytest.MonkeyPatch, settings_class, signal_variable: str
) -> None:
    assert settings_class.from_env().protocol == "grpc"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    assert settings_class.from_env().protocol == "http/protobuf"
    monkeypatch.setenv(signal_variable, "grpc")
    assert settings_class.from_env().protocol == "grpc"


@pytest.mark.parametrize(
    ("settings_class", "field", "variable", "value"),
    [
        (OTelSettings, "enabled", "OTEL_SDK_DISABLED", "maybe"),
        (OTelSettings, "protocol", "OTEL_EXPORTER_OTLP_PROTOCOL", "udp"),
        (OTelSettings, "trace_sampling_ratio", "OTEL_TRACES_SAMPLER_ARG", "2"),
        (OTelSettings, "trace_sampling_ratio", "OTEL_TRACES_SAMPLER_ARG", "nan"),
        # What OpenTelemetry's remote sampler takes.
        (OTelSettings, "trace_sampling_ratio", "OTEL_TRACES_SAMPLER_ARG", "endpoint=http://jaeger"),
        (OTelMetricsSettings, "export_interval_millis", "OTEL_METRIC_EXPORT_INTERVAL", "30s"),
        (OTelMetricsSettings, "export_interval_millis", "OTEL_METRIC_EXPORT_INTERVAL", "0"),
    ],
)
def test_an_opentelemetry_value_that_cant_be_used_counts_as_unset(
    clean_otel_env: None,
    monkeypatch: pytest.MonkeyPatch,
    settings_class: type[OTelSettings] | type[OTelMetricsSettings],
    field: str,
    variable: str,
    value: str,
) -> None:
    unset = getattr(settings_class.from_env(), field)
    monkeypatch.setenv(variable, value)

    settings = settings_class.from_env()

    assert getattr(settings, field) == unset
    assert list(settings._invalid_env_vars) == [variable]


def test_an_unusable_protocol_for_one_signal_leaves_the_shared_one_in_effect(
    clean_otel_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_PROTOCOL", "http")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")

    assert OTelLogsSettings.from_env().protocol == "http/protobuf"


def test_otlp_over_http_in_json_is_sent_as_protobuf(
    clean_otel_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/json")

    settings = OTelMetricsSettings.from_env()

    assert settings.protocol == "http/protobuf"
    assert settings._invalid_env_vars == {}


def test_malformed_resource_attributes_are_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "OTEL_RESOURCE_ATTRIBUTES", "team=orders,broken,=x,deployment.environment.name=prod"
    )

    assert OTelSettings.from_env().extra_resource_attributes == {
        "team": "orders",
        "deployment.environment.name": "prod",
    }


def test_a_value_of_the_librarys_own_that_cant_be_used_stops_the_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OBS_OTEL_ENABLED", "maybe")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "2")

    with pytest.raises(ValidationError, match="OBS_OTEL_ENABLED"):
        OTelSettings.from_env()


def _startup_warnings(caplog: pytest.LogCaptureFixture) -> dict[str, dict[str, Any]]:
    with caplog.at_level(logging.WARNING, logger="fastapiobserver"):
        install_observability(FastAPI())
    return {r.message: r.event for r in caplog.records if r.name == "fastapiobserver.fastapi"}


def test_settings_that_do_nothing_are_named_at_startup(
    clean_otel_env: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OBS_LOG_LEVL", "DEBUG")
    monkeypatch.setenv("OBS_OTEL_LOGS_ENABLED", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_PROTOCOL", "udp")
    monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", "30s")  # metrics are off, so no matter
    monkeypatch.setenv("OBS_TRUSTED_CIDRS", "10.0.0.0/8, 10.0.0.0/33, my-proxy")

    warnings = _startup_warnings(caplog)

    assert warnings["observability.settings_misspelled"]["did_you_mean"] == {
        "OBS_LOG_LEVL": "OBS_LOG_LEVEL"
    }
    assert list(warnings["observability.settings_invalid"]["variables"]) == [
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL"
    ]
    assert warnings["observability.trusted_cidrs_invalid"]["invalid"] == [
        "10.0.0.0/33", "my-proxy",
    ]
    assert warnings["observability.otel_logs_not_exported"]["logs_mode"] == "local_json"


def test_settings_that_take_effect_are_not_warned_about(
    clean_otel_env: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("obs_log_level", "WARNING")  # names match in any case
    monkeypatch.setenv("OBS_ENDPOINT", "https://storage.example.com")  # other software's
    monkeypatch.setenv("OBS_RUNTIME_CONTROL_TOKEN_ENV_VARS", "x")
    monkeypatch.setenv("OBS_RUNTIME_CONTROL_TOKEN_ENV_VAR", "OBS_RUNTIME_CONTROL_TOKEN_ENV_VARS")

    assert _startup_warnings(caplog) == {}


def test_a_subclass_of_the_settings_can_read_variables_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class AppSettings(ObservabilitySettings):
        log_levels: str = ""  # read from OBS_LOG_LEVELS

    monkeypatch.setenv("OBS_LOG_LEVELS", "sql=DEBUG")

    assert AppSettings().log_levels == "sql=DEBUG"
    assert misspelled_env_vars() == {}


def test_otel_logs_settings_from_env(
    clean_otel_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    defaults = OTelLogsSettings.from_env()
    assert defaults.enabled is False
    assert defaults.logs_mode == "local_json"
    assert defaults.otlp_endpoint is None  # the exporter reads the endpoint variables

    monkeypatch.setenv("OBS_OTEL_LOGS_ENABLED", "true")
    monkeypatch.setenv("OBS_OTEL_LOGS_MODE", "both")
    settings = OTelLogsSettings.from_env()
    assert settings.enabled is True
    assert settings.logs_mode == "both"

    monkeypatch.setenv("OBS_OTEL_LOGS_MODE", "invalid_mode")
    assert OTelLogsSettings.from_env().logs_mode == "local_json"


def test_otel_metrics_settings_from_env(
    clean_otel_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    defaults = OTelMetricsSettings.from_env()
    assert defaults.enabled is False
    assert defaults.otlp_endpoint is None
    assert defaults.export_interval_millis == 60_000

    monkeypatch.setenv("OBS_OTEL_METRICS_ENABLED", "true")
    monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", "500")
    settings = OTelMetricsSettings.from_env()
    assert settings.enabled is True
    assert settings.export_interval_millis == 500


@pytest.mark.parametrize("settings_class", [OTelSettings, OTelLogsSettings, OTelMetricsSettings])
def test_an_invalid_protocol_in_code_is_rejected(settings_class: Any) -> None:
    with pytest.raises(ValidationError, match="'grpc' or 'http/protobuf'"):
        settings_class(enabled=True, protocol="udp")


def test_runtime_control_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBS_RUNTIME_CONTROL_ENABLED", "true")
    monkeypatch.setenv("OBS_RUNTIME_CONTROL_PATH", "control/")
    monkeypatch.setenv("OBS_RUNTIME_CONTROL_TOKEN_ENV_VAR", "CONTROL_TOKEN")

    settings = RuntimeControlSettings.from_env()

    assert settings.enabled is True
    assert settings.path == "/control"
    assert settings.token_env_var == "CONTROL_TOKEN"


def test_latency_buckets_are_sorted_and_unique(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OBS_METRICS_LATENCY_BUCKETS_SECONDS", "30, 0.5,1,0.5")

    assert ObservabilitySettings().metrics_latency_buckets_seconds == (0.5, 1, 30)


@pytest.mark.parametrize("value", ["0,1", "inf", "50ms"])
def test_latency_buckets_must_be_positive_numbers(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("OBS_METRICS_LATENCY_BUCKETS_SECONDS", value)

    with pytest.raises(ValidationError):
        ObservabilitySettings()


@pytest.mark.parametrize("field", ["log_exclude_paths", "metrics_latency_buckets_seconds"])
def test_a_list_setting_rejects_a_single_value_in_code(field: str) -> None:
    with pytest.raises(ValidationError, match="valid tuple"):
        ObservabilitySettings(**{field: 5})


@pytest.mark.parametrize("value", ["/health,/ready", '["/health", "/ready"]'])
@pytest.mark.parametrize("field", ["metrics_exclude_paths", "log_exclude_paths"])
def test_list_settings_read_csv_or_json_from_env(
    monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    monkeypatch.setenv(f"OBS_{field.upper()}", value)

    assert getattr(ObservabilitySettings(), field) == ("/health", "/ready")


@pytest.mark.parametrize("value", ["", "[]"])
def test_empty_metrics_exclude_paths_excludes_nothing(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("OBS_METRICS_EXCLUDE_PATHS", value)
    assert ObservabilitySettings().metrics_exclude_paths == ()
    assert ObservabilitySettings(metrics_exclude_paths=()).metrics_exclude_paths == ()


def test_settings_ignore_variables_named_like_their_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in {
        "AUTH_MODE": "oauth",
        "ENABLED": "true",
        "PATH": "/usr/bin",
        "PROTOCOL": "http/protobuf",
        "LOG_LEVEL": "DEBUG",
        "METRICS_ENABLED": "true",
    }.items():
        monkeypatch.setenv(name, value)

    control = RuntimeControlSettings.from_env()
    assert control.enabled is False
    assert control.path == "/_observability/control"
    assert OTelSettings.from_env().enabled is False
    assert OTelSettings.from_env().protocol == "grpc"
    settings = ObservabilitySettings()
    assert settings.log_level == "INFO"
    assert settings.metrics_enabled is False
    # Field names still work in code.
    assert ObservabilitySettings(log_level="DEBUG").log_level == "DEBUG"


def test_slow_query_ms_setting_reads_env_and_rejects_non_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OBS_SLOW_QUERY_MS", raising=False)
    assert ObservabilitySettings().slow_query_ms == 1000.0

    for bad in (0, -5, float("inf"), float("nan")):
        with pytest.raises(ValidationError, match="slow_query_ms"):
            ObservabilitySettings(slow_query_ms=bad)

    monkeypatch.setenv("SLOW_QUERY_MS", "50")
    assert ObservabilitySettings.from_env().slow_query_ms == 1000.0

    monkeypatch.setenv("OBS_SLOW_QUERY_MS", "150")
    assert ObservabilitySettings.from_env().slow_query_ms == 150.0

    for bad_env in ("0", "inf", "nan"):
        monkeypatch.setenv("OBS_SLOW_QUERY_MS", bad_env)
        with pytest.raises(ValidationError, match="OBS_SLOW_QUERY_MS"):
            ObservabilitySettings.from_env()
