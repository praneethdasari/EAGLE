"""Regression tests for HTTP 413 handling, outbound context-budget pruning, and compact tool schemas."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from eagle.core.config import AIConfig, EagleConfig, MemoryConfig
from eagle.core.events import AIResponseGeneratedEvent, EventBus
from eagle.core.exceptions import RateLimitExceededError, RequestTooLargeError
from eagle.main import register_default_tools
from eagle.services.ai_provider import (
    AIOrchestrator,
    AIResponse,
    BaseAIProvider,
    ChatMessage,
    OpenAICompatibleProvider,
    ToolCall,
    _apply_context_budget,
)
from eagle.services.memory import MemoryStore
from eagle.tools.registry import ToolRegistry


class _CaptureProvider(BaseAIProvider):
    def __init__(self, exc: Exception | None = None) -> None:
        self.exc = exc
        self.captured: list[list[ChatMessage]] = []
        self.model_name = "openai/gpt-oss-20b"

    def is_available(self) -> bool:
        return True

    def check_health(self) -> tuple[bool, str]:
        return True, "OK"

    def generate_response(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
    ) -> AIResponse:
        self.captured.append(list(messages))
        if self.exc is not None:
            raise self.exc
        return AIResponse(content="OK", finish_reason="stop")


def test_http_413_raises_request_too_large_without_retrying(mocker: Any) -> None:
    resp_413 = MagicMock(status_code=413, text='{"error":{"message":"Request too large"}}')
    mock_post = mocker.patch("requests.post", return_value=resp_413)

    prov = OpenAICompatibleProvider(
        config=AIConfig(provider="groq", model_name="openai/gpt-oss-20b", api_key="test-key", max_retries=2)
    )
    with pytest.raises(RequestTooLargeError, match="HTTP 413"):
        prov.generate_response([ChatMessage(role="user", content="huge message")])

    # Must NOT retry an oversized payload
    assert mock_post.call_count == 1


def test_context_budget_trims_oldest_turns_and_preserves_system_memory_and_tool_pairs() -> None:
    messages = [
        ChatMessage(role="system", content="BASE PROMPT"),
        ChatMessage(role="system", content="<eagle_personal_memory_data>note</eagle_personal_memory_data>"),
        ChatMessage(role="user", content="old-" + ("a" * 800)),
        ChatMessage(
            role="assistant",
            content=None,
            tool_calls=[ToolCall(id="c1", tool_name="system_info", arguments={})],
        ),
        ChatMessage(role="tool", content="CPU 5% " + ("b" * 400), tool_call_id="c1", name="system_info"),
        ChatMessage(role="assistant", content="reply-" + ("c" * 400)),
        ChatMessage(role="user", content="latest question"),
    ]

    trimmed = _apply_context_budget(messages, max_chars=900)
    assert trimmed[0].content == "BASE PROMPT"
    assert "eagle_personal_memory_data" in (trimmed[1].content or "")
    assert trimmed[-1].content == "latest question"
    assert all(m.role != "tool" for m in trimmed)  # orphaned tool dropped cleanly


def test_groq_orchestrator_auto_trims_request_while_preserving_sqlite_history(
    tmp_path: Path,
) -> None:
    mem_cfg = MemoryConfig(db_path=str(tmp_path / "m.db"))
    store = MemoryStore(config=mem_cfg)
    cfg = EagleConfig(
        ai=AIConfig(provider="groq", model_name="openai/gpt-oss-20b", offline_mode=False),
        memory=mem_cfg,
    )
    prov = _CaptureProvider()

    # Seed a large persisted session exceeding Groq's 14,000-char outbound budget
    sess = store.create_session("Large chat", provider="groq", model_name="openai/gpt-oss-20b")
    for i in range(6):
        store.add_message(sess.id, "user", f"u{i}-" + ("x" * 2000))
        store.add_message(sess.id, "assistant", f"a{i}-" + ("y" * 2000))

    orch2 = AIOrchestrator(config=cfg, provider=prov, memory_store=store)
    assert orch2.process_query("short follow-up", origin="text") == "OK"

    sent_chars = sum(len(m.content or "") for m in prov.captured[-1])
    assert sent_chars <= 14_000
    assert prov.captured[-1][-1].content == "short follow-up"
    # Full SQLite history remains intact (12 seeded + 1 user + 1 assistant = 14)
    assert len(store.get_session_messages(sess.id)) == 14


def test_api_errors_are_visible_but_not_saved_into_prompt_history(tmp_path: Path) -> None:
    mem_cfg = MemoryConfig(db_path=str(tmp_path / "err.db"))
    store = MemoryStore(config=mem_cfg)
    cfg = EagleConfig(ai=AIConfig(provider="groq", model_name="openai/gpt-oss-20b"), memory=mem_cfg)
    bus = EventBus()
    events: list[AIResponseGeneratedEvent] = []
    bus.subscribe(AIResponseGeneratedEvent, lambda e: events.append(e))

    for exc, expected_fragment in (
        (RequestTooLargeError("HTTP 413"), "Ctrl+L"),
        (RateLimitExceededError("HTTP 429"), "rate limit"),
    ):
        prov = _CaptureProvider(exc=exc)
        orch = AIOrchestrator(config=cfg, event_bus=bus, provider=prov, memory_store=store)
        orch.start_new_session("Err Test")
        reply = orch.process_query("hello", origin="text")
        assert expected_fragment.lower() in reply.lower()
        assert expected_fragment.lower() in events[-1].text.lower()
        # Error reply must NOT be appended to ConversationManager or SQLite
        assert all(m.role != "assistant" for m in orch.conversation.get_messages())
        assert orch.active_session_id is not None
        assert all(m.role != "assistant" for m in store.get_session_messages(orch.active_session_id))


def test_tool_specs_strip_redundant_titles_and_keep_required_fields(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "tools.db")
    cfg = EagleConfig()
    reg = ToolRegistry()
    register_default_tools(reg, cfg, memory_store=store)
    specs = reg.get_tool_specs()
    serialized = json.dumps(specs)
    assert '"title"' not in serialized
    assert len(specs) == 13
    # Core schema fields preserved
    for spec in specs:
        assert spec["type"] == "function"
        fn = spec["function"]
        assert fn["name"]
        assert fn["description"]
        assert fn["parameters"]["type"] == "object"
        assert "properties" in fn["parameters"]
