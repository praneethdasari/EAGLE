"""Web browsing and search automation tools for EAGLE."""

import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import webbrowser
from pathlib import Path

from pydantic import BaseModel, Field

from eagle.core.config import SecurityConfig
from eagle.core.exceptions import SecurityViolationError
from eagle.core.logging import get_logger
from eagle.core.secrets import contains_secret
from eagle.tools.base import BaseTool, ToolResult

logger = get_logger("tools.web")

# Supported web protocols
ALLOWED_SCHEMES = {"http", "https"}

BROWSER_ALIASES: dict[str, tuple[str, str, list[str]]] = {
    "brave": (
        "brave",
        "brave.exe",
        [
            r"BraveSoftware\Brave-Browser\Application\brave.exe",
        ],
    ),
    "chrome": (
        "chrome",
        "chrome.exe",
        [
            r"Google\Chrome\Application\chrome.exe",
        ],
    ),
    "google chrome": (
        "chrome",
        "chrome.exe",
        [
            r"Google\Chrome\Application\chrome.exe",
        ],
    ),
    "edge": (
        "edge",
        "msedge.exe",
        [
            r"Microsoft\Edge\Application\msedge.exe",
        ],
    ),
    "msedge": (
        "edge",
        "msedge.exe",
        [
            r"Microsoft\Edge\Application\msedge.exe",
        ],
    ),
    "microsoft edge": (
        "edge",
        "msedge.exe",
        [
            r"Microsoft\Edge\Application\msedge.exe",
        ],
    ),
    "firefox": (
        "firefox",
        "firefox.exe",
        [
            r"Mozilla Firefox\firefox.exe",
        ],
    ),
}


def resolve_browser_executable(browser_name: str) -> str | None:
    """Safely locate an explicitly requested browser executable without silent substitution."""
    key = browser_name.strip().lower()
    if not key or key == "default":
        return None

    spec = BROWSER_ALIASES.get(key)
    if not spec:
        return None

    canonical, exe_name, rel_paths = spec

    # 1. Check PATH
    found_on_path = shutil.which(exe_name) or shutil.which(canonical)
    if found_on_path:
        return found_on_path

    if sys.platform == "win32":
        # 2. Check Windows App Paths registry keys (HKCU then HKLM)
        try:
            import winreg

            for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                reg_subkey = (
                    rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
                )
                try:
                    with winreg.OpenKey(root, reg_subkey) as reg_key:
                        raw_path, _ = winreg.QueryValueEx(reg_key, "")
                        candidate = Path(str(raw_path).strip('"'))
                        if candidate.is_file():
                            return str(candidate)
                except OSError:
                    continue
        except Exception:
            pass

        # 3. Check standard install directories
        roots = [
            os.environ.get("ProgramFiles"),
            os.environ.get("ProgramFiles(x86)"),
            os.environ.get("LOCALAPPDATA"),
        ]
        for base in roots:
            if not base:
                continue
            for rel in rel_paths:
                candidate = Path(base) / rel
                try:
                    if candidate.is_file():
                        return str(candidate)
                except OSError:
                    continue

    return None


def _open_url_in_browser(safe_url: str, browser: str | None = None) -> tuple[bool, str]:
    """Open a validated URL in either an explicit browser or the OS default browser.

    Never silently substitutes a different browser when an explicit browser is requested.
    """
    req_browser = (browser or "").strip().lower()
    if req_browser and req_browser != "default":
        spec = BROWSER_ALIASES.get(req_browser)
        if not spec:
            return False, f"Unsupported browser '{browser}'. Supported: brave, chrome, edge, firefox."
        canonical = spec[0]
        exe_path = resolve_browser_executable(canonical)
        if not exe_path:
            return (
                False,
                f"Requested browser '{canonical}' is not installed or could not be located on this system.",
            )
        subprocess.Popen([exe_path, safe_url], close_fds=True)
        return True, canonical

    opened = webbrowser.open(safe_url, new=2)
    if not opened:
        return False, "Operating system default browser failed to open the requested URL."
    return True, "default browser"


