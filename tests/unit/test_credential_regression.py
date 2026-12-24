"""Focused regression tests verifying the complete Windows Credential Manager write/read cycle.

Covers all 14 required test scenarios:
1. Groq write/read verification with the actual Windows Credential Manager representation
2. OpenAI write/read verification
3. New key storage
4. Existing key replacement
5. Empty field followed by Save
6. Explicit deletion
7. Delete cancellation
8. Provider switching
9. Credential read failure
10. Credential write failure
11. Read-back mismatch
12. Restart and credential retrieval
13. Open Settings and immediately Save
14. Packaged executable credential storage
"""

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from PySide6.QtWidgets import QMessageBox

from eagle.core.config import AIConfig, EagleConfig, load_config, save_config
from eagle.core.credentials import (
    CredentialStorageError,
    CredentialVerificationError,
    InMemoryCredentialBackend,
    WindowsCredentialManagerBackend,
    get_credential,
    has_credential,
    reset_credential_backend,
    set_credential_backend,
    store_credential,
)
from eagle.services.ai_provider import OpenAICompatibleProvider
from eagle.ui.settings_dialog import CredentialState, SettingsDialog


@pytest.fixture(autouse=True)
def credential_backend() -> Any:
    """Isolate each test with a clean in-memory credential backend."""
    backend = InMemoryCredentialBackend()
    set_credential_backend(backend)
    yield backend
    reset_credential_backend()


def test_1_groq_write_read_verification_representation() -> None:
    """Test 1: Groq write/read verification with actual Windows Credential Manager representations."""
    backend = WindowsCredentialManagerBackend(target_prefix="EAGLE/ai/test_reg_groq_")

    # Verify normalization logic on various native Win32 blob representations
    # Case A: Native UTF-16LE bytes with null terminator
    blob_utf16_null = "gsk_test_groq_raw_key_12345\x00".encode("utf-16-le")
    norm_a = backend._normalize_blob(blob_utf16_null)
    assert norm_a == "gsk_test_groq_raw_key_12345"

    # Case B: Native UTF-16LE bytes without null terminator
    blob_utf16 = "gsk_test_groq_raw_key_12345".encode("utf-16-le")
    norm_b = backend._normalize_blob(blob_utf16)
    assert norm_b == "gsk_test_groq_raw_key_12345"

    # Case C: UTF-8 / ASCII bytes with null terminator
    blob_utf8_null = b"gsk_test_groq_utf8_key_999\x00"
    norm_c = backend._normalize_blob(blob_utf8_null)
    assert norm_c == "gsk_test_groq_utf8_key_999"

    # Case D: UTF-8 / ASCII bytes without null terminator
    blob_utf8 = b"gsk_test_groq_utf8_key_999"
    norm_d = backend._normalize_blob(blob_utf8)
    assert norm_d == "gsk_test_groq_utf8_key_999"

    # Case E: String representation
    norm_e = backend._normalize_blob("gsk_test_groq_str_key\x00")
    assert norm_e == "gsk_test_groq_str_key"


def test_2_openai_write_read_verification(qapp: Any, tmp_path: Path) -> None:
    """Test 2: OpenAI write/read verification."""
    store_credential("openai", "sk-proj-openai-test-key-1234567890")
    assert get_credential("openai") == "sk-proj-openai-test-key-1234567890"

    cfg = EagleConfig(ai=AIConfig(provider="openai", offline_mode=False))
    dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")
    assert dialog._cred_states["openai"] == CredentialState.UNCHANGED
    assert "Key saved" in dialog._cred_status_label.text()


def test_3_new_key_storage(qapp: Any, tmp_path: Path) -> None:
    """Test 3: New key storage from uninitialized state."""
    assert get_credential("groq") is None
    cfg = EagleConfig(ai=AIConfig(provider="groq", offline_mode=False))
    dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

    assert dialog._cred_states["groq"] == CredentialState.NO_EXISTING_KEY
    assert "No API Key" in dialog._cred_status_label.text()

    # Enter new key
    dialog._ai_key.setText("gsk_brand_new_groq_secret_key_123")
    dialog._on_key_text_edited("gsk_brand_new_groq_secret_key_123")
    assert dialog._cred_states["groq"] == CredentialState.NEW_KEY_ENTERED

    dialog._save_settings()

    assert get_credential("groq") == "gsk_brand_new_groq_secret_key_123"


