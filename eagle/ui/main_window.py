"""Main desktop window for EAGLE voice assistant uniting UI widgets, audio visualizer, and event routing."""

import queue
import threading
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from eagle import __version__
from eagle.core.config import EagleConfig
from eagle.core.events import (
    AIResponseGeneratedEvent,
    EventBus,
    SpeechOutputRequestedEvent,
)
from eagle.core.logging import get_logger
from eagle.core.paths import get_default_config_path
from eagle.services.ai_provider import AIOrchestrator
from eagle.services.command_router import CommandRouter
from eagle.services.continuous_listener import AssistantState, ContinuousListener
from eagle.ui.bridge import EventBusQtBridge
from eagle.ui.conversation import ConversationFeedWidget
from eagle.ui.input_bar import InputBarWidget
from eagle.ui.settings_dialog import SettingsDialog
from eagle.ui.status_panel import StatusPanelWidget
from eagle.ui.theme import PALETTE, get_eagle_stylesheet
from eagle.ui.visualizer import AudioVisualizerWidget, MicrophoneIndicatorWidget

logger = get_logger("ui.main_window")


class MainWindow(QMainWindow):
    """Primary PySide6 desktop interface for the EAGLE voice assistant."""

    sig_ai_status_updated = Signal(dict)

    def __init__(
        self,
        config: EagleConfig,
        event_bus: EventBus,
        command_router: CommandRouter,
        ai_orchestrator: AIOrchestrator,
        continuous_listener: ContinuousListener,
        config_path: Path | str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.config_path = (
            Path(config_path).resolve()
            if config_path
            else get_default_config_path()
        )
        self.event_bus = event_bus
        self.command_router = command_router
        self.ai_orchestrator = ai_orchestrator
        self.continuous_listener = continuous_listener
        self._dedup_lock = threading.Lock()
        self._pending_ai_dedup: list[str] = []

        # Serialized FIFO queue & single worker thread for GUI text submissions
        self._ui_command_queue: queue.Queue[str | None] = queue.Queue()
        self._ui_stop_event = threading.Event()
        self._ui_worker_thread: threading.Thread | None = None
        self._ui_worker_lock = threading.Lock()
        self._is_closing = False
        self._health_thread: threading.Thread | None = None

        # Setup window properties
        self.setWindowTitle(self.config.ui.window_title)
        self.resize(self.config.ui.window_width, self.config.ui.window_height)
        self.setMinimumSize(800, 560)
        self.setStyleSheet(get_eagle_stylesheet())

        # Setup thread-safe EventBus bridge
        self.bridge = EventBusQtBridge(self.event_bus, parent=self)

        # Build UI layout
        self._init_ui()

        # Wire async AI provider health updates safely onto the GUI thread
        self.sig_ai_status_updated.connect(self.status_panel.update_ai_status)

        # Update initial AI status without blocking GUI startup on network I/O
        self._refresh_ai_status_async()

        # Connect bridge signals to UI slots
        self._wire_bridge_signals()

        # Keyboard shortcuts
        self._init_shortcuts()

        # Greeting in conversation feed
        self._show_initial_greeting()

    def _init_ui(self) -> None:
        central_widget = QWidget(self)
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # 1. Header Bar
        header = self._create_header_bar()
        main_layout.addWidget(header)

        # 2. Main Content Splitter (Chat Feed + Status Sidebar)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setStyleSheet("QSplitter::handle { background-color: #1E2638; width: 1px; }")

        # Conversation History Feed (Main Area)
        self.feed_widget = ConversationFeedWidget(self)
        splitter.addWidget(self.feed_widget)

        # Status Sidebar (Collapsible Panel)
        self.status_panel = StatusPanelWidget(config=self.config, parent=self)
        splitter.addWidget(self.status_panel)

        # Splitter sizing ratio: 75% chat feed, 25% status panel
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        main_layout.addWidget(splitter, stretch=1)

        # 3. Dynamic Audio Visualizer
        if self.config.ui.show_visualizer:
            visualizer_container = QFrame()
            visualizer_container.setStyleSheet(
                f"background-color: {PALETTE.BG_BASE}; padding: 0 16px;"
            )
            vis_layout = QHBoxLayout(visualizer_container)
            vis_layout.setContentsMargins(16, 4, 16, 4)
            self.visualizer_widget = AudioVisualizerWidget(bar_count=32, parent=self)
            vis_layout.addWidget(self.visualizer_widget)
            main_layout.addWidget(visualizer_container)
        else:
            self.visualizer_widget = None  # type: ignore[assignment]

        # 4. Bottom Input Bar
        self.input_bar = InputBarWidget(self)
        self.input_bar.text_submitted.connect(self._on_user_input)
        self.input_bar.mic_toggled.connect(self._toggle_listening)
        self.input_bar.clear_requested.connect(self._start_new_session)
        main_layout.addWidget(self.input_bar)

    def _create_header_bar(self) -> QFrame:
        header = QFrame(self)
        header.setObjectName("HeaderBar")
        header.setFixedHeight(54)

        layout = QHBoxLayout(header)
        layout.setContentsMargins(18, 8, 18, 8)
        layout.setSpacing(12)

        # Brand Title
        brand_label = QLabel("🦅 EAGLE")
        brand_label.setStyleSheet(
            f"font-weight: 800; font-size: 15px; letter-spacing: 1px; color: {PALETTE.ACCENT_CYAN};"
        )
        layout.addWidget(brand_label)

        sub_label = QLabel("Enhanced Autonomous Local Executive")
        sub_label.setStyleSheet(f"font-size: 11px; color: {PALETTE.TEXT_SECONDARY};")
        layout.addWidget(sub_label)

        layout.addStretch()

        # Subtle active session badge
        self._session_label = QLabel("")
        self._session_label.setObjectName("SessionBadge")
        self._session_label.setStyleSheet(
            f"font-size: 11px; color: {PALETTE.TEXT_SECONDARY}; padding: 0 6px;"
        )
        layout.addWidget(self._session_label)
        self._update_session_indicator()

        # Microphone State Indicator Pill
        self.mic_indicator = MicrophoneIndicatorWidget(header)
        self.mic_indicator.clicked.connect(self._toggle_listening)
        layout.addWidget(self.mic_indicator)

        # Settings Button
        self.settings_btn = QPushButton("⚙️ Settings")
        self.settings_btn.setFixedHeight(34)
        self.settings_btn.clicked.connect(self._open_settings_dialog)
        layout.addWidget(self.settings_btn)

        return header

    def _init_shortcuts(self) -> None:
        # Ctrl+M: Toggle Voice Listening
        mic_action = QAction(self)
        mic_action.setShortcut(QKeySequence("Ctrl+M"))
        mic_action.triggered.connect(self._toggle_listening)
        self.addAction(mic_action)

        # Ctrl+L: Start a new conversation session (preserving saved history & memories)
        clear_action = QAction(self)
        clear_action.setShortcut(QKeySequence("Ctrl+L"))
        clear_action.triggered.connect(self._start_new_session)
        self.addAction(clear_action)

        # Ctrl+,: Open Settings
        settings_action = QAction(self)
        settings_action.setShortcut(QKeySequence("Ctrl+,"))
        settings_action.triggered.connect(self._open_settings_dialog)
        self.addAction(settings_action)

    def _show_initial_greeting(self) -> None:
        from eagle.services.startup import SessionGreetingTracker, get_time_based_greeting

        user_title = getattr(self.config.voice, "user_title", "boss")
        greeting_line = get_time_based_greeting(user_title=user_title)

        tracker = SessionGreetingTracker.get_instance()
        if not tracker.has_greeted() and getattr(self.config.voice, "startup_greeting", True):
            tracker.mark_greeted()
            # Spoken time-based greeting on startup
            self.event_bus.publish(SpeechOutputRequestedEvent(text=greeting_line))

        welcome_text = (
            f"{greeting_line}\n"
            f"Welcome to EAGLE v{__version__}!\n"
            "I'm your autonomous personal AI executive for Windows.\n"
            "Currently in SLEEPING mode. Say 'Hey EAGLE' to activate me, or type any command below.\n"
            "• Direct actions: 'open downloads', 'open notepad', 'system info'\n"
            "• Web search: 'search for Python 3.13 courses'\n"
            "• Memory & preferences: 'remember my favorite editor is VS Code'"
        )
        self.feed_widget.add_assistant_message(welcome_text)

    def _wire_bridge_signals(self) -> None:
        # Audio level -> Visualizer
        if self.visualizer_widget:
            self.bridge.sig_audio_level.connect(self.visualizer_widget.set_amplitude)

        # Assistant state changed
        self.bridge.sig_state_changed.connect(self._on_state_changed)

        # Speech transcribed (voice input recognized)
        self.bridge.sig_speech_transcribed.connect(self._on_speech_transcribed)

        # Speech output requested (assistant verbal response)
        self.bridge.sig_speech_output_requested.connect(self._on_speech_output)

        # AI response generated (direct text response to GUI conversation feed)
        self.bridge.sig_ai_response.connect(self._on_ai_response)

        # Tool execution cards
        self.bridge.sig_tool_completed.connect(self._on_tool_completed)

        # Subsystem errors -> visible feed message
        self.bridge.sig_error_occurred.connect(self._on_error_occurred)

    def _on_state_changed(self, old_state: str, new_state: str, reason: str) -> None:
        self.mic_indicator.set_state(new_state, reason)
        self.status_panel.update_state(new_state, reason)
        is_listening = new_state in (
            AssistantState.SLEEPING.value,
            AssistantState.LISTENING_FOR_WAKE_WORD.value,
            AssistantState.AWAITING_FOLLOWUP.value,
        )
        self.input_bar.set_listening_active(is_listening)

    def _on_speech_transcribed(self, text: str, confidence: float) -> None:
        if text.strip():
            self.feed_widget.add_user_message(text)

    def _on_ai_response(self, text: str) -> None:
        """Display generated AI response directly in the conversation feed."""
        clean = text.strip()
        if clean:
            with self._dedup_lock:
                self._pending_ai_dedup.append(clean)
                if len(self._pending_ai_dedup) > 20:
                    self._pending_ai_dedup.pop(0)
            self.feed_widget.add_assistant_message(clean)
        self._update_session_indicator()

    def _on_speech_output(self, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        # If this exact message was already displayed via _on_ai_response, prevent duplicate bubble
        with self._dedup_lock:
            if clean in self._pending_ai_dedup:
                self._pending_ai_dedup.remove(clean)
                return
        self.feed_widget.add_assistant_message(clean)

    def _on_error_occurred(self, message: str, subsystem: str) -> None:
        """Render subsystem errors visibly in the conversation feed."""
        clean = message.strip()
        if clean:
            prefix = f"[{subsystem}] " if subsystem else ""
            self.feed_widget.add_assistant_message(f"⚠️ {prefix}{clean}")

    def _on_tool_completed(
        self, tool_name: str, success: bool, result: str, duration: float
    ) -> None:
        self.feed_widget.add_tool_card(
            tool_name=tool_name,
            result=result,
            success=success,
            duration=duration,
        )

    def _ensure_ui_worker_started(self) -> None:
        """Start the single serialized GUI command worker thread if not already running."""
        with self._ui_worker_lock:
            if self._ui_worker_thread is not None and self._ui_worker_thread.is_alive():
                return
            self._ui_stop_event.clear()
            self._ui_worker_thread = threading.Thread(
                target=self._ui_command_worker_loop,
                daemon=True,
                name="EAGLE-UICommandProcessor",
            )
            self._ui_worker_thread.start()

    def _ui_command_worker_loop(self) -> None:
        """Process submitted GUI text messages strictly in FIFO order."""
        while not self._ui_stop_event.is_set():
            try:
                text = self._ui_command_queue.get(timeout=0.2)
            except queue.Empty:
                continue

            if text is None or self._ui_stop_event.is_set():
                self._ui_command_queue.task_done()
                if text is None:
                    break
                continue

            try:
                self.command_router.handle_message(text, origin="text")
            except Exception as exc:
                logger.error("Error processing user text input '%s': %s", text, exc, exc_info=True)
                err_msg = f"Sorry, an error occurred while processing your message: {exc}"
                self.event_bus.publish(AIResponseGeneratedEvent(text=err_msg))
            finally:
                self._ui_command_queue.task_done()

    def _on_user_input(self, text: str) -> None:
        """Handle user text submitted from the bottom input bar."""
        cleaned = text.strip()
        if not cleaned:
            return
        self.feed_widget.add_user_message(cleaned)
        self._ensure_ui_worker_started()
        self._ui_command_queue.put(cleaned)

    def _toggle_listening(self) -> None:
        """Toggle continuous listening state."""
        if self.continuous_listener.is_active():
            self.continuous_listener.stop()
        else:
            self.continuous_listener.start()

    def _update_session_indicator(self) -> None:
        """Refresh the compact header badge showing the active session state."""
        if not hasattr(self, "_session_label"):
            return
        sid = getattr(self.ai_orchestrator, "active_session_id", None)
        if sid:
            self._session_label.setText(f"Session: {str(sid)[:8]}")
            self._session_label.setToolTip(f"Active conversation session ID: {sid}")
        else:
            self._session_label.setText("Session: New")
            self._session_label.setToolTip("No persisted session created yet for this chat.")

    def _start_new_session(self) -> None:
        """Start a fresh conversation session while preserving saved history and personal memories."""
        new_sid: str | None = None
        has_api = hasattr(self.ai_orchestrator, "start_new_session")
        if has_api:
            try:
                new_sid = self.ai_orchestrator.start_new_session()
            except Exception as exc:
                logger.error("Failed to start new conversation session: %s", exc)
                self.feed_widget.add_assistant_message(
                    f"⚠️ Could not start a new persisted session: {exc}. "
                    "Previous history and personal memories were preserved."
                )
                return
        elif hasattr(self.ai_orchestrator, "conversation"):
            self.ai_orchestrator.conversation.clear()

        with self._dedup_lock:
            self._pending_ai_dedup.clear()
        self.feed_widget.clear_feed()
        self._update_session_indicator()

        if new_sid:
            self.feed_widget.add_assistant_message(
                f"Started a new conversation session ({new_sid[:8]}). "
                "Previous history and personal memories are preserved."
            )
        else:
            self.feed_widget.add_assistant_message(
                "Started a new conversation session. Personal memories are preserved."
            )

    def _open_settings_dialog(self) -> None:
        dialog = SettingsDialog(
            config=self.config,
            config_path=self.config_path,
            memory_store=getattr(self.ai_orchestrator, "memory_store", None),
            ai_orchestrator=self.ai_orchestrator,
            parent=self,
        )
        dialog.settings_saved.connect(self._on_settings_saved)
        dialog.exec()
        self._update_session_indicator()

    def _refresh_ai_status_async(self) -> None:
        """Update AI provider status without blocking the GUI thread on live network checks."""
        if not hasattr(self.ai_orchestrator, "get_provider_status"):
            return

        provider_name = self.config.ai.provider.lower().strip()
        # Fast local path: if cloud provider has no API key, update immediately with zero network I/O
        try:
            is_avail = self.ai_orchestrator.is_available()
        except Exception:
            is_avail = False

        if not is_avail and provider_name != "ollama":
            self.status_panel.update_ai_status(
                {
                    "provider": self.config.ai.provider,
                    "model": getattr(
                        self.ai_orchestrator.provider, "model_name", self.config.ai.model_name
                    ),
                    "is_available": False,
                    "is_healthy": False,
                    "health_message": f"Missing API key for {self.config.ai.provider}.",
                    "offline_mode": self.config.ai.offline_mode,
                }
            )
            return

        # Show immediate non-blocking checking label and run health probe on a daemon thread
        def check_in_background() -> None:
            if self._is_closing:
                return
            try:
                status = self.ai_orchestrator.get_provider_status()
            except Exception as exc:
                status = {
                    "provider": self.config.ai.provider,
                    "model": getattr(
                        self.ai_orchestrator.provider, "model_name", self.config.ai.model_name
                    ),
                    "is_available": is_avail,
                    "is_healthy": False,
                    "health_message": f"Health check failed: {exc}",
                    "offline_mode": self.config.ai.offline_mode,
                }
            if self._is_closing:
                return
            try:
                self.sig_ai_status_updated.emit(status)
            except RuntimeError:
                pass

        thread = threading.Thread(
            target=check_in_background,
            daemon=True,
            name="EAGLE-AIHealthCheck",
        )
        self._health_thread = thread
        thread.start()

    def _on_settings_saved(self, updated_config: EagleConfig) -> None:
        self.config = updated_config
        self.status_panel.config = updated_config
        if hasattr(self.ai_orchestrator, "reconfigure"):
            try:
                self.ai_orchestrator.reconfigure(updated_config)
            except Exception as exc:
                logger.error("Failed to reconfigure AIOrchestrator: %s", exc)
        self._refresh_ai_status_async()
        self.status_panel.refresh_telemetry()
        self._update_session_indicator()
        self.feed_widget.add_assistant_message("⚙️ Settings updated and saved successfully.")

    def closeEvent(self, event: QCloseEvent) -> None:
        """Cleanly stop background services and detach EventBus bridge upon window close."""
        logger.info("Closing EAGLE MainWindow...")
        self._is_closing = True
        self._ui_stop_event.set()
        self._ui_command_queue.put(None)
        with self._ui_worker_lock:
            worker = self._ui_worker_thread
        if worker and worker.is_alive():
            worker.join(timeout=1.0)
        if self._health_thread and self._health_thread.is_alive():
            self._health_thread.join(timeout=0.5)
        if hasattr(self.status_panel, "_telemetry_timer"):
            self.status_panel._telemetry_timer.stop()
        if hasattr(self.mic_indicator, "_pulse_timer"):
            self.mic_indicator._pulse_timer.stop()
        if self.visualizer_widget and hasattr(self.visualizer_widget, "_timer"):
            self.visualizer_widget._timer.stop()
        if self.continuous_listener:
            self.continuous_listener.stop()
        if self.bridge:
            self.bridge.detach()
        super().closeEvent(event)
