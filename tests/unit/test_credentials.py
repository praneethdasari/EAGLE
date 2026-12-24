"""Unit tests for secure credential management, Windows Credential Manager integration, and secret isolation."""

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from eagle.core.config import AIConfig, EagleConfig, load_config, save_config
from eagle.core.credentials import (
    InMemoryCredentialBackend,
    WindowsCredentialManagerBackend,
    delete_credential,
    get_credential,
    has_credential,
    reset_credential_backend,
    set_credential_backend,
    store_credential,
)
from eagle.services.ai_provider import OpenAICompatibleProvider


@pytest.fixture(autouse=True)
def isolated_credentials() -> Any:
    """Ensure every test uses a fresh InMemoryCredentialBackend and resets afterwards."""
    backend = InMemoryCredentialBackend()
    set_credential_backend(backend)
    yield backend
    reset_credential_backend()


def test_in_memory_credential_backend_crud(isolated_credentials: InMemoryCredentialBackend) -> None:
    """Verify basic CRUD lifecycle in credential backend."""
    assert not has_credential("openai")
    assert get_credential("openai") is None

    store_credential("openai", "sk-test-12345")
    assert has_credential("openai")
    assert get_credential("openai") == "sk-test-12345"

    # Replace key
    store_credential("openai", "sk-new-key-999")
    assert get_credential("openai") == "sk-new-key-999"

    # Delete key
    assert delete_credential("openai") is True
    assert not has_credential("openai")
    assert get_credential("openai") is None

    # Deleting non-existent returns False
    assert delete_credential("openai") is False


def test_provider_credential_isolation(isolated_credentials: InMemoryCredentialBackend) -> None:
    """Verify storing, replacing, or deleting a key for one provider never affects another provider."""
    # 1. Store keys for both OpenAI and Groq
    store_credential("openai", "sk-openai-original")
    store_credential("groq", "gsk-groq-original")

    assert get_credential("openai") == "sk-openai-original"
    assert get_credential("groq") == "gsk-groq-original"

    # 2. Replace OpenAI key — Groq must remain completely untouched
    store_credential("openai", "sk-openai-replaced")
    assert get_credential("openai") == "sk-openai-replaced"
    assert get_credential("groq") == "gsk-groq-original"

    # 3. Replace Groq key — OpenAI must remain completely untouched
    store_credential("groq", "gsk-groq-replaced")
    assert get_credential("openai") == "sk-openai-replaced"
    assert get_credential("groq") == "gsk-groq-replaced"

    # 4. Delete OpenAI key — Groq must remain intact
    assert delete_credential("openai") is True
    assert get_credential("openai") is None
    assert get_credential("groq") == "gsk-groq-replaced"

    # 5. Delete Groq key
    assert delete_credential("groq") is True
    assert get_credential("groq") is None


def test_save_config_never_persists_plaintext_key(tmp_path: Path) -> None:
    """Verify save_config migrates any api_key to credential manager and never writes secrets to disk."""
    config_file = tmp_path / "config.json"
    cfg = EagleConfig(
        ai=AIConfig(
            provider="openai",
            model_name="gpt-4o-mini",
            api_key="sk-secret-do-not-leak",
            offline_mode=False,
        )
    )

    save_config(cfg, config_file)

    # Disk file check: raw file content must NOT contain the secret string
    raw_content = config_file.read_text(encoding="utf-8")
    assert "sk-secret-do-not-leak" not in raw_content
    assert '"api_key": null' in raw_content or '"api_key":null' in raw_content

    # The secret should now be in the credential storage
    assert get_credential("openai") == "sk-secret-do-not-leak"


def test_load_config_migrates_legacy_plaintext_key(tmp_path: Path) -> None:
    """Verify load_config extracts legacy plaintext key, stores it securely, and rewrites config without secrets."""
    config_file = tmp_path / "legacy_config.json"
    legacy_json = """{
  "version": "0.1.0",
  "app_name": "EAGLE",
  "log_level": "INFO",
  "ai": {
    "provider": "groq",
    "model_name": "llama-3.3-70b-versatile",
    "base_url": "https://api.groq.com/openai/v1",
    "api_key": "gsk-legacy-secret-key-12345",
    "offline_mode": false
  }
}"""
    config_file.write_text(legacy_json, encoding="utf-8")

    # Load config
    loaded = load_config(config_file)
    assert loaded.ai.provider == "groq"
    assert loaded.ai.api_key is None

    # Verify secret migrated into secure storage
    assert get_credential("groq") == "gsk-legacy-secret-key-12345"

    # Verify rewritten config on disk has no plaintext secret
    disk_content = config_file.read_text(encoding="utf-8")
    assert "gsk-legacy-secret-key-12345" not in disk_content


def test_openai_compatible_provider_resolves_from_credentials(isolated_credentials: InMemoryCredentialBackend) -> None:
    """Verify OpenAICompatibleProvider resolves API key from secure credential storage."""
    store_credential("openai", "sk-credential-mgr-key")

    cfg = EagleConfig(
        ai=AIConfig(
            provider="openai",
            model_name="gpt-4o-mini",
            api_key=None,
            offline_mode=False,
        )
    )

    provider = OpenAICompatibleProvider(cfg.ai)
    assert provider.api_key == "sk-credential-mgr-key"
    assert provider.is_available() is True


def test_windows_credential_manager_backend_calls() -> None:
    """Verify WindowsCredentialManagerBackend properly formats targets and calls win32cred."""
    backend = WindowsCredentialManagerBackend()

    with patch("win32cred.CredWrite") as mock_write, patch("win32cred.CredRead") as mock_read, patch("win32cred.CredDelete") as mock_delete:
        mock_read.return_value = {"CredentialBlob": "sk-win-cred-blob".encode("utf-16-le")}

        # Store
        backend.store_credential("openai", "sk-win-cred-blob")
        assert mock_write.called
        written_cred = mock_write.call_args[0][0]
        assert written_cred["TargetName"] == "EAGLE/ai/openai"
        assert written_cred["CredentialBlob"] == "sk-win-cred-blob"

        # Read
        retrieved = backend.get_credential("openai")
        assert retrieved == "sk-win-cred-blob"
        assert mock_read.called
        assert mock_read.call_args[0][0] == "EAGLE/ai/openai"

        # Delete
        mock_delete.return_value = None
        assert backend.delete_credential("openai") is True
        assert mock_delete.called
        assert mock_delete.call_args[0][0] == "EAGLE/ai/openai"
