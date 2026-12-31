"""Unit tests for EAGLE PySide6 desktop interface components, widgets, and EventBus bridge."""

from pathlib import Path
from typing import Any
from unittest.mock import patch

from PySide6.QtWidgets import QLabel, QMessageBox

from eagle.core.config import AIConfig, EagleConfig, load_config
from eagle.core.credentials import (
    InMemoryCredentialBackend,
    get_credential,
    reset_credential_backend,
    set_credential_backend,
    store_credential,
)
from eagle.core.events import (
    AudioLevelEvent,
    ErrorOccurredEvent,
    EventBus,
    ListeningStateChangedEvent,
    SpeechOutputRequestedEvent,
    SpeechTranscribedEvent,
    ToolExecutionCompletedEvent,
)
from eagle.services.ai_provider import AIOrchestrator, MockAIProvider, OpenAICompatibleProvider
from eagle.services.command_router import CommandRouter
from eagle.services.continuous_listener import AssistantState, ContinuousListener
from eagle.services.stt import MockSTTEngine
from eagle.services.tts import MockTTSEngine
from eagle.services.wake_word import MockWakeWordEngine
from eagle.tools.registry import ToolRegistry
from eagle.ui.bridge import EventBusQtBridge
from eagle.ui.conversation import ConversationFeedWidget, MessageBubble, ToolExecutionCard
from eagle.ui.input_bar import InputBarWidget
from eagle.ui.main_window import MainWindow
from eagle.ui.settings_dialog import SettingsDialog
from eagle.ui.status_panel import StatusPanelWidget
from eagle.ui.theme import PALETTE, get_eagle_stylesheet
from eagle.ui.visualizer import AudioVisualizerWidget, MicrophoneIndicatorWidget


def test_theme_palette_and_stylesheet() -> None:
    """Verify EAGLE theme palette colors and generated stylesheet rules."""
    assert PALETTE.BG_BASE == "#0B0E14"
    assert PALETTE.ACCENT_CYAN == "#00E5FF"
    assert PALETTE.ACCENT_GOLD == "#FFB300"
    assert PALETTE.ACCENT_GREEN == "#00E676"
    assert PALETTE.ACCENT_RED == "#FF5252"

    stylesheet = get_eagle_stylesheet()
    assert "QMainWindow" in stylesheet
    assert PALETTE.BG_BASE in stylesheet
    assert PALETTE.ACCENT_CYAN in stylesheet
    assert "#HeaderBar" in stylesheet
    assert "#MicButton" in stylesheet


def test_microphone_indicator_widget(qapp: Any) -> None:
    """Verify MicrophoneIndicatorWidget state transitions and click signals."""
    indicator = MicrophoneIndicatorWidget()
    assert indicator.current_state == AssistantState.IDLE.value
    assert "Idle" in indicator._label.text()

    # Transition to LISTENING_FOR_WAKE_WORD
    indicator.set_state(AssistantState.LISTENING_FOR_WAKE_WORD.value)
    assert indicator.current_state == AssistantState.LISTENING_FOR_WAKE_WORD.value
    assert "Hey EAGLE" in indicator._label.text()

    # Transition to CAPTURING_COMMAND
    indicator.set_state(AssistantState.CAPTURING_COMMAND.value)
    assert indicator.current_state == AssistantState.CAPTURING_COMMAND.value
    assert "Listening to Command" in indicator._label.text()

    # Transition to PROCESSING_COMMAND
    indicator.set_state(AssistantState.PROCESSING_COMMAND.value)
    assert "Thinking" in indicator._label.text()

    # Click signal emission
    clicks: list[bool] = []
    indicator.clicked.connect(lambda: clicks.append(True))
    indicator.mousePressEvent(None)  # type: ignore[arg-type]
    assert len(clicks) == 1


def test_audio_visualizer_widget(qapp: Any) -> None:
    """Verify AudioVisualizerWidget amplitude updates and decay calculation."""
    visualizer = AudioVisualizerWidget(bar_count=20)
    assert visualizer.bar_count == 20
    assert len(visualizer._current_levels) == 20

    # Set high amplitude (1.0)
    visualizer.set_amplitude(1.0)
    assert visualizer._current_amplitude == 1.0
    assert any(level > 0.05 for level in visualizer._target_levels)

    # Frame tick interpolates and decays smoothly
    visualizer._on_animation_frame()
    assert any(level > 0.05 for level in visualizer._current_levels)

    # Low amplitude clamps cleanly
    visualizer.set_amplitude(-0.5)
    assert visualizer._current_amplitude == 0.0


