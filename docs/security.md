# Security Defaults and Presets

### Default protections

| Protection | Default | Why |
|---|---|---|
| Body logging | `OFF` | Avoid leaking request/response secrets |
| Sensitive key masking | `ON` | Protect fields like `password`, `token`, `secret` |
| Sensitive header masking | `ON` | Protect `authorization`, `cookie`, `x-api-key` |
| Query string in logged path | Excluded | Prevent accidental token leakage |
| Request and trace ID trust boundary | Trusted CIDRs only | Prevent spoofed correlation IDs |

### What redaction covers

The default formatter and OTLP log handler sanitize structured mappings and
sequences by **field and header name**. Matching ignores case and treats
underscores as hyphens. For example, `{"token": "example-secret"}` is masked;
`{"message": "token=example-secret"}` keeps its text. Sensitive header rules
apply inside a mapping named `headers`. Values under other names remain visible.

A name is also masked when it holds a configured name as whole words, split at
`_`, `-`, `.`, capital letters and digits. `password` covers `new_password`,
`passwordConfirmation` and `password2`; `token` covers `id_token`, `accessToken`
and `X-Auth-Token`; `api_key` covers `x_api_key`. Part of a word does not match:
`tokenizer`, `passwordless` and `secretary` stay visible. Plurals such as `passwords`,
`secrets`, `cookies`, `api_keys` and `access_tokens` are in the list too, but not
`tokens` by itself, so that counts such as `max_tokens` stay visible. This can
mask a harmless field such as `token_type` or `password_changed_at`.

The fields of an object match too. In `event`, `user_context` and enriched fields, Pydantic
models, dataclasses, named tuples and database rows are logged as objects with one value per
field, and sets as lists. A field that the class leaves out of its `repr()`, as with
`Field(repr=False)`, is left out of the log line. If such a class has a
`__repr__` or `__str__` of its own, the log has only the fields that this text shows completely,
masked by name, or `{}` if there are none. The text itself is not logged, because it could hold
a secret in any form. A value counts as shown if the text has it as `str()` or JSON writes it,
so a number that the text rounds is left out. Any other object is logged as its `str()`, without
looking inside: what your class prints is what the log shows. A container that holds itself is
cut with `<circular reference>`, and what is nested deeper than 32 levels, or comes after
50,000 objects in one line, is left out.

Pairs match by their name too, so `request.headers.items()` and the raw headers in an ASGI
scope are masked like `request.headers`.

The library's own fields, such as `app_name` and `request_id`, are masked only if you list
their exact name. `OBS_REDACTED_FIELDS=name` masks a customer's `name` and `first_name`, and
leaves `app_name` readable.

`OBS_REDACTED_FIELDS` and `OBS_REDACTED_HEADERS` add names to the built-in or preset
list, and those match the same way. To set the exact list, pass
`SecurityPolicy(redacted_fields=...)` in code.

Exception text has no field names, so known patterns are masked instead. This covers
request exception summaries, JSON `error.message` / `error.stacktrace`, exceptions
logged as a value in `event`, and the library's OTLP exception attributes:

- URL user/password pairs: `postgresql://user:password@db/app` becomes
  `postgresql://***:***@db/app`.
- Values that database errors repeat: SQLAlchemy's `[parameters: ...]`, the
  conflicting key or refused row in PostgreSQL errors, and the duplicate value in
  MySQL and SQL Server errors.
- Input that Pydantic or FastAPI's response validation rejected: `input_value=...`
  and `'input': ...`.

These are specific patterns, not a general secret scanner. They do not remove query
tokens, arbitrary API keys, email addresses, phone numbers or card numbers from other
text. Regular log messages, arbitrary string values and exception text outside these
patterns can still contain them.

HTTPX logs the full URL of every call at `INFO`, and its path or query can hold a key.
The default logging pipeline sets the `httpx` and `httpx2` loggers to `WARNING`, unless
your application gave them a level.

The `pci` and `gdpr` presets extend the configured field names and masking rules.
They do not detect every occurrence of personal or payment data and do not
establish regulatory compliance. Keep body capture off unless you need it.

These protections cover the library's own output paths. Independently configured
handlers and exporters require their own sanitizer. So do spans that OpenTelemetry's
instrumentations record: the SQLAlchemy one sets a failed query's span status to the
database's error message, which on PostgreSQL can hold the conflicting key.

### Behind a proxy

