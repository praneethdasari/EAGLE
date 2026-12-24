"""Status panel widget displaying assistant state, system telemetry, and active permissions."""

from typing import Any

import psutil
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QVBoxLayout,
    QWidget,
)

from eagle.core.config import EagleConfig
from eagle.services.continuous_listener import AssistantState
from eagle.ui.theme import PALETTE


class StatusPanelWidget(QFrame):
    """Sidebar widget presenting live assistant metrics, system telemetry, and safety state."""

    def __init__(self, config: EagleConfig | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._config = config or EagleConfig()
        self.setObjectName("StatusPanel")
        self.setFixedWidth(260)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(14)

        # Title
        title_label = QLabel("SYSTEM STATUS")
        title_label.setStyleSheet(
            f"font-weight: 800; font-size: 11px; letter-spacing: 1px; color: {PALETTE.ACCENT_CYAN};"
        )
        layout.addWidget(title_label)

        # Assistant State Section
        state_section = self._create_card()
        state_layout = QVBoxLayout(state_section)
        state_layout.setContentsMargins(12, 10, 12, 10)
        state_layout.setSpacing(4)

        state_header = QLabel("ASSISTANT STATE")
        state_header.setStyleSheet(
            f"font-size: 10px; font-weight: bold; color: {PALETTE.TEXT_MUTED};"
        )
        state_layout.addWidget(state_header)

        self._state_val = QLabel("IDLE")
        self._state_val.setStyleSheet(
            f"font-size: 13px; font-weight: bold; color: {PALETTE.TEXT_PRIMARY};"
        )
        state_layout.addWidget(self._state_val)

        self._task_val = QLabel("Ready for commands")
        self._task_val.setStyleSheet(f"font-size: 11px; color: {PALETTE.TEXT_SECONDARY};")
        state_layout.addWidget(self._task_val)
        layout.addWidget(state_section)

        # Telemetry Section (CPU & RAM)
        telemetry_section = self._create_card()
        telemetry_layout = QVBoxLayout(telemetry_section)
        telemetry_layout.setContentsMargins(12, 10, 12, 10)
        telemetry_layout.setSpacing(8)

        telem_header = QLabel("SYSTEM TELEMETRY")
        telem_header.setStyleSheet(
            f"font-size: 10px; font-weight: bold; color: {PALETTE.TEXT_MUTED};"
        )
        telemetry_layout.addWidget(telem_header)

        # CPU Row
        cpu_row = QHBoxLayout()
        cpu_label = QLabel("CPU Load")
        cpu_label.setStyleSheet(f"font-size: 11px; color: {PALETTE.TEXT_SECONDARY};")
        self._cpu_val = QLabel("0%")
        self._cpu_val.setStyleSheet(
            f"font-size: 11px; font-weight: bold; color: {PALETTE.TEXT_PRIMARY};"
        )
        cpu_row.addWidget(cpu_label)
        cpu_row.addStretch()
        cpu_row.addWidget(self._cpu_val)
        telemetry_layout.addLayout(cpu_row)

        self._cpu_bar = QProgressBar()
        self._cpu_bar.setFixedHeight(4)
        self._cpu_bar.setTextVisible(False)
        self._cpu_bar.setRange(0, 100)
        self._cpu_bar.setValue(0)
        self._cpu_bar.setStyleSheet(
            f"""
            QProgressBar {{ background-color: {PALETTE.BG_BASE}; border: none; border-radius: 2px; }}
            QProgressBar::chunk {{ background-color: {PALETTE.ACCENT_CYAN}; border-radius: 2px; }}
            """
        )
        telemetry_layout.addWidget(self._cpu_bar)

        # RAM Row
        ram_row = QHBoxLayout()
        ram_label = QLabel("Memory")
        ram_label.setStyleSheet(f"font-size: 11px; color: {PALETTE.TEXT_SECONDARY};")
        self._ram_val = QLabel("0%")
        self._ram_val.setStyleSheet(
            f"font-size: 11px; font-weight: bold; color: {PALETTE.TEXT_PRIMARY};"
        )
        ram_row.addWidget(ram_label)
        ram_row.addStretch()
        ram_row.addWidget(self._ram_val)
        telemetry_layout.addLayout(ram_row)

        self._ram_bar = QProgressBar()
        self._ram_bar.setFixedHeight(4)
        self._ram_bar.setTextVisible(False)
        self._ram_bar.setRange(0, 100)
        self._ram_bar.setValue(0)
        self._ram_bar.setStyleSheet(
            f"""
            QProgressBar {{ background-color: {PALETTE.BG_BASE}; border: none; border-radius: 2px; }}
            QProgressBar::chunk {{ background-color: {PALETTE.ACCENT_GOLD}; border-radius: 2px; }}
            """
        )
        telemetry_layout.addWidget(self._ram_bar)

        layout.addWidget(telemetry_section)

        # Intelligence & Configuration Section
        config_section = self._create_card()
        config_layout = QVBoxLayout(config_section)
        config_layout.setContentsMargins(12, 10, 12, 10)
        config_layout.setSpacing(6)

        config_header = QLabel("INTELLIGENCE & TOOLS")
        config_header.setStyleSheet(
            f"font-size: 10px; font-weight: bold; color: {PALETTE.TEXT_MUTED};"
        )
        config_layout.addWidget(config_header)

        provider_name = self._config.ai.provider.upper()
        model_name = self._config.ai.model_name
        self._provider_label = QLabel(f"AI: {provider_name} ({model_name})")
        self._provider_label.setStyleSheet(f"font-size: 11px; color: {PALETTE.TEXT_SECONDARY};")
        config_layout.addWidget(self._provider_label)

        self._offline_mode_badge = QLabel(
            "🔒 Strict Offline Mode" if self._config.ai.offline_mode else "🌐 Network Enabled"
        )
        self._offline_mode_badge.setStyleSheet(
            f"font-size: 10px; font-weight: bold; color: {PALETTE.ACCENT_CYAN if self._config.ai.offline_mode else PALETTE.TEXT_MUTED};"
        )
        config_layout.addWidget(self._offline_mode_badge)

        app_count = len(self._config.security.allowed_applications)
        dir_count = len(self._config.security.allowed_directories)
        self._tools_summary = QLabel(f"Allowed: {app_count} Apps • {dir_count} Dirs")
        self._tools_summary.setStyleSheet(f"font-size: 11px; color: {PALETTE.TEXT_SECONDARY};")
        config_layout.addWidget(self._tools_summary)

        confirm_text = (
            "Confirm Sensitive: ON"
            if self._config.security.confirm_sensitive_actions
            else "Confirm: OFF"
        )
        self._confirm_label = QLabel(confirm_text)
        self._confirm_label.setStyleSheet(
            f"font-size: 10px; color: {PALETTE.ACCENT_GREEN if self._config.security.confirm_sensitive_actions else PALETTE.ACCENT_RED};"
        )
        config_layout.addWidget(self._confirm_label)

        layout.addWidget(config_section)

        layout.addStretch()

        # Telemetry refresh timer (every 2.5 seconds)
        self._telemetry_timer = QTimer(self)
        self._telemetry_timer.timeout.connect(self.refresh_telemetry)
        self._telemetry_timer.start(2500)
        self.refresh_telemetry()

    @property
    def config(self) -> EagleConfig:
        """Return the active configuration object."""
        return self._config

    @config.setter
    def config(self, new_config: EagleConfig) -> None:
        """Update active configuration and refresh dependent UI labels immediately."""
        self._config = new_config
        self._sync_config_widgets()

    def _sync_config_widgets(self) -> None:
        """Update static configuration labels to match active self._config."""
        provider_name = self._config.ai.provider.upper()
        model_name = self._config.ai.model_name
        self._provider_label.setText(f"AI: {provider_name} ({model_name})")
        if self._config.ai.offline_mode:
            self._offline_mode_badge.setText("🔒 Strict Offline Mode")
            self._offline_mode_badge.setStyleSheet(
                f"font-size: 10px; font-weight: bold; color: {PALETTE.ACCENT_CYAN};"
            )
        else:
            self._offline_mode_badge.setText("🌐 Network Enabled")
            self._offline_mode_badge.setStyleSheet(
                f"font-size: 10px; color: {PALETTE.TEXT_MUTED};"
            )
        app_count = len(self._config.security.allowed_applications)
        dir_count = len(self._config.security.allowed_directories)
        self._tools_summary.setText(f"Allowed: {app_count} Apps • {dir_count} Dirs")
        confirm_text = (
            "Confirm Sensitive: ON"
            if self._config.security.confirm_sensitive_actions
            else "Confirm: OFF"
        )
        self._confirm_label.setText(confirm_text)
        self._confirm_label.setStyleSheet(
            f"font-size: 10px; color: {PALETTE.ACCENT_GREEN if self._config.security.confirm_sensitive_actions else PALETTE.ACCENT_RED};"
        )

    def update_state(self, state: str, reason: str = "") -> None:
        """Update active assistant state presentation."""
        self._state_val.setText(state.replace("_", " "))
        if state == AssistantState.IDLE.value:
            self._state_val.setStyleSheet(
                f"font-size: 13px; font-weight: bold; color: {PALETTE.TEXT_SECONDARY};"
            )
            self._task_val.setText("Ready for commands")
        elif state in (
            AssistantState.SLEEPING.value,
            AssistantState.LISTENING_FOR_WAKE_WORD.value,
        ):
            self._state_val.setStyleSheet(
                f"font-size: 13px; font-weight: bold; color: {PALETTE.ACCENT_CYAN};"
            )
            self._task_val.setText("Sleeping (Waiting for 'Hey EAGLE')...")
        elif state == AssistantState.ACTIVE.value:
            self._state_val.setStyleSheet(
                f"font-size: 13px; font-weight: bold; color: {PALETTE.ACCENT_CYAN};"
            )
            self._task_val.setText("Active (Waking up)...")
        elif state == AssistantState.CAPTURING_COMMAND.value:
            self._state_val.setStyleSheet(
                f"font-size: 13px; font-weight: bold; color: {PALETTE.ACCENT_GOLD};"
            )
            self._task_val.setText("Capturing voice command...")
        elif state == AssistantState.PROCESSING_COMMAND.value:
            self._state_val.setStyleSheet(
                f"font-size: 13px; font-weight: bold; color: {PALETTE.ACCENT_PURPLE};"
            )
            self._task_val.setText("Analyzing & executing...")
        elif state == AssistantState.SPEAKING.value:
            self._state_val.setStyleSheet(
                f"font-size: 13px; font-weight: bold; color: {PALETTE.ACCENT_CYAN};"
            )
            self._task_val.setText("Speaking response...")
        elif state == AssistantState.AWAITING_FOLLOWUP.value:
            self._state_val.setStyleSheet(
                f"font-size: 13px; font-weight: bold; color: {PALETTE.ACCENT_GOLD};"
            )
            self._task_val.setText("Awaiting follow-up (5s)...")
        elif state == AssistantState.PRIVACY_MUTED.value:
            self._state_val.setStyleSheet(
                f"font-size: 13px; font-weight: bold; color: {PALETTE.ACCENT_RED};"
            )
            self._task_val.setText("Mic Muted (Privacy Mode)")
        elif state == AssistantState.ERROR.value:
            self._state_val.setStyleSheet(
                f"font-size: 13px; font-weight: bold; color: {PALETTE.ACCENT_RED};"
            )
            self._task_val.setText(reason or "Error occurred")

    def update_ai_status(self, provider_status: dict[str, Any]) -> None:
        """Dynamically update AI provider, model, and health status indicators."""
        raw_provider = provider_status.get("provider")
        provider = (str(raw_provider).upper() if raw_provider else self._config.ai.provider.upper())
        raw_model = provider_status.get("model")
        model = str(raw_model) if raw_model else self._config.ai.model_name
        is_avail = bool(provider_status.get("is_available", False))
        is_healthy = bool(provider_status.get("is_healthy", False))
        offline = bool(provider_status.get("offline_mode", self._config.ai.offline_mode))

        if is_healthy:
            self._provider_label.setText(f"AI: {provider} ({model}) • Online")
            self._provider_label.setStyleSheet(f"font-size: 11px; color: {PALETTE.ACCENT_GREEN};")
        elif not is_avail:
            self._provider_label.setText(f"AI: {provider} (No API Key)")
            self._provider_label.setStyleSheet(f"font-size: 11px; color: {PALETTE.ACCENT_GOLD};")
        else:
            self._provider_label.setText(f"AI: {provider} (Unavailable)")
            self._provider_label.setStyleSheet(f"font-size: 11px; color: {PALETTE.ACCENT_RED};")

        if offline:
            self._offline_mode_badge.setText("🔒 Strict Offline Mode")
            self._offline_mode_badge.setStyleSheet(
                f"font-size: 10px; font-weight: bold; color: {PALETTE.ACCENT_CYAN};"
            )
        else:
            self._offline_mode_badge.setText("🌐 Network Enabled")
            self._offline_mode_badge.setStyleSheet(f"font-size: 10px; color: {PALETTE.TEXT_MUTED};")

    def refresh_telemetry(self) -> None:
        """Query and display CPU and RAM metrics non-invasively."""
        try:
            cpu_pct = psutil.cpu_percent(interval=None)
            mem = psutil.virtual_memory()

            self._cpu_val.setText(f"{cpu_pct:.0f}%")
            self._cpu_bar.setValue(int(cpu_pct))

            self._ram_val.setText(f"{mem.percent:.0f}% ({mem.used / (1024**3):.1f}GB)")
            self._ram_bar.setValue(int(mem.percent))
        except Exception:
            pass

    def _create_card(self) -> QFrame:
        card = QFrame()
        card.setStyleSheet(
            f"""
            QFrame {{
                background-color: {PALETTE.BG_CARD};
                border: 1px solid {PALETTE.BORDER_DEFAULT};
                border-radius: 8px;
            }}
            """
        )
        return card