def test_message_bubble(qapp: Any) -> None:
    """Verify user and assistant MessageBubble construction and styling."""
    user_bubble = MessageBubble(text="Open calculator", is_user=True, timestamp="12:00")
    assert user_bubble.is_user is True
    assert "You" in user_bubble.findChild(QLabel).text()  # type: ignore[union-attr]

    assistant_bubble = MessageBubble(
        text="Launching calculator now.", is_user=False, timestamp="12:01"
    )
    assert assistant_bubble.is_user is False
    assert "EAGLE" in assistant_bubble.findChild(QLabel).text()  # type: ignore[union-attr]


def test_tool_execution_card(qapp: Any) -> None:
    """Verify ToolExecutionCard formatting, argument display, and status badge."""
    card = ToolExecutionCard(
        tool_name="launch_app",
        arguments={"application_name": "notepad"},
        result="Successfully launched Notepad.",
        success=True,
        duration=0.045,
    )
    labels = [lbl.text() for lbl in card.findChildren(QLabel)]
    assert any("launch_app" in t for t in labels)
    assert any("COMPLETED" in t for t in labels)
    assert any("notepad" in t for t in labels)
    assert any("Successfully launched Notepad" in t for t in labels)

    failed_card = ToolExecutionCard(
        tool_name="open_website",
        arguments={"url": "ftp://bad.com"},
        result="URL scheme 'ftp' not allowed.",
        success=False,
        duration=0.010,
    )
    failed_labels = [lbl.text() for lbl in failed_card.findChildren(QLabel)]
    assert any("FAILED" in t for t in failed_labels)


def test_conversation_feed_widget(qapp: Any) -> None:
    """Verify adding messages and cards to ConversationFeedWidget and clearing."""
    feed = ConversationFeedWidget()
    assert feed._layout.count() == 1  # Only trailing stretch item initially
    assert feed._auto_scroll_enabled is True

    feed.add_user_message("Hello EAGLE")
    assert feed._layout.count() == 2
    assert feed._auto_scroll_enabled is True

    feed.add_assistant_message("Greetings! How can I help?")
    assert feed._layout.count() == 3

    feed.add_tool_card("system_info", {}, "CPU: 12%", True, 0.02)
    assert feed._layout.count() == 4

    # Test manual scroll detection
    feed.verticalScrollBar().setMaximum(500)
    feed.verticalScrollBar().setValue(100)  # User scrolled up
    assert feed._auto_scroll_enabled is False

    # Adding user message re-enables auto-scroll
    feed.add_user_message("Next question")
    assert feed._auto_scroll_enabled is True

    feed.clear_feed()
    assert feed._layout.count() == 1  # All items removed except trailing stretch
    assert feed._auto_scroll_enabled is True


def test_status_panel_widget(qapp: Any) -> None:
    """Verify StatusPanelWidget state updates, telemetry refresh, and labels."""
    config = EagleConfig()
    panel = StatusPanelWidget(config=config)

    panel.update_state(AssistantState.LISTENING_FOR_WAKE_WORD.value)
    assert "LISTENING" in panel._state_val.text()

    panel.update_state(AssistantState.CAPTURING_COMMAND.value)
    assert "CAPTURING" in panel._state_val.text()

    panel.update_state(AssistantState.SPEAKING.value)
    assert "SPEAKING" in panel._state_val.text()

    # Telemetry refresh does not raise and sets non-negative values
    panel.refresh_telemetry()
    assert panel._cpu_bar.value() >= 0
    assert panel._ram_bar.value() >= 0


