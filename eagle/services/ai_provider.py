"""AI reasoning engine, provider integrations, conversation context, and structured tool calling."""

import json
import os
import re
import shutil
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from eagle.core.config import AIConfig, EagleConfig
from eagle.core.events import (
    AIResponseGeneratedEvent,
    EventBus,
    SpeechOutputRequestedEvent,
    ToolExecutionCompletedEvent,
    ToolExecutionRequestedEvent,
)
from eagle.core.exceptions import (
    AIProviderError,
    AuthenticationError,
    ConfigurationError,
    InvalidResponseError,
    ModelUnavailableError,
    NetworkTimeoutError,
    OfflinePolicyViolationError,
    RateLimitExceededError,
    RequestTooLargeError,
)
from eagle.core.logging import RedactingFilter, get_logger
from eagle.services.memory import (
    MemoryStore,
    StoredMessage,
    format_memories_as_untrusted_context,
    normalize_tool_message_sequence,
)
from eagle.tools.registry import ToolRegistry

logger = get_logger("services.ai")


@dataclass
class ToolCall:
    """Represents a structured tool execution request from the AI model."""

    id: str
    tool_name: str
    arguments: dict[str, Any]
    parse_error: str | None = None


@dataclass
class ChatMessage:
    """A single turn in the conversation history."""

    role: str  # "system", "user", "assistant", "tool"
    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to standard OpenAI-compatible message representation."""
        msg: dict[str, Any] = {"role": self.role}
        if self.content is not None:
            msg["content"] = self.content
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.tool_name,
                        "arguments": json.dumps(tc.arguments),
                    },
                }
                for tc in self.tool_calls
            ]
        if self.tool_call_id:
            msg["tool_call_id"] = self.tool_call_id
        if self.name:
            msg["name"] = self.name
        return msg


@dataclass
class AIResponse:
    """Standardized response from an AI reasoning provider."""

    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw_response: dict[str, Any] = field(default_factory=dict)
    finish_reason: str = "stop"  # "stop", "tool_calls", "length"


class BaseAIProvider(ABC):
    """Abstract base class for all EAGLE AI reasoning providers."""

    @abstractmethod
    def generate_response(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
    ) -> AIResponse:
        """Generate a reasoning response given conversation messages and optional tool specs.

        Raises:
            AuthenticationError: If credentials are invalid or missing.
            NetworkTimeoutError: If the request times out.
            ModelUnavailableError: If the remote endpoint is unreachable.
            RateLimitExceededError: If rate limits or quotas are hit.
            InvalidResponseError: If the provider returns unparseable or malformed output.
            AIProviderError: For any other provider-side failure.
        """
        pass

    @abstractmethod
    def is_available(self) -> bool:
        """Return True if the provider is configured and ready to handle requests."""
        pass

    @abstractmethod
    def check_health(self) -> tuple[bool, str]:
        """Perform a connection test / health check against the provider endpoint.

        Returns:
            (True, status_message) if operational and credentials valid.
            (False, error_message) if unreachable, unauthenticated, or failing.
        """
        pass


class MockAIProvider(BaseAIProvider):
    """Deterministic, offline AI provider for unit testing, CI, and local operation."""

    def __init__(
        self,
        config: AIConfig | None = None,
        simulate_error: str | None = None,
    ) -> None:
        self.config = config or AIConfig()
        self.simulate_error = simulate_error
        self.call_history: list[list[ChatMessage]] = []

    def is_available(self) -> bool:
        return True

    def check_health(self) -> tuple[bool, str]:
        """Simulate health check for unit testing."""
        if self.simulate_error == "auth":
            return False, "Simulated invalid or missing API key."
        if self.simulate_error in ("timeout", "unavailable"):
            return False, "Simulated connection failure."
        return True, "Mock AI provider is operational (testing mode)."

    def generate_response(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
    ) -> AIResponse:
        self.call_history.append(messages)

        # 1. Error simulation support for testing
        if self.simulate_error == "auth":
            raise AuthenticationError("Simulated invalid or missing API key.")
        if self.simulate_error == "timeout":
            raise NetworkTimeoutError("Simulated AI provider network timeout.")
        if self.simulate_error == "rate_limit":
            raise RateLimitExceededError("Simulated provider rate limit exceeded.")
        if self.simulate_error == "unavailable":
            raise ModelUnavailableError("Simulated remote AI endpoint unavailable.")
        if self.simulate_error == "invalid_json":
            raise InvalidResponseError("Simulated malformed response payload.")

        # 2. Check if the previous message was a tool result
        last_msg = messages[-1] if messages else None
        if last_msg and last_msg.role == "tool":
            tool_name = last_msg.name or "tool"
            tool_output = last_msg.content or "Done"
            return AIResponse(
                content=f"I have executed {tool_name}. Here is the result:\n{tool_output}",
                finish_reason="stop",
            )

        # 3. Analyze latest user message for tool calling triggers
        user_text = ""
        for m in reversed(messages):
            if m.role == "user" and m.content:
                user_text = m.content.strip().lower()
                break

        # Check for tool calling requests if tools are enabled
        if tools and user_text:
            # Check app launch: "open notepad", "launch calculator"
            app_match = re.search(r"\b(?:open|launch|start|run)\s+([a-zA-Z0-9_\-]+)\b", user_text)
            if app_match and not any(kw in user_text for kw in ("http", "website", "file")):
                app_target = app_match.group(1)
                return AIResponse(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="call_mock_app_1",
                            tool_name="launch_app",
                            arguments={"app_name": app_target},
                        )
                    ],
                    finish_reason="tool_calls",
                )

            # Check web search: "search for X", "google Y"
            search_match = re.search(r"\b(?:search(?:\s+for)?|look\s+up|google)\s+(.+)$", user_text)
            if search_match and "website" not in user_text:
                query = search_match.group(1).strip()
                return AIResponse(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="call_mock_search_1",
                            tool_name="web_search",
                            arguments={"query": query},
                        )
                    ],
                    finish_reason="tool_calls",
                )

            # Check web open: "go to github.com", "open python.org"
            web_match = re.search(
                r"\b(?:go\s+to|navigate\s+to|open\s+website)\s+([a-zA-Z0-9\.\-]+\.[a-zA-Z]{2,}[^\s]*)\b",
                user_text,
            )
            if web_match:
                url = web_match.group(1).strip()
                return AIResponse(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="call_mock_web_1",
                            tool_name="open_website",
                            arguments={"url": url},
                        )
                    ],
                    finish_reason="tool_calls",
                )

            # Check system telemetry: "battery level", "system status", "cpu usage"
            if any(
                kw in user_text
                for kw in ("battery", "cpu", "memory", "ram", "system info", "system status")
            ):
                topic = "all"
                if "battery" in user_text:
                    topic = "battery"
                elif "cpu" in user_text:
                    topic = "cpu"
                elif "memory" in user_text or "ram" in user_text:
                    topic = "memory"
                return AIResponse(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="call_mock_sys_1",
                            tool_name="system_info",
                            arguments={"topic": topic},
                        )
                    ],
                    finish_reason="tool_calls",
                )

            # Check file operations: "list files", "show files"
            if "list files" in user_text or "show files" in user_text:
                return AIResponse(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="call_mock_files_1",
                            tool_name="list_files",
                            arguments={},
                        )
                    ],
                    finish_reason="tool_calls",
                )

            # Check inspect file: "inspect file X"
            inspect_match = re.search(r"\binspect\s+(?:file\s+)?([a-zA-Z0-9_\.\-]+)\b", user_text)
            if inspect_match:
                filename = inspect_match.group(1).strip()
                return AIResponse(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id="call_mock_inspect_1",
                            tool_name="inspect_file",
                            arguments={"path": filename},
                        )
                    ],
                    finish_reason="tool_calls",
                )

        # 4. Standard conversational responses
        if "who are you" in user_text or "what are you" in user_text:
            return AIResponse(
                content=(
                    "I am EAGLE (Enhanced Autonomous General-purpose Local Executive), "
                    "your personal desktop voice assistant. I can converse, answer questions, "
                    "and safely perform computer automation actions."
                ),
                finish_reason="stop",
            )

        if "hello" in user_text or "hi" in user_text:
            return AIResponse(
                content="Greetings! How can I assist you with your tasks or system today?",
                finish_reason="stop",
            )

        if "help" in user_text:
            return AIResponse(
                content=(
                    "You can ask me questions, or command me to launch approved apps (Notepad, Calculator), "
                    "search the web, open websites, inspect files in permitted directories, or check system status."
                ),
                finish_reason="stop",
            )

        # General helpful answer
        return AIResponse(
            content=f"I understand your query: '{user_text}'. As EAGLE, I am ready to help.",
            finish_reason="stop",
        )


class OpenAICompatibleProvider(BaseAIProvider):
    """Generic OpenAI-compatible REST API client supporting OpenAI, Groq, Ollama, and local servers."""

    PROVIDER_DEFAULTS = {
        "openai": {
            "base_url": "https://api.openai.com/v1",
            "env_var": "OPENAI_API_KEY",
            "default_model": "gpt-4o-mini",
        },
        "groq": {
            "base_url": "https://api.groq.com/openai/v1",
            "env_var": "GROQ_API_KEY",
            "default_model": "openai/gpt-oss-20b",
        },
        "ollama": {
            "base_url": "http://localhost:11434/v1",
            "env_var": "OLLAMA_API_KEY",
            "default_model": "llama3.2",
        },
    }

    def __init__(self, config: AIConfig | None = None) -> None:
        self.config = config or AIConfig()
        provider_key = self.config.provider.lower().strip()

        defaults = self.PROVIDER_DEFAULTS.get(
            provider_key,
            {
                "base_url": "https://api.openai.com/v1",
                "env_var": "OPENAI_API_KEY",
                "default_model": "gpt-4o-mini",
            },
        )

        self.base_url = (self.config.base_url or defaults["base_url"]).rstrip("/")
        self.env_var = defaults["env_var"]
        raw_model = (self.config.model_name or "").strip()
        if provider_key == "groq" and (not raw_model or raw_model == "gpt-4o-mini"):
            self.model_name = defaults["default_model"]
        else:
            self.model_name = raw_model or defaults["default_model"]
        self.timeout = self.config.timeout_seconds
        self.max_retries = max(0, int(getattr(self.config, "max_retries", 2)))
        self.retry_backoff_seconds = 0.5
        self.api_key = self._resolve_api_key()

    @staticmethod
    def _parse_tool_arguments(raw_args: Any) -> tuple[dict[str, Any], str | None]:
        """Safely parse tool-call arguments into a dict without silently dropping errors."""
        if raw_args is None or raw_args == "":
            return {}, None
        if isinstance(raw_args, dict):
            return raw_args, None
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
            except Exception as exc:
                return {}, f"Malformed JSON arguments: {exc}"
            if not isinstance(parsed, dict):
                return {}, f"Tool arguments must be a JSON object, got {type(parsed).__name__}."
            return parsed, None
        return {}, f"Unsupported tool arguments type: {type(raw_args).__name__}."

    @staticmethod
    def _get_retry_delay(response: Any | None, attempt: int, base_delay: float) -> float:
        """Compute bounded exponential backoff delay, honoring numeric Retry-After headers."""
        if response is not None:
            headers = getattr(response, "headers", None)
            if isinstance(headers, dict):
                retry_after = headers.get("Retry-After") or headers.get("retry-after")
                if isinstance(retry_after, str):
                    try:
                        return max(0.0, min(5.0, float(retry_after.strip())))
                    except ValueError:
                        pass
        return float(min(5.0, base_delay * (2**attempt)))

    def _resolve_api_key(self) -> str | None:
        """Resolve API key from secure credential storage, explicit config, or environment variables."""
        # 1. Secure Windows Credential Manager / DPAPI
        from eagle.core.credentials import get_credential

        cred = get_credential(self.config.provider)
        if cred and cred.strip():
            return cred.strip()

        # 2. In-memory config override (runtime / test fixtures)
        if self.config.api_key and self.config.api_key.strip():
            return self.config.api_key.strip()

        # 3. Provider-specific environment variable (e.g. OPENAI_API_KEY, GROQ_API_KEY)
        key = os.environ.get(self.env_var)
        if key and key.strip():
            return key.strip()

        # 4. Generic AI_API_KEY environment variable fallback
        generic_key = os.environ.get("AI_API_KEY")
        if generic_key and generic_key.strip():
            return generic_key.strip()

        return None

    def is_available(self) -> bool:
        """Check whether the provider has credentials (or doesn't require credentials like Ollama)."""
        # Local Ollama does not strictly require an API key
        if self.config.provider.lower() == "ollama":
            return True
        return bool(self.api_key)

    def check_health(self) -> tuple[bool, str]:
        """Verify API connectivity and authentication credentials against the provider endpoint."""
        if self.config.offline_mode and self.config.provider.lower() in (
            "openai",
            "groq",
            "gemini",
            "anthropic",
        ):
            return False, f"Strict offline mode is active: Cloud AI requests to '{self.config.provider}' are blocked."

        if not self.api_key and self.config.provider.lower() != "ollama":
            return False, f"Missing API key for {self.config.provider}. Set {self.env_var} or configure in Settings."

        endpoint = f"{self.base_url}/models"
        headers: dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        try:
            resp = requests.get(endpoint, headers=headers, timeout=min(self.timeout, 5.0))
            if resp.status_code == 200:
                try:
                    payload = resp.json()
                    models_data = payload.get("data", []) if isinstance(payload, dict) else []
                    model_ids = [
                        str(m.get("id", ""))
                        for m in models_data
                        if isinstance(m, dict) and m.get("id")
                    ]
                    if model_ids and self.model_name not in model_ids:
                        sample = ", ".join(model_ids[:3])
                        return (
                            False,
                            f"Connected to {self.config.provider.capitalize()}, but model "
                            f"'{self.model_name}' was not found. Available examples: {sample}.",
                        )
                except Exception:
                    pass
                return True, f"Connected to {self.config.provider.capitalize()} ({self.model_name})."
            if resp.status_code == 401:
                return (
                    False,
                    f"Authentication failed (HTTP 401): Invalid API key for {self.config.provider}.",
                )
            if resp.status_code == 403:
                return (
                    False,
                    f"Access denied (HTTP 403): API key lacks permission for {self.config.provider}.",
                )
            if resp.status_code == 404:
                return (
                    False,
                    f"Endpoint or model not found (HTTP 404) at '{self.base_url}'. Check Base URL.",
                )
            if resp.status_code == 429:
                return (
                    False,
                    f"Rate limit or quota exceeded (HTTP 429) for {self.config.provider}.",
                )
            return False, f"Provider returned HTTP error {resp.status_code}."
        except requests.exceptions.Timeout:
            return False, f"Connection timed out contacting {self.config.provider} at '{self.base_url}'."
        except requests.exceptions.ConnectionError:
            return False, f"Cannot connect to {self.config.provider} endpoint at '{self.base_url}'. Check your internet connection."
        except Exception as exc:
            return False, f"Health check failed: {RedactingFilter.redact(str(exc))}"

    def generate_response(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
    ) -> AIResponse:
        """Send chat completion request to the OpenAI-compatible REST endpoint."""
        # Check offline policy enforcement for cloud providers
        if self.config.offline_mode and self.config.provider.lower() in (
            "openai",
            "groq",
            "gemini",
            "anthropic",
        ):
            raise OfflinePolicyViolationError(
                f"Offline mode active: Cloud AI requests to '{self.config.provider}' are prohibited. "
                "Switch to a local provider ('ollama') or disable offline mode in settings.",
                details={"provider": self.config.provider, "offline_mode": True},
            )

        # Ollama can run without an API key; cloud providers require an API key
        if not self.is_available():
            raise AuthenticationError(
                f"Missing API key for AI provider '{self.config.provider}'. "
                f"Please set the {self.env_var} environment variable or configure 'ai.api_key' in config.json.",
                details={"provider": self.config.provider, "expected_env_var": self.env_var},
            )

        headers: dict[str, str] = {
            "Content-Type": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": [m.to_dict() for m in messages],
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }

        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        endpoint = f"{self.base_url}/chat/completions"
        logger.debug(
            "Dispatching request to AI endpoint: %s (model: %s)", endpoint, self.model_name
        )

        transient_statuses = {429, 500, 502, 503, 504}
        response: Any = None
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            last_exc = None
            try:
                response = requests.post(
                    endpoint,
                    json=payload,
                    headers=headers,
                    timeout=self.timeout,
                )
            except requests.exceptions.Timeout as exc:
                last_exc = NetworkTimeoutError(
                    f"AI provider request timed out after {self.timeout} seconds.",
                    details={"endpoint": endpoint, "timeout": self.timeout},
                )
                last_exc.__cause__ = exc
                logger.warning(
                    "AI provider timeout (attempt %d/%d) after %ss",
                    attempt + 1,
                    self.max_retries + 1,
                    self.timeout,
                )
                if attempt < self.max_retries:
                    time.sleep(self._get_retry_delay(None, attempt, self.retry_backoff_seconds))
                    continue
                raise last_exc from exc
            except requests.exceptions.ConnectionError as exc:
                last_exc = ModelUnavailableError(
                    f"Cannot connect to AI provider endpoint '{self.base_url}'. Verify your network or local server.",
                    details={"endpoint": endpoint},
                )
                last_exc.__cause__ = exc
                logger.warning(
                    "AI provider connection error (attempt %d/%d): %s",
                    attempt + 1,
                    self.max_retries + 1,
                    RedactingFilter.redact(str(exc)),
                )
                if attempt < self.max_retries:
                    time.sleep(self._get_retry_delay(None, attempt, self.retry_backoff_seconds))
                    continue
                raise last_exc from exc
            except Exception as exc:
                safe_err = RedactingFilter.redact(str(exc))
                logger.error("Unexpected error contacting AI provider: %s", safe_err)
                raise AIProviderError(f"Failed to communicate with AI provider: {safe_err}") from exc

            if response.status_code in transient_statuses and attempt < self.max_retries:
                delay = self._get_retry_delay(response, attempt, self.retry_backoff_seconds)
                logger.warning(
                    "Transient HTTP %d from '%s' (attempt %d/%d); retrying in %.2fs",
                    response.status_code,
                    self.config.provider,
                    attempt + 1,
                    self.max_retries + 1,
                    delay,
                )
                time.sleep(delay)
                continue
            break

        safe_body = RedactingFilter.redact(str(getattr(response, "text", "")))

        # Handle HTTP error statuses
        if response.status_code == 401:
            raise AuthenticationError(
                f"Authentication failed (HTTP 401) for provider '{self.config.provider}'. Check {self.env_var}.",
                details={"status_code": 401, "response": safe_body},
            )
        if response.status_code == 403:
            raise AuthenticationError(
                f"Access denied (HTTP 403) for provider '{self.config.provider}'. Check key permissions for {self.env_var}.",
                details={"status_code": 403, "response": safe_body},
            )
        if response.status_code == 404:
            raise ModelUnavailableError(
                f"Model '{self.model_name}' or endpoint was not found (HTTP 404) for provider '{self.config.provider}'.",
                details={"status_code": 404, "model": self.model_name, "response": safe_body},
            )
        if response.status_code == 413:
            raise RequestTooLargeError(
                f"Request exceeded token or payload size limit (HTTP 413) for provider '{self.config.provider}' "
                f"(model '{self.model_name}').",
                details={"status_code": 413, "model": self.model_name, "response": safe_body},
            )
        if response.status_code == 429:
            raise RateLimitExceededError(
                f"Rate limit or quota exceeded (HTTP 429) for provider '{self.config.provider}'.",
                details={"status_code": 429, "response": safe_body},
            )
        if response.status_code != 200:
            raise AIProviderError(
                f"AI provider returned HTTP error {response.status_code}: {safe_body}",
                details={"status_code": response.status_code, "response": safe_body},
            )

        # Parse JSON response
        try:
            data = response.json()
        except Exception as exc:
            raise InvalidResponseError(
                f"AI provider returned malformed non-JSON payload: {exc}",
                details={"raw_text": safe_body},
            ) from exc

        choices = data.get("choices")
        if not choices or not isinstance(choices, list):
            raise InvalidResponseError(
                "AI provider response missing 'choices' list.",
                details={"data": data},
            )

        choice = choices[0]
        message = choice.get("message", {})
        content = message.get("content")
        finish_reason = choice.get("finish_reason", "stop")

        # Parse tool calls if present
        raw_tool_calls = message.get("tool_calls", [])
        if raw_tool_calls is None:
            raw_tool_calls = []
        if not isinstance(raw_tool_calls, list):
            raise InvalidResponseError(
                "AI provider response field 'tool_calls' must be a list.",
                details={"tool_calls_type": type(raw_tool_calls).__name__},
            )

        parsed_tool_calls: list[ToolCall] = []
        for tc in raw_tool_calls:
            if not isinstance(tc, dict):
                continue
            tc_id = str(tc.get("id") or f"call_{len(parsed_tool_calls)}")
            func_data = tc.get("function", {})
            if not isinstance(func_data, dict):
                func_data = {}
            func_name = str(func_data.get("name") or "").strip()
            raw_args = func_data.get("arguments", "{}")
            args_dict, parse_err = self._parse_tool_arguments(raw_args)

            parsed_tool_calls.append(
                ToolCall(
                    id=tc_id,
                    tool_name=func_name,
                    arguments=args_dict,
                    parse_error=parse_err,
                )
            )

        return AIResponse(
            content=content,
            tool_calls=parsed_tool_calls,
            raw_response=data,
            finish_reason=finish_reason,
        )


class OllamaProvider(OpenAICompatibleProvider):
    """Local, offline AI reasoning provider connecting to an Ollama server."""

    DEFAULT_BASE_URL = "http://localhost:11434"
    DEFAULT_MODEL = "qwen2.5:3b"

    def __init__(self, config: AIConfig | None = None) -> None:
        # Ensure provider identity is always 'ollama' before credential resolution in super().__init__
        if config is None:
            ollama_cfg = AIConfig(provider="ollama")
        elif config.provider.lower().strip() != "ollama":
            ollama_cfg = config.model_copy(update={"provider": "ollama"})
        else:
            ollama_cfg = config
        super().__init__(config=ollama_cfg)
        raw_url = self.config.base_url or self.DEFAULT_BASE_URL
        # Normalize base URL (strip trailing slash and /v1 if present)
        clean_url = raw_url.rstrip("/")
        if clean_url.endswith("/v1"):
            clean_url = clean_url[:-3]
        self.base_url = clean_url

        # Model selection: prefer explicit config; if default gpt-4o-mini is set, use qwen2.5:3b
        if self.config.model_name and self.config.model_name != "gpt-4o-mini":
            self.model_name = self.config.model_name
        else:
            self.model_name = self.DEFAULT_MODEL

        self.timeout = max(self.config.timeout_seconds, 60.0)
        self.offline_mode = self.config.offline_mode

    @staticmethod
    def is_installed() -> bool:
        """Detect whether Ollama CLI/executable is installed on the host system."""
        if shutil.which("ollama") is not None:
            return True

        standard_paths: list[Path] = []
        for pf_env in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
            pf_val = os.environ.get(pf_env)
            if pf_val:
                standard_paths.append(Path(pf_val) / "Ollama" / "ollama.exe")
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            standard_paths.append(Path(local_appdata) / "Programs" / "Ollama" / "ollama.exe")
        standard_paths.append(Path(r"E:\Ollama\ollama.exe"))

        for p in standard_paths:
            try:
                if p.is_file():
                    return True
            except OSError:
                continue
        return False

    def is_server_running(self) -> bool:
        """Check whether the local Ollama server is responding to HTTP requests."""
        endpoint = f"{self.base_url}/api/version"
        try:
            resp = requests.get(endpoint, timeout=1.5)
            return resp.status_code == 200
        except Exception:
            return False

    def get_available_models(self) -> list[str]:
        """Fetch list of pulled/installed models from the Ollama server."""
        endpoint = f"{self.base_url}/api/tags"
        try:
            resp = requests.get(endpoint, timeout=2.0)
            if resp.status_code == 200:
                data = resp.json()
                models = data.get("models", [])
                return [m.get("name", "") for m in models if m.get("name")]
        except Exception as exc:
            logger.debug("Failed querying Ollama models at %s: %s", endpoint, exc)
        return []

    def is_model_available(self, model_name: str | None = None) -> bool:
        """Check if the configured or requested model is available locally in Ollama."""
        target = (model_name or self.model_name).lower().strip()
        available = [m.lower().strip() for m in self.get_available_models()]

        for m in available:
            if m == target or m.startswith(f"{target}:") or target.startswith(f"{m}:"):
                return True
            base_m = m.split(":")[0]
            base_target = target.split(":")[0]
            if base_m == base_target and (":3b" in m or ":3b" in target):
                return True

        return False

    def discover_active_model(self) -> str:
        """Auto-discover the most suitable active model on the local Ollama server."""
        if not self.is_server_running():
            return self.model_name

        models = self.get_available_models()
        if not models:
            return self.model_name

        # If configured model is already available, preserve it
        if self.is_model_available(self.model_name):
            return self.model_name

        # Preferred local model families: qwen, llama, mistral, deepseek, phi
        preferred_prefixes = ("qwen", "llama", "mistral", "deepseek", "phi")
        for pref in preferred_prefixes:
            for m in models:
                if m.lower().startswith(pref):
                    logger.info(
                        "Auto-discovered installed Ollama model '%s' matching preference '%s'",
                        m,
                        pref,
                    )
                    self.model_name = m
                    return m

        # Fallback to first available model installed in Ollama
        logger.info("Auto-discovered installed Ollama model: '%s'", models[0])
        self.model_name = models[0]
        return self.model_name

    def check_health(self) -> tuple[bool, str]:
        """Perform comprehensive health check on Ollama runtime."""
        if not self.is_installed() and not self.is_server_running():
            return (
                False,
                "Ollama is not installed or not found on PATH. Download from https://ollama.com",
            )

        if not self.is_server_running():
            return (
                False,
                f"Ollama server is not running at {self.base_url}. Start Ollama to enable local AI reasoning.",
            )

        models = self.get_available_models()
        if not models:
            return (
                False,
                f"Ollama server is running, but no models are installed. Run 'ollama pull {self.model_name}'.",
            )

        if not self.is_model_available():
            available_str = ", ".join(models[:3])
            return (
                False,
                f"Configured model '{self.model_name}' is not in Ollama. Available: {available_str}. Run 'ollama pull {self.model_name}'.",
            )

        return True, f"Ollama operational with model '{self.model_name}'."

    def is_available(self) -> bool:
        """Return True if the Ollama server is running and reachable."""
        return self.is_server_running()

    def generate_response(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
    ) -> AIResponse:
        """Generate reasoning response using Ollama's OpenAI-compatible completions API."""
        if not self.is_server_running():
            raise ModelUnavailableError(
                f"Ollama server is not reachable at '{self.base_url}'. "
                "Ensure Ollama is running locally ('ollama serve') before querying.",
                details={"base_url": self.base_url, "model": self.model_name},
            )

        endpoint = f"{self.base_url}/v1/chat/completions"
        headers = {"Content-Type": "application/json"}

        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": [m.to_dict() for m in messages],
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
            "stream": False,
        }

        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        logger.debug(
            "Dispatching request to Ollama endpoint: %s (model: %s)", endpoint, self.model_name
        )

        try:
            response = requests.post(endpoint, json=payload, headers=headers, timeout=self.timeout)
        except requests.exceptions.Timeout as exc:
            logger.error("Ollama request timed out after %ss: %s", self.timeout, exc)
            raise NetworkTimeoutError(
                f"Local Ollama generation timed out after {self.timeout} seconds for model '{self.model_name}'.",
                details={"endpoint": endpoint, "model": self.model_name, "timeout": self.timeout},
            ) from exc
        except requests.exceptions.ConnectionError as exc:
            logger.error("Cannot connect to Ollama server: %s", exc)
            raise ModelUnavailableError(
                f"Cannot connect to Ollama at '{self.base_url}'. The server may have stopped.",
                details={"endpoint": endpoint},
            ) from exc
        except Exception as exc:
            logger.error("Unexpected error contacting Ollama: %s", exc)
            raise AIProviderError(f"Failed to communicate with local Ollama: {exc}") from exc

        if response.status_code == 404:
            raise ModelUnavailableError(
                f"Model '{self.model_name}' was not found in Ollama (HTTP 404). "
                f"Please pull the model using: ollama pull {self.model_name}",
                details={"status_code": 404, "model": self.model_name, "response": response.text},
            )

        if response.status_code != 200:
            raise AIProviderError(
                f"Ollama returned HTTP {response.status_code}: {response.text}",
                details={"status_code": response.status_code, "response": response.text},
            )

        try:
            data = response.json()
        except Exception as exc:
            raise InvalidResponseError(
                f"Ollama returned malformed non-JSON payload: {exc}",
                details={"raw_text": response.text},
            ) from exc

        choices = data.get("choices")
        if not choices or not isinstance(choices, list):
            raise InvalidResponseError(
                "Ollama response missing 'choices' list.", details={"data": data}
            )

        choice = choices[0]
        message = choice.get("message", {})
        content = message.get("content")
        finish_reason = choice.get("finish_reason", "stop")

        raw_tool_calls = message.get("tool_calls", [])
        if raw_tool_calls is None:
            raw_tool_calls = []
        parsed_tool_calls: list[ToolCall] = []

        if isinstance(raw_tool_calls, list):
            for tc in raw_tool_calls:
                if not isinstance(tc, dict):
                    continue
                tc_id = str(tc.get("id") or f"call_ollama_{len(parsed_tool_calls)}")
                func_data = tc.get("function", {})
                if not isinstance(func_data, dict):
                    func_data = {}
                func_name = str(func_data.get("name") or "").strip()
                raw_args = func_data.get("arguments", "{}")
                args_dict, parse_err = self._parse_tool_arguments(raw_args)

                parsed_tool_calls.append(
                    ToolCall(
                        id=tc_id,
                        tool_name=func_name,
                        arguments=args_dict,
                        parse_error=parse_err,
                    )
                )

        # Fallback: Extract inline tool calls from message content if native tool_calls is empty
        if not parsed_tool_calls and content and tools:
            parsed_tool_calls = self._extract_inline_tool_calls(content, tools)
            if parsed_tool_calls:
                finish_reason = "tool_calls"
                content = None

        return AIResponse(
            content=content,
            tool_calls=parsed_tool_calls,
            raw_response=data,
            finish_reason=finish_reason,
        )

    def _extract_inline_tool_calls(self, text: str, tools: list[dict[str, Any]]) -> list[ToolCall]:
        """Extract tool calls if a model rendered them as inline JSON or code blocks."""
        tool_names = {
            t.get("function", {}).get("name", "")
            for t in tools
            if t.get("function", {}).get("name")
        }
        extracted: list[ToolCall] = []

        # Check for json code blocks ```json { "name": ..., "arguments": ... } ```
        json_blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        for block in json_blocks:
            try:
                data = json.loads(block)
                name = data.get("name") or data.get("tool")
                args = data.get("arguments") or data.get("parameters") or {}
                if name in tool_names:
                    extracted.append(
                        ToolCall(
                            id=f"call_inline_{len(extracted)}",
                            tool_name=name,
                            arguments=args if isinstance(args, dict) else {},
                        )
                    )
            except Exception:
                continue

        return extracted


