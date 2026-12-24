"""What a log line carries, as it was when the application logged it."""

from __future__ import annotations

import hashlib
import logging
import traceback
from types import TracebackType
from typing import Any

from ..security.redaction import (
    MAX_SANITIZE_CONTAINERS,
    MAX_SANITIZE_DEPTH,
    _CONTAINER_TYPES,
    _MAPPING_TYPES,
    _with_field_names,
    redact_error_text,
)
from ..utils import safe_str

PLAIN_TYPES = frozenset({str, int, float, bool, type(None), bytes})
# Caps the message text and an error's. What is passed in `extra` is not measured.
MAX_MESSAGE_CHARS = 32 * 1024
_format_exception = logging.Formatter().formatException


def snapshot(value: Any) -> Any:
    """*value* as dicts, lists, text and numbers that nothing else refers to.

    Lines are written on another thread. By then the application may have changed the
    value. And a database model that was asked for its text over there could query the
    database, on the session that the application is using at the same time.
    """
    return value if type(value) in PLAIN_TYPES else _plain(value, {}, 0)


def _plain(value: Any, copies: dict[int, tuple[Any, Any]], depth: int) -> Any:
    known = copies.get(id(value))
    if known is not None:
        return known[1]
    copied: dict[Any, Any] | list[Any]
    try:
        source = value if type(value) in (dict, list) else _with_field_names(value)
        if not isinstance(source, _CONTAINER_TYPES):
            return source if isinstance(source, (str, int, float, bytes)) else safe_str(source)
        if depth > MAX_SANITIZE_DEPTH or len(copies) >= MAX_SANITIZE_CONTAINERS:
            return "<too large to log>"
        if isinstance(source, _MAPPING_TYPES):
            # Kept with the value, whose ID could otherwise be reused for another one.
            copies[id(value)] = value, (copied := {})
            for key, item in list(source.items()):
                if type(item) not in PLAIN_TYPES:
                    item = _plain(item, copies, depth + 1)
                copied[key if isinstance(key, (str, bytes)) else safe_str(key)] = item
        else:
            copies[id(value)] = value, (copied := [])
            for item in list(source):
                if type(item) not in PLAIN_TYPES:
                    item = _plain(item, copies, depth + 1)
                copied.append(item)
    except Exception:  # such as a deque that another thread is changing
        return f"<unprintable {type(value).__name__} object>"
    return copied


def snapshot_error(exc_info: Any) -> dict[str, str]:
    """The ``error`` of a log line, which has an exception's text without what is secret in it."""
    if not isinstance(exc_info, tuple) or len(exc_info) != 3:
        return {"type": "Exception", "message": "", "stacktrace": ""}
    exc_type, exc_value, exc_tb = exc_info
    error_type = exc_type.__name__ if exc_type is not None else "Exception"
    try:
        return {
            "type": error_type,
            "message": error_text(safe_str(exc_value)) if exc_value is not None else "",
            "stacktrace": error_text(_format_exception(exc_info)),
            "fingerprint": _error_fingerprint(error_type, exc_tb),
        }
    except Exception as error:
        return {"type": error_type, "message": f"<unprintable: {type(error).__name__}>"}


def error_text(text: str) -> str:
    """*text* redacted, and without its middle if it's longer than a log message may be.

    A stack trace starts with where the error came from and ends with what it was.
    """
    text = redact_error_text(text)
    cut = len(text) - MAX_MESSAGE_CHARS
    if cut <= 0:
        return text
    half = MAX_MESSAGE_CHARS // 2
    return f"{text[:half]}... [{cut} characters cut] ...{text[-half:]}"


def _error_fingerprint(error_type: str, exc_tb: TracebackType | None) -> str:
    """Hash the exception type and the file, function and source of each frame.

    The message is left out, since it often holds IDs that differ each time the
    same bug is hit, and so are line numbers, which shift with unrelated edits.
    """
    frames = "".join(
        f"{frame.filename}:{frame.name}:{frame.line}\n" for frame in traceback.extract_tb(exc_tb)
    )
    return hashlib.sha256(f"{error_type}\n{frames}".encode("utf-8")).hexdigest()[:32]