def test_input_bar_widget(qapp: Any) -> None:
    """Verify InputBarWidget text typing, send button state, and signal emission."""
    input_bar = InputBarWidget()
    assert input_bar._send_btn.isEnabled() is False

    # Typing enables send button
    input_bar._input_field.setText("What is the battery level?")
    assert input_bar._send_btn.isEnabled() is True

    # Submitting emits signal and clears input field
    submitted_texts: list[str] = []
    input_bar.text_submitted.connect(lambda t: submitted_texts.append(t))
    input_bar._on_submit()

    assert len(submitted_texts) == 1
    assert submitted_texts[0] == "What is the battery level?"
    assert input_bar._input_field.text() == ""
    assert input_bar._send_btn.isEnabled() is False

    # Mic toggle signal
    mic_events: list[bool] = []
    input_bar.mic_toggled.connect(lambda: mic_events.append(True))
    input_bar._mic_btn.click()
    assert len(mic_events) == 1

    # Clear requested signal
    clear_events: list[bool] = []
    input_bar.clear_requested.connect(lambda: clear_events.append(True))
    input_bar._clear_btn.click()
    assert len(clear_events) == 1


def test_settings_dialog_save(qapp: Any, tmp_path: Path) -> None:
    """Verify SettingsDialog modifies configuration and saves preferences to disk."""
    config = EagleConfig()
    dialog = SettingsDialog(config=config, config_path=tmp_path / "config.json")

    # Modify settings in UI widgets
    dialog._ww_enabled.setChecked(True)
    dialog._ww_phrase.setText("hey assistant")
    dialog._ww_sens.setValue(75)
    dialog._ai_provider.setCurrentText("ollama")
    dialog._ai_model.setText("llama3.2")
    dialog._confirm_actions.setChecked(False)

    saved_configs: list[EagleConfig] = []
    dialog.settings_saved.connect(lambda c: saved_configs.append(c))

    # Trigger save
    dialog._save_settings()

    assert len(saved_configs) == 1
    updated = saved_configs[0]
    assert updated.audio.wake_word_enabled is True
    assert updated.audio.wake_word_phrase == "hey assistant"
    assert updated.audio.wake_word_sensitivity == 0.75
    assert updated.ai.provider == "ollama"
    assert updated.ai.model_name == "llama3.2"
    assert updated.security.confirm_sensitive_actions is False


def test_event_bus_qt_bridge(qapp: Any) -> None:
    """Verify EventBusQtBridge receives EventBus events and forwards them to Qt signals."""
    event_bus = EventBus()
    bridge = EventBusQtBridge(event_bus)

    audio_levels: list[float] = []
    state_changes: list[tuple[str, str, str]] = []
    transcriptions: list[tuple[str, float]] = []
    speech_outputs: list[str] = []
    tool_events: list[tuple[str, bool, str, float]] = []
    errors: list[tuple[str, str]] = []

    bridge.sig_audio_level.connect(lambda a: audio_levels.append(a))
    bridge.sig_state_changed.connect(
        lambda old, new, reason: state_changes.append((old, new, reason))
    )
    bridge.sig_speech_transcribed.connect(lambda text, conf: transcriptions.append((text, conf)))
    bridge.sig_speech_output_requested.connect(lambda text: speech_outputs.append(text))
    bridge.sig_tool_completed.connect(
        lambda name, ok, res, dur: tool_events.append((name, ok, res, dur))
    )
    bridge.sig_error_occurred.connect(lambda msg, sub: errors.append((msg, sub)))

    # 1. Audio level
    event_bus.publish(AudioLevelEvent(amplitude=0.82))
    assert len(audio_levels) == 1
    assert audio_levels[0] == 0.82

    # 2. State change
    event_bus.publish(
        ListeningStateChangedEvent(
            old_state="IDLE", new_state="LISTENING_FOR_WAKE_WORD", reason="start"
        )
    )
    assert len(state_changes) == 1
    assert state_changes[0] == ("IDLE", "LISTENING_FOR_WAKE_WORD", "start")

    # 3. Speech transcribed
    event_bus.publish(SpeechTranscribedEvent(text="open edge", confidence=0.98))
    assert len(transcriptions) == 1
    assert transcriptions[0] == ("open edge", 0.98)

    # 4. Speech output requested
    event_bus.publish(SpeechOutputRequestedEvent(text="Opening Edge browser."))
    assert len(speech_outputs) == 1
    assert speech_outputs[0] == "Opening Edge browser."

    # 5. Tool completed
    event_bus.publish(
        ToolExecutionCompletedEvent(
            tool_name="launch_app",
            success=True,
            result="Launched app",
        )
    )
    assert len(tool_events) == 1
    assert tool_events[0][0] == "launch_app"
    assert tool_events[0][1] is True

    # 6. Error occurred
    event_bus.publish(ErrorOccurredEvent(error_type="NetworkError", message="Host unreachable"))
    assert len(errors) == 1
    assert errors[0] == ("Host unreachable", "NetworkError")

    # Detach bridge
    bridge.detach()
    event_bus.publish(AudioLevelEvent(amplitude=0.1))
    assert len(audio_levels) == 1  # No new event received after detach


