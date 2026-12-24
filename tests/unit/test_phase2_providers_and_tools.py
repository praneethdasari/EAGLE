"""Phase 2 regression tests: AI provider reliability, credentials, tool calling, and browser/app intent."""

import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from eagle.core.config import AIConfig, EagleConfig, SecurityConfig, save_config
from eagle.core.credentials import (
    InMemoryCredentialBackend,
    get_credential,
    reset_credential_backend,
    set_credential_backend,
    store_credential,
)
from eagle.core.events import EventBus, ToolExecutionCompletedEvent
from eagle.core.exceptions import (
    AuthenticationError,
    ConfigurationError,
    ModelUnavailableError,
    NetworkTimeoutError,
    RateLimitExceededError,
)
from eagle.core.logging import RedactingFilter
from eagle.main import register_default_tools
from eagle.services.ai_provider import (
    AIOrchestrator,
    AIResponse,
    ChatMessage,
    MockAIProvider,
    OllamaProvider,
    OpenAICompatibleProvider,
    ToolCall,
)
from eagle.services.command_router import CommandIntent, CommandRouter, extract_browser_directive
from eagle.services.continuous_listener import ContinuousListener
from eagle.services.stt import MockSTTEngine
from eagle.services.tts import MockTTSEngine
from eagle.services.wake_word import MockWakeWordEngine
from eagle.tools.apps import LaunchAppTool
from eagle.tools.files import OpenFolderTool
from eagle.tools.registry import ToolRegistry
from eagle.tools.web import OpenWebsiteTool, WebSearchTool
from eagle.ui.main_window import MainWindow
from eagle.ui.settings_dialog import SettingsDialog

# =====================================================================
# 1. AI Provider Reliability (OpenAI, Groq, Ollama)
# =====================================================================


def test_groq_provider_defaults_model_and_base_url() -> None:
    """Verify Groq automatically uses its own default model and endpoint."""
    cfg = AIConfig(provider="groq", api_key="gsk-test-key-12345678901234567890")
    provider = OpenAICompatibleProvider(cfg)
    assert provider.base_url == "https://api.groq.com/openai/v1"
    assert provider.model_name == "openai/gpt-oss-20b"
    assert provider.env_var == "GROQ_API_KEY"

    # Explicit non-default Groq model is preserved
    cfg_custom = AIConfig(
        provider="groq",
        model_name="llama-3.1-8b-instant",
        api_key="gsk-test-key-12345678901234567890",
    )
    assert OpenAICompatibleProvider(cfg_custom).model_name == "llama-3.1-8b-instant"


def test_provider_check_health_validates_model_and_http_statuses(mocker: Any) -> None:
    """Verify check_health validates model presence and reports 401/403/404/429 clearly."""
    cfg = AIConfig(provider="openai", model_name="gpt-4o-mini", api_key="sk-valid-key-test-12345")
    provider = OpenAICompatibleProvider(cfg)

    # Model present
    r_ok = MagicMock(status_code=200)
    r_ok.json.return_value = {"data": [{"id": "gpt-4o-mini"}, {"id": "gpt-4o"}]}
    mocker.patch("requests.get", return_value=r_ok)
    ok, msg = provider.check_health()
    assert ok is True
    assert "gpt-4o-mini" in msg

    # Model missing
    r_missing = MagicMock(status_code=200)
    r_missing.json.return_value = {"data": [{"id": "gpt-4o"}]}
    mocker.patch("requests.get", return_value=r_missing)
    ok, msg = provider.check_health()
    assert ok is False
    assert "not found" in msg.lower()

    # HTTP 403 & 404
    mocker.patch("requests.get", return_value=MagicMock(status_code=403))
    ok, msg = provider.check_health()
    assert ok is False and "403" in msg

    mocker.patch("requests.get", return_value=MagicMock(status_code=404))
    ok, msg = provider.check_health()
    assert ok is False and "404" in msg


