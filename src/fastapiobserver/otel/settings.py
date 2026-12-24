"""OTel signal settings models with env-based loading."""

from __future__ import annotations

import threading
from typing import Annotated, ClassVar, Literal, Mapping, Self
from urllib.parse import unquote

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from ..utils import EnvLoadable, InternalSettingsBase

OTEL_PROTOCOLS = {"grpc", "http/protobuf"}


def _normalize_protocol(value: object) -> object:
    protocol = value.strip().lower() if isinstance(value, str) else value
    # The specification also has http/json. The exporters used here can't send it, but
    # the endpoints that take it take protobuf too.
    return "http/protobuf" if protocol == "http/json" else protocol


_Protocol = Annotated[Literal["grpc", "http/protobuf"], BeforeValidator(_normalize_protocol)]
_RUNTIME_LOCK = threading.RLock()
_RUNTIME_TRACE_SAMPLING_RATIO = 1.0
_RUNTIME_SAMPLER_INSTALLED = False


class _BaseOTelSettings(EnvLoadable, BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    otlp_endpoint: str | None = None
    protocol: _Protocol = "grpc"
    # The variables that couldn't be used, each with the reason.
    _invalid_env_vars: dict[str, str] = PrivateAttr(default_factory=dict)
    # What the specification has a variable for. The SDK itself reads the endpoints, and adds
    # the resource attributes that aren't set here.
    _standard_fields: ClassVar[frozenset[str]] = frozenset({"protocol"})

    @classmethod
    def from_env(cls) -> Self:
        """Read the settings from the environment."""
        env_settings, invalid = cls._read_env()
        settings = cls(**env_settings.model_dump())
        settings._invalid_env_vars = invalid
        return settings

    def with_standard_env(self) -> Self:
        """These settings with the ``OTEL_*`` variables for what the code left open, and
        off if ``OTEL_SDK_DISABLED`` is set, as OpenTelemetry's own classes treat them."""
        env_settings, invalid = self._read_env(only_standard=True)
        values = {
            name: getattr(env_settings, name)
            for name in self._standard_fields & env_settings.model_fields_set
            if name not in self.model_fields_set
        }
        if env_settings.sdk_disabled:
            values["enabled"] = False
        settings = self.model_copy(update=values)
        settings._invalid_env_vars = invalid
        return settings

    @classmethod
    def _read_env(
        cls, *, only_standard: bool = False
    ) -> tuple[_BaseOTelEnvSettings, dict[str, str]]:
        """What the environment says, and the ``OTEL_*`` variables that can't be used.

        Those count as unset, as the specification asks. They are often set for every
        service at once, so one that suits another service must not stop this app. With
        *only_standard*, the same goes for ``OBS_*`` variables, which nobody asked for then.
        """
        env_class = cls._env_settings_class()
        invalid: dict[str, str] = {}
        try:
            env_settings = env_class()
        except ValidationError as exc:
            invalid = {str(error["loc"][0]): error["msg"] for error in exc.errors()}
            standard = {name: why for name, why in invalid.items() if name.startswith("OTEL_")}
            if standard != invalid and not only_standard:
                raise  # an OBS_* value, which can only be meant for this library
            unset = {
                name: field
                for name, field in env_class.model_fields.items()
                if field.validation_alias in invalid
            }
            env_settings = env_class(
                **{str(field.validation_alias): field.default for field in unset.values()}
            )
            env_settings.model_fields_set.difference_update(unset)
            invalid = standard
        return env_settings, invalid

    @classmethod
    def _env_settings_class(cls) -> type[_BaseOTelEnvSettings]:
        raise NotImplementedError


class OTelSettings(_BaseOTelSettings):

    enabled: bool = False
    # None: ObservabilitySettings' service, version and environment, so traces
    # and metrics name the service the same way.
    service_name: str | None = None
    service_version: str | None = None
    environment: str | None = None
    trace_sampling_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    extra_resource_attributes: dict[str, str] = Field(default_factory=dict)
    _standard_fields: ClassVar[frozenset[str]] = frozenset({"protocol", "trace_sampling_ratio"})

    @field_validator("extra_resource_attributes", mode="before")
    @classmethod
    def _parse_resource_attributes(cls, value: object) -> dict[str, str]:
        return parse_resource_attributes(value)

    @classmethod
    def _env_settings_class(cls) -> type[_BaseOTelEnvSettings]:
        return _OTelEnvSettings


class OTelLogsSettings(_BaseOTelSettings):
    """Configuration for OTLP log export.

    ``logs_mode`` controls where logs are sent:

    * ``"local_json"`` — current behaviour, no OTLP export (default)
    * ``"otlp"`` — export via OTLP only
    * ``"both"`` — local JSON **and** OTLP export (useful during migration)
    """

    logs_mode: Literal["local_json", "otlp", "both"] = "local_json"

    @classmethod
    def _env_settings_class(cls) -> type[_BaseOTelEnvSettings]:
        return _OTelLogsEnvSettings


class OTelMetricsSettings(_BaseOTelSettings):
    """Configuration for OTLP metrics export."""

    export_interval_millis: int = Field(default=60_000, gt=0)
    _standard_fields: ClassVar[frozenset[str]] = frozenset({"protocol", "export_interval_millis"})

    @classmethod
    def _env_settings_class(cls) -> type[_BaseOTelEnvSettings]:
        return _OTelMetricsEnvSettings


def invalid_otel_env_vars(*signals: _BaseOTelSettings) -> dict[str, str]:
    """The variables that the enabled *signals* couldn't use, each with the reason."""
    return {
        name: reason
        for signal in signals
        if signal.enabled
        for name, reason in signal._invalid_env_vars.items()
    }


# ---------------------------------------------------------------------------
# Runtime trace sampling ratio — shared mutable state
# ---------------------------------------------------------------------------


def get_trace_sampling_ratio() -> float:
    with _RUNTIME_LOCK:
        return _RUNTIME_TRACE_SAMPLING_RATIO


def set_trace_sampling_ratio(ratio: float) -> float:
    value = max(0.0, min(1.0, float(ratio)))
    with _RUNTIME_LOCK:
        global _RUNTIME_TRACE_SAMPLING_RATIO
        _RUNTIME_TRACE_SAMPLING_RATIO = value
    return value


def mark_runtime_sampler_installed() -> None:
    global _RUNTIME_SAMPLER_INSTALLED
    _RUNTIME_SAMPLER_INSTALLED = True


def runtime_sampler_installed() -> bool:
    """Whether traces are sampled at the ratio set here.

    False with no tracing, or with a tracer provider the app set up itself,
    whose own sampler decides.
    """
    return _RUNTIME_SAMPLER_INSTALLED


# ---------------------------------------------------------------------------
# Env-based settings wrappers
# ---------------------------------------------------------------------------


class _BaseOTelEnvSettings(InternalSettingsBase):
    """Endpoints aren't read here: the OTLP exporters read the specification's
    ``OTEL_EXPORTER_OTLP_*ENDPOINT`` variables themselves."""

    enabled: bool = False
    # The specification's switch for the whole SDK: it overrides every enable flag.
    sdk_disabled: bool = Field(default=False, validation_alias="OTEL_SDK_DISABLED", exclude=True)
    protocol: _Protocol = Field(default="grpc", validation_alias="OTEL_EXPORTER_OTLP_PROTOCOL")
    # The variable for one signal, which overrides the one for all of them.
    signal_protocol: _Protocol | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def _apply_overrides(self) -> Self:
        if self.sdk_disabled:
            self.enabled = False
        if self.signal_protocol:
            self.protocol = self.signal_protocol
        return self


class _OTelEnvSettings(_BaseOTelEnvSettings):

    enabled: bool = Field(default=False, validation_alias="OBS_OTEL_ENABLED")
    signal_protocol: _Protocol | None = Field(
        default=None, validation_alias="OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", exclude=True
    )
    trace_sampling_ratio: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        validation_alias="OTEL_TRACES_SAMPLER_ARG",
    )
    extra_resource_attributes: str | None = Field(
        default=None,
        validation_alias="OTEL_RESOURCE_ATTRIBUTES",
    )

    @field_validator("extra_resource_attributes")
    @classmethod
    def _skip_malformed_pairs(cls, value: str | None) -> str | None:
        # As the SDK does, which also warns about each when it creates the resource.
        pairs = (value or "").split(",")
        return ",".join(pair for pair in pairs if pair.partition("=")[0].strip() and "=" in pair)