def test_main_window_instantiation_and_lifecycle(qapp: Any) -> None:
    """Verify MainWindow integrates all UI sub-widgets and terminates cleanly."""
    config = EagleConfig()
    event_bus = EventBus()
    registry = ToolRegistry()
    mock_ai = MockAIProvider()
    orchestrator = AIOrchestrator(provider=mock_ai, tool_registry=registry, event_bus=event_bus)
    tts = MockTTSEngine()
    stt = MockSTTEngine()
    wake_word = MockWakeWordEngine()
    router = CommandRouter(
        config=config,
        tool_registry=registry,
        event_bus=event_bus,
        ai_orchestrator=orchestrator,
    )
    listener = ContinuousListener(
        config=config,
        event_bus=event_bus,
        wake_word_engine=wake_word,
        stt_engine=stt,
        tts_engine=tts,
        command_router=router,
    )

    window = MainWindow(
        config=config,
        event_bus=event_bus,
        command_router=router,
        ai_orchestrator=orchestrator,
        continuous_listener=listener,
    )

    assert window.windowTitle() == config.ui.window_title
    assert window.feed_widget is not None
    assert window.status_panel is not None
    assert window.input_bar is not None
    assert window.mic_indicator is not None
    assert window.visualizer_widget is not None

    # Initial greeting is populated
    assert window.feed_widget._layout.count() >= 2

    # Speech transcribed triggers user bubble
    window._on_speech_transcribed("open calculator", 0.95)
    assert window.feed_widget._layout.count() >= 3

    # Speech output triggers assistant bubble
    window._on_speech_output("Launching calculator.")
    assert window.feed_widget._layout.count() >= 4

    # Close window cleanly
    window.close()
    assert listener.is_active() is False


def test_settings_dialog_ai_tab_features(qapp: Any, tmp_path: Path) -> None:
    """Verify SettingsDialog API key visibility toggle and connection test button."""
    from PySide6.QtWidgets import QLineEdit

    config = EagleConfig()
    dialog = SettingsDialog(config=config, config_path=tmp_path / "config.json")

    # 1. API key masked by default
    assert dialog._ai_key.echoMode() == QLineEdit.EchoMode.Password
    assert dialog._key_toggle_btn.text() == "👁️ Show"

    # Toggle show
    dialog._key_toggle_btn.click()
    assert dialog._ai_key.echoMode() == QLineEdit.EchoMode.Normal
    assert dialog._key_toggle_btn.text() == "🔒 Hide"

    # Toggle hide
    dialog._key_toggle_btn.click()
    assert dialog._ai_key.echoMode() == QLineEdit.EchoMode.Password

    # 2. Test connection button triggers asynchronous health check feedback
    import time

    dialog._ai_provider.setCurrentText("openai")
    dialog._ai_key.setText("")  # Empty key
    dialog._test_conn_btn.click()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not dialog._test_conn_btn.isEnabled():
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()
    assert dialog._test_conn_btn.isEnabled()
    assert "❌" in dialog._conn_status_label.text()
    assert "Missing API key" in dialog._conn_status_label.text()
    dialog.reject()
    dialog.deleteLater()
    qapp.processEvents()


def test_status_panel_ai_status_rendering(qapp: Any) -> None:
    """Verify StatusPanelWidget accurately displays AI provider, model, and connectivity states."""
    config = EagleConfig()
    panel = StatusPanelWidget(config=config)

    # 1. Healthy online state
    panel.update_ai_status({
        "provider": "openai",
        "model": "gpt-4o-mini",
        "is_available": True,
        "is_healthy": True,
        "offline_mode": False,
    })
    assert "OPENAI (gpt-4o-mini) • Online" in panel._provider_label.text()

    # 2. Missing API key state
    panel.update_ai_status({
        "provider": "openai",
        "model": "gpt-4o-mini",
        "is_available": False,
        "is_healthy": False,
        "offline_mode": False,
    })
    assert "OPENAI (No API Key)" in panel._provider_label.text()

    # 3. Connection failure / offline state
    panel.update_ai_status({
        "provider": "openai",
        "model": "gpt-4o-mini",
        "is_available": True,
        "is_healthy": False,
        "offline_mode": False,
    })
    assert "OPENAI (Unavailable)" in panel._provider_label.text()