class ConversationManager:
    """Maintains thread-safe conversational context, enforces turn budgets, and formats messages."""

    def __init__(self, system_prompt: str, max_turns: int = 20) -> None:
        self.system_prompt = system_prompt
        self.max_turns = max_turns
        self._lock = threading.RLock()
        self.messages: list[ChatMessage] = [ChatMessage(role="system", content=self.system_prompt)]

    def add_user_message(self, content: str) -> None:
        with self._lock:
            self.messages.append(ChatMessage(role="user", content=content))
            self._prune_history()

    def add_assistant_message(
        self,
        content: str | None,
        tool_calls: list[ToolCall] | None = None,
    ) -> None:
        with self._lock:
            self.messages.append(
                ChatMessage(role="assistant", content=content, tool_calls=tool_calls or [])
            )
            self._prune_history()

    def add_tool_result(self, tool_call_id: str, tool_name: str, result: str) -> None:
        with self._lock:
            self.messages.append(
                ChatMessage(
                    role="tool",
                    content=result,
                    tool_call_id=tool_call_id,
                    name=tool_name,
                )
            )

    def get_messages(self) -> list[ChatMessage]:
        with self._lock:
            return list(self.messages)

    def clear(self) -> None:
        """Reset conversation context back to initial system prompt."""
        with self._lock:
            self.messages = [ChatMessage(role="system", content=self.system_prompt)]

    def set_system_prompt(self, system_prompt: str) -> None:
        """Update the base system prompt at index 0 without discarding conversation turns."""
        with self._lock:
            self.system_prompt = system_prompt
            if self.messages and self.messages[0].role == "system":
                self.messages[0] = ChatMessage(role="system", content=self.system_prompt)
            else:
                self.messages.insert(0, ChatMessage(role="system", content=self.system_prompt))

    def restore_messages(self, restored_messages: list[ChatMessage]) -> None:
        """Replace non-system turns with restored history while keeping base system prompt at index 0."""
        with self._lock:
            non_system = [m for m in restored_messages if m.role != "system"]
            self.messages = [ChatMessage(role="system", content=self.system_prompt)] + non_system
            self._prune_history()

    def _prune_history(self) -> None:
        """Keep context within budget, preserving system prompt and avoiding orphaned tool turns."""
        # Each conversational turn has roughly a user message + assistant message.
        # Max message count = 1 (system) + max_turns * 2.
        max_messages = 1 + (self.max_turns * 2)
        if len(self.messages) > max_messages:
            # Retain system prompt at [0], slice the excess from the oldest turns
            excess = len(self.messages) - max_messages
            trimmed = self.messages[1 + excess :]
            # Drop leading orphaned tool-result messages so providers never receive invalid sequences
            while trimmed and trimmed[0].role == "tool":
                trimmed.pop(0)
            self.messages = [self.messages[0]] + trimmed


