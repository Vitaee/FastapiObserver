from __future__ import annotations

import logging
import os
import secrets
import weakref
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_settings import BaseSettings

from .logging import get_log_level, set_log_level
from .otel import get_trace_sampling_ratio, set_trace_sampling_ratio
from .otel.settings import runtime_sampler_installed
from .security import TrustedProxyPolicy, is_trusted_client_ip, resolve_client_ip
from .utils import EnvLoadable, InternalSettingsBase, normalize_path

__all__ = [
    "RuntimeControlSettings",
    "ControlPlanePayload",
    "mount_control_plane",
]

_LOGGER = logging.getLogger("fastapiobserver.control_plane")
_MOUNTED_CONTROL_PATHS: weakref.WeakKeyDictionary[FastAPI, set[str]] = weakref.WeakKeyDictionary()

class RuntimeControlSettings(EnvLoadable, BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    path: str = "/_observability/control"
    auth_mode: Literal["token"] = "token"
    token_env_var: str = "OBSERVABILITY_CONTROL_TOKEN"

    @field_validator("path")
    @classmethod
    def _normalize_control_path(cls, value: str) -> str:
        return normalize_path(value, default="/_observability/control")

    @field_validator("token_env_var")
    @classmethod
    def _validate_token_env_var(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("token_env_var cannot be empty")
        return normalized

    @classmethod
    def _env_settings_class(cls) -> type[BaseSettings]:
        return _RuntimeControlEnvSettings


class ControlPlanePayload(BaseModel):
    log_level: str | None = None
    trace_sampling_ratio: float | None = Field(default=None, ge=0.0, le=1.0)


def mount_control_plane(
    app: FastAPI,
    settings: RuntimeControlSettings,
    trusted_proxy_policy: TrustedProxyPolicy | None = None,
) -> None:
    """Mount the runtime control endpoint.

    Callers must come from ``OBS_TRUSTED_CIDRS`` and send the bearer token.
    """
    if not settings.enabled:
        return
    if settings.auth_mode != "token":
        raise RuntimeError("Only token auth mode is supported")

    token = os.getenv(settings.token_env_var)
    if not token:
        raise RuntimeError(
            f"Runtime control plane requires `{settings.token_env_var}` to be set"
        )

    normalized_path = settings.path
    mounted_paths = _MOUNTED_CONTROL_PATHS.setdefault(app, set())
    if normalized_path in mounted_paths:
        return

    policy = trusted_proxy_policy or TrustedProxyPolicy.from_env()

    # Async, like the endpoints, so it answers when the thread pool is exhausted.
    async def authorize(
        request: Request,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        # Checked before the token, so callers outside the network can't guess it.
        if not _is_trusted_caller(request, policy):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
        current_token = os.getenv(settings.token_env_var)
        if not current_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
            )
        expected = f"Bearer {current_token}".encode()
        # Bytes: compare_digest rejects str with non-ASCII characters by raising.
        if not authorization or not secrets.compare_digest(authorization.encode(), expected):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
            )

    router = APIRouter(
        prefix=normalized_path,
        tags=["observability-control"],
        dependencies=[Depends(authorize)],
    )

    @router.get("")
    async def get_current_settings() -> dict[str, object]:
        return _current_runtime_settings()

    @router.post("")
    async def update_settings(
        payload: ControlPlanePayload, request: Request
    ) -> dict[str, object]:
        level = _parse_log_level(payload.log_level) if payload.log_level else None
        runtime = getattr(request.app.state, "_observability_state", None)
        if level is not None and runtime is not None and not runtime.configure_logging:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Log levels are controlled by the application's logging configuration.",
            )
        if payload.trace_sampling_ratio is not None and not runtime_sampler_installed():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Trace sampling isn't controlled here: tracing is off, or the "
                    "app's own tracer provider decides it."
                ),
            )
        # Logged before the change, so a higher new level can't drop the record.
        _LOGGER.warning(
            "control_plane.settings_changed",
            extra={
                "event": {
                    "requested": payload.model_dump(exclude_none=True),
                    "previous": _current_runtime_settings(),
                    "client_ip": request.client.host if request.client else None,
                },
                "_skip_enrichers": True,
            },
        )
        if level is not None:
            set_log_level(level)
        if payload.trace_sampling_ratio is not None:
            set_trace_sampling_ratio(payload.trace_sampling_ratio)
        return _current_runtime_settings()

    app.include_router(router)
    mounted_paths.add(normalized_path)


def mounted_control_paths(app: FastAPI) -> set[str]:
    return _MOUNTED_CONTROL_PATHS.get(app, set())


def _is_trusted_caller(request: Request, policy: TrustedProxyPolicy) -> bool:
    headers = request.scope["headers"]
    if (
        policy.enabled
        and not policy.honor_forwarded_headers
        and any(name.lower() == b"x-forwarded-for" for name, _ in headers)
    ):
        # Came through a proxy, so the peer address isn't the real caller's.
        return False
    peer = request.client.host if request.client else None
    return is_trusted_client_ip(resolve_client_ip(peer, headers, policy), policy)


def _current_runtime_settings() -> dict[str, object]:
    return {
        "log_level": get_log_level(),
        "trace_sampling_ratio": (
            get_trace_sampling_ratio() if runtime_sampler_installed() else None
        ),
        # Changes apply to this process only. Each worker of a multi-worker
        # server has its own settings.
        "process_id": os.getpid(),
    }


def _parse_log_level(value: str) -> int:
    level = logging.getLevelName(value.upper().strip())
    if not isinstance(level, int):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid log level: {value}",
        )
    return level


class _RuntimeControlEnvSettings(InternalSettingsBase):

    enabled: bool = Field(
        default=False,
        validation_alias="OBS_RUNTIME_CONTROL_ENABLED",
    )
    path: str = Field(
        default="/_observability/control",
        validation_alias="OBS_RUNTIME_CONTROL_PATH",
    )
    token_env_var: str = Field(
        default="OBSERVABILITY_CONTROL_TOKEN",
        validation_alias="OBS_RUNTIME_CONTROL_TOKEN_ENV_VAR",
    )