def test_settings_dialog_provider_switching_updates_base_url_and_models(
    qapp: Any, tmp_path: Path
) -> None:
    """Verify switching providers in SettingsDialog dynamically updates default Base URLs and models."""
    cfg = EagleConfig(ai=AIConfig(provider="ollama", model_name="qwen2.5:3b", offline_mode=True))
    dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

    # 1. Switch to OpenAI
    dialog._ai_provider.setCurrentText("openai")
    assert dialog._ai_base_url.text() == "https://api.openai.com/v1"
    assert dialog._ai_model.text() == "gpt-4o-mini"
    assert dialog._ai_offline_mode.isChecked() is False

    # 2. Switch to Groq
    dialog._ai_provider.setCurrentText("groq")
    assert dialog._ai_base_url.text() == "https://api.groq.com/openai/v1"
    assert dialog._ai_model.text() == "openai/gpt-oss-20b"
    assert dialog._ai_offline_mode.isChecked() is False

    # 3. Switch back to Ollama
    dialog._ai_provider.setCurrentText("ollama")
    assert dialog._ai_base_url.text() == "http://localhost:11434/v1"
    assert dialog._ai_model.text() == "qwen2.5:3b"


def test_settings_dialog_save_persists_openai_and_offline_false(
    qapp: Any, tmp_path: Path
) -> None:
    """Verify SettingsDialog save persists selected cloud provider and offline_mode=False to disk."""
    config_file = tmp_path / "config.json"
    init_cfg = EagleConfig(
        ai=AIConfig(
            provider="ollama",
            model_name="qwen2.5:3b",
            base_url="http://localhost:11434/v1",
            offline_mode=True,
        )
    )
    dialog = SettingsDialog(config=init_cfg, config_path=config_file)

    # User switches to OpenAI and unchecks offline mode
    dialog._ai_provider.setCurrentText("openai")
    dialog._ai_offline_mode.setChecked(False)

    saved_configs: list[EagleConfig] = []
    dialog.settings_saved.connect(lambda c: saved_configs.append(c))

    dialog._save_settings()

    # Emitted config validation
    assert len(saved_configs) == 1
    updated = saved_configs[0]
    assert updated.ai.provider == "openai"
    assert updated.ai.model_name == "gpt-4o-mini"
    assert updated.ai.base_url == "https://api.openai.com/v1"
    assert updated.ai.offline_mode is False

    # File on disk validation
    assert config_file.exists()
    reloaded = load_config(config_file)
    assert reloaded.ai.provider == "openai"
    assert reloaded.ai.model_name == "gpt-4o-mini"
    assert reloaded.ai.base_url == "https://api.openai.com/v1"
    assert reloaded.ai.offline_mode is False


