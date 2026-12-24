"""Unit and regression tests for EAGLE unified conversation pipeline (Phase 1).

Validates:
- Direct routing of typed GUI messages to AIOrchestrator.
- Protection against premature regex interception for natural language queries.
- Direct delivery of AI responses to the GUI feed independently of audio/TTS.
- GUI resilience against TTS failures and background-thread exceptions.
- Separation of text and voice modes (no mic wake-up or follow-up loop on typed messages).
- Context retention and multi-turn consistency in ConversationManager.
- Clear, visible handling of unavailable providers and authentication/network errors.
"""

import time
from typing import Any
from unittest.mock import MagicMock

from eagle.core.config import AIConfig, EagleConfig
from eagle.core.events import (
    AIResponseGeneratedEvent,
    EventBus,
    SpeechOutputFinishedEvent,
    SpeechOutputRequestedEvent,
)
from eagle.core.exceptions import SynthesisError
from eagle.services.ai_provider import AIOrchestrator, MockAIProvider
from eagle.services.command_router import CommandIntent, CommandRouter
from eagle.services.continuous_listener import AssistantState, ContinuousListener
from eagle.services.stt import MockSTTEngine
from eagle.services.tts import MockTTSEngine
from eagle.services.wake_word import MockWakeWordEngine
from eagle.tools.registry import ToolRegistry
from eagle.ui.main_window import MainWindow


def _create_test_window(
    provider: Any | None = None,
    tts_engine: Any | None = None,
) -> tuple[MainWindow, AIOrchestrator, ContinuousListener, EventBus]:
    """Helper to instantiate a fully-wired MainWindow for testing."""
    config = EagleConfig(ai=AIConfig(provider="mock"))
    event_bus = EventBus()
    registry = ToolRegistry()
    ai_provider = provider or MockAIProvider()
    orchestrator = AIOrchestrator(
        config=config,
        provider=ai_provider,
        tool_registry=registry,
        event_bus=event_bus,
    )
    tts = tts_engine or MockTTSEngine()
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
        ai_orchestrator=orchestrator,
    )
    window = MainWindow(
        config=config,
        event_bus=event_bus,
        command_router=router,
        ai_orchestrator=orchestrator,
        continuous_listener=listener,
    )
    return window, orchestrator, listener, event_bus


def _cleanup_test_window(window: MainWindow, qapp: Any) -> None:
    """Drain worker queue, close window cleanly, and destroy Qt object on main thread."""
    window._ui_command_queue.join()
    qapp.processEvents()
    window.close()
    window.deleteLater()
    qapp.processEvents()


def test_typed_message_reaches_ai_orchestrator(qapp: Any) -> None:
    """Verify that typed user messages reach AIOrchestrator and produce GUI responses."""
    window, orchestrator, listener, event_bus = _create_test_window()

    initial_bubble_count = window.feed_widget._layout.count()

    # User submits conversational query
    window._on_user_input("What is the capital of France?")

    # Wait deterministically for FIFO worker thread to finish processing
    window._ui_command_queue.join()
    qapp.processEvents()

    # Verify conversation history has the turn
    messages = orchestrator.conversation.get_messages()
    assert any(m.role == "user" and "capital of France" in (m.content or "") for m in messages)
    assert any(m.role == "assistant" for m in messages)

    # Verify GUI feed received both the user bubble and the assistant response
    final_bubble_count = window.feed_widget._layout.count()
    assert final_bubble_count >= initial_bubble_count + 2

    _cleanup_test_window(window, qapp)


def test_open_and_search_not_prematurely_rejected(qapp: Any) -> None:
    """Verify natural-language queries starting with 'open' or 'search' reach AI reasoning."""
    window, orchestrator, listener, event_bus = _create_test_window()

    # 1. Query starting with 'open' but pointing to a website/topic
    window._on_user_input("open youtube in brave")
    window._ui_command_queue.join()
    qapp.processEvents()

    messages = orchestrator.conversation.get_messages()
    assert any("open youtube in brave" in (m.content or "") for m in messages)

    # 2. Query starting with 'search'
    window._on_user_input("search for latest developments in quantum physics")
    window._ui_command_queue.join()
    qapp.processEvents()

    messages2 = orchestrator.conversation.get_messages()
    assert any("search for latest developments" in (m.content or "") for m in messages2)

    _cleanup_test_window(window, qapp)