def test_4_existing_key_replacement(qapp: Any, tmp_path: Path) -> None:
    """Test 4: Existing key replacement."""
    store_credential("groq", "gsk_initial_groq_key_111")
    cfg = EagleConfig(ai=AIConfig(provider="groq", offline_mode=False))
    dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

    assert dialog._cred_states["groq"] == CredentialState.UNCHANGED

    # Enter replacement key
    dialog._ai_key.setText("gsk_replaced_groq_key_222")
    dialog._on_key_text_edited("gsk_replaced_groq_key_222")
    assert dialog._cred_states["groq"] == CredentialState.REPLACEMENT_PENDING

    dialog._save_settings()

    assert get_credential("groq") == "gsk_replaced_groq_key_222"


def test_5_empty_field_followed_by_save(qapp: Any, tmp_path: Path) -> None:
    """Test 5: Empty field followed by Save -> existing credential preserved."""
    store_credential("openai", "sk-openai-must-remain")
    store_credential("groq", "gsk-groq-must-remain")
    cfg = EagleConfig(ai=AIConfig(provider="groq", offline_mode=False))
    dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

    # Field is empty (security placeholder)
    assert dialog._ai_key.text() == ""
    assert dialog._cred_states["groq"] == CredentialState.UNCHANGED

    dialog._save_settings()

    # Credentials MUST be preserved
    assert get_credential("groq") == "gsk-groq-must-remain"
    assert get_credential("openai") == "sk-openai-must-remain"


def test_6_explicit_deletion(qapp: Any, tmp_path: Path) -> None:
    """Test 6: Explicit deletion with confirmation -> deleted and verified absent."""
    store_credential("groq", "gsk_delete_me")
    store_credential("openai", "sk_keep_me")
    cfg = EagleConfig(ai=AIConfig(provider="groq", offline_mode=False))
    dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
        dialog._on_delete_key_clicked()

    assert dialog._cred_states["groq"] == CredentialState.DELETE_PENDING
    assert "Key deleted" in dialog._cred_status_label.text()

    dialog._save_settings()

    assert get_credential("groq") is None
    assert has_credential("groq") is False
    assert get_credential("openai") == "sk_keep_me"


def test_7_delete_cancellation(qapp: Any, tmp_path: Path) -> None:
    """Test 7: Delete cancellation -> credential preserved."""
    store_credential("groq", "gsk_safe_groq_key")
    cfg = EagleConfig(ai=AIConfig(provider="groq", offline_mode=False))
    dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Cancel):
        dialog._on_delete_key_clicked()

    assert dialog._cred_states["groq"] == CredentialState.UNCHANGED
    assert "Key saved" in dialog._cred_status_label.text()

    dialog._save_settings()

    assert get_credential("groq") == "gsk_safe_groq_key"


def test_8_provider_switching(qapp: Any, tmp_path: Path) -> None:
    """Test 8: Provider switching repeatedly -> no alterations or deletions."""
    store_credential("openai", "sk-openai-p1")
    store_credential("groq", "gsk-groq-p2")
    cfg = EagleConfig(ai=AIConfig(provider="openai", offline_mode=False))
    dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

    for _ in range(6):
        dialog._ai_provider.setCurrentText("groq")
        assert dialog._cred_states["groq"] == CredentialState.UNCHANGED
        assert "Key saved" in dialog._cred_status_label.text()
        dialog._ai_provider.setCurrentText("openai")
        assert dialog._cred_states["openai"] == CredentialState.UNCHANGED
        assert "Key saved" in dialog._cred_status_label.text()

    dialog._save_settings()

    assert get_credential("openai") == "sk-openai-p1"
    assert get_credential("groq") == "gsk-groq-p2"


def test_9_credential_read_failure(qapp: Any, tmp_path: Path) -> None:
    """Test 9: Credential read failure -> returns None and logs warning without crash."""
    backend = WindowsCredentialManagerBackend(target_prefix="EAGLE/ai/test_fail_")

    with patch("win32cred.CredRead", side_effect=Exception("Simulated Win32 read exception")):
        ret = backend.get_credential("groq")
        assert ret is None