def get_ai_provider(config: EagleConfig | None = None) -> BaseAIProvider:
    """Factory function creating the configured AI reasoning provider."""
    cfg = config or EagleConfig()
    provider_name = cfg.ai.provider.lower().strip()

    if cfg.ai.offline_mode and provider_name in ("openai", "groq", "gemini", "anthropic"):
        raise OfflinePolicyViolationError(
            f"Offline mode active: Cloud AI provider '{provider_name}' is forbidden. "
            "Switch to 'ollama' or 'mock' for local offline operation.",
            details={"provider": provider_name, "offline_mode": True},
        )

    if provider_name == "mock":
        return MockAIProvider(config=cfg.ai)

    if provider_name in ("openai", "auto", "openai_compatible"):
        return OpenAICompatibleProvider(config=cfg.ai)

    if provider_name == "groq":
        return OpenAICompatibleProvider(config=cfg.ai)

    if provider_name == "ollama":
        ollama = OllamaProvider(config=cfg.ai)
        ollama.discover_active_model()
        return ollama

    raise ConfigurationError(
        f"Unsupported or unrecognized AI provider '{provider_name}'. "
        "Valid options: 'openai', 'groq', 'ollama', 'auto', 'mock' (test only)."
    )


# Conservative message character budgets per provider to avoid TPM/context overflows
_DEFAULT_CONTEXT_CHAR_BUDGETS: dict[str, int] = {
    "groq": 14_000,  # Leaves headroom for compacted tool schemas + completion under 8k TPM
}
_FALLBACK_CONTEXT_CHAR_BUDGET = 48_000