class _OTelLogsEnvSettings(_BaseOTelEnvSettings):

    enabled: bool = Field(default=False, validation_alias="OBS_OTEL_LOGS_ENABLED")
    logs_mode: Literal["local_json", "otlp", "both"] = Field(
        default="local_json", validation_alias="OBS_OTEL_LOGS_MODE"
    )
    signal_protocol: _Protocol | None = Field(
        default=None, validation_alias="OTEL_EXPORTER_OTLP_LOGS_PROTOCOL", exclude=True
    )

    @field_validator("logs_mode", mode="before")
    @classmethod
    def _normalize_logs_mode(cls, value: object) -> str:
        normalized = str(value).strip().lower()
        if normalized not in ("local_json", "otlp", "both"):
            return "local_json"
        return normalized


class _OTelMetricsEnvSettings(_BaseOTelEnvSettings):

    enabled: bool = Field(default=False, validation_alias="OBS_OTEL_METRICS_ENABLED")
    signal_protocol: _Protocol | None = Field(
        default=None, validation_alias="OTEL_EXPORTER_OTLP_METRICS_PROTOCOL", exclude=True
    )
    export_interval_millis: int = Field(
        default=60_000,
        gt=0,
        validation_alias="OTEL_METRIC_EXPORT_INTERVAL",
    )


# ---------------------------------------------------------------------------
# Resource attribute parsing helper
# ---------------------------------------------------------------------------


def parse_resource_attributes(value: object) -> dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return {
            str(key).strip(): str(val).strip()
            for key, val in value.items()
            if str(key).strip()
        }
    if isinstance(value, str):
        attributes: dict[str, str] = {}
        for item in value.split(","):
            candidate = item.strip()
            if not candidate:
                continue
            if "=" not in candidate:
                raise ValueError(
                    "Invalid OTEL extra resource attribute format; expected key=value"
                )
            key, raw_value = candidate.split("=", 1)
            normalized_key = key.strip()
            if not normalized_key:
                raise ValueError(
                    "Invalid OTEL extra resource attribute format; key cannot be empty"
                )
            attributes[normalized_key] = unquote(raw_value.strip())  # percent-encoded per spec
        return attributes
    raise ValueError("extra_resource_attributes must be a mapping or key=value CSV string")