def test_ai_response_appears_in_gui_without_tts(qapp: Any) -> None:
    """Verify that AIResponseGeneratedEvent delivers responses to GUI feed directly."""
    window, orchestrator, listener, event_bus = _create_test_window()

    initial_count = window.feed_widget._layout.count()

    # Directly fire AIResponseGeneratedEvent without any speech event
    event_bus.publish(AIResponseGeneratedEvent(text="Direct response arrived without speech."))
    qapp.processEvents()

    new_count = window.feed_widget._layout.count()
    assert new_count == initial_count + 1

    _cleanup_test_window(window, qapp)


def test_tts_failure_does_not_suppress_gui_response(qapp: Any) -> None:
    """Verify that TTS engine exceptions do not prevent assistant responses from appearing in GUI."""

    class FailingTTSEngine(MockTTSEngine):
        def speak(self, text: str, interruptible: bool = True) -> None:
            raise SynthesisError("SAPI5 initialization failed.")

    window, orchestrator, listener, event_bus = _create_test_window(tts_engine=FailingTTSEngine())

    initial_count = window.feed_widget._layout.count()

    window._on_user_input("Tell me a joke")
    window._ui_command_queue.join()
    qapp.processEvents()

    # Response bubble MUST be present in GUI despite TTS failure
    final_count = window.feed_widget._layout.count()
    assert final_count >= initial_count + 2

    _cleanup_test_window(window, qapp)


def test_background_exception_produces_visible_gui_error(qapp: Any) -> None:
    """Verify that unhandled exceptions in background processing render a visible error in GUI."""
    window, orchestrator, listener, event_bus = _create_test_window()

    # Force orchestrator to fail with an unhandled exception
    orchestrator.process_query = MagicMock(side_effect=RuntimeError("Unexpected subsystem crash"))  # type: ignore[method-assign]

    initial_count = window.feed_widget._layout.count()

    window._on_user_input("Perform complex analysis")
    window._ui_command_queue.join()
    qapp.processEvents()

    # An error bubble MUST be displayed in the feed
    final_count = window.feed_widget._layout.count()
    assert final_count >= initial_count + 2

    _cleanup_test_window(window, qapp)


def test_text_input_does_not_activate_microphone_followup(qapp: Any) -> None:
    """Verify that typed text responses (origin='text') do not trigger voice follow-up or open mic."""
    window, orchestrator, listener, event_bus = _create_test_window()

    # Put listener in listening state (listening for wake word)
    listener.start()
    assert listener.state in (AssistantState.SLEEPING, AssistantState.LISTENING_FOR_WAKE_WORD)
    initial_state = listener.state

    # Publish speech request originating from typed text
    event_bus.publish(SpeechOutputRequestedEvent(text="Here is your answer.", origin="text"))
    qapp.processEvents()

    # State MUST remain in initial listening state (not transition to SPEAKING)
    assert listener.state == initial_state
    assert listener.state != AssistantState.SPEAKING

    # When speech finishes, it MUST NOT transition to AWAITING_FOLLOWUP
    event_bus.publish(SpeechOutputFinishedEvent(text="Here is your answer."))
    qapp.processEvents()

    assert listener.state == initial_state
    assert listener.state != AssistantState.AWAITING_FOLLOWUP

    listener.stop()
    _cleanup_test_window(window, qapp)