A request's `X-Request-ID` and `traceparent` count only when they come from an address in
`OBS_TRUSTED_CIDRS`, by default private networks and loopback. With tracing on, the trace
headers of any other sender are removed from the request before anything reads them, so it
can neither join another trace nor force its own to be sampled. With
`OBS_HONOR_FORWARDED_HEADERS=true`, `client_ip` is the rightmost address in
`X-Forwarded-For` that isn't in one of those networks.

- **Ports are ignored.** Azure Application Gateway adds them to `X-Forwarded-For`, as in
  `203.0.113.7:51234`, and AWS load balancers can be set to.
- **IPv4 on an IPv6 socket counts as IPv4.** `::ffff:10.0.0.5`, as a server listening on
  `::` sees the peer, is trusted and logged like `10.0.0.5`.
- **A Unix socket counts as local.** Its peer has no address, so it is trusted like
  `127.0.0.1`.
- **Uvicorn can hide the proxy.** For the proxies in its `--forwarded-allow-ips`, by
  default one on the same host, Uvicorn puts the client's address in place of the proxy's.
  Such a request counts as coming from `127.0.0.1`, so the proxy's request ID is accepted
  unless you left loopback out of `OBS_TRUSTED_CIDRS`. With `--forwarded-allow-ips='*'`,
  anyone who can reach Uvicorn directly can choose their address and request ID.
- **A hidden proxy that writes ports isn't recognized**, so its requests get a new ID.
  `--no-proxy-headers` avoids that, but Uvicorn then ignores `X-Forwarded-Proto` too.

### Keep your own sanitizer

If your application already has a redaction filter, JSON formatter or shared
Python/TypeScript sanitization contract, retain it with
[`configure_logging=False`](logging.md#application-owned-logging). Request
diagnostics pass through those existing handlers and their filters, including
structured context and exception records. Keep the same test vectors in your
application's integration tests, checking messages, `event`, `user_context`,
rendered tracebacks and every intended output/export destination.

If you want the library's JSON schema in an application-owned handler,
`StructuredJsonFormatter` already accepts a `sanitize_payload` callback:

```python
from fastapiobserver import StructuredJsonFormatter
from fastapiobserver.security import sanitize_record
from my_app.redaction import redact_payload  # Your existing, tested implementation.

def sanitize_payload(payload, policy):
    return redact_payload(sanitize_record(payload, policy))

handler.setFormatter(StructuredJsonFormatter(sanitize_payload=sanitize_payload))
```

This callback replaces the formatter's sanitization step; composing it with
`sanitize_record` retains the built-in field rules too. It covers that formatter's
output, not other handlers or direct OTel exports. The
[runnable application example](https://github.com/Vitaee/FastapiObserver/blob/main/examples/existing_logging_app.py)
demonstrates a custom filter instead, including traceback sanitization. Its
patterns are examples only.

### Presets for regulated environments

```python
from fastapiobserver import SecurityPolicy

# Strictest option: drop sensitive values and keep minimal safe headers
strict_policy = SecurityPolicy.from_preset("strict")

# PCI-focused redaction fields
pci_policy = SecurityPolicy.from_preset("pci")

# GDPR-focused hashed PII fields
gdpr_policy = SecurityPolicy.from_preset("gdpr")
```

The `hash` mode, used by `gdpr`, writes `hmac-sha256:<hex>`: an HMAC keyed with `OBS_REDACTION_HASH_KEY` (or `SecurityPolicy(hash_key=...)`). Keep the key secret. Without one, a random key is picked at startup, so hashes differ between processes and after a restart, and a warning says so.

Use a preset in installation:

```python
install_observability(app, settings, security_policy=SecurityPolicy.from_preset("pci"))
```

### Allowlist-only logging (audit-style)

If your compliance model is "log only approved fields", use allowlists:

```python
from fastapiobserver import SecurityPolicy

policy = SecurityPolicy(
    header_allowlist=("x-request-id", "content-type", "user-agent"),
    event_key_allowlist=("method", "path", "status_code"),
)
```

### Body capture

Captured bodies are cut at `OBS_MAX_BODY_LENGTH` bytes, then parsed as JSON or URL-encoded forms before sensitive keys are checked. JSON escapes and percent-encoded form names are decoded, and nested JSON values are redacted with the same policy as other structured fields. Repeated form fields are preserved.

Malformed or cut-off JSON, invalid forms and unsupported body formats (including free text and binary data) are masked as a whole. A cut-off form value can still be redacted when its key is complete. JSON and forms are re-encoded for the log; application traffic is unchanged. Values under keys outside the redacted fields remain visible. In `drop` mode, sensitive body values continue to be masked.

### Body capture media-type guard

```python
policy = SecurityPolicy(
    log_request_body=True,
    body_capture_media_types=("application/json",),
)
```