def _estimate_message_chars(msg: ChatMessage) -> int:
    """Roughly estimate serialized character size of a ChatMessage."""
    size = len(msg.content or "") + len(msg.role) + 16
    if msg.tool_calls:
        for tc in msg.tool_calls:
            size += len(tc.tool_name) + len(json.dumps(tc.arguments)) + len(tc.id) + 32
    if msg.name:
        size += len(msg.name)
    if msg.tool_call_id:
        size += len(msg.tool_call_id)
    return size


def _apply_context_budget(messages: list[ChatMessage], max_chars: int) -> list[ChatMessage]:
    """Trim oldest complete history turns so outbound requests fit within `max_chars`.

    Always keeps leading system messages (base prompt + optional transient memory block)
    and the active trailing turn (from the last user message onward). Never mutates
    persisted SQLite history or the original ChatMessage list.
    """
    if max_chars <= 0 or not messages:
        return messages

    # Separate leading system messages from conversational history
    prefix_end = 0
    while prefix_end < len(messages) and messages[prefix_end].role == "system":
        prefix_end += 1
    prefix = messages[:prefix_end]
    history = messages[prefix_end:]

    total_chars = sum(_estimate_message_chars(m) for m in messages)
    if total_chars <= max_chars or not history:
        return messages

    remaining_budget = max_chars - sum(_estimate_message_chars(m) for m in prefix)

    # Identify start of the latest active turn (last user message) so we always keep it
    last_user_idx = 0
    for idx in range(len(history) - 1, -1, -1):
        if history[idx].role == "user":
            last_user_idx = idx
            break

    active_turn = history[last_user_idx:]
    older = history[:last_user_idx]

    used = sum(_estimate_message_chars(m) for m in active_turn)
    kept_older: list[ChatMessage] = []

    # Walk backwards keeping complete oldest-safe blocks until budget is exhausted
    for msg in reversed(older):
        cost = _estimate_message_chars(msg)
        if used + cost > remaining_budget:
            break
        kept_older.append(msg)
        used += cost

    kept_older.reverse()

    # Never start trimmed history with an orphaned tool result or dangling assistant tool call
    while kept_older and kept_older[0].role == "tool":
        kept_older.pop(0)
    if kept_older and kept_older[0].role == "assistant" and kept_older[0].tool_calls:
        declared = {tc.id for tc in kept_older[0].tool_calls}
        present = {m.tool_call_id for m in kept_older if m.role == "tool" and m.tool_call_id}
        if not declared.issubset(present):
            kept_older.pop(0)

    combined = kept_older + active_turn
    dropped = len(history) - len(combined)
    if dropped > 0:
        logger.info(
            "Applied outbound context budget (%d chars): trimmed %d older messages from request (SQLite history preserved).",
            max_chars,
            dropped,
        )
    return prefix + combined


