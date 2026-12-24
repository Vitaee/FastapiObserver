import functools
import hashlib
import hmac
import json
import re
import secrets
from collections import deque
from collections.abc import ItemsView, Mapping, ValuesView
from dataclasses import fields, is_dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode

from pydantic import BaseModel

from ..utils import safe_str
from .normalize import _normalize_key, _normalize_media_type
from .policy import _DROP, SecurityPolicy

MAX_SANITIZE_DEPTH = 32
_SCALAR_TYPES = frozenset({str, int, float, bool, type(None)})
# Named, since other collections can be huge once written out: range(10**9), a NumPy array.
_SEQUENCE_TYPES = (list, tuple, set, frozenset, deque, ValuesView)
_MAPPING_TYPES = (dict, Mapping)  # dict is one too, but is found faster by its own type
_CONTAINER_TYPES = (*_MAPPING_TYPES, *_SEQUENCE_TYPES)
_PROCESS_KEY = secrets.token_bytes(32)  # for policies without a hash_key
# The user and password in a URL such as postgresql://user:password@host, which
# connection errors repeat in their message. Neither part can hold whitespace,
# "/", "?", "#" or "@" unencoded, so a match never runs past the URL.
_URL_CREDENTIALS = re.compile(r"://[^\s/?#@:]*:[^\s/?#@]+@")
# Errors also repeat the values they failed on, with no field name to match. Each
# pattern keeps what is around such a value: group 1 before it, group 2 after it.
# With no end in sight the rest is masked, which also keeps matching linear.
_ERROR_VALUES = tuple(
    re.compile(rf"({before}).*?({after}|\Z)", re.DOTALL | re.MULTILINE)
    for before, after in (
        # SQLAlchemy: the statement's bound parameters.
        (r"\[parameters: ", r"\]$"),
        # PostgreSQL: the key that conflicts, and the row a constraint refused. The
        # lookahead stops at the next "key (", so repeating it costs nothing extra.
        (
            r"\b[Kk]ey \((?:(?!ey \()[^\n]){1,200}?\)=\(",
            r"\)(?:\.$| already exists| conflicts with| is not present| is still referenced)",
        ),
        (r"Failing row contains \(", r"\)\.$"),
        # MySQL and SQL Server: the duplicate value.
        (r"Duplicate entry '", r"' for key"),
        (r"duplicate key value is \(", r"\)\."),
        # Pydantic's rejected input, as its error prints it and as FastAPI's
        # response validation error does, one error per line.
        (r", input_value=", r", input_type="),
        (r"['\"], 'input': ", r"$"),
    )
)
# What a URL-encoded form is made of: the characters RFC 3986 allows in a query
# string. Multipart, XML and free text hold whitespace, quotes or angle brackets,
# so one "=" doesn't make them a form. ";" is left out because parsers differ on
# whether it separates fields, which would hide a field name from the check.
_FORM_BODY = re.compile(r"[A-Za-z0-9\-._~!$&'()*+,/:=?@%]+")
_WORD = re.compile(r"[^\W\d_]+|\d+")
# "accessToken" and "APIKey" start a new word without a separator.
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
# Names from captured bodies are the client's to choose: remember only so many,
# and only short ones.
_MAX_REMEMBERED_NAMES = 4096
_MAX_REMEMBERED_NAME_LENGTH = 64


def _words(name: str) -> tuple[str, ...]:
    return tuple(_WORD.findall(name.lower()))


def _word_forms(name: str) -> set[tuple[str, ...]]:
    return {words for words in (_words(name), _words(_CAMEL_BOUNDARY.sub(" ", name))) if words}


class _SensitiveNames:
    """``names[key]`` is whether *key* holds a configured name, exactly or as whole words.

    ``password`` covers ``new_password``, ``passwordConfirmation`` and
    ``password2`` but not ``passwordless``, and ``token`` covers ``id_token`` but
    not ``max_tokens``.
    """

    __slots__ = ("_match", "_cached")

    def __init__(self, names: tuple[str, ...]) -> None:
        exact = frozenset(_normalize_key(name) for name in names)
        phrases = frozenset(phrase for name in names for phrase in _word_forms(name))
        longest = max(map(len, phrases), default=0)

        def match(key: str) -> bool:
            return _normalize_key(key) in exact or any(
                words[start:start + size] in phrases
                for words in _word_forms(key)
                for size in range(1, min(longest, len(words)) + 1)
                for start in range(len(words) - size + 1)
            )

        self._match = match
        self._cached = functools.lru_cache(maxsize=_MAX_REMEMBERED_NAMES)(match)

    def __getitem__(self, key: str) -> bool:
        if len(key) > _MAX_REMEMBERED_NAME_LENGTH:
            return self._match(key)
        return self._cached(key)