def test_main_window_settings_saved_reconfigures_orchestrator_and_dashboard(
    qapp: Any, tmp_path: Path
) -> None:
    """Verify MainWindow._on_settings_saved propagates configuration to AIOrchestrator and StatusPanel."""
    config_file = tmp_path / "config.json"
    init_cfg = EagleConfig(
        ai=AIConfig(
            provider="mock",
            model_name="mock-model",
            offline_mode=False,
        )
    )
    event_bus = EventBus()
    registry = ToolRegistry()
    orchestrator = AIOrchestrator(
        config=init_cfg,
        provider=MockAIProvider(),
        tool_registry=registry,
        event_bus=event_bus,
    )
    router = CommandRouter(
        config=init_cfg,
        tool_registry=registry,
        event_bus=event_bus,
        ai_orchestrator=orchestrator,
    )
    listener = ContinuousListener(
        config=init_cfg,
        event_bus=event_bus,
        wake_word_engine=MockWakeWordEngine(),
        stt_engine=MockSTTEngine(),
        tts_engine=MockTTSEngine(),
        command_router=router,
    )

    window = MainWindow(
        config=init_cfg,
        event_bus=event_bus,
        command_router=router,
        ai_orchestrator=orchestrator,
        continuous_listener=listener,
        config_path=config_file,
    )

    # Initial dashboard check
    assert "MOCK" in window.status_panel._provider_label.text().upper()

    # User modifies settings in dialog to OpenAI
    new_cfg = EagleConfig(
        ai=AIConfig(
            provider="openai",
            model_name="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
            api_key=None,
            offline_mode=False,
        )
    )

    window._on_settings_saved(new_cfg)

    # Orchestrator reconfiguration check
    assert isinstance(window.ai_orchestrator.provider, OpenAICompatibleProvider)
    assert window.ai_orchestrator.config.ai.provider == "openai"
    assert window.ai_orchestrator.config.ai.model_name == "gpt-4o-mini"
    assert window.ai_orchestrator.config.ai.offline_mode is False

    # Status panel UI synchronization check
    assert "OPENAI (No API Key)" in window.status_panel._provider_label.text()
    assert "Network Enabled" in window.status_panel._offline_mode_badge.text()


def test_settings_dialog_credential_status_and_masking(qapp: Any, tmp_path: Path) -> None:
    """Verify SettingsDialog credential masking, visibility toggle, and status indicators."""
    backend = InMemoryCredentialBackend()
    set_credential_backend(backend)
    try:
        cfg = EagleConfig(ai=AIConfig(provider="openai", offline_mode=False))
        dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

        # Initial state with no key saved
        assert "No API Key" in dialog._cred_status_label.text()
        assert not dialog._key_delete_btn.isEnabled()
        assert dialog._ai_key.text() == ""

        # Typing a key updates status
        dialog._ai_key.setText("sk-typed-test-key")
        dialog._on_key_text_edited("sk-typed-test-key")
        assert "Key updated" in dialog._cred_status_label.text()
        assert dialog._key_delete_btn.isEnabled()

        # Masking / Unmasking toggle
        from PySide6.QtWidgets import QLineEdit

        assert dialog._ai_key.echoMode() == QLineEdit.EchoMode.Password
        dialog._key_toggle_btn.click()
        assert dialog._ai_key.echoMode() == QLineEdit.EchoMode.Normal
        assert "Hide" in dialog._key_toggle_btn.text()
        dialog._key_toggle_btn.click()
        assert dialog._ai_key.echoMode() == QLineEdit.EchoMode.Password
        assert "Show" in dialog._key_toggle_btn.text()
    finally:
        reset_credential_backend()


def test_settings_dialog_replace_openai_key_preserves_groq(qapp: Any, tmp_path: Path) -> None:
    """Verify replacing OpenAI API key persists new key and leaves Groq key completely untouched."""
    backend = InMemoryCredentialBackend()
    set_credential_backend(backend)
    try:
        store_credential("openai", "sk-openai-original")
        store_credential("groq", "gsk-groq-original")

        cfg = EagleConfig(ai=AIConfig(provider="openai", offline_mode=False))
        dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

        assert "Key saved" in dialog._cred_status_label.text()
        assert dialog._key_delete_btn.isEnabled()

        # Enter replacement key for OpenAI
        dialog._ai_key.setText("sk-openai-replacement")
        dialog._on_key_text_edited("sk-openai-replacement")
        assert "Key updated" in dialog._cred_status_label.text()

        dialog._save_settings()

        # Check credentials in storage
        assert get_credential("openai") == "sk-openai-replacement"
        assert get_credential("groq") == "gsk-groq-original"
    finally:
        reset_credential_backend()


def test_settings_dialog_replace_groq_key_preserves_openai(qapp: Any, tmp_path: Path) -> None:
    """Verify replacing Groq API key persists new key and leaves OpenAI key completely untouched."""
    backend = InMemoryCredentialBackend()
    set_credential_backend(backend)
    try:
        store_credential("openai", "sk-openai-original")
        store_credential("groq", "gsk-groq-original")

        cfg = EagleConfig(ai=AIConfig(provider="groq", offline_mode=False))
        dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

        assert "Key saved" in dialog._cred_status_label.text()

        # Enter replacement key for Groq
        dialog._ai_key.setText("gsk-groq-replacement")
        dialog._on_key_text_edited("gsk-groq-replacement")
        assert "Key updated" in dialog._cred_status_label.text()

        dialog._save_settings()

        # Check credentials in storage
        assert get_credential("groq") == "gsk-groq-replacement"
        assert get_credential("openai") == "sk-openai-original"
    finally:
        reset_credential_backend()


