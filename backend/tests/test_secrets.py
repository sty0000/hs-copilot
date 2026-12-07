from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from app.knowledge.engine import KnowledgeStore
from app.knowledge import secrets
from app.knowledge.secrets import SecretEncryptionError


def test_dpapi_round_trip_with_mocked_native_calls(monkeypatch):
    monkeypatch.setattr(secrets.sys, "platform", "win32")
    monkeypatch.setattr(secrets, "_crypt_protect_data", lambda value: value[::-1])
    monkeypatch.setattr(secrets, "_crypt_unprotect_data", lambda value: value[::-1])

    encrypted = secrets.encrypt_secret("test-key")

    assert encrypted is not None and encrypted.startswith("dpapi:")
    assert secrets.decrypt_secret(encrypted) == "test-key"


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows DPAPI")
def test_dpapi_round_trip_with_windows_api():
    encrypted = secrets.encrypt_secret("test-key")

    assert encrypted is not None and encrypted.startswith("dpapi:")
    assert secrets.decrypt_secret(encrypted) == "test-key"


def test_legacy_plaintext_and_empty_values_are_compatible(monkeypatch):
    monkeypatch.setattr(secrets.sys, "platform", "linux")

    assert secrets.encrypt_secret("legacy-key") == "legacy-key"
    assert secrets.decrypt_secret("legacy-key") == "legacy-key"
    assert secrets.encrypt_secret("") == ""
    assert secrets.decrypt_secret(None) is None


def test_corrupt_dpapi_value_is_not_exposed_as_a_key(monkeypatch):
    monkeypatch.setattr(secrets.sys, "platform", "win32")

    assert secrets.decrypt_secret("dpapi:not-base64!") is None


def test_dpapi_native_failure_rejects_secret_persistence(monkeypatch):
    monkeypatch.setattr(secrets.sys, "platform", "win32")
    monkeypatch.setattr(secrets, "_crypt_protect_data", lambda value: (_ for _ in ()).throw(OSError("DPAPI unavailable")))
    monkeypatch.setattr(secrets, "_crypt_unprotect_data", lambda value: (_ for _ in ()).throw(OSError("DPAPI unavailable")))

    with pytest.raises(SecretEncryptionError):
        secrets.encrypt_secret("test-key")
    assert secrets.decrypt_secret("dpapi:dGVzdA==") is None


def test_dpapi_ciphertext_is_unavailable_off_windows(monkeypatch):
    monkeypatch.setattr(secrets.sys, "platform", "linux")

    assert secrets.decrypt_secret("dpapi:dGVzdA==") is None


def test_store_encrypts_saved_key_and_hides_corrupt_values(monkeypatch):
    monkeypatch.setattr("app.knowledge.engine.encrypt_secret", lambda value: f"dpapi:encrypted-{value}")
    monkeypatch.setattr("app.knowledge.engine.decrypt_secret", lambda value: None if value == "dpapi:broken" else "decrypted-key")
    store = KnowledgeStore()
    endpoint = SimpleNamespace(
        name="remote", base_url="https://example.test", model="model", enabled=True,
        api_key_env=None, api_key="plain-key", supports_thinking=False,
    )

    store.save_llm_endpoint(endpoint)

    assert store.connection.execute("SELECT api_key FROM llm_endpoints").fetchone()[0] == "dpapi:encrypted-plain-key"
    assert store.load_llm_endpoints()[0]["api_key"] == "decrypted-key"
    store.connection.execute("UPDATE llm_endpoints SET api_key = 'dpapi:broken'")
    store.connection.commit()
    assert store.load_llm_endpoints()[0]["api_key"] is None


def test_loading_legacy_key_migrates_it_after_successful_dpapi_encryption(monkeypatch):
    monkeypatch.setattr("app.knowledge.engine.sys.platform", "win32")
    monkeypatch.setattr("app.knowledge.engine.encrypt_secret", lambda value: f"dpapi:encrypted-{value}")
    store = KnowledgeStore()
    store.connection.execute(
        "INSERT INTO llm_endpoints(name, base_url, model, api_key) VALUES (?, ?, ?, ?)",
        ("legacy", "https://example.test", "model", "legacy-key"),
    )
    store.connection.commit()

    assert store.load_llm_endpoints()[0]["api_key"] == "legacy-key"
    assert store.connection.execute("SELECT api_key FROM llm_endpoints WHERE name = 'legacy'").fetchone()[0] == "dpapi:encrypted-legacy-key"


def test_loading_legacy_key_leaves_database_unchanged_when_encryption_fails(monkeypatch):
    monkeypatch.setattr("app.knowledge.engine.sys.platform", "win32")
    monkeypatch.setattr("app.knowledge.engine.encrypt_secret", lambda value: (_ for _ in ()).throw(SecretEncryptionError("DPAPI unavailable")))
    store = KnowledgeStore()
    store.connection.execute(
        "INSERT INTO llm_endpoints(name, base_url, model, api_key) VALUES (?, ?, ?, ?)",
        ("legacy", "https://example.test", "model", "legacy-key"),
    )
    store.connection.commit()

    assert store.load_llm_endpoints()[0]["api_key"] == "legacy-key"
    assert store.connection.execute("SELECT api_key FROM llm_endpoints WHERE name = 'legacy'").fetchone()[0] == "legacy-key"