class AIOrchestrator:
    """High-level orchestrator connecting AI Provider, Conversation Context, Memory, and ToolRegistry."""

    def __init__(
        self,
        config: EagleConfig | None = None,
        tool_registry: ToolRegistry | None = None,
        event_bus: EventBus | None = None,
        provider: BaseAIProvider | None = None,
        memory_store: MemoryStore | None = None,
    ) -> None:
        self.config = config or EagleConfig()
        self.tool_registry = tool_registry or ToolRegistry()
        self.event_bus = event_bus
        self.provider = provider or get_ai_provider(self.config)
        self.memory_store = memory_store
        self.active_session_id: str | None = None
        self.conversation = ConversationManager(
            system_prompt=self.config.ai.system_prompt,
            max_turns=self.config.ai.max_conversation_turns,
        )
        if self._is_history_persistence_enabled():
            self._restore_active_session()

    def _is_history_persistence_enabled(self) -> bool:
        return (
            self.memory_store is not None
            and self.config.memory.enabled
            and self.config.memory.persist_conversation_history
        )

    def _is_local_provider(self) -> bool:
        """Determine whether the active provider is strictly local (no remote network egress)."""
        provider_name = self.config.ai.provider.lower().strip()
        if provider_name in ("openai", "groq", "gemini", "anthropic", "auto", "openai_compatible"):
            return False
        if provider_name in ("ollama", "mock"):
            return isinstance(self.provider, (OllamaProvider, MockAIProvider))
        return False

    def _should_inject_memories(self) -> bool:
        """Check memory, cloud-sharing, and offline policies before injecting personal memories."""
        if (
            self.memory_store is None
            or not self.config.memory.enabled
            or self.config.memory.max_injected_memories <= 0
        ):
            return False

        if self._is_local_provider():
            return True

        # Remote / cloud provider: obey both offline_mode and share_with_cloud strictly
        if self.config.ai.offline_mode or not self.config.memory.share_with_cloud:
            return False
        return True

    @staticmethod
    def _chat_tool_calls_to_dicts(tool_calls: list[ToolCall] | None) -> list[dict[str, Any]]:
        if not tool_calls:
            return []
        return [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.tool_name,
                    "arguments": json.dumps(tc.arguments),
                },
            }
            for tc in tool_calls
        ]

    @staticmethod
    def _stored_message_to_chat_message(msg: StoredMessage) -> ChatMessage:
        restored_tcs: list[ToolCall] = []
        for raw_tc in msg.tool_calls:
            if not isinstance(raw_tc, dict):
                continue
            fn = raw_tc.get("function", {})
            if not isinstance(fn, dict):
                continue
            tc_id = str(raw_tc.get("id", ""))
            tc_name = str(fn.get("name", ""))
            raw_args = fn.get("arguments", {})
            parsed_args: dict[str, Any] = {}
            if isinstance(raw_args, dict):
                parsed_args = raw_args
            elif isinstance(raw_args, str):
                try:
                    loaded = json.loads(raw_args)
                    if isinstance(loaded, dict):
                        parsed_args = loaded
                except json.JSONDecodeError:
                    parsed_args = {}
            if tc_id and tc_name:
                restored_tcs.append(ToolCall(id=tc_id, tool_name=tc_name, arguments=parsed_args))

        return ChatMessage(
            role=msg.role,
            content=msg.content,
            tool_calls=restored_tcs,
            tool_call_id=msg.tool_call_id,
            name=msg.name,
        )

    def _restore_active_session(self) -> None:
        """Restore the latest persisted conversation session safely, preserving tool pairing."""
        if not self._is_history_persistence_enabled() or self.memory_store is None:
            return
        try:
            latest = self.memory_store.get_latest_session()
            if latest is None:
                return
            self.active_session_id = latest.id
            max_msgs = self.config.ai.max_conversation_turns * 2
            stored = self.memory_store.get_session_messages(
                latest.id,
                limit=max_msgs,
                preserve_tool_pairs=True,
            )
            normalized = normalize_tool_message_sequence(stored)
            restored_chat = [self._stored_message_to_chat_message(m) for m in normalized]
            self.conversation.restore_messages(restored_chat)
            logger.info(
                "Restored conversation session '%s' with %d messages.",
                latest.id,
                len(restored_chat),
            )
        except Exception as exc:
            logger.warning("Failed to restore persisted conversation session: %s", exc)

    def _ensure_active_session(self, initial_title: str = "New conversation") -> str | None:
        """Ensure an active DB session exists when history persistence is enabled."""
        if not self._is_history_persistence_enabled() or self.memory_store is None:
            return None
        if self.active_session_id is not None:
            if self.memory_store.get_session(self.active_session_id) is not None:
                return self.active_session_id
        session = self.memory_store.create_session(
            title=initial_title or "New conversation",
            provider=self.config.ai.provider,
            model_name=getattr(self.provider, "model_name", self.config.ai.model_name),
        )
        self.active_session_id = session.id
        return session.id

    def _persist_message(
        self,
        role: str,
        content: str | None = None,
        tool_calls: list[ToolCall] | None = None,
        tool_call_id: str | None = None,
        name: str | None = None,
        origin: str = "text",
        title_hint: str | None = None,
    ) -> None:
        """Persist a single turn directly into MemoryStore (never duplicated via EventBus)."""
        if not self._is_history_persistence_enabled() or self.memory_store is None:
            return
        safe_origin = origin if origin in ("text", "voice", "system") else "text"
        try:
            session_id = self._ensure_active_session(initial_title=title_hint or "New conversation")
            if session_id is None:
                return
            self.memory_store.add_message(
                session_id=session_id,
                role=role,
                content=content,
                tool_calls=self._chat_tool_calls_to_dicts(tool_calls),
                tool_call_id=tool_call_id,
                name=name,
                origin=safe_origin,
            )
        except Exception as exc:
            logger.warning("Failed to persist conversation message (role=%s): %s", role, exc)

    def _context_char_budget(self) -> int:
        provider_key = self.config.ai.provider.lower().strip()
        return _DEFAULT_CONTEXT_CHAR_BUDGETS.get(provider_key, _FALLBACK_CONTEXT_CHAR_BUDGET)

    def _build_request_messages(self) -> list[ChatMessage]:
        """Build request message list with transient untrusted memory context and budget pruning.

        Never mutates `self.config.ai.system_prompt` or `self.conversation.messages`.
        """
        messages = self.conversation.get_messages()
        assembled = messages
        if self._should_inject_memories() and self.memory_store is not None:
            try:
                memories = self.memory_store.list_memories(
                    limit=self.config.memory.max_injected_memories
                )
                untrusted_block = format_memories_as_untrusted_context(
                    memories,
                    max_items=self.config.memory.max_injected_memories,
                )
            except Exception as exc:
                logger.warning("Failed to load personal memories for request context: %s", exc)
                untrusted_block = None

            if untrusted_block:
                transient_msg = ChatMessage(role="system", content=untrusted_block)
                if messages and messages[0].role == "system":
                    assembled = [messages[0], transient_msg] + messages[1:]
                else:
                    assembled = [transient_msg] + messages

        return _apply_context_budget(assembled, self._context_char_budget())

    def start_new_session(self, title: str = "New conversation") -> str | None:
        """Start a fresh conversation session without deleting previous history or personal memories."""
        self.conversation.clear()
        if self._is_history_persistence_enabled() and self.memory_store is not None:
            session = self.memory_store.create_session(
                title=title,
                provider=self.config.ai.provider,
                model_name=getattr(self.provider, "model_name", self.config.ai.model_name),
            )
            self.active_session_id = session.id
            logger.info("Started new conversation session '%s'.", session.id)
            return session.id
        self.active_session_id = None
        return None

    def reconfigure(self, new_config: EagleConfig) -> None:
        """Update active configuration and re-initialize provider while preserving active session."""
        new_provider = get_ai_provider(new_config)
        self.config = new_config
        self.provider = new_provider
        self.conversation.max_turns = self.config.ai.max_conversation_turns
        self.conversation.set_system_prompt(self.config.ai.system_prompt)
        with self.conversation._lock:
            self.conversation._prune_history()

        # If persistence was newly enabled and no turns are loaded in memory yet, restore safely
        if self._is_history_persistence_enabled() and len(self.conversation.get_messages()) <= 1:
            if self.active_session_id is not None and self.memory_store is not None:
                stored = self.memory_store.get_session_messages(
                    self.active_session_id,
                    limit=self.config.ai.max_conversation_turns * 2,
                    preserve_tool_pairs=True,
                )
                normalized = normalize_tool_message_sequence(stored)
                self.conversation.restore_messages(
                    [self._stored_message_to_chat_message(m) for m in normalized]
                )
            else:
                self._restore_active_session()

        logger.info(
            "AIOrchestrator reconfigured: provider=%s, model=%s, offline_mode=%s, share_with_cloud=%s",
            self.config.ai.provider,
            self.config.ai.model_name,
            self.config.ai.offline_mode,
            self.config.memory.share_with_cloud,
        )

    def is_available(self) -> bool:
        """Return True if the underlying AI provider is configured and available."""
        if isinstance(self.provider, OpenAICompatibleProvider) and not self.provider.api_key:
            refreshed_key = self.provider._resolve_api_key()
            if refreshed_key:
                self.provider.api_key = refreshed_key
        return self.provider.is_available()

    def check_health(self) -> tuple[bool, str]:
        """Delegate health check to the active provider."""
        return self.provider.check_health()

    def get_provider_status(self) -> dict[str, Any]:
        """Return diagnostic status of the active AI reasoning provider."""
        provider_name = self.config.ai.provider
        model_name = getattr(self.provider, "model_name", self.config.ai.model_name)
        is_avail = self.provider.is_available()
        try:
            healthy, health_msg = self.provider.check_health()
        except Exception as exc:
            healthy, health_msg = False, f"Health check failed: {exc}"

        status: dict[str, Any] = {
            "provider": provider_name,
            "model": model_name,
            "is_available": is_avail,
            "is_healthy": healthy,
            "health_message": health_msg,
            "offline_mode": self.config.ai.offline_mode,
            "base_url": getattr(self.provider, "base_url", None),
            "available_models": [],
        }

        if isinstance(self.provider, OllamaProvider) and is_avail:
            try:
                status["available_models"] = self.provider.get_available_models()
            except Exception:
                status["available_models"] = []

        return status

    def process_query(self, user_query: str, origin: str = "text") -> str:
        """Process a natural language user query through reasoning and structured tool calling.

        Args:
            user_query: The natural language query or command from the user.
            origin: The origin of the input ("text", "voice", "system").

        Returns:
            The final text response from the assistant.
        """
        trimmed = user_query.strip()
        if not trimmed:
            return ""

        logger.info("AIOrchestrator processing query (origin=%s): '%s'", origin, trimmed)
        self.conversation.add_user_message(trimmed)
        self._persist_message(role="user", content=trimmed, origin=origin, title_hint=trimmed[:80])

        # Retrieve registered tool specs from ToolRegistry
        tool_specs = self.tool_registry.get_tool_specs() if self.tool_registry else []

        max_iterations = self.config.ai.max_tool_iterations
        iteration = 0

        try:
            while iteration < max_iterations:
                iteration += 1

                response = self.provider.generate_response(
                    messages=self._build_request_messages(),
                    tools=tool_specs if tool_specs else None,
                )

                # Case 1: Final conversational response (no tool calls)
                if not response.tool_calls:
                    final_text = (response.content or "").strip()
                    is_truncated = response.finish_reason == "length"
                    if not final_text:
                        if is_truncated:
                            final_text = (
                                "I reached the maximum output length before producing a complete response."
                            )
                        else:
                            final_text = (
                                "I processed your request, but received an empty response from the AI provider."
                            )
                    self.conversation.add_assistant_message(final_text)
                    self._persist_message(role="assistant", content=final_text, origin=origin)

                    display_text = final_text
                    if is_truncated:
                        logger.warning(
                            "AI response truncated (finish_reason='length', provider=%s, model=%s).",
                            self.config.ai.provider,
                            self.config.ai.model_name,
                        )
                        display_text = (
                            f"{final_text}\n\n"
                            "[Note: This response was truncated because it reached the model's "
                            "maximum output length. Ask me to continue or increase ai.max_tokens in Settings.]"
                        )

                    if self.event_bus:
                        self.event_bus.publish(
                            AIResponseGeneratedEvent(text=display_text, tool_calls=[])
                        )
                        self.event_bus.publish(
                            SpeechOutputRequestedEvent(text=final_text, origin=origin)
                        )

                    return display_text

                # Case 2: AI returned one or more structured tool calls
                logger.info(
                    "AI requested %d tool calls: %s",
                    len(response.tool_calls),
                    [tc.tool_name for tc in response.tool_calls],
                )
                self.conversation.add_assistant_message(
                    response.content, tool_calls=response.tool_calls
                )
                self._persist_message(
                    role="assistant",
                    content=response.content,
                    tool_calls=response.tool_calls,
                    origin=origin,
                )

                for tool_call in response.tool_calls:
                    tc_id = tool_call.id
                    name = tool_call.tool_name
                    args = tool_call.arguments
                    parse_err = getattr(tool_call, "parse_error", None)

                    # Handle malformed tool call name or JSON arguments before touching ToolRegistry
                    if not name:
                        error_msg = "Tool Error: Model returned a tool call without a tool name."
                        logger.warning(error_msg)
                        self.conversation.add_tool_result(tc_id, "unknown_tool", error_msg)
                        self._persist_message(
                            role="tool",
                            content=error_msg,
                            tool_call_id=tc_id,
                            name="unknown_tool",
                            origin=origin,
                        )
                        if self.event_bus:
                            self.event_bus.publish(
                                ToolExecutionCompletedEvent(
                                    tool_name="unknown_tool", success=False, error=error_msg
                                )
                            )
                        continue

                    if parse_err:
                        error_msg = f"Invalid Tool Arguments for '{name}': {parse_err}"
                        logger.warning(error_msg)
                        self.conversation.add_tool_result(tc_id, name, error_msg)
                        self._persist_message(
                            role="tool",
                            content=error_msg,
                            tool_call_id=tc_id,
                            name=name,
                            origin=origin,
                        )
                        if self.event_bus:
                            self.event_bus.publish(
                                ToolExecutionCompletedEvent(
                                    tool_name=name, success=False, error=error_msg
                                )
                            )
                        continue

                    # Notify event bus before execution (orchestrator executes the tool itself)
                    if self.event_bus:
                        self.event_bus.publish(
                            ToolExecutionRequestedEvent(
                                tool_name=name,
                                arguments=args,
                                origin=origin,
                                notify_only=True,
                            )
                        )

                    # 1. Enforce ToolRegistry allowlist
                    if not self.tool_registry.has_tool(name):
                        error_msg = (
                            f"Security Error: Tool '{name}' is not in the approved EAGLE allowlist."
                        )
                        logger.warning(error_msg)
                        self.conversation.add_tool_result(tc_id, name, error_msg)
                        self._persist_message(
                            role="tool",
                            content=error_msg,
                            tool_call_id=tc_id,
                            name=name,
                            origin=origin,
                        )
                        if self.event_bus:
                            self.event_bus.publish(
                                ToolExecutionCompletedEvent(
                                    tool_name=name, success=False, error=error_msg
                                )
                            )
                        continue

                    # 2. Execute tool through ToolRegistry
                    try:
                        result = self.tool_registry.execute(name, args)
                        output_str = (
                            result.output if result.success else f"Tool Error: {result.error}"
                        )

                        if self.event_bus:
                            self.event_bus.publish(
                                ToolExecutionCompletedEvent(
                                    tool_name=name,
                                    success=result.success,
                                    result=result.output,
                                    error=result.error,
                                )
                            )

                        self.conversation.add_tool_result(tc_id, name, str(output_str))
                        self._persist_message(
                            role="tool",
                            content=str(output_str),
                            tool_call_id=tc_id,
                            name=name,
                            origin=origin,
                        )
                    except Exception as exc:
                        logger.error("Tool execution failed for '%s': %s", name, exc)
                        err_str = f"Execution exception: {exc}"
                        self.conversation.add_tool_result(tc_id, name, err_str)
                        self._persist_message(
                            role="tool",
                            content=err_str,
                            tool_call_id=tc_id,
                            name=name,
                            origin=origin,
                        )
                        if self.event_bus:
                            self.event_bus.publish(
                                ToolExecutionCompletedEvent(
                                    tool_name=name, success=False, error=err_str
                                )
                            )

            # Max iterations reached without a final conversational answer
            fallback_text = (
                "I completed the requested actions, but the conversation limit was reached."
            )
            self.conversation.add_assistant_message(fallback_text)
            self._persist_message(role="assistant", content=fallback_text, origin=origin)
            if self.event_bus:
                self.event_bus.publish(AIResponseGeneratedEvent(text=fallback_text))
                self.event_bus.publish(
                    SpeechOutputRequestedEvent(text=fallback_text, origin=origin)
                )
            return fallback_text

        except RequestTooLargeError as size_err:
            msg = (
                f"This message or conversation is too large for {self.config.ai.provider}'s token limit "
                f"({size_err.message}). Press Ctrl+L (or click the clear button) to start a new session, "
                "or send a shorter message."
            )
            logger.warning(msg)
            if self.event_bus:
                self.event_bus.publish(AIResponseGeneratedEvent(text=msg))
                self.event_bus.publish(SpeechOutputRequestedEvent(text=msg, origin=origin))
            return msg

        except OfflinePolicyViolationError as offline_err:
            msg = (
                f"EAGLE Offline Mode Policy: {offline_err.message} "
                "Disable Strict Offline Mode in Settings (⚙️) or select a local provider."
            )
            logger.warning(msg)
            if self.event_bus:
                self.event_bus.publish(AIResponseGeneratedEvent(text=msg))
                self.event_bus.publish(SpeechOutputRequestedEvent(text=msg, origin=origin))
            return msg

        except AuthenticationError as auth_err:
            msg = (
                f"EAGLE AI Authentication Error: {auth_err.message} "
                "Please configure a valid API key in Settings (⚙️) or environment variables."
            )
            logger.warning(msg)
            if self.event_bus:
                self.event_bus.publish(AIResponseGeneratedEvent(text=msg))
                self.event_bus.publish(SpeechOutputRequestedEvent(text=msg, origin=origin))
            return msg

        except (NetworkTimeoutError, ModelUnavailableError) as net_err:
            msg = (
                f"EAGLE AI is currently unavailable: {net_err.message} "
                "Supported direct commands (e.g. open notepad, list files, system info) remain available."
            )
            logger.warning(msg)
            if self.event_bus:
                self.event_bus.publish(AIResponseGeneratedEvent(text=msg))
                self.event_bus.publish(SpeechOutputRequestedEvent(text=msg, origin=origin))
            return msg

        except RateLimitExceededError:
            msg = "EAGLE AI rate limit reached. Please wait a moment before trying again."
            logger.warning(msg)
            if self.event_bus:
                self.event_bus.publish(AIResponseGeneratedEvent(text=msg))
                self.event_bus.publish(SpeechOutputRequestedEvent(text=msg, origin=origin))
            return msg

        except InvalidResponseError as inv_err:
            msg = f"EAGLE received an invalid response from the AI provider: {inv_err.message}"
            logger.error(msg)
            if self.event_bus:
                self.event_bus.publish(AIResponseGeneratedEvent(text=msg))
                self.event_bus.publish(SpeechOutputRequestedEvent(text=msg, origin=origin))
            return msg

        except Exception as exc:
            msg = f"An unexpected error occurred during AI processing: {exc}"
            logger.error(msg, exc_info=True)
            if self.event_bus:
                self.event_bus.publish(AIResponseGeneratedEvent(text=msg))
                self.event_bus.publish(SpeechOutputRequestedEvent(text=msg, origin=origin))
            return msg
