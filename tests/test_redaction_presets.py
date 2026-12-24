from __future__ import annotations

import hashlib
import hmac

import pytest

from fastapiobserver.security import SecurityPolicy, sanitize_event


def test_strict_preset_drops_all_sensitive_fields() -> None:
    policy = SecurityPolicy.from_preset("strict")
    payload = {
        "password": "secret",
        "token": "token",
        "headers": {
            "authorization": "Bearer abc",
            "x-request-id": "req-1",
        },
    }

    sanitized = sanitize_event(payload, policy)

    assert "password" not in sanitized
    assert "token" not in sanitized
    assert sanitized["headers"] == {"x-request-id": "req-1"}


def test_pci_preset_masks_cardholder_data() -> None:
    policy = SecurityPolicy.from_preset("pci")
    payload = {
        "card_number": "4111111111111111",
        "cvv": "123",
        "pan": "4111111111111111",
    }

    sanitized = sanitize_event(payload, policy)

    assert sanitized["card_number"] == "***"
    assert sanitized["cvv"] == "***"
    assert sanitized["pan"] == "***"


def test_gdpr_preset_hashes_pii_fields() -> None:
    policy = SecurityPolicy.from_preset("gdpr")
    payload = {
        "email": "name@example.com",
        "phone": "+1234567890",
        "address": "Main street",
        "client_ip": "203.0.113.42",
        "nested": {"client_ip": "10.0.0.1"},
        "method": "GET",
    }

    sanitized = sanitize_event(payload, policy)

    for value in (sanitized["email"], sanitized["phone"], sanitized["address"],
                  sanitized["client_ip"], sanitized["nested"]["client_ip"]):
        assert value.startswith("hmac-sha256:")
    assert sanitized["method"] == "GET"


def test_env_overrides_a_preset_and_adds_to_its_redacted_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OBS_REDACTION_PRESET", "gdpr")
    monkeypatch.setenv("OBS_REDACTION_MODE", "mask")
    monkeypatch.setenv("OBS_REDACTED_FIELDS", "internal_note,password")
    monkeypatch.setenv("OBS_REDACTED_HEADERS", "x-internal")
    preset = SecurityPolicy.from_preset("gdpr")

    policy = SecurityPolicy.from_env()

    assert policy.redaction_mode == "mask"
    assert policy.redacted_fields == (*preset.redacted_fields, "internal_note")
    assert policy.redacted_headers == (*preset.redacted_headers, "x-internal")
    in_code = SecurityPolicy(redacted_fields=("internal_note",))
    assert in_code.redacted_fields == ("internal_note",)  # the exact list


def test_hash_mode_is_keyed_so_values_cannot_be_recovered_by_guessing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    phone = "+1234567890"
    monkeypatch.setenv("OBS_REDACTION_PRESET", "gdpr")
    monkeypatch.setenv("OBS_REDACTION_HASH_KEY", "k1")
    from_env = sanitize_event({"phone": phone}, SecurityPolicy.from_env())["phone"]
    keyed = hmac.new(b"k1", phone.encode(), hashlib.sha256).hexdigest()

    assert from_env == f"hmac-sha256:{keyed}"
    assert hashlib.sha256(phone.encode()).hexdigest() not in from_env
    other_key = SecurityPolicy(redaction_mode="hash", redacted_fields=("phone",), hash_key="k2")
    assert sanitize_event({"phone": phone}, other_key)["phone"] != from_env
