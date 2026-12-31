"""Regression tests for Phase 4C: Shared secrets, open_folder routing, and domain allowlist."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from eagle.core.config import EagleConfig, SecurityConfig
from eagle.core.events import EventBus, ToolExecutionRequestedEvent
from eagle.core.exceptions import SecretStorageError
from eagle.core.logging import RedactingFilter
from eagle.core.secrets import contains_secret, detect_secret_reason, redact_secrets
from eagle.services.command_router import CommandIntent, CommandRoute, CommandRouter
from eagle.services.memory import MemoryStore
from eagle.tools.files import OpenFolderTool
from eagle.tools.registry import ToolRegistry
from eagle.tools.web import OpenWebsiteTool, WebSearchTool

# Synthetic fake secrets for unit testing only (never real credentials).
_SECRET_SAMPLES: list[tuple[str, str]] = [
    ("sk-" + "a1B2" * 7, "sk-" + "a1B2" * 7),
    ("gsk_" + "x9Y8" * 7, "gsk_" + "x9Y8" * 7),
    ("sk-ant-" + "m3N4" * 7, "sk-ant-" + "m3N4" * 7),
    ("AIza" + "Z" * 35, "AIza" + "Z" * 35),
    ("ghp_" + "9AbC" * 7, "ghp_" + "9AbC" * 7),
    ("github_pat_" + "1234567890abcdefghij12", "github_pat_" + "1234567890abcdefghij12"),
    ("xoxb-" + "1234567890-abcdef", "xoxb-" + "1234567890-abcdef"),
    ("AKIA" + "1234567890ABCDEF", "AKIA" + "1234567890ABCDEF"),
    ("-----BEGIN RSA PRIVATE KEY-----\nBODY\n-----END RSA PRIVATE KEY-----", "BODY"),
    ("api_key=1234567890abcdef1234", "1234567890abcdef1234"),
    ("Bearer " + "jwtTokenValue1234567890.sig", "jwtTokenValue1234567890.sig"),
    ("token=abcdef1234567890abcd", "abcdef1234567890abcd"),
    ("passwd=SuperSecretPass99", "SuperSecretPass99"),
    ("client_secret=OAuthSecret8888", "OAuthSecret8888"),
    ("access_key=AccessKey7777", "AccessKey7777"),
    ("private_key=PrivateKey6666", "PrivateKey6666"),
    ("my password is Hunter2Password", "Hunter2Password"),
]


class TestSharedSecretHandling:
    """Verify logging, memory, and web search share identical secret-detection coverage."""

    @pytest.mark.parametrize(("sample", "fragment"), _SECRET_SAMPLES)
    def test_consistent_detection_and_redaction_across_subsystems(
        self, tmp_path: Path, mocker: Any, sample: str, fragment: str
    ) -> None:
        # 1. Core module
        assert contains_secret(sample) is True
        assert detect_secret_reason(sample) is not None
        assert fragment not in redact_secrets(sample)

        # 2. Logging redaction matches core
        assert fragment not in RedactingFilter.redact(sample)

        # 3. MemoryStore rejects secret without echoing fragment
        store = MemoryStore(db_path=tmp_path / "m.db")
        with pytest.raises(SecretStorageError) as exc_info:
            store.add_memory(sample, category="fact", source="user_ui")
        assert fragment not in str(exc_info.value)

        # 4. WebSearchTool blocks query before launching any browser
        mock_open = mocker.patch("eagle.tools.web._open_url_in_browser")
        ws = WebSearchTool()
        result = ws.execute({"query": sample})
        assert result.success is False
        assert result.metadata.get("blocked") is True
        mock_open.assert_not_called()

    @pytest.mark.parametrize("local_query", [r"C:\Users\alice\secrets.txt", "file:///etc/passwd"])
    def test_web_search_still_blocks_local_paths(self, mocker: Any, local_query: str) -> None:
        mock_open = mocker.patch("eagle.tools.web._open_url_in_browser")
        res = WebSearchTool().execute({"query": local_query})
        assert res.success is False
        assert res.metadata.get("blocked") is True
        mock_open.assert_not_called()


class TestOpenFolderAuthorizationPath:
    """Verify CommandRouter never bypasses ToolRegistry when opening folders."""

    def test_dispatch_open_folder_uses_tool_registry_not_subprocess(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        allowed_dir = tmp_path / "allowed"
        allowed_dir.mkdir()
        blocked_dir = tmp_path / "outside"
        blocked_dir.mkdir()

        bus = EventBus()
        tool_events: list[ToolExecutionRequestedEvent] = []
        bus.subscribe(ToolExecutionRequestedEvent, lambda e: tool_events.append(e))

        popen_calls: list[Any] = []
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: popen_calls.append(a))

        sec = SecurityConfig(allowed_directories=[str(allowed_dir)])
        router = CommandRouter(config=EagleConfig(security=sec), event_bus=bus)
        registry = ToolRegistry()
        registry.register(OpenFolderTool(security_config=sec))

        # Dispatch unauthorized folder path -> router must NOT call Popen directly
        custom_route = CommandRoute(
            intent=CommandIntent.FILE_OPERATION,
            raw_text="open outside",
            normalized_text="open outside",
            action_name="open_folder",
            parameters={"folder_path": str(blocked_dir), "folder_name": "Outside"},
        )
        router.dispatch(custom_route, origin="text")
        assert popen_calls == []
        assert len(tool_events) == 1
        assert tool_events[0].tool_name == "open_folder"

        # Executing the emitted event through ToolRegistry blocks outside directory
        result = registry.execute(tool_events[0].tool_name, tool_events[0].arguments)
        assert result.success is False
        assert result.metadata.get("blocked") is True
        assert popen_calls == []


class TestDomainAllowlistContract:
    """Verify advisory default vs strict enforce_domain_allowlist=True behavior."""

    def test_default_is_advisory_and_allows_unlisted_domains(self, mocker: Any) -> None:
        sec = SecurityConfig(allowed_domains=["github.com"])
        assert sec.enforce_domain_allowlist is False
        mocker.patch("eagle.tools.web._open_url_in_browser", return_value=(True, "default browser"))

        tool = OpenWebsiteTool(security_config=sec)
        res = tool.execute({"url": "https://example.org"})
        assert res.success is True

    def test_enforced_allowlist_permits_listed_and_subdomains_only(self, mocker: Any) -> None:
        sec = SecurityConfig(
            allowed_domains=["github.com", "python.org"],
            enforce_domain_allowlist=True,
        )
        mock_open = mocker.patch(
            "eagle.tools.web._open_url_in_browser", return_value=(True, "default browser")
        )
        tool = OpenWebsiteTool(security_config=sec)

        assert tool.execute({"url": "https://github.com"}).success is True
        assert tool.execute({"url": "https://api.github.com/repos"}).success is True
        assert tool.execute({"url": "https://docs.python.org/3/"}).success is True
        assert mock_open.call_count == 3

        # Unlisted domain and suffix-lookalike must be blocked before launching browser
        for bad_url in ("https://example.org", "https://evilgithub.com"):
            res = tool.execute({"url": bad_url})
            assert res.success is False
            assert res.metadata.get("blocked") is True
        assert mock_open.call_count == 3

    def test_enforced_empty_allowlist_blocks_all_domains(self, mocker: Any) -> None:
        sec = SecurityConfig(allowed_domains=[], enforce_domain_allowlist=True)
        mock_open = mocker.patch("eagle.tools.web._open_url_in_browser")
        tool = OpenWebsiteTool(security_config=sec)

        res = tool.execute({"url": "https://github.com"})
        assert res.success is False
        assert res.metadata.get("blocked") is True
        mock_open.assert_not_called()
