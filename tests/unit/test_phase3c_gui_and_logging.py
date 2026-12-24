"""Tests for Phase 3C: Logging redaction hardening, unified session controls, and Memory & Privacy UI.

All tests use isolated `tmp_path` SQLite databases and config files. The real
`%APPDATA%\\EAGLE` directory and Credential Manager are never accessed.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QMessageBox

from eagle.core.config import AIConfig, EagleConfig, MemoryConfig, load_config
from eagle.core.events import EventBus
from eagle.core.exceptions import MemoryDatabaseError
from eagle.core.logging import RedactingFilter, RedactingFormatter, sanitize_for_log
from eagle.main import register_default_tools
from eagle.services.ai_provider import AIOrchestrator, MockAIProvider
from eagle.services.command_router import CommandRouter
from eagle.services.continuous_listener import ContinuousListener
from eagle.services.memory import MemoryStore
from eagle.services.stt import MockSTTEngine
from eagle.services.tts import MockTTSEngine
from eagle.services.wake_word import MockWakeWordEngine
from eagle.tools.registry import ToolRegistry
from eagle.ui.main_window import MainWindow
from eagle.ui.settings_dialog import SettingsDialog

# Synthetic fake secrets for tests only (never real credentials).
_FAKE_SK = "sk-" + "z1Y2" * 7
_FAKE_GSK = "gsk_" + "w3V4" * 7
_FAKE_ANT = "sk-ant-" + "u5T6" * 7
_FAKE_AIZA = "AIza" + "Q" * 35
_FAKE_GH = "ghp_" + "9AbC" * 7
_FAKE_GH_PAT = "github_pat_" + "1234567890abcdefghij12"
_FAKE_SLACK = "xoxb-" + "9988776655-abcdef"
_FAKE_AWS = "AKIA" + "ABCDEF1234567890"
_FAKE_BEARER = "Bearer " + "jwtSecretToken1234567890.sig"


def _make_window_with_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[MainWindow, AIOrchestrator, MemoryStore, Path]:
    cfg_path = tmp_path / "config.json"
    mem_cfg = MemoryConfig(db_path=str(tmp_path / "eagle_memory.db"))
    cfg = EagleConfig(ai=AIConfig(provider="mock", model_name="mock-model"), memory=mem_cfg)
    store = MemoryStore(config=mem_cfg)
    bus = EventBus()
    reg = ToolRegistry()
    register_default_tools(reg, cfg, memory_store=store)
    orch = AIOrchestrator(
        config=cfg,
        tool_registry=reg,
        event_bus=bus,
        provider=MockAIProvider(),
        memory_store=store,
    )
    router = CommandRouter(config=cfg, tool_registry=reg, event_bus=bus, ai_orchestrator=orch)
    listener = ContinuousListener(
        config=cfg,
        event_bus=bus,
        wake_word_engine=MockWakeWordEngine(),
        stt_engine=MockSTTEngine(),
        tts_engine=MockTTSEngine(),
        command_router=router,
        ai_orchestrator=orch,
    )
    monkeypatch.setattr("eagle.ui.settings_dialog.get_credential", lambda _p: None)
    win = MainWindow(
        config=cfg,
        event_bus=bus,
        command_router=router,
        ai_orchestrator=orch,
        continuous_listener=listener,
        config_path=cfg_path,
    )
    return win, orch, store, cfg_path


def _cleanup_window(win: MainWindow, qapp: Any) -> None:
    win._ui_command_queue.join()
    qapp.processEvents()
    win.close()
    win.deleteLater()
    qapp.processEvents()


class TestLoggingSecurityHardening:
    """Verify RedactingFilter, RedactingFormatter, and tool-argument log sanitization."""

    @pytest.mark.parametrize(
        ("raw_text", "secret_fragment"),
        [
            (f"OpenAI {_FAKE_SK}", _FAKE_SK),
            (f"Groq {_FAKE_GSK}", _FAKE_GSK),
            (f"Anthropic {_FAKE_ANT}", _FAKE_ANT),
            (f"Google {_FAKE_AIZA}", _FAKE_AIZA),
            (f"GitHub {_FAKE_GH}", _FAKE_GH),
            (f"GitHubPAT {_FAKE_GH_PAT}", _FAKE_GH_PAT),
            (f"Slack {_FAKE_SLACK}", _FAKE_SLACK),
            (f"AWS {_FAKE_AWS}", _FAKE_AWS),
            ("-----BEGIN RSA PRIVATE KEY-----\nSECRETBODY\n-----END RSA PRIVATE KEY-----", "SECRETBODY"),
            ("api_key=1234567890abcdef1234", "1234567890abcdef1234"),
            ("token=abcdef1234567890abcd", "abcdef1234567890abcd"),
            (_FAKE_BEARER, "jwtSecretToken1234567890.sig"),
            ("password=MyPlainPassword99", "MyPlainPassword99"),
            ("passwd=AnotherPassword88", "AnotherPassword88"),
            ("pwd=ShortPwd77", "ShortPwd77"),
            ("passphrase=CorrectHorseBattery", "CorrectHorseBattery"),
            ("secret=TopSecretValue42", "TopSecretValue42"),
            ("client_secret=OAuthSecret9876", "OAuthSecret9876"),
            ("access_key=AccessKeyValue555", "AccessKeyValue555"),
            ("private_key=PrivKeyValue666", "PrivKeyValue666"),
            ("my password is Hunter2Password", "Hunter2Password"),
        ],
    )
    def test_redacts_all_secret_patterns_in_logs_and_tracebacks(
        self, raw_text: str, secret_fragment: str
    ) -> None:
        # Direct redaction
        assert secret_fragment not in RedactingFilter.redact(raw_text)

        # LogRecord filter on message and args
        redactor = RedactingFilter()
        rec = logging.LogRecord("eagle.test", logging.INFO, __file__, 1, "msg: %s", (raw_text,), None)
        redactor.filter(rec)
        assert secret_fragment not in str(rec.args)

        # Formatted traceback via RedactingFormatter
        formatter = RedactingFormatter("%(levelname)s %(message)s")
        try:
            raise RuntimeError(raw_text)
        except RuntimeError:
            exc_info = sys.exc_info()
            tb_rec = logging.LogRecord(
                "eagle.test", logging.ERROR, __file__, 1, "boom", (), exc_info
            )
            rendered = formatter.format(tb_rec)
        assert secret_fragment not in rendered

    def test_sanitize_for_log_masks_sensitive_dict_keys_even_when_short(self) -> None:
        payload = {
            "query": f"find {_FAKE_GSK}",
            "password": "abc",
            "nested": {"token": "xyz", "normal": "hello"},
            "items": [{"client_secret": "1234", "safe": "ok"}],
        }
        cleaned = sanitize_for_log(payload)
        assert isinstance(cleaned, dict)
        assert _FAKE_GSK not in str(cleaned["query"])
        assert cleaned["password"] == "[REDACTED]"
        assert cleaned["nested"] == {"token": "[REDACTED]", "normal": "hello"}
        assert cleaned["items"] == [{"client_secret": "[REDACTED]", "safe": "ok"}]

    def test_tool_registry_does_not_log_raw_secrets(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        store = MemoryStore(db_path=tmp_path / "m.db")
        cfg = EagleConfig(ai=AIConfig(provider="mock"), memory=MemoryConfig(db_path=str(tmp_path / "m.db")))
        reg = ToolRegistry()
        register_default_tools(reg, cfg, memory_store=store)

        with caplog.at_level(logging.INFO, logger="eagle.tools.registry"):
            reg.execute(
                "remember_memory",
                {
                    "content": f"my password=SuperLoggedSecret99 and {_FAKE_SK}",
                    "user_explicitly_requested": True,
                },
            )
        assert "SuperLoggedSecret99" not in caplog.text
        assert _FAKE_SK not in caplog.text


class TestUnifiedNewSessionControls:
    """Verify Ctrl+L and input-bar clear both call _start_new_session cleanly."""

    def test_ctrl_l_and_input_bar_clear_start_new_sessions_preserving_data(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qapp: Any
    ) -> None:
        win, orch, store, _ = _make_window_with_memory(tmp_path, monkeypatch)
        try:
            mem = store.add_memory("Favorite language is Python", category="preference", source="user_ui")

            # Turn 1
            win._on_user_input("Hello session one")
            win._ui_command_queue.join()
            qapp.processEvents()
            sid1 = orch.active_session_id
            assert sid1 is not None
            assert sid1[:8] in win._session_label.text()

            # Trigger Ctrl+L action directly
            ctrl_l_actions = [a for a in win.actions() if a.shortcut().toString() == "Ctrl+L"]
            assert len(ctrl_l_actions) == 1
            ctrl_l_actions[0].trigger()
            qapp.processEvents()

            sid2 = orch.active_session_id
            assert sid2 is not None and sid2 != sid1
            assert sid2[:8] in win._session_label.text()
            assert len(orch.conversation.get_messages()) == 1
            # Previous session and personal memory preserved
            assert len(store.get_session_messages(sid1)) == 2
            assert store.get_memory(mem.id) is not None

            # Turn 2 then clear via input bar signal
            win._on_user_input("Hello session two")
            win._ui_command_queue.join()
            qapp.processEvents()
            win.input_bar.clear_requested.emit()
            qapp.processEvents()

            sid3 = orch.active_session_id
            assert sid3 is not None and sid3 not in (sid1, sid2)
            assert len(store.get_session_messages(sid2)) == 2
            assert len(store.list_sessions()) == 3
            assert len(store.list_memories()) == 1
        finally:
            _cleanup_window(win, qapp)

    def test_start_new_session_db_error_is_visible_and_preserves_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qapp: Any
    ) -> None:
        win, orch, store, _ = _make_window_with_memory(tmp_path, monkeypatch)
        try:
            win._on_user_input("Keep this visible")
            win._ui_command_queue.join()
            qapp.processEvents()
            before_count = win.feed_widget._layout.count()
            old_sid = orch.active_session_id

            with patch.object(
                orch, "start_new_session", side_effect=MemoryDatabaseError("Disk read-only")
            ):
                win._start_new_session()
            qapp.processEvents()

            # Did NOT clear the feed silently and kept old session ID
            assert win.feed_widget._layout.count() == before_count + 1
            assert orch.active_session_id == old_sid
        finally:
            _cleanup_window(win, qapp)

    def test_settings_saved_reconfigure_preserves_active_context(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qapp: Any
    ) -> None:
        win, orch, store, _ = _make_window_with_memory(tmp_path, monkeypatch)
        try:
            win._on_user_input("Remember context turn")
            win._ui_command_queue.join()
            qapp.processEvents()
            sid = orch.active_session_id
            assert sid is not None

            updated_cfg = win.config.model_copy(deep=True)
            updated_cfg.memory.share_with_cloud = False
            updated_cfg.ai.provider = "mock"
            win._on_settings_saved(updated_cfg)
            qapp.processEvents()

            assert orch.active_session_id == sid
            assert any(
                "Remember context turn" in (m.content or "")
                for m in orch.conversation.get_messages()
            )
            assert orch.config.memory.share_with_cloud is False
        finally:
            _cleanup_window(win, qapp)


class TestMemoryAndPrivacySettingsUI:
    """Verify SettingsDialog Memory & Privacy settings, memory CRUD, and history viewer."""

    def test_memory_settings_load_and_save_preserving_provider_settings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qapp: Any
    ) -> None:
        monkeypatch.setattr("eagle.ui.settings_dialog.get_credential", lambda _p: None)
        cfg_path = tmp_path / "config.json"
        mem_cfg = MemoryConfig(
            enabled=True,
            persist_conversation_history=True,
            share_with_cloud=True,
            max_injected_memories=10,
            db_path=str(tmp_path / "custom_mem.db"),
        )
        cfg = EagleConfig(
            ai=AIConfig(provider="groq", model_name="openai/gpt-oss-20b"),
            memory=mem_cfg,
        )
        store = MemoryStore(config=mem_cfg)
        dialog = SettingsDialog(config=cfg, config_path=cfg_path, memory_store=store)
        try:
            assert dialog._mem_enabled.isChecked() is True
            assert dialog._mem_persist_history.isChecked() is True
            assert dialog._mem_share_cloud.isChecked() is True
            assert dialog._mem_max_injected.value() == 10
            assert dialog._mem_db_path.isReadOnly() is True
            assert str(store.db_path) == dialog._mem_db_path.text()

            # Modify only memory settings and save
            dialog._mem_share_cloud.setChecked(False)
            dialog._mem_persist_history.setChecked(False)
            dialog._mem_max_injected.setValue(5)
            dialog._save_settings()

            reloaded = load_config(cfg_path)
            assert reloaded.memory.share_with_cloud is False
            assert reloaded.memory.persist_conversation_history is False
            assert reloaded.memory.max_injected_memories == 5
            # Provider settings remain intact
            assert reloaded.ai.provider == "groq"
            assert reloaded.ai.model_name == "openai/gpt-oss-20b"
        finally:
            dialog.close()
            dialog.deleteLater()
            qapp.processEvents()

    def test_memory_crud_secret_rejection_and_delete_all_confirmation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qapp: Any
    ) -> None:
        monkeypatch.setattr("eagle.ui.settings_dialog.get_credential", lambda _p: None)
        cfg_path = tmp_path / "config.json"
        store = MemoryStore(db_path=tmp_path / "mem.db")
        sess = store.create_session("Keep this chat")
        store.add_message(sess.id, "user", "Do not delete me")
        cfg = EagleConfig(
            ai=AIConfig(provider="mock"),
            memory=MemoryConfig(db_path=str(store.db_path)),
        )
        dialog = SettingsDialog(config=cfg, config_path=cfg_path, memory_store=store)
        try:
            # 1. Add valid memory via dialog
            fake_editor = MagicMock()
            fake_editor.exec.return_value = QDialog.DialogCode.Accepted
            fake_editor.values.return_value = ("preference", "editor", "Uses VS Code")
            with patch("eagle.ui.settings_dialog._MemoryEntryDialog", return_value=fake_editor):
                dialog._on_add_memory()
            assert dialog._memories_table.rowCount() == 1
            mems = store.list_memories()
            assert len(mems) == 1 and mems[0].content == "Uses VS Code"

            # 2. Secret rejection displays warning without echoing secret
            secret_editor = MagicMock()
            secret_editor.exec.return_value = QDialog.DialogCode.Accepted
            secret_editor.values.return_value = ("fact", "leak", f"token={_FAKE_SK}")
            with (
                patch("eagle.ui.settings_dialog._MemoryEntryDialog", return_value=secret_editor),
                patch.object(QMessageBox, "warning") as mock_warn,
            ):
                dialog._on_add_memory()
            mock_warn.assert_called_once()
            assert _FAKE_SK not in str(mock_warn.call_args)
            assert len(store.list_memories()) == 1

            # 3. Edit selected memory
            dialog._memories_table.selectRow(0)
            edit_editor = MagicMock()
            edit_editor.exec.return_value = QDialog.DialogCode.Accepted
            edit_editor.values.return_value = ("preference", "editor", "Uses Neovim")
            with patch("eagle.ui.settings_dialog._MemoryEntryDialog", return_value=edit_editor):
                dialog._on_edit_memory()
            assert store.list_memories()[0].content == "Uses Neovim"

            # 4. Delete All cancelled preserves everything
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
                dialog._on_delete_all_memories()
            assert len(store.list_memories()) == 1

            # 5. Delete All confirmed deletes memories ONLY, preserves history
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                dialog._on_delete_all_memories()
            assert store.list_memories() == []
            assert dialog._memories_table.rowCount() == 0
            assert len(store.get_session_messages(sess.id)) == 1
        finally:
            dialog.close()
            dialog.deleteLater()
            qapp.processEvents()

    def test_history_readonly_viewer_and_clear_confirmation_isolation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qapp: Any
    ) -> None:
        monkeypatch.setattr("eagle.ui.settings_dialog.get_credential", lambda _p: None)
        cfg_path = tmp_path / "config.json"
        mem_cfg = MemoryConfig(db_path=str(tmp_path / "mem.db"))
        store = MemoryStore(config=mem_cfg)
        mem = store.add_memory("Lives in India", category="fact", source="user_ui")
        cfg = EagleConfig(ai=AIConfig(provider="mock"), memory=mem_cfg)
        orch = AIOrchestrator(config=cfg, provider=MockAIProvider(), memory_store=store)
        orch.process_query("Old turn", origin="text")
        old_sid = orch.active_session_id
        assert old_sid is not None
        new_sid = orch.start_new_session("Current Chat")
        assert new_sid is not None
        orch.process_query("Current turn", origin="text")

        dialog = SettingsDialog(
            config=cfg,
            config_path=cfg_path,
            memory_store=store,
            ai_orchestrator=orch,
        )
        try:
            assert dialog._history_table.rowCount() == 2
            # Select old session and inspect read-only
            old_row = next(
                r
                for r in range(dialog._history_table.rowCount())
                if (item := dialog._history_table.item(r, 0)) is not None
                and item.data(Qt.ItemDataRole.UserRole) == old_sid
            )
            dialog._history_table.selectRow(old_row)
            with patch("eagle.ui.settings_dialog._ConversationViewerDialog") as mock_viewer_cls:
                mock_viewer_cls.return_value.exec.return_value = QDialog.DialogCode.Accepted
                dialog._on_view_session()
            mock_viewer_cls.assert_called_once()
            # Active session completely unchanged after viewing old session
            assert orch.active_session_id == new_sid
            assert "Old turn" in mock_viewer_cls.call_args.kwargs["messages_text"]

            # Cancel clear history preserves both sessions and memory
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
                dialog._on_clear_conversation_history()
            assert len(store.list_sessions()) == 2
            assert orch.active_session_id == new_sid

            # Confirm clear history deletes sessions only, resets active context, keeps memory
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                dialog._on_clear_conversation_history()
            assert store.list_sessions() == []
            assert orch.active_session_id is None
            assert len(orch.conversation.get_messages()) == 1
            persisted_mem = store.get_memory(mem.id)
            assert persisted_mem is not None and persisted_mem.content == "Lives in India"
        finally:
            dialog.close()
            dialog.deleteLater()
            qapp.processEvents()

    def test_database_error_in_settings_ui_is_visible(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qapp: Any
    ) -> None:
        monkeypatch.setattr("eagle.ui.settings_dialog.get_credential", lambda _p: None)
        store = MemoryStore(db_path=tmp_path / "mem.db")
        cfg = EagleConfig(ai=AIConfig(provider="mock"), memory=MemoryConfig(db_path=str(store.db_path)))
        dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json", memory_store=store)
        try:
            with (
                patch.object(
                    store, "delete_all_memories", side_effect=MemoryDatabaseError("SQLite locked")
                ),
                patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
                patch.object(QMessageBox, "warning") as mock_warn,
            ):
                dialog._on_delete_all_memories()
            mock_warn.assert_called_once()
            assert "SQLite locked" in str(mock_warn.call_args)
        finally:
            dialog.close()
            dialog.deleteLater()
            qapp.processEvents()
