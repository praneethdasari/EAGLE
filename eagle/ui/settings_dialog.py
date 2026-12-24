"""Settings and preferences dialog for EAGLE configuration management."""

from enum import Enum
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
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
from eagle.core.logging import get_logger
from eagle.core.paths import get_default_config_path
from eagle.ui.theme import PALETTE

logger = get_logger("ui.settings")


class CredentialState(Enum):
    """Explicit lifecycle states for provider credentials."""

    UNCHANGED = "unchanged"
    NEW_KEY_ENTERED = "new_key_entered"
    REPLACEMENT_PENDING = "replacement_pending"
    DELETE_PENDING = "delete_pending"
    NO_EXISTING_KEY = "no_existing_key"


class SettingsDialog(QDialog):
    """Modal configuration dialog allowing user customization across all EAGLE subsystems."""

    settings_saved = Signal(object)  # Emits updated EagleConfig

    def __init__(
        self,
        config: EagleConfig,
        config_path: Path | str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.config_path = config_path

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
        self.resize(680, 560)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        # Tab Widget
        self._tabs = QTabWidget()
        layout.addWidget(self._tabs)

        self._init_voice_tab()
        self._init_ai_tab()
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

    def _test_ai_connection(self) -> None:
        """Perform a live health check on the currently configured AI provider."""
        from eagle.core.config import AIConfig, EagleConfig
        from eagle.services.ai_provider import get_ai_provider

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

        try:
            prov = get_ai_provider(temp_cfg)
            healthy, msg = prov.check_health()
            if healthy:
                self._conn_status_label.setText(f"✅ {msg}")
                self._conn_status_label.setStyleSheet("font-size: 11px; color: #98C379;")
            else:
                self._conn_status_label.setText(f"❌ {msg}")
                self._conn_status_label.setStyleSheet("font-size: 11px; color: #E06C75;")
        except Exception as exc:
            self._conn_status_label.setText(f"❌ Error: {exc}")
            self._conn_status_label.setStyleSheet("font-size: 11px; color: #E06C75;")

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
