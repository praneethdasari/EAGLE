"""Regression and packaging tests for Phase 4E hardening.

Covers:
1. User-facing truncation notice when AIResponse.finish_reason == "length".
2. No truncation notice when finish_reason == "stop".
3. eagle.spec inclusion of eagle.core.secrets and faster_whisper data files.
4. requirements.txt alignment with runtime dependencies.
"""

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from eagle.core.config import AIConfig, EagleConfig
from eagle.core.events import AIResponseGeneratedEvent, EventBus, SpeechOutputRequestedEvent
from eagle.services.ai_provider import AIOrchestrator, AIResponse


class TestTruncatedResponseNotice:
    """Verify truncated AI responses (finish_reason='length') surface a clear notice."""

    def _make_orchestrator(self, response: AIResponse) -> tuple[AIOrchestrator, list[Any]]:
        cfg = EagleConfig(ai=AIConfig(provider="mock", model_name="mock-model"))
        provider = MagicMock()
        provider.generate_response.return_value = response
        event_bus = EventBus()
        events: list[Any] = []
        event_bus.subscribe(AIResponseGeneratedEvent, lambda e: events.append(e))
        event_bus.subscribe(SpeechOutputRequestedEvent, lambda e: events.append(e))
        orch = AIOrchestrator(config=cfg, provider=provider, event_bus=event_bus)
        return orch, events

    def test_length_finish_reason_appends_truncation_notice(self) -> None:
        resp = AIResponse(content="Partial answer", finish_reason="length")
        orch, events = self._make_orchestrator(resp)

        returned = orch.process_query("Explain everything")

        assert returned.startswith("Partial answer")
        assert "truncated" in returned.lower()
        assert "ai.max_tokens" in returned

        ai_events = [e for e in events if isinstance(e, AIResponseGeneratedEvent)]
        assert len(ai_events) == 1
        assert ai_events[0].text == returned

        # TTS speaks clean model text; conversation history stores clean model text
        tts_events = [e for e in events if isinstance(e, SpeechOutputRequestedEvent)]
        assert len(tts_events) == 1
        assert tts_events[0].text == "Partial answer"

        last_msg = orch.conversation.get_messages()[-1]
        assert last_msg.role == "assistant"
        assert last_msg.content == "Partial answer"

    def test_length_finish_reason_with_empty_content(self) -> None:
        resp = AIResponse(content="", finish_reason="length")
        orch, events = self._make_orchestrator(resp)

        returned = orch.process_query("Long reasoning task")

        assert "maximum output length" in returned.lower()
        assert "truncated" in returned.lower()
        ai_events = [e for e in events if isinstance(e, AIResponseGeneratedEvent)]
        assert len(ai_events) == 1
        assert ai_events[0].text == returned

    def test_stop_finish_reason_has_no_truncation_notice(self) -> None:
        resp = AIResponse(content="Complete answer.", finish_reason="stop")
        orch, events = self._make_orchestrator(resp)

        returned = orch.process_query("Simple question")

        assert returned == "Complete answer."
        assert "truncated" not in returned.lower()
        ai_events = [e for e in events if isinstance(e, AIResponseGeneratedEvent)]
        assert len(ai_events) == 1
        assert ai_events[0].text == "Complete answer."


class TestPackagingManifestAlignment:
    """Verify eagle.spec and requirements.txt reflect Phase 4 runtime requirements."""

    def test_eagle_spec_includes_secrets_hidden_import(self) -> None:
        spec_path = Path(__file__).resolve().parent.parent.parent / "eagle.spec"
        content = spec_path.read_text(encoding="utf-8")
        assert '"eagle.core.secrets"' in content
        assert 'collect_data_files("faster_whisper")' in content
        assert '"sqlite3"' in content

    def test_requirements_txt_includes_runtime_dependencies(self) -> None:
        req_path = Path(__file__).resolve().parent.parent.parent / "requirements.txt"
        content = req_path.read_text(encoding="utf-8").lower()
        for pkg in (
            "pydantic",
            "requests",
            "pyttsx3",
            "sounddevice",
            "pyside6",
            "psutil",
            "faster-whisper",
            "ctranslate2",
            "av",
            "numpy",
            "huggingface-hub",
            "pycaw",
            "screen-brightness-control",
            "pywin32",
            "comtypes",
        ):
            assert pkg in content, f"Missing runtime dependency in requirements.txt: {pkg}"