def test_provider_retries_transient_errors_and_succeeds(mocker: Any) -> None:
    """Verify bounded retries with backoff recover from transient 429/503/timeout failures."""
    mock_sleep = mocker.patch("eagle.services.ai_provider.time.sleep")
    cfg = AIConfig(provider="openai", api_key="sk-test-retry-12345", max_retries=2)
    provider = OpenAICompatibleProvider(cfg)

    resp_429 = MagicMock(status_code=429, text="rate limited", headers={"Retry-After": "1"})
    resp_ok = MagicMock(status_code=200, headers={})
    resp_ok.json.return_value = {
        "choices": [{"message": {"role": "assistant", "content": "Recovered!"}, "finish_reason": "stop"}]
    }
    mock_post = mocker.patch("requests.post", side_effect=[resp_429, resp_ok])

    result = provider.generate_response([ChatMessage(role="user", content="Hello")])
    assert result.content == "Recovered!"
    assert mock_post.call_count == 2
    mock_sleep.assert_called_once_with(1.0)


def test_provider_does_not_retry_auth_or_not_found(mocker: Any) -> None:
    """Verify non-transient HTTP 401/403/404 errors fail immediately without retrying."""
    mock_sleep = mocker.patch("eagle.services.ai_provider.time.sleep")
    cfg = AIConfig(provider="groq", api_key="gsk-test-key-12345", max_retries=2)
    provider = OpenAICompatibleProvider(cfg)

    for status, exc_cls in [
        (401, AuthenticationError),
        (403, AuthenticationError),
        (404, ModelUnavailableError),
    ]:
        mock_post = mocker.patch("requests.post", return_value=MagicMock(status_code=status, text="err"))
        with pytest.raises(exc_cls):
            provider.generate_response([ChatMessage(role="user", content="hi")])
        assert mock_post.call_count == 1
        mock_sleep.assert_not_called()


def test_provider_exhausts_retries_on_timeout_and_429(mocker: Any) -> None:
    """Verify bounded retries stop after max_retries and raise the correct typed exception."""
    mocker.patch("eagle.services.ai_provider.time.sleep")
    cfg = AIConfig(provider="openai", api_key="sk-test-key-12345", max_retries=2)
    provider = OpenAICompatibleProvider(cfg)

    mock_timeout = mocker.patch("requests.post", side_effect=requests.exceptions.Timeout("slow"))
    with pytest.raises(NetworkTimeoutError):
        provider.generate_response([ChatMessage(role="user", content="hi")])
    assert mock_timeout.call_count == 3

    mock_429 = mocker.patch(
        "requests.post", return_value=MagicMock(status_code=429, text="quota exceeded", headers={})
    )
    with pytest.raises(RateLimitExceededError):
        provider.generate_response([ChatMessage(role="user", content="hi")])
    assert mock_429.call_count == 3


def test_redacting_filter_preserves_labels_and_scrubs_secrets() -> None:
    """Verify RedactingFilter redacts secrets while keeping key labels readable."""
    raw = "api_key=sk-123456789012345678901234 Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    redacted = RedactingFilter.redact(raw)
    assert "sk-123456789012345678901234" not in redacted
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in redacted
    assert "api_key=[REDACTED]" in redacted
    assert "Bearer [REDACTED]" in redacted


def test_provider_error_body_redacts_secrets(mocker: Any) -> None:
    """Verify secrets echoed inside HTTP error bodies are redacted in exceptions."""
    mocker.patch("eagle.services.ai_provider.time.sleep")
    secret = "sk-supersecretkeyvalue1234567890"
    cfg = AIConfig(provider="openai", api_key=secret, max_retries=0)
    provider = OpenAICompatibleProvider(cfg)

    mocker.patch(
        "requests.post",
        return_value=MagicMock(status_code=401, text=f"Incorrect API key provided: {secret}"),
    )
    with pytest.raises(AuthenticationError) as exc_info:
        provider.generate_response([ChatMessage(role="user", content="hi")])
    assert secret not in str(exc_info.value.details)
    assert "[REDACTED]" in str(exc_info.value.details)