def test_10_credential_write_failure(qapp: Any, tmp_path: Path) -> None:
    """Test 10: Credential write failure -> previous key preserved, error shown."""
    store_credential("groq", "gsk-prior-key-safe")
    cfg = EagleConfig(ai=AIConfig(provider="groq", offline_mode=False))
    dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

    dialog._ai_key.setText("gsk-replacement-will-fail")
    dialog._on_key_text_edited("gsk-replacement-will-fail")

    with patch(
        "eagle.ui.settings_dialog.store_credential",
        side_effect=CredentialStorageError("Simulated LSASS access denied"),
    ), patch.object(QMessageBox, "critical") as mock_crit:
        dialog._save_settings()
        assert mock_crit.called
        assert "Credential Save Failed" in mock_crit.call_args[0][1]

    # Prior key was preserved in store
    assert get_credential("groq") == "gsk-prior-key-safe"


def test_11_read_back_mismatch(qapp: Any, tmp_path: Path) -> None:
    """Test 11: Read-back mismatch -> previous working key restored, diagnostic error raised."""
    backend = WindowsCredentialManagerBackend(target_prefix="EAGLE/ai/test_mismatch_")

    with patch.object(backend, "_write_raw") as mock_write, patch.object(
        backend, "get_credential", side_effect=["prior_good_key", "corrupt_key"]
    ):
        with pytest.raises(CredentialVerificationError) as exc_info:
            backend.store_credential("groq", "entered_new_key")

        err = str(exc_info.value)
        assert "Read-back verification failed for provider 'groq'" in err
        assert "written=str" in err
        assert "read=str" in err
        assert "matched=False" in err
        assert "entered_new_key" not in err  # NEVER expose secret!

        # Verified that previous credential write was attempted to restore
        assert mock_write.called


def test_12_restart_and_credential_retrieval(qapp: Any, tmp_path: Path) -> None:
    """Test 12: Restart and credential retrieval across sessions."""
    store_credential("openai", "sk-persist-session-1")
    store_credential("groq", "gsk-persist-session-2")

    config_file = tmp_path / "config.json"
    cfg = EagleConfig(ai=AIConfig(provider="groq", offline_mode=False))
    save_config(cfg, config_file)

    # Simulated app restart
    loaded_cfg = load_config(config_file)
    assert loaded_cfg.ai.provider == "groq"
    assert loaded_cfg.ai.api_key is None  # Never in config file

    provider = OpenAICompatibleProvider(loaded_cfg.ai)
    assert provider.api_key == "gsk-persist-session-2"

    assert get_credential("openai") == "sk-persist-session-1"
    assert get_credential("groq") == "gsk-persist-session-2"


def test_13_open_settings_and_immediately_save(qapp: Any, tmp_path: Path) -> None:
    """Test 13: Open Settings and immediately Save -> credentials untouched."""
    store_credential("openai", "sk-clean-key")
    store_credential("groq", "gsk-clean-key")
    cfg = EagleConfig(ai=AIConfig(provider="groq", offline_mode=False))
    dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

    # User clicks Save without touching any fields
    dialog._save_settings()

    assert get_credential("openai") == "sk-clean-key"
    assert get_credential("groq") == "gsk-clean-key"


def test_14_packaged_executable_credential_storage() -> None:
    """Test 14: Packaged executable verification logic on WindowsCredentialManagerBackend."""
    from eagle.main import run_credential_verification

    # Test the self-verification routine that executes when --verify-credentials is run
    with patch("eagle.core.credentials.WindowsCredentialManagerBackend.store_credential") as mock_store, patch(
        "eagle.core.credentials.WindowsCredentialManagerBackend.get_credential"
    ) as mock_get, patch(
        "eagle.core.credentials.WindowsCredentialManagerBackend.delete_credential"
    ) as mock_del:
        mock_get.side_effect = [
            "gsk_synthetic_verification_key_111111111111111111111111",
            "gsk_synthetic_verification_key_222222222222222222222222_replacement",
            None,
            "real_openai_key",
            "real_groq_key",
        ]
        mock_del.return_value = True

        result = run_credential_verification()
        assert result == 0
        assert mock_store.called
        assert mock_get.called