class OpenWebsiteArgs(BaseModel):
    """Arguments for opening a website in a web browser."""

    url: str = Field(
        description="Full HTTP or HTTPS web address to open (e.g. 'https://github.com')"
    )
    browser: str | None = Field(
        default=None,
        description="Optional explicit browser: 'brave', 'chrome', 'edge', 'firefox', or 'default'",
    )


class OpenWebsiteTool(BaseTool):
    """Tool to open validated HTTP/HTTPS URLs in the requested or default browser."""

    name = "open_website"
    description = (
        "Open a validated website URL in the user's default web browser or a specified browser "
        "('brave', 'chrome', 'edge', 'firefox')."
    )
    parameters_schema = OpenWebsiteArgs
    is_sensitive = False

    def __init__(self, security_config: SecurityConfig | None = None) -> None:
        self.security_config = security_config or SecurityConfig()

    def _validate_url(self, raw_url: str) -> str:
        """Sanitize and validate URL structure and security constraints.

        Raises:
            SecurityViolationError: If scheme is forbidden or URL is malformed.
        """
        trimmed = raw_url.strip()
        if not trimmed:
            raise SecurityViolationError("URL cannot be empty.")

        # 1. Scheme enforcement: Check if URL already specifies a scheme
        parsed = urllib.parse.urlsplit(trimmed)
        if parsed.scheme:
            if parsed.scheme.lower() not in ALLOWED_SCHEMES:
                raise SecurityViolationError(
                    f"Unsupported URL scheme '{parsed.scheme}'. Only HTTP and HTTPS are permitted.",
                    details={"requested_scheme": parsed.scheme, "allowed": list(ALLOWED_SCHEMES)},
                )
            target_url = trimmed
        else:
            # Missing scheme: default to https://
            target_url = f"https://{trimmed}"
            parsed = urllib.parse.urlsplit(target_url)

        # 2. Reject embedded credentials (e.g. http://user:pass@host)
        if parsed.username or parsed.password:
            raise SecurityViolationError(
                "URLs containing embedded username or password credentials are forbidden."
            )

        # 3. Hostname validation
        hostname = parsed.hostname
        if not hostname or "." not in hostname:
            raise SecurityViolationError(f"Invalid domain hostname '{hostname}'.")

        # 4. Domain allowlist check (advisory by default; strictly enforced when configured)
        hostname_lower = hostname.lower()
        allowed_domains = self.security_config.allowed_domains
        domain_match = bool(
            allowed_domains
            and any(
                hostname_lower == d.strip().lower()
                or hostname_lower.endswith(f".{d.strip().lower()}")
                for d in allowed_domains
                if d.strip()
            )
        )
        if self.security_config.enforce_domain_allowlist:
            if not domain_match:
                raise SecurityViolationError(
                    f"Domain '{hostname}' is not permitted by the configured domain allowlist.",
                    details={"hostname": hostname, "allowed_domains": allowed_domains},
                )
        elif allowed_domains and not domain_match:
            logger.info(
                "Domain '%s' not in advisory allowed_domains list; permitting navigation (enforce_domain_allowlist=False).",
                hostname,
            )

        return target_url

    def run(self, validated_args: BaseModel) -> ToolResult:
        args: OpenWebsiteArgs = validated_args  # type: ignore[assignment]
        raw_url = args.url

        try:
            safe_url = self._validate_url(raw_url)
        except SecurityViolationError as sec_err:
            logger.warning("Rejected navigation to unsafe URL '%s': %s", raw_url, sec_err)
            return ToolResult(
                success=False,
                error=sec_err.message,
                metadata={"url": raw_url, "blocked": True},
            )

        logger.info("Opening URL '%s' (browser=%s)", safe_url, args.browser or "default")
        try:
            opened, browser_label = _open_url_in_browser(safe_url, browser=args.browser)
            if not opened:
                logger.warning("Failed to open '%s': %s", safe_url, browser_label)
                return ToolResult(
                    success=False,
                    error=browser_label,
                    metadata={"url": safe_url, "browser": args.browser or "default"},
                )

            return ToolResult(
                success=True,
                output=f"Navigated to '{safe_url}' in {browser_label}.",
                metadata={"url": safe_url, "browser": browser_label},
            )
        except Exception as exc:
            logger.error("Failed to open browser for '%s': %s", safe_url, exc)
            return ToolResult(
                success=False,
                error=f"Failed to open browser: {exc}",
                metadata={"url": safe_url, "browser": args.browser or "default"},
            )