# =====================================================================
# 2. Credential Preservation & Failure Recovery
# =====================================================================


def test_save_config_refuses_to_discard_key_when_storage_fails(tmp_path: Path) -> None:
    """Verify save_config raises ConfigurationError and leaves disk untouched if store_credential fails."""
    cfg_file = tmp_path / "config.json"
    baseline = EagleConfig(ai=AIConfig(provider="openai", model_name="gpt-4o-mini"))
    save_config(baseline, cfg_file)
    original_disk = cfg_file.read_text(encoding="utf-8")

    failing_backend = InMemoryCredentialBackend()
    failing_backend.store_credential = MagicMock(side_effect=RuntimeError("vault locked"))  # type: ignore[method-assign]
    set_credential_backend(failing_backend)
    try:
        cfg_with_key = EagleConfig(ai=AIConfig(provider="openai", api_key="sk-do-not-lose-this-key"))
        with pytest.raises(ConfigurationError, match="Refusing to discard API key"):
            save_config(cfg_with_key, cfg_file)
        assert cfg_file.read_text(encoding="utf-8") == original_disk
    finally:
        reset_credential_backend()


def test_settings_dialog_persists_all_three_provider_credentials(qapp: Any, tmp_path: Path) -> None:
    """Verify SettingsDialog supports independent credential save/preserve for openai, groq, and ollama."""
    backend = InMemoryCredentialBackend()
    set_credential_backend(backend)
    try:
        store_credential("openai", "sk-openai-keep")
        store_credential("groq", "gsk-groq-keep")
        cfg = EagleConfig(ai=AIConfig(provider="ollama", offline_mode=True))
        dialog = SettingsDialog(config=cfg, config_path=tmp_path / "config.json")
        dialog._ai_key.setText("ollama-optional-token")
        dialog._on_key_text_edited("ollama-optional-token")
        dialog._save_settings()

        assert get_credential("openai") == "sk-openai-keep"
        assert get_credential("groq") == "gsk-groq-keep"
        assert get_credential("ollama") == "ollama-optional-token"
    finally:
        reset_credential_backend()


# =====================================================================
# 3. Tool Calling (open_folder, malformed args, sequential & parallel)
# =====================================================================


def test_open_folder_registered_and_sandboxed(tmp_path: Path, mocker: Any) -> None:
    """Verify open_folder is registered as a default AI tool and enforces directory boundaries."""
    sandbox = tmp_path / "allowed"
    sandbox.mkdir()
    outside = tmp_path / "forbidden"
    outside.mkdir()

    cfg = EagleConfig(security=SecurityConfig(allowed_directories=[str(sandbox)]))
    registry = ToolRegistry()
    register_default_tools(registry, cfg)
    assert registry.has_tool("open_folder")

    mock_popen = mocker.patch("subprocess.Popen")
    tool = OpenFolderTool(security_config=cfg.security)

    res_ok = tool.execute({"folder": str(sandbox)})
    assert res_ok.success is True
    mock_popen.assert_called_once_with(["explorer.exe", str(sandbox.resolve())])

    res_blocked = tool.execute({"folder": str(outside)})
    assert res_blocked.success is False
    assert res_blocked.metadata.get("blocked") is True
    assert mock_popen.call_count == 1


