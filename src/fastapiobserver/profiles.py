"""Environment profile logic for zero-glue setup."""

from __future__ import annotations

import os
from collections.abc import Generator
from contextlib import contextmanager

_PROFILE_DEFAULTS: dict[str, dict[str, str]] = {
    "development": {"OBS_LOG_LEVEL": "DEBUG"},
    "production": {
        "OBS_LOG_LEVEL": "INFO",
        "OBS_LOG_QUEUE_MAX_SIZE": "20000",
        "OBS_REDACTION_PRESET": "strict",
        # Costs nothing per request; see decision record 0014. Held DEBUG logs
        # (OBS_LOG_LEVEL_ON_ERROR) stay opt-in: each held record costs CPU.
        "OBS_LOOP_BLOCK_THRESHOLD_MS": "250",
    },
}
PROFILES = tuple(_PROFILE_DEFAULTS)


def requested_profile() -> str | None:
    """``OBS_PROFILE``, whether or not it names one of ``PROFILES``."""
    return os.getenv("OBS_PROFILE", "").strip().lower() or None


@contextmanager
def apply_profile_context() -> Generator[None, None, None]:
    """Add the defaults of the ``OBS_PROFILE`` profile to the environment while
    settings are read. Variables already set win; an empty one counts as unset.

    Only the variables added here are restored afterwards, so changes other
    threads make to the environment meanwhile are kept.
    """
    added = {
        name: value
        for name, value in _PROFILE_DEFAULTS.get(requested_profile() or "", {}).items()
        if not os.environ.get(name)
    }
    empty = {name: "" for name in added if name in os.environ}
    os.environ.update(added)
    try:
        yield
    finally:
        for name in added:
            os.environ.pop(name, None)
        os.environ.update(empty)


__all__ = ["PROFILES", "apply_profile_context", "requested_profile"]