def test_conversation_history_consistency_and_no_duplicates(qapp: Any) -> None:
    """Verify multi-turn history consistency and absence of duplicate response bubbles."""
    window, orchestrator, listener, event_bus = _create_test_window()

    # Turn 1
    window._on_user_input("First query")
    window._ui_command_queue.join()
    qapp.processEvents()

    # Turn 2
    window._on_user_input("Second query")
    window._ui_command_queue.join()
    qapp.processEvents()

    messages = orchestrator.conversation.get_messages()
    # Expect 1 system prompt + 2 user messages + 2 assistant messages = 5
    assert len(messages) == 5
    assert messages[1].content == "First query"
    assert messages[3].content == "Second query"

    # Verify no duplicate bubbles were added in feed (initial greeting is 2 widgets, + 2 user + 2 assistant = 6)
    assert window.feed_widget._layout.count() == 6

    _cleanup_test_window(window, qapp)


def test_provider_unavailable_behavior(qapp: Any) -> None:
    """Verify helpful GUI response when AI provider is unavailable and local commands still work."""
    window, orchestrator, listener, event_bus = _create_test_window()

    # Simulate AI provider unavailable (e.g. no API key configured)
    orchestrator.is_available = MagicMock(return_value=False)  # type: ignore[method-assign]

    # Conversational query while offline produces informative guidance
    window._on_user_input("Who discovered penicillin?")
    window._ui_command_queue.join()
    qapp.processEvents()

    # Informative message must be displayed
    assert window.feed_widget._layout.count() >= 4

    # Direct allowed system command (e.g. quit/exit) is handled safely
    route = window.command_router.route("exit")
    assert route.intent == CommandIntent.SYSTEM_CONTROL

    _cleanup_test_window(window, qapp)


def test_provider_errors_produce_visible_explanations(qapp: Any) -> None:
    """Verify that AuthenticationError and NetworkTimeoutError render visible explanations."""
    window, orchestrator, listener, event_bus = _create_test_window()

    # 1. Test AuthenticationError
    mock_provider = MockAIProvider(simulate_error="auth")
    orchestrator.provider = mock_provider

    resp_auth = orchestrator.process_query("Test auth failure", origin="text")
    qapp.processEvents()
    assert "Authentication Error" in resp_auth

    # 2. Test NetworkTimeoutError
    mock_provider.simulate_error = "timeout"
    resp_timeout = orchestrator.process_query("Test timeout failure", origin="text")
    qapp.processEvents()
    assert "unavailable" in resp_timeout.lower() or "timeout" in resp_timeout.lower()

    _cleanup_test_window(window, qapp)


def test_rapid_gui_submissions_are_serialized_fifo(qapp: Any) -> None:
    """Verify rapid typed messages execute strictly one-at-a-time in FIFO order."""
    import threading

    order: list[str] = []
    active_count = 0
    max_concurrent = 0
    lock = threading.Lock()

    window, orchestrator, listener, event_bus = _create_test_window()

    def slow_process_query(user_query: str, origin: str = "text") -> str:
        nonlocal active_count, max_concurrent
        with lock:
            active_count += 1
            max_concurrent = max(max_concurrent, active_count)
        time.sleep(0.05)
        with lock:
            order.append(user_query)
            active_count -= 1
        event_bus.publish(AIResponseGeneratedEvent(text=f"Reply: {user_query}"))
        return f"Reply: {user_query}"

    orchestrator.process_query = slow_process_query  # type: ignore[method-assign]

    for i in range(4):
        window._on_user_input(f"Message {i}")

    window._ui_command_queue.join()
    qapp.processEvents()

    assert max_concurrent == 1
    assert order == ["Message 0", "Message 1", "Message 2", "Message 3"]

    _cleanup_test_window(window, qapp)


