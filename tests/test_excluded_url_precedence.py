from __future__ import annotations

import pytest

from fastapiobserver.config import ObservabilitySettings
from fastapiobserver.otel import build_excluded_urls_csv
from fastapiobserver.otel.exclusions import path_pattern

parse_excluded_urls = pytest.importorskip("opentelemetry.util.http").parse_excluded_urls


def test_tier1_explicit_config_takes_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", "/should-be-ignored")
    settings = ObservabilitySettings(
        otel_excluded_urls=("/custom/path", "/another"),
    )
    result = build_excluded_urls_csv(settings)
    assert result is not None
    assert "/custom/path" in result
    assert "/another" in result


def test_tier2_otel_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", "/health,/ready")
    settings = ObservabilitySettings()
    assert settings.otel_excluded_urls is None  # not explicitly set
    assert build_excluded_urls_csv(settings) == "/health,/ready"


@pytest.mark.parametrize("blank", ["", " "])
def test_tier2_generic_otel_env_var(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    monkeypatch.setenv("OTEL_PYTHON_EXCLUDED_URLS", "/ping")
    monkeypatch.setenv("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", blank)
    assert build_excluded_urls_csv(ObservabilitySettings()) == "/ping"


def test_blank_env_vars_count_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", "")
    monkeypatch.setenv("OTEL_PYTHON_EXCLUDED_URLS", "")
    result = build_excluded_urls_csv(ObservabilitySettings())
    assert result is not None
    assert parse_excluded_urls(result).url_disabled("/metrics")


def test_tier3_package_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", raising=False)
    monkeypatch.delenv("OTEL_PYTHON_EXCLUDED_URLS", raising=False)
    settings = ObservabilitySettings()
    result = build_excluded_urls_csv(settings)
    assert result is not None
    excluded = parse_excluded_urls(result)
    assert excluded.url_disabled("/metrics")
    assert excluded.url_disabled("/_observability/control")


@pytest.mark.parametrize(
    ("url", "disabled"),
    [
        ("/health", True),
        ("http://testserver/health", True),  # the instrumentation checks the full URL
        ("/healthcare", False),
        ("/api/health", False),
        ("http://testserver/api/metrics/x", False),
    ],
)
def test_default_exclusions_match_whole_paths_only(
    monkeypatch: pytest.MonkeyPatch, url: str, disabled: bool
) -> None:
    monkeypatch.delenv("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", raising=False)
    monkeypatch.delenv("OTEL_PYTHON_EXCLUDED_URLS", raising=False)
    csv = build_excluded_urls_csv(ObservabilitySettings())
    assert csv is not None
    assert parse_excluded_urls(csv).url_disabled(url) is disabled


@pytest.mark.parametrize(
    ("template", "url", "disabled"),
    [
        ("/hidden/{item_id}", "/hidden/42", True),
        ("/hidden/{item_id}", "/hidden/42/more", False),
        ("/files/{file_path:path}", "/files/a/b.txt", True),
    ],
)
def test_path_pattern_matches_route_templates(template: str, url: str, disabled: bool) -> None:
    assert parse_excluded_urls(path_pattern(template)).url_disabled(url) is disabled


def test_explicit_empty_exclusion_returns_empty_string() -> None:
    settings = ObservabilitySettings(otel_excluded_urls="")  # type: ignore[arg-type]
    assert settings.otel_excluded_urls == ()  # validator converts "" → empty tuple
    result = build_excluded_urls_csv(settings)
    assert result == ""  # empty string = trace everything, no exclusions


def test_install_otel_passes_empty_excluded_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("opentelemetry.instrumentation.fastapi")

    from fastapi import FastAPI
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    from fastapiobserver.otel import OTelSettings, install_otel

    captured_kwargs: dict = {}

    def spy_instrument_app(app, **kwargs):
        captured_kwargs.update(kwargs)

    monkeypatch.setattr(FastAPIInstrumentor, "instrument_app", spy_instrument_app)

    app = FastAPI(telemetry={"tracing": False})  # the instrumentation, as before 0.142
    settings = ObservabilitySettings(otel_excluded_urls="")  # type: ignore[arg-type]
    otel_settings = OTelSettings(enabled=True, service_name="test-svc")

    try:
        install_otel(app, settings, otel_settings)
    except Exception:
        pass  # partial install is fine; we only care about the kwargs

    assert "excluded_urls" in captured_kwargs, (
        "install_otel must pass excluded_urls to instrument_app"
    )
    assert captured_kwargs["excluded_urls"] == ""


def test_explicit_trace_exclusions_are_not_extended_with_discovered_routes() -> None:
    from fastapi import FastAPI

    from fastapiobserver import fastapi as fastapi_module
    from fastapiobserver.otel.exclusions import NativeExclusions
    from fastapiobserver.security import TrustedProxyPolicy

    app = FastAPI()

    @app.get("/hidden", include_in_schema=False)
    def hidden() -> None:
        return None

    settings = ObservabilitySettings(otel_excluded_urls="")  # type: ignore[arg-type]
    app._telemetry = {
        "exclude": NativeExclusions(build_excluded_urls_csv(settings), TrustedProxyPolicy())
    }
    app.state._observability_state = fastapi_module.ObservabilityRuntimeState(settings=settings)

    fastapi_module._auto_discover_excluded_routes(app, settings)

    assert not app._telemetry["exclude"]({"path": "/hidden"})