@functools.lru_cache(maxsize=64)
def _policy_key_sets(
    policy: SecurityPolicy,
) -> tuple[_SensitiveNames, _SensitiveNames, frozenset[str] | None, frozenset[str] | None]:
    # Policies are frozen, so the lookups are built once per policy instead of
    # once per log record.
    def normalized(items: tuple[str, ...]) -> frozenset[str]:
        return frozenset(_normalize_key(item) for item in items)

    return (
        _SensitiveNames(policy.redacted_fields),
        _SensitiveNames(policy.redacted_headers),
        normalized(policy.header_allowlist) if policy.header_allowlist is not None else None,
        normalized(policy.event_key_allowlist)
        if policy.event_key_allowlist is not None
        else None,
    )


def _redact_value(value: Any, policy: SecurityPolicy) -> Any:
    if policy.redaction_mode == "drop":
        return _DROP
    if policy.redaction_mode == "hash":
        # Keyed: a plain hash of an email or phone number is reversed by
        # hashing candidates until one matches.
        key = policy.hash_key.get_secret_value().encode() if policy.hash_key else _PROCESS_KEY
        # JSON permits escaped unpaired surrogates; hashing them must not fail
        # request finalization. Valid Unicode keeps its existing byte encoding.
        encoded = safe_str(value).encode("utf-8", errors="surrogatepass")
        digest = hmac.new(key, encoded, hashlib.sha256).hexdigest()
        return f"hmac-sha256:{digest}"
    return policy.mask_text


def redact_body(body: str, policy: SecurityPolicy) -> str:
    """Decode JSON/form keys before redaction; mask bodies that cannot be inspected.

    Capture can cut JSON mid-value, so malformed JSON must never fall back to
    another parser. Body ``drop`` mode keeps its existing masking behavior.
    """
    if policy.redaction_mode == "drop":
        policy = policy.model_copy(update={"redaction_mode": "mask"})
    redactor = _Redactor(policy)
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        # Also covers cut-off JSON, which starts with "{", "[" or a quote.
        if not _FORM_BODY.fullmatch(body):
            return policy.mask_text
        try:
            pairs = parse_qsl(body, keep_blank_values=True, strict_parsing=True, errors="strict")
        except ValueError:
            return policy.mask_text
        return urlencode(
            [
                (
                    key,
                    _redact_value(value, policy)
                    if redactor.sensitive_fields[key]
                    else value,
                )
                for key, value in pairs
            ],
            safe="*",
        )
    sanitized = redactor.redact(value, depth=0)
    return json.dumps(sanitized, separators=(",", ":"))


def strip_url_credentials(text: str) -> str:
    """*text* with the user and password of every URL in it masked."""
    return _URL_CREDENTIALS.sub("://***:***@", text)


def redact_error_text(text: str) -> str:
    """An exception's message or stack trace without URL credentials or the values
    that database and validation errors repeat."""
    for values in _ERROR_VALUES:
        text = values.sub(r"\1***\2", text)
    return strip_url_credentials(text)


def sanitize_event(data: dict[str, Any], policy: SecurityPolicy) -> dict[str, Any]:
    """*data* redacted, keeping only the event-key allowlist's keys, if there is one."""
    return _Redactor(policy, keep_only_event_keys=True).redact_mapping(data)


def sanitize_record(data: dict[str, Any], policy: SecurityPolicy) -> dict[str, Any]:
    """A log record's fields redacted as by :func:`sanitize_event`, with the
    event-key allowlist applied to their ``event`` only: the record's own fields,
    such as ``timestamp`` and ``request_id``, aren't event keys."""
    sanitized = _Redactor(policy).redact_mapping(data)
    event = data.get("event")
    if policy.event_key_allowlist is not None and isinstance(event, dict) and "event" in sanitized:
        sanitized["event"] = sanitize_event(event, policy)
    return sanitized