def test_malformed_tool_calls_handled_gracefully_in_providers_and_orchestrator(mocker: Any) -> None:
    """Verify malformed JSON args, non-dict args, and missing tool names never crash orchestration."""
    mock_resp = MagicMock(status_code=200, headers={})
    mock_resp.json.return_value = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "tc_bad_json",
                            "type": "function",
                            "function": {"name": "system_info", "arguments": "{bad json"},
                        },
                        {
                            "id": "tc_non_dict",
                            "type": "function",
                            "function": {"name": "system_info", "arguments": "[1, 2, 3]"},
                        },
                        {
                            "id": "tc_no_name",
                            "type": "function",
                            "function": {"name": "", "arguments": "{}"},
                        },
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    mocker.patch("requests.post", return_value=mock_resp)

    p = OpenAICompatibleProvider(AIConfig(provider="openai", api_key="sk-test-12345"))
    ai_resp = p.generate_response([ChatMessage(role="user", content="check")])
    assert len(ai_resp.tool_calls) == 3
    assert ai_resp.tool_calls[0].parse_error is not None
    assert "Malformed JSON" in ai_resp.tool_calls[0].parse_error
    assert ai_resp.tool_calls[1].parse_error is not None
    assert "JSON object" in ai_resp.tool_calls[1].parse_error
    assert ai_resp.tool_calls[2].tool_name == ""

    # Orchestrator handles all three cleanly and records matching tool results
    mock_provider = MagicMock(spec=MockAIProvider)
    mock_provider.is_available.return_value = True
    mock_provider.generate_response.side_effect = [
        ai_resp,
        AIResponse(content="I encountered malformed tool arguments.", tool_calls=[]),
    ]
    orch = AIOrchestrator(provider=mock_provider, tool_registry=ToolRegistry())
    final = orch.process_query("check")
    assert "malformed" in final.lower()
    tool_msgs = [m for m in orch.conversation.get_messages() if m.role == "tool"]
    assert len(tool_msgs) == 3
    assert all(m.tool_call_id in {"tc_bad_json", "tc_non_dict", "tc_no_name"} for m in tool_msgs)


def test_parallel_and_sequential_tool_calls(mocker: Any) -> None:
    """Verify AIOrchestrator executes multiple parallel tool calls and sequential turns cleanly."""
    mock_proc = MagicMock(spec=subprocess.Popen)
    mock_proc.pid = 7777
    mocker.patch("subprocess.Popen", return_value=mock_proc)

    cfg = EagleConfig(security=SecurityConfig(allowed_applications={"notepad": "notepad.exe"}))
    registry = ToolRegistry()
    register_default_tools(registry, cfg)
    bus = EventBus()
    completed: list[ToolExecutionCompletedEvent] = []
    bus.subscribe(ToolExecutionCompletedEvent, lambda e: completed.append(e))

    mock_provider = MagicMock(spec=MockAIProvider)
    mock_provider.is_available.return_value = True
    mock_provider.generate_response.side_effect = [
        # Turn 1: two parallel tool calls
        AIResponse(
            content=None,
            tool_calls=[
                ToolCall(id="p1", tool_name="system_info", arguments={"topic": "cpu"}),
                ToolCall(id="p2", tool_name="launch_app", arguments={"app_name": "notepad"}),
            ],
            finish_reason="tool_calls",
        ),
        # Turn 2: sequential follow-up tool call
        AIResponse(
            content=None,
            tool_calls=[
                ToolCall(id="s1", tool_name="system_info", arguments={"topic": "memory"}),
            ],
            finish_reason="tool_calls",
        ),
        # Turn 3: final summary
        AIResponse(content="All tasks completed.", tool_calls=[], finish_reason="stop"),
    ]

    orch = AIOrchestrator(config=cfg, tool_registry=registry, event_bus=bus, provider=mock_provider)
    answer = orch.process_query("Check CPU, open notepad, then check memory.")
    assert answer == "All tasks completed."
    assert len(completed) == 3
    assert [c.tool_name for c in completed] == ["system_info", "launch_app", "system_info"]
    assert all(c.success for c in completed)


def test_ollama_malformed_tool_arguments_captured(mocker: Any) -> None:
    """Verify OllamaProvider surfaces malformed JSON tool arguments via parse_error."""
    provider = OllamaProvider()
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "o1",
                            "type": "function",
                            "function": {"name": "system_info", "arguments": "{oops"},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    mocker.patch.object(provider, "is_server_running", return_value=True)
    mocker.patch("requests.post", return_value=mock_resp)

    resp = provider.generate_response([ChatMessage(role="user", content="cpu")])
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].parse_error is not None