def test_settings_dialog_delete_key_confirmation_and_isolation(qapp: Any, tmp_path: Path) -> None:
    """Verify deleting API key asks for confirmation, cancels safely, and deletes only targeted provider."""
    backend = InMemoryCredentialBackend()
    set_credential_backend(backend)
    try:
        store_credential("openai", "sk-openai-orig")
        store_credential("groq", "gsk-groq-orig")

        cfg = EagleConfig(ai=AIConfig(provider="openai", offline_mode=False))
        dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

        assert "Key saved" in dialog._cred_status_label.text()

        # Case 1: User clicks Cancel on the confirmation box -> key is NOT deleted
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Cancel):
            dialog._on_delete_key_clicked()

        assert "Key saved" in dialog._cred_status_label.text()
        assert "openai" not in dialog._staged_deletions

        # Case 2: User clicks Yes on the confirmation box -> key deletion is staged
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            dialog._on_delete_key_clicked()

        assert "Key deleted" in dialog._cred_status_label.text()
        assert not dialog._key_delete_btn.isEnabled()
        assert "openai" in dialog._staged_deletions

        # Save settings to commit
        dialog._save_settings()

        # OpenAI key deleted, Groq key untouched
        assert get_credential("openai") is None
        assert get_credential("groq") == "gsk-groq-orig"
    finally:
        reset_credential_backend()


def test_settings_dialog_cancel_preserves_backend_credentials(qapp: Any, tmp_path: Path) -> None:
    """Verify cancelling SettingsDialog leaves persistent credentials completely untouched."""
    backend = InMemoryCredentialBackend()
    set_credential_backend(backend)
    try:
        store_credential("openai", "sk-openai-safe")

        cfg = EagleConfig(ai=AIConfig(provider="openai", offline_mode=False))
        dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

        # User stages a deletion and confirms it in the prompt
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            dialog._on_delete_key_clicked()

        assert "Key deleted" in dialog._cred_status_label.text()

        # User clicks Cancel on the dialog
        dialog.reject()

        # The credential in backend was NEVER deleted because _save_settings() was not called
        assert get_credential("openai") == "sk-openai-safe"
    finally:
        reset_credential_backend()


def test_settings_dialog_provider_switching_dynamic_loading(qapp: Any, tmp_path: Path) -> None:
    """Verify switching providers dynamically loads correct credential status and preserves edits."""
    backend = InMemoryCredentialBackend()
    set_credential_backend(backend)
    try:
        store_credential("openai", "sk-openai-saved")
        # Groq has NO saved key

        cfg = EagleConfig(ai=AIConfig(provider="openai", offline_mode=False))
        dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")

        # OpenAI shows Key saved
        assert "Key saved" in dialog._cred_status_label.text()

        # Switch to Groq -> should show No API Key
        dialog._ai_provider.setCurrentText("groq")
        assert "No API Key" in dialog._cred_status_label.text()
        assert not dialog._key_delete_btn.isEnabled()

        # Enter key for Groq
        dialog._ai_key.setText("gsk-groq-staged-key")
        dialog._on_key_text_edited("gsk-groq-staged-key")
        assert "Key updated" in dialog._cred_status_label.text()

        # Switch back to OpenAI -> should restore OpenAI Key saved status
        dialog._ai_provider.setCurrentText("openai")
        assert "Key saved" in dialog._cred_status_label.text()

        # Switch back to Groq -> should restore staged key
        dialog._ai_provider.setCurrentText("groq")
        assert dialog._ai_key.text() == "gsk-groq-staged-key"
        assert "Key updated" in dialog._cred_status_label.text()

        # Save preferences
        dialog._save_settings()

        # Both keys are now in backend
        assert get_credential("openai") == "sk-openai-saved"
        assert get_credential("groq") == "gsk-groq-staged-key"
    finally:
        reset_credential_backend()