def test_voice_and_text_origins_propagate_through_unified_router() -> None:
    """Verify voice transcriptions keep origin='voice' and typed commands keep origin='text'."""
    from eagle.core.events import SpeechTranscribedEvent, TextCommandReceivedEvent

    bus = EventBus()
    spoken_events: list[SpeechOutputRequestedEvent] = []
    bus.subscribe(SpeechOutputRequestedEvent, lambda e: spoken_events.append(e))

    orchestrator = AIOrchestrator(provider=MockAIProvider(), event_bus=bus)
    router = CommandRouter(event_bus=bus, ai_orchestrator=orchestrator)

    # Voice transcription -> must route through AI with origin='voice'
    bus.publish(SpeechTranscribedEvent(text="open youtube", is_final=True))
    assert len(spoken_events) >= 1
    assert spoken_events[-1].origin == "voice"

    # Typed text -> must route through AI with origin='text'
    bus.publish(TextCommandReceivedEvent(text="hello eagle"))
    assert spoken_events[-1].origin == "text"

    # Offline fallback typed command -> must preserve origin='text' on speech & tool events
    from eagle.core.events import ToolExecutionRequestedEvent

    tool_events: list[ToolExecutionRequestedEvent] = []
    bus.subscribe(ToolExecutionRequestedEvent, lambda e: tool_events.append(e))
    offline_router = CommandRouter(event_bus=bus, ai_orchestrator=None)
    offline_router.handle_message("search for python", origin="text")
    assert spoken_events[-1].origin == "text"
    assert tool_events[-1].origin == "text"
    assert router is not None


def test_conversation_manager_pruning_drops_orphaned_tool_messages() -> None:
    """Verify history pruning never leaves an orphaned role='tool' message after system prompt."""
    from eagle.services.ai_provider import ConversationManager, ToolCall

    cm = ConversationManager(system_prompt="You are EAGLE.", max_turns=2)
    # max_messages = 1 + 2*2 = 5
    cm.add_user_message("first")
    cm.add_assistant_message(None, tool_calls=[ToolCall(id="c1", tool_name="system_info", arguments={})])
    cm.add_tool_result("c1", "system_info", "CPU 10%")
    cm.add_assistant_message("CPU is 10%.")
    cm.add_user_message("second")
    cm.add_assistant_message("Second reply.")

    msgs = cm.get_messages()
    assert msgs[0].role == "system"
    assert msgs[1].role != "tool"
    assert all(m.role != "tool" or msgs[idx - 1].role == "assistant" for idx, m in enumerate(msgs))


def test_blank_gui_submission_is_ignored(qapp: Any) -> None:
    """Verify empty or whitespace-only typed messages do not create bubbles or invoke AI."""
    window, orchestrator, listener, event_bus = _create_test_window()
    initial_count = window.feed_widget._layout.count()
    orchestrator.process_query = MagicMock()  # type: ignore[method-assign]

    window._on_user_input("   \t  ")
    qapp.processEvents()

    assert window.feed_widget._layout.count() == initial_count
    orchestrator.process_query.assert_not_called()

    _cleanup_test_window(window, qapp)


def test_error_occurred_event_is_visible_in_gui(qapp: Any) -> None:
    """Verify ErrorOccurredEvent displays a visible error message in the GUI feed."""
    from eagle.core.events import ErrorOccurredEvent

    window, orchestrator, listener, event_bus = _create_test_window()
    initial_count = window.feed_widget._layout.count()

    event_bus.publish(ErrorOccurredEvent(error_type="AI", message="Provider crashed"))
    qapp.processEvents()

    assert window.feed_widget._layout.count() == initial_count + 1

    _cleanup_test_window(window, qapp)


def test_offline_policy_violation_produces_visible_gui_response() -> None:
    """Verify OfflinePolicyViolationError is reported visibly via AIResponseGeneratedEvent."""
    from eagle.core.exceptions import OfflinePolicyViolationError

    bus = EventBus()
    ai_events: list[AIResponseGeneratedEvent] = []
    bus.subscribe(AIResponseGeneratedEvent, lambda e: ai_events.append(e))

    provider = MagicMock(spec=MockAIProvider)
    provider.is_available.return_value = True
    provider.generate_response.side_effect = OfflinePolicyViolationError(
        "Cloud AI blocked in strict offline mode."
    )

    orchestrator = AIOrchestrator(provider=provider, event_bus=bus)
    result = orchestrator.process_query("Tell me the weather", origin="text")

    assert "Offline Mode Policy" in result
    assert len(ai_events) == 1
    assert "Offline Mode Policy" in ai_events[0].text