# =====================================================================
# 4. Browser & Application Intent Clarity
# =====================================================================


def test_browser_directive_extraction_and_routing() -> None:
    """Verify browser directives are stripped cleanly and websites vs searches are distinguished."""
    assert extract_browser_directive("open youtube in brave") == ("open youtube", "brave")
    assert extract_browser_directive("search python using google chrome") == (
        "search python",
        "chrome",
    )
    assert extract_browser_directive("open github.com on microsoft edge browser") == (
        "open github.com",
        "edge",
    )

    router = CommandRouter()

    r_yt = router.route("open youtube in brave")
    assert r_yt.intent == CommandIntent.WEB_OPEN
    assert r_yt.parameters["url"] == "https://www.youtube.com"
    assert r_yt.parameters["browser"] == "brave"

    r_gh = router.route("open github.com using chrome")
    assert r_gh.intent == CommandIntent.WEB_OPEN
    assert r_gh.parameters["url"] == "https://github.com"
    assert r_gh.parameters["browser"] == "chrome"

    r_search = router.route("search for python tutorials in brave")
    assert r_search.intent == CommandIntent.WEB_SEARCH
    assert r_search.parameters["query"] == "python tutorials"
    assert r_search.parameters["browser"] == "brave"


def test_ambiguous_requests_do_not_launch_apps() -> None:
    """Verify single letters and natural-language phrases do not trigger false app launches."""
    router = CommandRouter()

    r_single = router.route("open a")
    assert r_single.intent != CommandIntent.APP_LAUNCH or r_single.parameters.get("is_allowed") is False

    r_phrase = router.route("open the discussion about artificial intelligence")
    assert r_phrase.intent == CommandIntent.CONVERSATION

    # LaunchAppTool strictly rejects ambiguous single-char / unrelated phrases
    app_tool = LaunchAppTool(
        security_config=SecurityConfig(
            allowed_applications={"notepad": "notepad.exe", "paint": "mspaint.exe"}
        )
    )
    assert app_tool.execute({"app_name": "a"}).success is False
    assert app_tool.execute({"app_name": "my paint shop"}).success is False
    assert app_tool.execute({"app_name": "note"}).success is True


def test_web_tools_respect_explicit_browser_without_silent_substitution(mocker: Any) -> None:
    """Verify explicit browser is launched when present and fails honestly when missing."""
    mock_browser_open = mocker.patch("webbrowser.open", return_value=False)
    mock_popen = mocker.patch("subprocess.Popen")

    web_tool = OpenWebsiteTool()
    search_tool = WebSearchTool()

    # Default browser returning False must report failure honestly
    res_fail_default = web_tool.execute({"url": "https://github.com"})
    assert res_fail_default.success is False
    assert mock_browser_open.call_count == 1

    # Explicit browser present -> launches exact executable
    mocker.patch("eagle.tools.web.resolve_browser_executable", return_value=r"C:\Fake\brave.exe")
    res_brave = web_tool.execute({"url": "https://www.youtube.com", "browser": "brave"})
    assert res_brave.success is True
    assert res_brave.metadata["browser"] == "brave"
    mock_popen.assert_called_with([r"C:\Fake\brave.exe", "https://www.youtube.com"], close_fds=True)

    # Explicit browser missing -> NEVER falls back to webbrowser.open
    mocker.patch("eagle.tools.web.resolve_browser_executable", return_value=None)
    res_missing = search_tool.execute({"query": "python", "browser": "brave"})
    assert res_missing.success is False
    assert "not installed" in (res_missing.error or "")
    assert mock_browser_open.call_count == 1  # No fallback call!


def test_web_search_blocks_groq_and_anthropic_keys(mocker: Any) -> None:
    """Verify web search blocks Groq and Anthropic API keys as well as OpenAI/GitHub tokens."""
    mock_browser = mocker.patch("webbrowser.open")
    tool = WebSearchTool()
    for secret_q in [
        "gsk_12345678901234567890123456",
        "sk-ant-1234567890123456789012345",
        "sk-proj_1234567890123456789012345",
    ]:
        res = tool.execute({"query": secret_q})
        assert res.success is False
        assert res.metadata.get("blocked") is True
    mock_browser.assert_not_called()