class _Redactor:
    """Copies one event or body, with the values that *policy* protects redacted."""

    __slots__ = (
        "policy", "sensitive_fields", "sensitive_headers", "header_allowlist", "event_keys",
        "_open",
    )

    def __init__(self, policy: SecurityPolicy, *, keep_only_event_keys: bool = False) -> None:
        self.policy = policy
        self.sensitive_fields, self.sensitive_headers, self.header_allowlist, event_keys = (
            _policy_key_sets(policy)
        )
        self.event_keys = event_keys if keep_only_event_keys else None
        self._open: set[int] = set()  # IDs of the objects that the current value is inside

    def redact_mapping(
        self, data: Mapping[Any, Any], *, is_headers: bool = False, depth: int = 0
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in data.items():
            # A StrEnum-like key by its value, as JSON writes it, not as "Field.PASSWORD".
            name = str.__str__(key) if isinstance(key, str) else safe_str(key)
            normalized_key = _normalize_key(name)

            if is_headers and self.header_allowlist is not None:
                if normalized_key not in self.header_allowlist:
                    continue
            if depth == 0 and self.event_keys is not None:
                if normalized_key not in self.event_keys:
                    continue

            if self.sensitive_fields[name] or (is_headers and self.sensitive_headers[name]):
                redacted = _redact_value(value, self.policy)
                if redacted is not _DROP:
                    out[name] = redacted
            elif type(value) in _SCALAR_TYPES:
                out[name] = value
            else:
                out[name] = self.redact(
                    value, is_headers=normalized_key == "headers", depth=depth + 1
                )
        return out

    def redact(self, value: Any, *, is_headers: bool = False, depth: int) -> Any:
        if type(value) in _SCALAR_TYPES:
            return value
        identity = id(value)
        if identity in self._open:
            return "<circular reference>"
        if type(value) not in (dict, list):  # the common ones, which need no closer look
            value = _with_field_names(value)
        if not isinstance(value, _CONTAINER_TYPES):
            return value
        if depth > MAX_SANITIZE_DEPTH:
            # Too deep to inspect: mask rather than pass unchecked data through.
            return self.policy.mask_text
        self._open.add(identity)
        try:
            if isinstance(value, _MAPPING_TYPES):
                return self.redact_mapping(value, is_headers=is_headers, depth=depth)
            items = [self.redact(item, depth=depth + 1) for item in value]
            return tuple(items) if isinstance(value, tuple) else items
        finally:
            self._open.discard(identity)


def _with_field_names(value: Any) -> Any:
    """A model, dataclass, named tuple or database row as a mapping, an exception as its
    redacted text, or *value* itself.

    Text such as ``User(password='...')`` hides the field names that redaction goes by.
    Fields that the object leaves out of its own ``repr()`` are left out here too.
    """
    if isinstance(value, BaseException):
        return redact_error_text(safe_str(value))
    try:
        if isinstance(value, BaseModel):
            return {str(name): field for name, field in value.__repr_args__()}
        if is_dataclass(value) and not isinstance(value, type):
            # Reading an attribute that a SQLAlchemy model hasn't loaded would query the
            # database, from the log thread.
            loaded = getattr(value, "__dict__", {})
            return {
                field.name: getattr(value, field.name)
                for field in fields(value)
                if field.repr and (field.name in loaded or "_sa_instance_state" not in loaded)
            }
        if hasattr(type(value), "_asdict"):  # a named tuple or a SQLAlchemy row
            return value._asdict()
        if isinstance(value, ItemsView):
            return dict(value)
    except Exception:
        return f"<unprintable {type(value).__name__} object>"
    return value


def is_body_capturable(content_type: str | None, policy: SecurityPolicy) -> bool:
    if policy.body_capture_media_types is None:
        return True
    if not content_type:
        return False
    normalized_content_type = _normalize_media_type(content_type)
    for media_type in policy.body_capture_media_types:
        if normalized_content_type.startswith(media_type):
            return True
    return False

__all__ = [
    "sanitize_event",
    "sanitize_record",
    "redact_body",
    "redact_error_text",
    "strip_url_credentials",
    "is_body_capturable",
]
