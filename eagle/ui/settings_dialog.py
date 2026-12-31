"""Settings and preferences dialog for EAGLE configuration management."""

import threading
from enum import Enum
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from eagle.core.config import EagleConfig, save_config
from eagle.core.credentials import (
    CredentialVerificationError,
    delete_credential,
    get_credential,
    has_credential,
    store_credential,
)
from eagle.core.exceptions import MemoryDatabaseError, SecretStorageError
from eagle.core.logging import get_logger
from eagle.core.paths import get_default_config_path
from eagle.services.memory import (
    ConversationSession,
    MemoryStore,
    PersonalMemory,
    resolve_memory_db_path,
)
from eagle.ui.theme import PALETTE

logger = get_logger("ui.settings")


class CredentialState(Enum):
    """Explicit lifecycle states for provider credentials."""

    UNCHANGED = "unchanged"
    NEW_KEY_ENTERED = "new_key_entered"
    REPLACEMENT_PENDING = "replacement_pending"
    DELETE_PENDING = "delete_pending"
    NO_EXISTING_KEY = "no_existing_key"


class _MemoryEntryDialog(QDialog):
    """Modal editor dialog for explicitly adding or updating a personal memory entry."""

    def __init__(
        self,
        existing: PersonalMemory | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit Personal Memory" if existing else "Add Personal Memory")
        self.resize(440, 260)
        self.setModal(True)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        note = QLabel(
            "Memories are stored explicitly for future personalization. "
            "Do NOT enter passwords, API keys, or tokens — secrets are rejected."
        )
        note.setWordWrap(True)
        note.setStyleSheet(f"color: {PALETTE.TEXT_SECONDARY}; font-size: 11px;")
        layout.addWidget(note)

        self.category_combo = QComboBox()
        self.category_combo.addItems(["preference", "fact", "instruction", "general"])
        if existing:
            idx = self.category_combo.findText(existing.category)
            if idx >= 0:
                self.category_combo.setCurrentIndex(idx)
        form.addRow("Category:", self.category_combo)

        self.key_edit = QLineEdit(existing.memory_key or "" if existing else "")
        self.key_edit.setPlaceholderText("Optional key (e.g. favorite_editor)")
        form.addRow("Key:", self.key_edit)

        self.content_edit = QPlainTextEdit(existing.content if existing else "")
        self.content_edit.setPlaceholderText("Enter the explicit fact or preference to remember...")
        form.addRow("Content:", self.content_edit)

        layout.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Save Memory")
        save_btn.setObjectName("PrimaryButton")
        save_btn.clicked.connect(self.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

    def values(self) -> tuple[str, str | None, str]:
        """Return (category, optional_key, content)."""
        raw_key = self.key_edit.text().strip()
        return (
            self.category_combo.currentText(),
            raw_key or None,
            self.content_edit.toPlainText().strip(),
        )


class _ConversationViewerDialog(QDialog):
    """Read-only viewer for inspecting an earlier persisted conversation session."""

    def __init__(
        self,
        session: ConversationSession,
        messages_text: str,
        is_active: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        badge = " (Active Session — Read-Only View)" if is_active else " (Read-Only View)"
        self.setWindowTitle(f"Conversation: {session.title}{badge}")
        self.resize(580, 440)
        self.setModal(True)

        layout = QVBoxLayout(self)
        meta = QLabel(
            f"Session ID: {session.id}\n"
            f"Provider/Model: {session.provider or '—'} / {session.model_name or '—'}\n"
            f"Created: {session.created_at}   |   Updated: {session.updated_at}"
        )
        meta.setStyleSheet(f"color: {PALETTE.TEXT_SECONDARY}; font-size: 11px;")
        meta.setWordWrap(True)
        layout.addWidget(meta)

        viewer = QPlainTextEdit()
        viewer.setReadOnly(True)
        viewer.setPlainText(messages_text)
        layout.addWidget(viewer, stretch=1)

        notice = QLabel("Read-only inspection: viewing this conversation does not change your active session.")
        notice.setStyleSheet(f"color: {PALETTE.TEXT_SECONDARY}; font-size: 11px;")
        layout.addWidget(notice)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)


class SettingsDialog(QDialog):
    """Modal configuration dialog allowing user customization across all EAGLE subsystems."""

    settings_saved = Signal(object)  # Emits updated EagleConfig
    sig_health_check_done = Signal(bool, str)  # (healthy, status_message)

    def __init__(
        self,
        config: EagleConfig,
        config_path: Path | str | None = None,
        memory_store: MemoryStore | None = None,
        ai_orchestrator: Any | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.config_path = config_path
        self.memory_store = memory_store
        self.ai_orchestrator = ai_orchestrator
        self._health_thread: threading.Thread | None = None
        self._is_closing = False
        self.sig_health_check_done.connect(self._on_health_check_done)

        # Credential management tracking (per-provider state machine)
        self._cred_states: dict[str, CredentialState] = {}
        self._staged_keys: dict[str, str] = {}
        self._original_keys: dict[str, str | None] = {}
        for p in ("openai", "groq", "ollama"):
            key = get_credential(p)
            if not key and p == self.config.ai.provider.lower() and self.config.ai.api_key:
                key = self.config.ai.api_key
            self._original_keys[p] = key
            if key:
                self._cred_states[p] = CredentialState.UNCHANGED
            else:
                self._cred_states[p] = CredentialState.NO_EXISTING_KEY

        self.setWindowTitle("EAGLE — Settings & Preferences")
        self.resize(720, 590)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        # Tab Widget
        self._tabs = QTabWidget()
        layout.addWidget(self._tabs)

        self._init_voice_tab()
        self._init_ai_tab()
        self._init_memory_tab()
        self._init_security_tab()
        self._init_ui_tab()

        # Dialog Buttons (Save / Cancel)
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()

        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(self._cancel_btn)

        self._save_btn = QPushButton("Save Preferences")
        self._save_btn.setObjectName("PrimaryButton")
        self._save_btn.clicked.connect(self._save_settings)
        btn_layout.addWidget(self._save_btn)

        layout.addLayout(btn_layout)

    @property
    def _staged_deletions(self) -> set[str]:
        """Backwards-compatible view of providers with pending deletion."""
        return {p for p, s in self._cred_states.items() if s == CredentialState.DELETE_PENDING}

    def _init_voice_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(14)

        # Wake word group
        ww_group = QGroupBox("Wake-Word Detection")
        ww_layout = QFormLayout(ww_group)
        ww_layout.setSpacing(10)

        self._ww_enabled = QCheckBox("Enable Continuous Wake-Word Detection")
        self._ww_enabled.setChecked(self.config.audio.wake_word_enabled)
        ww_layout.addRow(self._ww_enabled)

        self._ww_phrase = QLineEdit(self.config.audio.wake_word_phrase)
        ww_layout.addRow("Wake Phrase:", self._ww_phrase)

        self._ww_engine = QComboBox()
        self._ww_engine.addItems(["local_stt", "openwakeword", "mock"])
        idx = self._ww_engine.findText(self.config.audio.wake_word_engine)
        if idx >= 0:
            self._ww_engine.setCurrentIndex(idx)
        ww_layout.addRow("Wake Engine:", self._ww_engine)

        self._ww_sens = QSlider(Qt.Orientation.Horizontal)
        self._ww_sens.setRange(10, 95)
        self._ww_sens.setValue(int(self.config.audio.wake_word_sensitivity * 100))
        self._ww_sens_val = QLabel(f"{self.config.audio.wake_word_sensitivity:.2f}")
        self._ww_sens.valueChanged.connect(lambda v: self._ww_sens_val.setText(f"{v / 100.0:.2f}"))
        sens_row = QHBoxLayout()
        sens_row.addWidget(self._ww_sens)
        sens_row.addWidget(self._ww_sens_val)
        ww_layout.addRow("Sensitivity:", sens_row)

        layout.addWidget(ww_group)

        # TTS & Audio synthesis group
        tts_group = QGroupBox("Voice Output & Synthesis (TTS)")
        tts_layout = QFormLayout(tts_group)
        tts_layout.setSpacing(10)

        self._tts_voice_combo = QComboBox()
        self._tts_voice_combo.addItem("default", "default")
        try:
            from eagle.services.tts import create_tts_engine

            engine = create_tts_engine(self.config.audio)
            for v in engine.get_available_voices():
                vid = v.get("id", "")
                vname = v.get("name", vid)
                if vid and vid != "default":
                    self._tts_voice_combo.addItem(f"{vname}", vid)
        except Exception:
            pass

        # Select currently configured voice if present
        cur_voice = self.config.audio.tts_voice
        for i in range(self._tts_voice_combo.count()):
            if (
                self._tts_voice_combo.itemData(i) == cur_voice
                or self._tts_voice_combo.itemText(i) == cur_voice
            ):
                self._tts_voice_combo.setCurrentIndex(i)
                break
        tts_layout.addRow("Voice:", self._tts_voice_combo)

        self._tts_rate = QSlider(Qt.Orientation.Horizontal)
        self._tts_rate.setRange(100, 300)
        self._tts_rate.setValue(self.config.audio.tts_rate)
        self._tts_rate_val = QLabel(f"{self.config.audio.tts_rate} WPM")
        self._tts_rate.valueChanged.connect(lambda v: self._tts_rate_val.setText(f"{v} WPM"))
        rate_row = QHBoxLayout()
        rate_row.addWidget(self._tts_rate)
        rate_row.addWidget(self._tts_rate_val)
        tts_layout.addRow("Speech Rate:", rate_row)

        self._tts_volume = QSlider(Qt.Orientation.Horizontal)
        self._tts_volume.setRange(10, 100)
        self._tts_volume.setValue(int(self.config.audio.tts_volume * 100))
        self._tts_volume_val = QLabel(f"{int(self.config.audio.tts_volume * 100)}%")
        self._tts_volume.valueChanged.connect(lambda v: self._tts_volume_val.setText(f"{v}%"))
        vol_row = QHBoxLayout()
        vol_row.addWidget(self._tts_volume)
        vol_row.addWidget(self._tts_volume_val)
        tts_layout.addRow("Volume:", vol_row)

        layout.addWidget(tts_group)
        layout.addStretch()

        self._tabs.addTab(tab, "🎙️ Voice & Audio")

    def _init_ai_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(14)

        ai_group = QGroupBox("AI Reasoning & Cloud Intelligence")
        ai_layout = QFormLayout(ai_group)
        ai_layout.setSpacing(10)

        # Provider dropdown
        self._ai_provider = QComboBox()
        self._ai_provider.addItems(["openai", "groq", "ollama"])
        idx = self._ai_provider.findText(self.config.ai.provider.lower())
        if idx >= 0:
            self._ai_provider.setCurrentIndex(idx)
        else:
            self._ai_provider.setCurrentIndex(0)
        ai_layout.addRow("AI Provider:", self._ai_provider)

        # Model name input
        self._ai_model = QLineEdit(self.config.ai.model_name)
        self._ai_model.setPlaceholderText("gpt-4o-mini, openai/gpt-oss-20b, qwen/qwen3.8-27b, etc.")
        ai_layout.addRow("Model Name:", self._ai_model)

        # Base URL input
        init_base_url = self.config.ai.base_url or (
            "https://api.openai.com/v1"
            if self.config.ai.provider.lower() == "openai"
            else (
                "https://api.groq.com/openai/v1"
                if self.config.ai.provider.lower() == "groq"
                else "http://localhost:11434/v1"
            )
        )
        self._ai_base_url = QLineEdit(init_base_url)
        self._ai_base_url.setPlaceholderText(
            "https://api.openai.com/v1, https://api.groq.com/openai/v1, or http://localhost:11434/v1"
        )
        ai_layout.addRow("Base URL:", self._ai_base_url)

        # API Key container with Show/Hide toggle, Delete button, and Credential Status
        key_container = QWidget()
        key_container_layout = QVBoxLayout(key_container)
        key_container_layout.setContentsMargins(0, 0, 0, 0)
        key_container_layout.setSpacing(4)

        key_row = QWidget()
        key_layout = QHBoxLayout(key_row)
        key_layout.setContentsMargins(0, 0, 0, 0)
        key_layout.setSpacing(6)

        self._ai_key = QLineEdit()
        self._ai_key.setEchoMode(QLineEdit.EchoMode.Password)
        key_layout.addWidget(self._ai_key, stretch=1)

        self._key_toggle_btn = QPushButton("👁️ Show")
        self._key_toggle_btn.setFixedWidth(75)

        def _toggle_key_visibility() -> None:
            if self._ai_key.echoMode() == QLineEdit.EchoMode.Password:
                self._ai_key.setEchoMode(QLineEdit.EchoMode.Normal)
                self._key_toggle_btn.setText("🔒 Hide")
            else:
                self._ai_key.setEchoMode(QLineEdit.EchoMode.Password)
                self._key_toggle_btn.setText("👁️ Show")

        self._key_toggle_btn.clicked.connect(_toggle_key_visibility)
        key_layout.addWidget(self._key_toggle_btn)

        self._key_delete_btn = QPushButton("🗑️ Delete API Key")
        self._key_delete_btn.setObjectName("DestructiveButton")
        self._key_delete_btn.setStyleSheet(
            f"QPushButton {{ background-color: {PALETTE.BG_CARD}; color: {PALETTE.ACCENT_RED}; border: 1px solid {PALETTE.BORDER_DEFAULT}; border-radius: 4px; padding: 4px 8px; font-size: 11px; }} "
            f"QPushButton:hover {{ background-color: #2D1414; border-color: {PALETTE.ACCENT_RED}; }} "
            f"QPushButton:disabled {{ color: {PALETTE.TEXT_MUTED}; border-color: transparent; }}"
        )
        self._key_delete_btn.clicked.connect(self._on_delete_key_clicked)
        key_layout.addWidget(self._key_delete_btn)
        key_container_layout.addWidget(key_row)

        self._cred_status_label = QLabel("No API Key")
        self._cred_status_label.setStyleSheet("font-size: 11px; font-weight: bold; color: #8892B0;")
        key_container_layout.addWidget(self._cred_status_label)

        ai_layout.addRow("API Key:", key_container)

        self._ai_key.textEdited.connect(self._on_key_text_edited)

        def _on_provider_changed(provider: str) -> None:
            p_lower = provider.lower()
            if p_lower == "openai":
                self._ai_base_url.setText("https://api.openai.com/v1")
                self._ai_base_url.setPlaceholderText("https://api.openai.com/v1")
                if not self._ai_model.text().strip() or self._ai_model.text().strip() in (
                    "qwen2.5:3b",
                    "llama3.2",
                    "llama-3.3-70b-versatile",
                    "openai/gpt-oss-20b",
                    "mock-model",
                ):
                    self._ai_model.setText("gpt-4o-mini")
                self._ai_offline_mode.setChecked(False)
            elif p_lower == "groq":
                self._ai_base_url.setText("https://api.groq.com/openai/v1")
                self._ai_base_url.setPlaceholderText("https://api.groq.com/openai/v1")
                if not self._ai_model.text().strip() or self._ai_model.text().strip() in (
                    "gpt-4o-mini",
                    "qwen2.5:3b",
                    "llama3.2",
                    "llama-3.3-70b-versatile",
                    "mock-model",
                ):
                    self._ai_model.setText("openai/gpt-oss-20b")
                self._ai_offline_mode.setChecked(False)
            elif p_lower == "ollama":
                self._ai_base_url.setText("http://localhost:11434/v1")
                self._ai_base_url.setPlaceholderText("http://localhost:11434/v1")
                if not self._ai_model.text().strip() or self._ai_model.text().strip() in (
                    "gpt-4o-mini",
                    "llama-3.3-70b-versatile",
                    "openai/gpt-oss-20b",
                    "mock-model",
                ):
                    self._ai_model.setText("qwen2.5:3b")

            self._update_credential_ui(p_lower)

        self._ai_provider.currentTextChanged.connect(_on_provider_changed)
        self._update_credential_ui(self.config.ai.provider)

        # Connection test button and feedback label
        test_container = QWidget()
        test_layout = QHBoxLayout(test_container)
        test_layout.setContentsMargins(0, 0, 0, 0)
        test_layout.setSpacing(10)

        self._test_conn_btn = QPushButton("🔌 Test Connection")
        self._test_conn_btn.clicked.connect(self._test_ai_connection)
        test_layout.addWidget(self._test_conn_btn)

        self._conn_status_label = QLabel("Not tested")
        self._conn_status_label.setStyleSheet("font-size: 11px; color: #8892B0;")
        test_layout.addWidget(self._conn_status_label, stretch=1)
        ai_layout.addRow("Connection:", test_container)

        self._ai_offline_mode = QCheckBox("Strict Offline Mode (prohibit all external cloud calls)")
        self._ai_offline_mode.setChecked(self.config.ai.offline_mode)
        ai_layout.addRow(self._ai_offline_mode)

        self._ai_max_turns = QSpinBox()
        self._ai_max_turns.setRange(2, 50)
        self._ai_max_turns.setValue(self.config.ai.max_conversation_turns)
        ai_layout.addRow("Max Turns:", self._ai_max_turns)

        self._ai_max_tools = QSpinBox()
        self._ai_max_tools.setRange(1, 10)
        self._ai_max_tools.setValue(self.config.ai.max_tool_iterations)
        ai_layout.addRow("Max Tool Loops:", self._ai_max_tools)

        layout.addWidget(ai_group)
        layout.addStretch()

        self._tabs.addTab(tab, "🧠 AI Reasoning")

    def _update_credential_ui(self, provider: str) -> None:
        """Update the credential UI elements based on the selected provider and state machine."""
        p = provider.lower().strip()
        if p == "ollama":
            self._ai_key.clear()
            self._ai_key.setPlaceholderText("Optional for local Ollama")
            self._cred_status_label.setText("Local (No key required)")
            self._cred_status_label.setStyleSheet("font-size: 11px; font-weight: bold; color: #8892B0;")
            self._key_delete_btn.setEnabled(False)
            return

        state = self._cred_states.get(p, CredentialState.NO_EXISTING_KEY)

        if state == CredentialState.DELETE_PENDING:
            self._ai_key.clear()
            self._ai_key.setPlaceholderText(f"Enter {p.capitalize()} API key...")
            self._cred_status_label.setText("🗑️ Key deleted")
            self._cred_status_label.setStyleSheet("font-size: 11px; font-weight: bold; color: #E06C75;")
            self._key_delete_btn.setEnabled(False)
        elif state == CredentialState.REPLACEMENT_PENDING:
            staged = self._staged_keys.get(p, "")
            self._ai_key.setText(staged)
            self._ai_key.setPlaceholderText(f"Enter {p.capitalize()} API key...")
            self._cred_status_label.setText("✏️ Key replacement pending (Key updated)")
            self._cred_status_label.setStyleSheet("font-size: 11px; font-weight: bold; color: #61AFEF;")
            self._key_delete_btn.setEnabled(True)
        elif state == CredentialState.NEW_KEY_ENTERED:
            staged = self._staged_keys.get(p, "")
            self._ai_key.setText(staged)
            self._ai_key.setPlaceholderText(f"Enter {p.capitalize()} API key...")
            self._cred_status_label.setText("✏️ Key updated (new key entered)")
            self._cred_status_label.setStyleSheet("font-size: 11px; font-weight: bold; color: #61AFEF;")
            self._key_delete_btn.setEnabled(True)
        elif state == CredentialState.UNCHANGED:
            # Preserved existing credential; keep secret out of the UI
            self._ai_key.clear()
            self._ai_key.setPlaceholderText("•••••••• (saved — enter new key to replace)")
            self._cred_status_label.setText("🔒 Key saved")
            self._cred_status_label.setStyleSheet("font-size: 11px; font-weight: bold; color: #98C379;")
            self._key_delete_btn.setEnabled(True)
        else:  # NO_EXISTING_KEY
            self._ai_key.clear()
            self._ai_key.setPlaceholderText(f"Enter {p.capitalize()} API key...")
            self._cred_status_label.setText("⚠️ No API Key")
            self._cred_status_label.setStyleSheet("font-size: 11px; font-weight: bold; color: #E5C07B;")
            self._key_delete_btn.setEnabled(False)

    def _on_key_text_edited(self, text: str) -> None:
        """Handle user typing in the API key field."""
        p = self._ai_provider.currentText().lower().strip()
        if p == "ollama":
            return
        cleaned = text.strip()
        if cleaned:
            self._staged_keys[p] = cleaned
            if self._original_keys.get(p):
                self._cred_states[p] = CredentialState.REPLACEMENT_PENDING
                self._cred_status_label.setText("✏️ Key replacement pending (Key updated)")
            else:
                self._cred_states[p] = CredentialState.NEW_KEY_ENTERED
                self._cred_status_label.setText("✏️ Key updated (new key entered)")
            self._cred_status_label.setStyleSheet("font-size: 11px; font-weight: bold; color: #61AFEF;")
            self._key_delete_btn.setEnabled(True)
        else:
            self._staged_keys.pop(p, None)
            # RULE 2: If the API key field is empty and the user has NOT clicked Delete API Key:
            # PRESERVE THE EXISTING CREDENTIAL.
            if self._cred_states.get(p) == CredentialState.DELETE_PENDING:
                self._cred_status_label.setText("🗑️ Key deleted")
                self._cred_status_label.setStyleSheet("font-size: 11px; font-weight: bold; color: #E06C75;")
                self._key_delete_btn.setEnabled(False)
            elif self._original_keys.get(p):
                self._cred_states[p] = CredentialState.UNCHANGED
                self._cred_status_label.setText("🔒 Key saved")
                self._cred_status_label.setStyleSheet("font-size: 11px; font-weight: bold; color: #98C379;")
                self._key_delete_btn.setEnabled(True)
            else:
                self._cred_states[p] = CredentialState.NO_EXISTING_KEY
                self._cred_status_label.setText("⚠️ No API Key")
                self._cred_status_label.setStyleSheet("font-size: 11px; font-weight: bold; color: #E5C07B;")
                self._key_delete_btn.setEnabled(False)

    def _on_delete_key_clicked(self) -> None:
        """Handle deletion of the API key for the currently selected provider."""
        provider = self._ai_provider.currentText().strip()
        p = provider.lower()
        if p == "ollama":
            return

        reply = QMessageBox.question(
            self,
            "Delete API Key",
            f"Are you sure you want to delete the saved API key for {provider}?\n\n"
            "This will remove the credential from Windows Credential Manager when settings are saved.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if reply == QMessageBox.StandardButton.Yes:
            # RULE 3: Only an explicit, confirmed Delete API Key action may set DELETE_PENDING.
            self._cred_states[p] = CredentialState.DELETE_PENDING
            self._staged_keys.pop(p, None)
            self._ai_key.clear()
            self._ai_key.setPlaceholderText(f"Enter {provider} API key...")
            self._cred_status_label.setText("🗑️ Key deleted")
            self._cred_status_label.setStyleSheet("font-size: 11px; font-weight: bold; color: #E06C75;")
            self._key_delete_btn.setEnabled(False)
        # RULE 4: If user clicks Cancel: preserve existing credential, do not modify state

    def _on_health_check_done(self, healthy: bool, msg: str) -> None:
        """Update connection test feedback safely on the Qt main thread."""
        if self._is_closing:
            return
        if healthy:
            self._conn_status_label.setText(f"✅ {msg}")
            self._conn_status_label.setStyleSheet("font-size: 11px; color: #98C379;")
        else:
            self._conn_status_label.setText(f"❌ {msg}")
            self._conn_status_label.setStyleSheet("font-size: 11px; color: #E06C75;")
        self._test_conn_btn.setEnabled(True)

    def _stop_health_check_thread(self) -> None:
        """Mark dialog as closing and briefly wait for any active health check thread."""
        self._is_closing = True
        thread = self._health_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.5)

    def accept(self) -> None:
        self._stop_health_check_thread()
        super().accept()

    def reject(self) -> None:
        self._stop_health_check_thread()
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._stop_health_check_thread()
        super().closeEvent(event)

    def _test_ai_connection(self) -> None:
        """Perform a non-blocking live health check on the configured AI provider."""
        from eagle.core.config import AIConfig, EagleConfig
        from eagle.services.ai_provider import get_ai_provider

        if self._health_thread is not None and self._health_thread.is_alive():
            return

        provider_name = self._ai_provider.currentText().strip().lower()
        model_name = self._ai_model.text().strip() or "gpt-4o-mini"
        base_url = self._ai_base_url.text().strip() or None
        offline = self._ai_offline_mode.isChecked()

        api_key: str | None = self._ai_key.text().strip()
        if not api_key:
            state = self._cred_states.get(provider_name, CredentialState.NO_EXISTING_KEY)
            if state in (CredentialState.NEW_KEY_ENTERED, CredentialState.REPLACEMENT_PENDING):
                api_key = self._staged_keys.get(provider_name)
            elif state != CredentialState.DELETE_PENDING:
                api_key = self._original_keys.get(provider_name) or get_credential(provider_name)

        self._test_conn_btn.setEnabled(False)
        self._conn_status_label.setText("Testing connection...")
        self._conn_status_label.setStyleSheet("font-size: 11px; color: #E5C07B;")

        temp_cfg = EagleConfig(
            ai=AIConfig(
                provider=provider_name,
                model_name=model_name,
                base_url=base_url,
                api_key=api_key or None,
                offline_mode=offline,
            )
        )

        def _worker() -> None:
            try:
                prov = get_ai_provider(temp_cfg)
                healthy, msg = prov.check_health()
            except Exception as exc:
                healthy, msg = False, f"Error: {exc}"
            if self._is_closing:
                return
            try:
                self.sig_health_check_done.emit(bool(healthy), str(msg))
            except RuntimeError:
                pass

        self._health_thread = threading.Thread(
            target=_worker,
            name="EAGLE-SettingsHealthCheck",
            daemon=True,
        )
        self._health_thread.start()

    def _init_memory_tab(self) -> None:
        tab = QWidget()
        outer_layout = QVBoxLayout(tab)
        outer_layout.setContentsMargins(12, 12, 12, 12)
        outer_layout.setSpacing(10)

        self._memory_subtabs = QTabWidget()
        outer_layout.addWidget(self._memory_subtabs)

        # ── Sub-tab 1: Privacy Settings ──
        privacy_tab = QWidget()
        p_layout = QVBoxLayout(privacy_tab)
        p_layout.setContentsMargins(12, 12, 12, 12)
        p_layout.setSpacing(12)

        mem_group = QGroupBox("Persistent Memory & History Privacy")
        mem_form = QFormLayout(mem_group)
        mem_form.setSpacing(10)

        self._mem_enabled = QCheckBox("Enable personal memory and conversation persistence")
        self._mem_enabled.setChecked(self.config.memory.enabled)
        mem_form.addRow(self._mem_enabled)

        self._mem_persist_history = QCheckBox("Persist conversation history across restarts")
        self._mem_persist_history.setChecked(self.config.memory.persist_conversation_history)
        mem_form.addRow(self._mem_persist_history)

        self._mem_share_cloud = QCheckBox(
            "Share approved personal memories with cloud AI providers"
        )
        self._mem_share_cloud.setChecked(self.config.memory.share_with_cloud)
        mem_form.addRow(self._mem_share_cloud)

        cloud_note = QLabel(
            "Controls whether explicitly saved personal memories are included as untrusted "
            "reference data in prompts sent to remote AI providers (e.g. Groq, OpenAI). "
            "When unchecked, memories stay strictly local and are never sent to cloud APIs."
        )
        cloud_note.setWordWrap(True)
        cloud_note.setStyleSheet(f"color: {PALETTE.TEXT_SECONDARY}; font-size: 11px;")
        mem_form.addRow(cloud_note)

        self._mem_max_injected = QSpinBox()
        self._mem_max_injected.setRange(0, 50)
        self._mem_max_injected.setValue(self.config.memory.max_injected_memories)
        mem_form.addRow("Max Injected Memories:", self._mem_max_injected)

        resolved_db = (
            self.memory_store.db_path
            if self.memory_store is not None
            else resolve_memory_db_path(self.config.memory, config_path=self.config_path)
        )
        self._mem_db_path = QLineEdit(str(resolved_db))
        self._mem_db_path.setReadOnly(True)
        self._mem_db_path.setToolTip("Local SQLite database location (read-only).")
        mem_form.addRow("Database Path:", self._mem_db_path)

        p_layout.addWidget(mem_group)
        p_layout.addStretch()
        self._memory_subtabs.addTab(privacy_tab, "Privacy Settings")

        # ── Sub-tab 2: Personal Memories ──
        memories_tab = QWidget()
        m_layout = QVBoxLayout(memories_tab)
        m_layout.setContentsMargins(12, 12, 12, 12)
        m_layout.setSpacing(8)

        m_note = QLabel(
            "Only explicitly saved information appears here — EAGLE never saves personal facts "
            "automatically from chat. Passwords, API keys, and tokens are rejected."
        )
        m_note.setWordWrap(True)
        m_note.setStyleSheet(f"color: {PALETTE.TEXT_SECONDARY}; font-size: 11px;")
        m_layout.addWidget(m_note)

        self._memories_table = QTableWidget(0, 5)
        self._memories_table.setHorizontalHeaderLabels(
            ["ID", "Category", "Key", "Content", "Last Updated"]
        )
        self._memories_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._memories_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._memories_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        mem_header = self._memories_table.horizontalHeader()
        mem_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        mem_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        mem_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        mem_header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        mem_header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        m_layout.addWidget(self._memories_table, stretch=1)

        m_btns = QHBoxLayout()
        self._add_mem_btn = QPushButton("Add Memory")
        self._add_mem_btn.clicked.connect(self._on_add_memory)
        self._edit_mem_btn = QPushButton("Edit Selected")
        self._edit_mem_btn.clicked.connect(self._on_edit_memory)
        self._del_mem_btn = QPushButton("Delete Selected")
        self._del_mem_btn.clicked.connect(self._on_delete_memory)
        self._del_all_mem_btn = QPushButton("Delete All Memories")
        self._del_all_mem_btn.setStyleSheet("color: #EF4444;")
        self._del_all_mem_btn.clicked.connect(self._on_delete_all_memories)
        m_btns.addWidget(self._add_mem_btn)
        m_btns.addWidget(self._edit_mem_btn)
        m_btns.addWidget(self._del_mem_btn)
        m_btns.addStretch()
        m_btns.addWidget(self._del_all_mem_btn)
        m_layout.addLayout(m_btns)

        self._memory_subtabs.addTab(memories_tab, "Personal Memories")

        # ── Sub-tab 3: Conversation History ──
        history_tab = QWidget()
        h_layout = QVBoxLayout(history_tab)
        h_layout.setContentsMargins(12, 12, 12, 12)
        h_layout.setSpacing(8)

        h_note = QLabel(
            "Inspect saved conversations in read-only mode. Viewing an earlier session does not "
            "change your active session. Clearing history never deletes personal memories."
        )
        h_note.setWordWrap(True)
        h_note.setStyleSheet(f"color: {PALETTE.TEXT_SECONDARY}; font-size: 11px;")
        h_layout.addWidget(h_note)

        self._history_table = QTableWidget(0, 5)
        self._history_table.setHorizontalHeaderLabels(
            ["Session ID", "Title", "Provider / Model", "Created", "Updated"]
        )
        self._history_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._history_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._history_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        hist_header = self._history_table.horizontalHeader()
        hist_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hist_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hist_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hist_header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hist_header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        h_layout.addWidget(self._history_table, stretch=1)

        h_btns = QHBoxLayout()
        self._view_hist_btn = QPushButton("View Conversation")
        self._view_hist_btn.clicked.connect(self._on_view_session)
        self._refresh_hist_btn = QPushButton("Refresh")
        self._refresh_hist_btn.clicked.connect(self._refresh_history_table)
        self._clear_hist_btn = QPushButton("Clear Conversation History")
        self._clear_hist_btn.setStyleSheet("color: #EF4444;")
        self._clear_hist_btn.clicked.connect(self._on_clear_conversation_history)
        h_btns.addWidget(self._view_hist_btn)
        h_btns.addWidget(self._refresh_hist_btn)
        h_btns.addStretch()
        h_btns.addWidget(self._clear_hist_btn)
        h_layout.addLayout(h_btns)

        self._memory_subtabs.addTab(history_tab, "Conversation History")

        store_available = self.memory_store is not None
        for btn in (
            self._add_mem_btn,
            self._edit_mem_btn,
            self._del_mem_btn,
            self._del_all_mem_btn,
            self._view_hist_btn,
            self._refresh_hist_btn,
            self._clear_hist_btn,
        ):
            btn.setEnabled(store_available)

        if store_available:
            self._refresh_memories_table()
            self._refresh_history_table()

        self._tabs.addTab(tab, "🧠 Memory & Privacy")

    def _refresh_memories_table(self) -> None:
        self._memories_table.setRowCount(0)
        if self.memory_store is None:
            return
        try:
            memories = self.memory_store.list_memories()
        except Exception as exc:
            logger.error("Failed to list personal memories: %s", exc)
            QMessageBox.warning(
                self,
                "Database Error",
                f"Could not load personal memories: {exc}",
            )
            return

        self._memories_table.setRowCount(len(memories))
        for row_idx, mem in enumerate(memories):
            id_item = QTableWidgetItem(str(mem.id))
            id_item.setData(Qt.ItemDataRole.UserRole, mem.id)
            self._memories_table.setItem(row_idx, 0, id_item)
            self._memories_table.setItem(row_idx, 1, QTableWidgetItem(mem.category))
            self._memories_table.setItem(row_idx, 2, QTableWidgetItem(mem.memory_key or "—"))
            self._memories_table.setItem(row_idx, 3, QTableWidgetItem(mem.content))
            self._memories_table.setItem(row_idx, 4, QTableWidgetItem(mem.updated_at[:19].replace("T", " ")))

    def _selected_memory_id(self) -> int | None:
        row = self._memories_table.currentRow()
        if row < 0:
            return None
        item = self._memories_table.item(row, 0)
        if item is None:
            return None
        val = item.data(Qt.ItemDataRole.UserRole)
        return int(val) if val is not None else None

    def _on_add_memory(self) -> None:
        if self.memory_store is None:
            return
        editor = _MemoryEntryDialog(parent=self)
        if editor.exec() != QDialog.DialogCode.Accepted:
            return
        category, mem_key, content = editor.values()
        try:
            self.memory_store.add_memory(
                content=content,
                category=category,
                memory_key=mem_key,
                source="user_ui",
            )
        except SecretStorageError as sec_err:
            QMessageBox.warning(self, "Secret Rejected", sec_err.message)
            return
        except (ValueError, MemoryDatabaseError) as err:
            QMessageBox.warning(self, "Could Not Save Memory", str(err))
            return
        self._refresh_memories_table()

    def _on_edit_memory(self) -> None:
        if self.memory_store is None:
            return
        mem_id = self._selected_memory_id()
        if mem_id is None:
            return
        try:
            existing = self.memory_store.get_memory(mem_id)
        except Exception as exc:
            QMessageBox.warning(self, "Database Error", f"Could not load memory: {exc}")
            return
        if existing is None:
            self._refresh_memories_table()
            return

        editor = _MemoryEntryDialog(existing=existing, parent=self)
        if editor.exec() != QDialog.DialogCode.Accepted:
            return
        category, mem_key, content = editor.values()
        try:
            self.memory_store.update_memory(
                memory_id=mem_id,
                content=content,
                category=category,
                memory_key=mem_key,
            )
        except SecretStorageError as sec_err:
            QMessageBox.warning(self, "Secret Rejected", sec_err.message)
            return
        except (ValueError, MemoryDatabaseError) as err:
            QMessageBox.warning(self, "Could Not Update Memory", str(err))
            return
        self._refresh_memories_table()

    def _on_delete_memory(self) -> None:
        if self.memory_store is None:
            return
        mem_id = self._selected_memory_id()
        if mem_id is None:
            return
        reply = QMessageBox.question(
            self,
            "Delete Personal Memory",
            f"Delete personal memory id={mem_id}? Conversation history will not be affected.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            self.memory_store.delete_memory(mem_id)
        except Exception as exc:
            logger.error("Failed to delete personal memory id=%d: %s", mem_id, exc)
            QMessageBox.warning(self, "Database Error", f"Could not delete memory: {exc}")
            return
        self._refresh_memories_table()

    def _on_delete_all_memories(self) -> None:
        if self.memory_store is None:
            return
        reply = QMessageBox.question(
            self,
            "Delete All Personal Memories",
            "Are you sure you want to permanently delete ALL saved personal memories?\n\n"
            "Conversation history will NOT be deleted.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            deleted = self.memory_store.delete_all_memories()
            logger.info("User deleted all personal memories (%d entries).", deleted)
        except Exception as exc:
            logger.error("Failed to delete all personal memories: %s", exc)
            QMessageBox.warning(
                self, "Database Error", f"Could not delete personal memories: {exc}"
            )
            return
        self._refresh_memories_table()

    def _refresh_history_table(self) -> None:
        self._history_table.setRowCount(0)
        if self.memory_store is None:
            return
        try:
            sessions = self.memory_store.list_sessions(limit=200)
        except Exception as exc:
            logger.error("Failed to list conversation sessions: %s", exc)
            QMessageBox.warning(
                self, "Database Error", f"Could not load conversation history: {exc}"
            )
            return

        active_sid = (
            getattr(self.ai_orchestrator, "active_session_id", None)
            if self.ai_orchestrator is not None
            else None
        )
        self._history_table.setRowCount(len(sessions))
        for row_idx, sess in enumerate(sessions):
            is_active = active_sid is not None and sess.id == active_sid
            sid_label = f"{sess.id[:8]} (Active)" if is_active else sess.id[:8]
            sid_item = QTableWidgetItem(sid_label)
            sid_item.setData(Qt.ItemDataRole.UserRole, sess.id)
            self._history_table.setItem(row_idx, 0, sid_item)
            self._history_table.setItem(row_idx, 1, QTableWidgetItem(sess.title))
            pm = f"{sess.provider or '—'} / {sess.model_name or '—'}"
            self._history_table.setItem(row_idx, 2, QTableWidgetItem(pm))
            self._history_table.setItem(
                row_idx, 3, QTableWidgetItem(sess.created_at[:19].replace("T", " "))
            )
            self._history_table.setItem(
                row_idx, 4, QTableWidgetItem(sess.updated_at[:19].replace("T", " "))
            )

    def _selected_session_id(self) -> str | None:
        row = self._history_table.currentRow()
        if row < 0:
            return None
        item = self._history_table.item(row, 0)
        if item is None:
            return None
        val = item.data(Qt.ItemDataRole.UserRole)
        return str(val) if val is not None else None

    def _on_view_session(self) -> None:
        if self.memory_store is None:
            return
        sid = self._selected_session_id()
        if not sid:
            return
        try:
            sess = self.memory_store.get_session(sid)
            if sess is None:
                self._refresh_history_table()
                return
            messages = self.memory_store.get_session_messages(sid, preserve_tool_pairs=False)
        except Exception as exc:
            logger.error("Failed to view conversation session '%s': %s", sid, exc)
            QMessageBox.warning(
                self, "Database Error", f"Could not load conversation messages: {exc}"
            )
            return

        lines: list[str] = []
        for msg in messages:
            role_label = msg.role.upper()
            ts = msg.created_at[:19].replace("T", " ")
            header = f"[{ts}] {role_label} ({msg.origin})"
            if msg.tool_calls:
                names = ", ".join(
                    str(tc.get("function", {}).get("name", "tool"))
                    for tc in msg.tool_calls
                    if isinstance(tc, dict)
                )
                header += f" [tool_calls: {names}]"
            if msg.name:
                header += f" [{msg.name}]"
            lines.append(header)
            if msg.content:
                lines.append(msg.content)
            lines.append("")

        transcript = "\n".join(lines).strip() or "(No messages in this session.)"
        active_sid = (
            getattr(self.ai_orchestrator, "active_session_id", None)
            if self.ai_orchestrator is not None
            else None
        )
        viewer = _ConversationViewerDialog(
            session=sess,
            messages_text=transcript,
            is_active=(active_sid is not None and sess.id == active_sid),
            parent=self,
        )
        viewer.exec()

    def _on_clear_conversation_history(self) -> None:
        if self.memory_store is None:
            return
        active_sid = (
            getattr(self.ai_orchestrator, "active_session_id", None)
            if self.ai_orchestrator is not None
            else None
        )
        extra_warning = (
            "\n\nThis includes the currently active session — its active context will be reset."
            if active_sid
            else ""
        )
        reply = QMessageBox.question(
            self,
            "Clear Conversation History",
            "Are you sure you want to permanently delete ALL saved conversation sessions and messages?"
            f"{extra_warning}\n\nPersonal memories will NOT be deleted.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            cleared = self.memory_store.clear_conversation_history()
            logger.info("User cleared conversation history (%d sessions).", cleared)
        except Exception as exc:
            logger.error("Failed to clear conversation history: %s", exc)
            QMessageBox.warning(
                self, "Database Error", f"Could not clear conversation history: {exc}"
            )
            return

        if self.ai_orchestrator is not None and active_sid is not None:
            self.ai_orchestrator.active_session_id = None
            if hasattr(self.ai_orchestrator, "conversation"):
                self.ai_orchestrator.conversation.clear()

        self._refresh_history_table()

    def _init_security_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)

        # Allowed directories
        dirs_group = QGroupBox("Allowed Filesystem Directories")
        dirs_layout = QVBoxLayout(dirs_group)
        dirs_layout.setSpacing(8)

        self._dirs_list = QListWidget()
        for d in self.config.security.allowed_directories:
            self._dirs_list.addItem(d)
        dirs_layout.addWidget(self._dirs_list)

        dir_btns = QHBoxLayout()
        self._add_dir_btn = QPushButton("Add Folder...")
        self._add_dir_btn.clicked.connect(self._add_directory)
        self._rem_dir_btn = QPushButton("Remove Selected")
        self._rem_dir_btn.clicked.connect(self._remove_directory)
        dir_btns.addWidget(self._add_dir_btn)
        dir_btns.addWidget(self._rem_dir_btn)
        dir_btns.addStretch()
        dirs_layout.addLayout(dir_btns)

        layout.addWidget(dirs_group)

        # Confirmation toggle
        self._confirm_actions = QCheckBox(
            "Require explicit confirmation before destructive system/file actions"
        )
        self._confirm_actions.setChecked(self.config.security.confirm_sensitive_actions)
        layout.addWidget(self._confirm_actions)

        layout.addStretch()
        self._tabs.addTab(tab, "🔒 Security & Tools")

    def _init_ui_tab(self) -> None:
        tab = QWidget()
        layout = QFormLayout(tab)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)

        self._ui_visualizer = QCheckBox("Enable dynamic real-time audio visualizer")
        self._ui_visualizer.setChecked(self.config.ui.show_visualizer)
        layout.addRow(self._ui_visualizer)

        self._ui_minimized = QCheckBox("Start minimized in system tray")
        self._ui_minimized.setChecked(self.config.ui.start_minimized)
        layout.addRow(self._ui_minimized)

        self._tabs.addTab(tab, "🖥️ Interface")

    def _add_directory(self) -> None:
        dir_path = QFileDialog.getExistingDirectory(self, "Select Allowed Directory")
        if dir_path:
            norm_path = str(Path(dir_path).resolve())
            items = [self._dirs_list.item(i).text() for i in range(self._dirs_list.count())]
            if norm_path not in items:
                self._dirs_list.addItem(norm_path)

    def _remove_directory(self) -> None:
        selected = self._dirs_list.currentRow()
        if selected >= 0:
            self._dirs_list.takeItem(selected)

    def _save_settings(self) -> None:
        # Update audio settings
        self.config.audio.wake_word_enabled = self._ww_enabled.isChecked()
        self.config.audio.wake_word_phrase = self._ww_phrase.text().strip().lower()
        self.config.audio.wake_word_engine = self._ww_engine.currentText()
        self.config.audio.wake_word_sensitivity = self._ww_sens.value() / 100.0
        self.config.audio.tts_rate = self._tts_rate.value()
        self.config.audio.tts_volume = self._tts_volume.value() / 100.0
        self.config.audio.tts_voice = (
            self._tts_voice_combo.currentData() or self._tts_voice_combo.currentText()
        )

        # Update AI settings
        provider = self._ai_provider.currentText().strip().lower()
        self.config.ai.provider = provider
        default_model = (
            "gpt-4o-mini"
            if provider == "openai"
            else ("openai/gpt-oss-20b" if provider == "groq" else "qwen2.5:3b")
        )
        self.config.ai.model_name = self._ai_model.text().strip() or default_model

        default_base_url = (
            "https://api.openai.com/v1"
            if provider == "openai"
            else (
                "https://api.groq.com/openai/v1"
                if provider == "groq"
                else "http://localhost:11434/v1"
            )
        )
        base_url = self._ai_base_url.text().strip() or default_base_url
        self.config.ai.base_url = base_url

        # Check if the active provider field has newly typed text
        active_key = self._ai_key.text().strip()
        if active_key:
            self._staged_keys[provider] = active_key
            if self._original_keys.get(provider):
                self._cred_states[provider] = CredentialState.REPLACEMENT_PENDING
            else:
                self._cred_states[provider] = CredentialState.NEW_KEY_ENTERED

        # Execute safe credential state machine with verification across all providers
        save_errors: list[str] = []

        for p in ("openai", "groq", "ollama"):
            state = self._cred_states.get(p, CredentialState.NO_EXISTING_KEY)

            # RULE 1: If user enters a new API key or replacement, save and verify
            if state in (CredentialState.NEW_KEY_ENTERED, CredentialState.REPLACEMENT_PENDING):
                new_key = self._staged_keys.get(p, "").strip()
                if new_key:
                    try:
                        store_credential(p, new_key)
                        # Verify read-back (RULE 9 & RULE 10)
                        verified = get_credential(p)
                        import hmac

                        if verified is None or not (
                            hmac.compare_digest(verified, new_key)
                            or hmac.compare_digest(verified.rstrip("\x00"), new_key.rstrip("\x00"))
                            or hmac.compare_digest(verified.strip(), new_key.strip())
                        ):
                            raise CredentialVerificationError(
                                f"Read-back verification failed for provider '{p}': saved key does not match entered key."
                            )
                        self._original_keys[p] = new_key
                        self._cred_states[p] = CredentialState.UNCHANGED
                        self._staged_keys.pop(p, None)
                        logger.info("Successfully stored and verified credential for '%s'", p)
                    except Exception as exc:
                        logger.error("Failed to store credential for '%s': %s", p, exc)
                        save_errors.append(f"Failed to save {p.upper()} API key: {exc}")

            # RULE 3: Only an explicit, confirmed Delete API Key action may set DELETE_PENDING
            elif state == CredentialState.DELETE_PENDING:
                try:
                    delete_credential(p)
                    if has_credential(p):
                        raise CredentialVerificationError(
                            f"Deletion verification failed for '{p}': credential still present in store."
                        )
                    self._original_keys[p] = None
                    self._cred_states[p] = CredentialState.NO_EXISTING_KEY
                    logger.info("Successfully deleted and verified removal for '%s'", p)
                except Exception as exc:
                    logger.error("Failed to delete credential for '%s': %s", p, exc)
                    save_errors.append(f"Failed to delete {p.upper()} API key: {exc}")

            # RULE 2: If UNCHANGED or NO_EXISTING_KEY: PRESERVE EXISTING CREDENTIAL.
            # Do NOT call delete_credential()!
            elif state in (CredentialState.UNCHANGED, CredentialState.NO_EXISTING_KEY):
                pass

        if save_errors:
            err_msg = "\n".join(save_errors)
            QMessageBox.critical(
                self,
                "Credential Save Failed",
                f"Could not save or verify credentials:\n\n{err_msg}\n\n"
                "Your previous credentials were preserved.",
            )
            self._update_credential_ui(provider)
            return

        # Ensure plain text key is never stored in config
        self.config.ai.api_key = None

        self.config.ai.max_conversation_turns = self._ai_max_turns.value()
        self.config.ai.max_tool_iterations = self._ai_max_tools.value()

        # Cloud AI providers strictly require network access; disable offline mode
        if provider in ("openai", "groq"):
            self.config.ai.offline_mode = False
        else:
            self.config.ai.offline_mode = self._ai_offline_mode.isChecked()

        # Update Security settings
        dirs: list[str] = [self._dirs_list.item(i).text() for i in range(self._dirs_list.count())]
        self.config.security.allowed_directories = dirs
        self.config.security.confirm_sensitive_actions = self._confirm_actions.isChecked()

        # Update Memory & Privacy settings (preserving unrelated settings)
        self.config.memory.enabled = self._mem_enabled.isChecked()
        self.config.memory.persist_conversation_history = self._mem_persist_history.isChecked()
        self.config.memory.share_with_cloud = self._mem_share_cloud.isChecked()
        self.config.memory.max_injected_memories = self._mem_max_injected.value()

        # Update UI settings
        self.config.ui.show_visualizer = self._ui_visualizer.isChecked()
        self.config.ui.start_minimized = self._ui_minimized.isChecked()

        # Persist to disk atomically
        target_path = self.config_path or get_default_config_path()
        try:
            save_config(self.config, config_path=target_path)
            logger.info(
                "Successfully persisted configuration to '%s' (provider: %s, model: %s, offline_mode: %s)",
                target_path,
                self.config.ai.provider,
                self.config.ai.model_name,
                self.config.ai.offline_mode,
            )
        except Exception as exc:
            logger.error("Could not persist configuration to disk at '%s': %s", target_path, exc)
            QMessageBox.warning(
                self,
                "Save Failed",
                f"Could not persist configuration to disk: {exc}",
            )

        self.settings_saved.emit(self.config)
        self.accept()
