from __future__ import annotations

import importlib
import json
import re
from collections.abc import Iterable
from typing import Any, Callable, ClassVar, TypeVar
from urllib.parse import urlsplit, urlunsplit

from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

_NULLISH_VALUES = frozenset({"none", "null", "unset"})
# Each matches a whole segment only, so `/auth/2fa` stays as it is.
_DYNAMIC_SEGMENT_RE = re.compile(
    r"/(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}"
    r"|[0-9a-fA-F]{16,}|\d+)(?=/|$)"  # a UUID, a long hex ID or a number
)
TEnvLoadable = TypeVar("TEnvLoadable", bound="EnvLoadable")


def safe_str(value: object) -> str:
    """``str(value)``, or a placeholder if that fails, as it does for a detached ORM model."""
    try:
        return str(value)
    except Exception:
        return f"<unprintable {type(value).__name__} object>"


def collapse_dynamic_segments(path: str) -> str:
    """Replace dynamic path segments with ``/:id`` to control label cardinality."""
    return _DYNAMIC_SEGMENT_RE.sub("/:id", path)


def endpoint_for_log(endpoint: str | None) -> str | None:
    """An exporter endpoint without userinfo, query or fragment secrets."""
    if not endpoint:
        return None
    try:
        parts = urlsplit(endpoint)
        return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))
    except ValueError:
        return "<invalid-endpoint>"


def db_url_for_log(url: Any) -> str:
    """A SQLAlchemy URL without its password, or its query, which can hold one too."""
    return str(url.set(query={}).render_as_string(hide_password=True))


def normalize_path(path: str, *, default: str = "/") -> str:
    candidate = path.strip() if isinstance(path, str) else ""
    candidate = candidate or default
    if not candidate.startswith("/"):
        candidate = f"/{candidate}"
    if len(candidate) > 1:
        candidate = candidate.rstrip("/")
    return candidate


def with_and_without_slash(paths: Iterable[str]) -> frozenset[str]:
    """Normalized *paths*, and each with the trailing slash its route may be declared with."""
    return frozenset(variant for path in paths for variant in (path, f"{path}/"))


class InternalSettingsBase(BaseSettings):
    """Base class for the models that read settings from the environment.

    Each field is read from its alias only. Matching field names too would read
    variables nobody meant for this library, such as ``PATH`` or ``ENABLED``.

    An empty variable counts as unset, except for those in ``_empty_lists``: there it
    is an empty list.
    """

    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)
    _empty_lists: ClassVar[frozenset[str]] = frozenset()

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Not the env_ignore_empty option, which has no exceptions.
        if isinstance(env_settings, EnvSettingsSource):
            env_settings.env_vars = {
                name: value
                for name, value in env_settings.env_vars.items()
                if value or name.upper() in cls._empty_lists
            }
        return init_settings, env_settings, dotenv_settings, file_secret_settings


class EnvLoadable:
    """Mixin for BaseModel classes that load values from a BaseSettings model."""

    @classmethod
    def _env_settings_class(cls) -> type[BaseSettings]:
        raise NotImplementedError(f"{cls.__name__} must define _env_settings_class()")

    @classmethod
    def _env_values(cls) -> dict[str, Any]:
        env_settings_cls = cls._env_settings_class()
        return env_settings_cls().model_dump()

    @classmethod
    def from_env(cls: type[TEnvLoadable]) -> TEnvLoadable:
        return cls(**cls._env_values())


def parse_csv(
    value: object,
    *,
    default: tuple[str, ...] = (),
    optional: bool = False,
    normalize_fn: Callable[[str], str] | None = None,
    nullish_values: set[str] | frozenset[str] = _NULLISH_VALUES,
) -> tuple[str, ...] | None:
    """Parse CSV-like values, or a JSON array, into tuples.

    Behaviour:
    - ``optional=False``: returns ``default`` on empty/invalid input.
    - ``optional=True``: returns ``None`` for ``None`` or nullish markers
      (``none``, ``null``, ``unset``), and returns tuples otherwise.
    """

    items: tuple[str, ...]
    if value is None:
        return None if optional else default
    if isinstance(value, str) and value.lstrip().startswith("["):
        # A JSON array, the format pydantic-settings expects for list settings.
        value = json.loads(value)

    if isinstance(value, str):
        normalized_text = value.strip()
        if optional and normalized_text.lower() in nullish_values:
            return None
        items = tuple(part.strip() for part in value.split(",") if part.strip())
    elif isinstance(value, (tuple, list, set, frozenset)):
        items = tuple(str(item).strip() for item in value if str(item).strip())
    else:
        return None if optional else default

    if normalize_fn is not None:
        normalized_items: list[str] = []
        for item in items:
            normalized_item = normalize_fn(item)
            if normalized_item:
                normalized_items.append(normalized_item)
        items = tuple(normalized_items)

    if optional:
        return items
    return items or default


def lazy_import(
    module_path: str,
    attr: str | None = None,
    *,
    package_hint: str | None = None,
) -> Any:
    try:
        module = importlib.import_module(module_path)
    except ModuleNotFoundError as exc:
        if package_hint:
            raise RuntimeError(
                f"Missing optional dependency for `{module_path}`. "
                f"Install `{package_hint}`."
            ) from exc
        raise

    if attr is None:
        return module

    if not hasattr(module, attr):
        raise RuntimeError(f"Module `{module_path}` does not define attribute `{attr}`")
    return getattr(module, attr)