# =====================================================================
# 5. Non-Blocking GUI Health Check
# =====================================================================


def test_main_window_health_check_is_non_blocking(qapp: Any) -> None:
    """Verify MainWindow.__init__ returns immediately even if get_provider_status is slow."""
    started = threading.Event()
    release = threading.Event()

    class SlowProvider(MockAIProvider):
        def check_health(self) -> tuple[bool, str]:
            started.set()
            release.wait(timeout=2.0)
            return True, "Connected after delay."

    cfg = EagleConfig(ai=AIConfig(provider="mock"))
    bus = EventBus()
    reg = ToolRegistry()
    orch = AIOrchestrator(config=cfg, provider=SlowProvider(), tool_registry=reg, event_bus=bus)
    router = CommandRouter(config=cfg, tool_registry=reg, event_bus=bus, ai_orchestrator=orch)
    listener = ContinuousListener(
        config=cfg,
        event_bus=bus,
        wake_word_engine=MockWakeWordEngine(),
        stt_engine=MockSTTEngine(),
        tts_engine=MockTTSEngine(),
        command_router=router,
    )

    t0 = time.monotonic()
    window = MainWindow(
        config=cfg,
        event_bus=bus,
        command_router=router,
        ai_orchestrator=orch,
        continuous_listener=listener,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5  # Must not block on slow health check

    assert started.wait(timeout=1.0)
    release.set()
    time.sleep(0.15)
    qapp.processEvents()
    assert "Online" in window.status_panel._provider_label.text()

    window.bridge.detach()
    window.close()


def test_ai_tool_call_executes_only_once_with_event_bus_handler(mocker: Any) -> None:
    """Verify AIOrchestrator marks ToolExecutionRequestedEvent notify_only=True so tools never run twice."""
    from eagle.core.events import ToolExecutionRequestedEvent

    mock_proc = MagicMock(spec=subprocess.Popen)
    mock_proc.pid = 5555
    mock_popen = mocker.patch("subprocess.Popen", return_value=mock_proc)

    cfg = EagleConfig(security=SecurityConfig(allowed_applications={"notepad": "notepad.exe"}))
    reg = ToolRegistry()
    register_default_tools(reg, cfg)
    bus = EventBus()

    req_events: list[ToolExecutionRequestedEvent] = []
    comp_events: list[ToolExecutionCompletedEvent] = []

    def main_py_style_handler(evt: ToolExecutionRequestedEvent) -> None:
        req_events.append(evt)
        if evt.notify_only:
            return
        res = reg.execute(evt.tool_name, evt.arguments)
        bus.publish(
            ToolExecutionCompletedEvent(
                tool_name=evt.tool_name, success=res.success, result=res.output, error=res.error
            )
        )

    bus.subscribe(ToolExecutionRequestedEvent, main_py_style_handler)
    bus.subscribe(ToolExecutionCompletedEvent, lambda e: comp_events.append(e))

    mock_provider = MagicMock(spec=MockAIProvider)
    mock_provider.is_available.return_value = True
    mock_provider.generate_response.side_effect = [
        AIResponse(
            content=None,
            tool_calls=[ToolCall(id="once_1", tool_name="launch_app", arguments={"app_name": "notepad"})],
            finish_reason="tool_calls",
        ),
        AIResponse(content="Notepad opened.", tool_calls=[], finish_reason="stop"),
    ]

    orch = AIOrchestrator(config=cfg, tool_registry=reg, event_bus=bus, provider=mock_provider)
    reply = orch.process_query("Open notepad", origin="text")

    assert reply == "Notepad opened."
    assert len(req_events) == 1
    assert req_events[0].notify_only is True
    assert len(comp_events) == 1
    assert mock_popen.call_count == 1