class WebSearchArgs(BaseModel):
    """Arguments for web search query."""

    query: str = Field(description="Search term or question to query on the web")
    provider: str = Field(
        default="google", description="Search engine ('google', 'duckduckgo', 'bing')"
    )
    browser: str | None = Field(
        default=None,
        description="Optional explicit browser: 'brave', 'chrome', 'edge', 'firefox', or 'default'",
    )


# Local file-path patterns forbidden in web search queries
LOCAL_PATH_QUERY_PATTERNS = [
    re.compile(r"^[a-zA-Z]:[\\/]", re.IGNORECASE),
    re.compile(r"^file:\/\/", re.IGNORECASE),
]


class WebSearchTool(BaseTool):
    """Tool to perform web searches using configured search providers."""

    name = "web_search"
    description = (
        "Search the web for information using a search engine in the default or specified browser "
        "('brave', 'chrome', 'edge', 'firefox')."
    )
    parameters_schema = WebSearchArgs
    is_sensitive = False

    SEARCH_PROVIDERS = {
        "google": "https://www.google.com/search?q=",
        "duckduckgo": "https://duckduckgo.com/?q=",
        "bing": "https://www.bing.com/search?q=",
    }

    def run(self, validated_args: BaseModel) -> ToolResult:
        args: WebSearchArgs = validated_args  # type: ignore[assignment]
        query = args.query.strip()
        provider = args.provider.strip().lower()

        if not query:
            return ToolResult(
                success=False,
                error="Search query cannot be empty.",
            )

        # Safeguard: prevent transmitting credentials or local file paths to search engines
        if contains_secret(query) or any(p.search(query) for p in LOCAL_PATH_QUERY_PATTERNS):
            logger.warning("Blocked web search containing sensitive credentials or local path.")
            return ToolResult(
                success=False,
                error="Search query blocked: contains potential credentials or local file paths.",
                metadata={"blocked": True},
            )

        if provider not in self.SEARCH_PROVIDERS:
            supported = ", ".join(sorted(self.SEARCH_PROVIDERS.keys()))
            return ToolResult(
                success=False,
                error=f"Unsupported search provider '{provider}'. Supported: {supported}.",
                metadata={"provider": provider},
            )

        base_url = self.SEARCH_PROVIDERS[provider]
        search_url = f"{base_url}{urllib.parse.quote_plus(query)}"

        logger.info(
            "Executing web search via %s for query: '%s' (browser=%s)",
            provider,
            query,
            args.browser or "default",
        )
        try:
            opened, browser_label = _open_url_in_browser(search_url, browser=args.browser)
            if not opened:
                logger.warning("Failed to launch search '%s': %s", query, browser_label)
                return ToolResult(
                    success=False,
                    error=browser_label,
                    metadata={
                        "query": query,
                        "provider": provider,
                        "browser": args.browser or "default",
                    },
                )
            return ToolResult(
                success=True,
                output=f"Opened search for '{query}' on {provider} in {browser_label}.",
                metadata={
                    "query": query,
                    "provider": provider,
                    "url": search_url,
                    "browser": browser_label,
                },
            )
        except Exception as exc:
            logger.error("Failed to execute web search for '%s': %s", query, exc)
            return ToolResult(
                success=False,
                error=f"Failed to launch search: {exc}",
                metadata={"query": query, "provider": provider},
            )
