"""Reliable voice and text command recognition, intent parsing, and routing for EAGLE."""

import re
import subprocess
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from eagle.core.config import EagleConfig, SecurityConfig
from eagle.core.events import (
    AIResponseGeneratedEvent,
    EventBus,
    SpeechOutputRequestedEvent,
    SpeechTranscribedEvent,
    StateChangedEvent,
    TextCommandReceivedEvent,
    ToolExecutionRequestedEvent,
)
from eagle.core.logging import get_logger
from eagle.core.paths import get_desktop_dir, get_documents_dir, get_downloads_dir
from eagle.tools.registry import ToolRegistry

logger = get_logger("services.command_router")


class CommandIntent(StrEnum):
    """High-level classified intent of a user voice/text command."""

    SYSTEM_CONTROL = "system_control"  # Stop, quit, exit, cancel
    APP_LAUNCH = "app_launch"  # Open notepad, launch calculator
    WEB_SEARCH = "web_search"  # Search web for X, google Y
    WEB_OPEN = "web_open"  # Go to github.com, open python.org
    SYSTEM_INFO = "system_info"  # Battery level, system status
    VOLUME_CONTROL = "volume_control"  # Master volume, mute, unmute
    BRIGHTNESS_CONTROL = "brightness_control"  # Display brightness
    FILE_OPERATION = "file_operation"  # List files in Documents
    CONVERSATION = "conversation"  # Question answering, AI chat
    UNKNOWN = "unknown"  # Unrecognized command


@dataclass
class CommandRoute:
    """Structured result of parsing and classifying a voice command."""

    intent: CommandIntent
    raw_text: str
    normalized_text: str
    action_name: str | None = None
    parameters: dict[str, Any] = field(default_factory=dict)
    confidence: float = 1.0
    matched_rule: str = "default"

    @property
    def is_actionable(self) -> bool:
        """Return True if the route can be executed as a local action."""
        return self.intent not in (CommandIntent.UNKNOWN, CommandIntent.CONVERSATION)


# Common conversational prefixes and filler phrases to strip during normalization
FILLER_PREFIXES = [
    r"^(?:hey\s+|hi\s+|ok\s+)?eagle[,\s]+(?:can\s+you\s+(?:please\s+)?)?",
    r"^(?:can\s+you\s+(?:please\s+)?|could\s+you\s+(?:please\s+)?|please\s+|would\s+you\s+(?:kindly\s+)?)",
    r"^(?:i\s+want\s+you\s+to\s+|i\s+need\s+you\s+to\s+|go\s+ahead\s+and\s+)",
]

# Explicit browser directives at the end of web open / search commands
_BROWSER_DIRECTIVE_PATTERN = re.compile(
    r"\s+(?:in|using|with|on|via)\s+(?:the\s+)?(google\s+chrome|microsoft\s+edge|brave|chrome|edge|msedge|firefox)(?:\s+browser)?$",
    re.IGNORECASE,
)

# Canonical URLs for common bare website names
WELL_KNOWN_SITES: dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "github": "https://github.com",
    "gmail": "https://mail.google.com",
    "reddit": "https://www.reddit.com",
    "wikipedia": "https://www.wikipedia.org",
    "stackoverflow": "https://stackoverflow.com",
    "stack overflow": "https://stackoverflow.com",
    "twitter": "https://twitter.com",
    "x": "https://x.com",
    "linkedin": "https://www.linkedin.com",
    "netflix": "https://www.netflix.com",
    "amazon": "https://www.amazon.com",
}

# Safe unambiguous aliases for allowlisted desktop apps
APP_ALIASES: dict[str, str] = {
    "calc": "calculator",
    "note": "notepad",
    "edge": "browser",
    "msedge": "browser",
    "file explorer": "explorer",
}


def extract_browser_directive(text: str) -> tuple[str, str | None]:
    """Strip a trailing explicit browser directive (e.g. 'in brave') and return (cleaned, browser)."""
    match = _BROWSER_DIRECTIVE_PATTERN.search(text.strip())
    if not match:
        return text.strip(), None
    raw_browser = match.group(1).lower().strip()
    if raw_browser == "google chrome":
        browser = "chrome"
    elif raw_browser in ("microsoft edge", "msedge"):
        browser = "edge"
    else:
        browser = raw_browser
    cleaned = text[: match.start()].strip()
    return cleaned, browser


def normalize_command_text(text: str) -> str:
    """Normalize input command text by stripping noise, fillers, and extra whitespace."""
    cleaned = text.strip().lower()

    # Strip conversational filler prefixes
    for prefix_pat in FILLER_PREFIXES:
        cleaned = re.sub(prefix_pat, "", cleaned, flags=re.IGNORECASE).strip()

    # Strip trailing punctuation
    cleaned = re.sub(r"[?!.,;]+$", "", cleaned).strip()
    # Normalize multiple whitespaces
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


SAFETY_CONTROL_ACTIONS = frozenset(
    {
        "exit",
        "quit",
        "goodbye",
        "stop",
        "cancel",
        "terminate",
        "shut_down",
        "close_eagle",
    }
)


class CommandRouter:
    """Parses natural language recognized speech and routes commands to appropriate tools or AI."""

    def __init__(
        self,
        config: EagleConfig | None = None,
        tool_registry: ToolRegistry | None = None,
        event_bus: EventBus | None = None,
        ai_orchestrator: Any | None = None,
    ) -> None:
        self.config = config or EagleConfig()
        self.security_config: SecurityConfig = self.config.security
        self.tool_registry = tool_registry
        self.event_bus = event_bus
        self.ai_orchestrator = ai_orchestrator

        # Wire event bus listeners if provided
        if self.event_bus:
            self.event_bus.subscribe(SpeechTranscribedEvent, self._handle_speech_transcribed)
            self.event_bus.subscribe(TextCommandReceivedEvent, self._handle_text_command)

    def route(self, raw_text: str) -> CommandRoute:
        """Analyze, classify, and route a user command text."""
        normalized = normalize_command_text(raw_text)

        if not normalized:
            return CommandRoute(
                intent=CommandIntent.UNKNOWN,
                raw_text=raw_text,
                normalized_text="",
                confidence=0.0,
                matched_rule="empty_input",
            )

        # 1. System Control (Highest priority)
        system_control_route = self._check_system_control(normalized, raw_text)
        if system_control_route:
            return system_control_route

        # 2. Windows Known Folder Navigation (Desktop, Documents, Downloads)
        folder_route = self._check_known_folder_open(normalized, raw_text)
        if folder_route:
            return folder_route

        # 3. Direct Website Opening (evaluated before general app launch to protect web domains)
        web_open_route = self._check_web_open(normalized, raw_text)
        if web_open_route:
            return web_open_route

        # 4. Application Launch
        app_route = self._check_app_launch(normalized, raw_text)
        if app_route:
            return app_route

        # 4. Web Search
        web_search_route = self._check_web_search(normalized, raw_text)
        if web_search_route:
            return web_search_route

        # 5. System Information
        system_info_route = self._check_system_info(normalized, raw_text)
        if system_info_route:
            return system_info_route

        # 6. Volume Control
        volume_route = self._check_volume_control(normalized, raw_text)
        if volume_route:
            return volume_route

        # 7. Brightness Control
        brightness_route = self._check_brightness_control(normalized, raw_text)
        if brightness_route:
            return brightness_route

        # 8. File Operations
        file_route = self._check_file_operations(normalized, raw_text)
        if file_route:
            return file_route

        # 9. Conversational / Informational Query
        if self._is_conversational_query(normalized):
            return CommandRoute(
                intent=CommandIntent.CONVERSATION,
                raw_text=raw_text,
                normalized_text=normalized,
                confidence=0.9,
                matched_rule="conversational_query",
            )

        # Fallback to general conversation
        return CommandRoute(
            intent=CommandIntent.CONVERSATION,
            raw_text=raw_text,
            normalized_text=normalized,
            confidence=0.6,
            matched_rule="fallback_to_ai",
        )

    # ------------------------------------------------------------------
    # Pattern Matchers
    # ------------------------------------------------------------------

    def _check_system_control(self, text: str, raw: str) -> CommandRoute | None:
        match = re.match(r"^(exit|quit|stop|cancel|terminate|shut down|close eagle|goodbye)$", text)
        if match:
            action = match.group(1).replace(" ", "_")
            return CommandRoute(
                intent=CommandIntent.SYSTEM_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name=action,
                parameters={"action": action},
                confidence=1.0,
                matched_rule="system_control",
            )
        return None

    def _check_known_folder_open(self, text: str, raw: str) -> CommandRoute | None:
        """Matches requests to open Windows Known Folders: downloads, documents, desktop."""
        match = re.match(
            r"^(?:open|show|view|explore|browse)(?:\s+my)?(?:\s+the)?\s+(downloads?|documents?|desktop)(?:\s+folder|\s+directory)?$",
            text,
            flags=re.IGNORECASE,
        )
        if match:
            target = match.group(1).lower().rstrip("s")
            folder_map = {
                "download": (get_downloads_dir(), "Downloads"),
                "document": (get_documents_dir(), "Documents"),
                "desktop": (get_desktop_dir(), "Desktop"),
            }
            folder_info = folder_map.get(target)
            if folder_info:
                folder_path, display_name = folder_info
                return CommandRoute(
                    intent=CommandIntent.FILE_OPERATION,
                    raw_text=raw,
                    normalized_text=text,
                    action_name="open_folder",
                    parameters={"folder_path": str(folder_path), "folder_name": display_name},
                    confidence=0.98,
                    matched_rule="known_folder_open",
                )
        return None

    def _check_app_launch(self, text: str, raw: str) -> CommandRoute | None:
        # Matches: "open notepad", "launch calculator", "start paint", "run browser"
        match = re.match(r"^(?:open|launch|start|run)(?:\s+up)?\s+([a-zA-Z0-9_\-\.\s]+)$", text)
        if not match:
            return None

        target = match.group(1).strip()
        allowed_apps = self.security_config.allowed_applications

        # Do not intercept natural-language phrases with prepositions/articles (e.g. "open the discussion about AI")
        words = target.split()
        if len(words) > 2 or any(w in ("about", "regarding", "discussion", "between") for w in words):
            return None

        # Explicit alias lookup (e.g. "calc" -> "calculator")
        if target in APP_ALIASES and APP_ALIASES[target] in allowed_apps:
            alias_key = APP_ALIASES[target]
            return CommandRoute(
                intent=CommandIntent.APP_LAUNCH,
                raw_text=raw,
                normalized_text=text,
                action_name="launch_app",
                parameters={"app_name": alias_key, "executable": allowed_apps[alias_key]},
                confidence=0.95,
                matched_rule="app_launch",
            )

        # Exact match or unambiguous standalone word match (never loose 1-char substring matching)
        for app_alias, app_exec in allowed_apps.items():
            alias_lower = app_alias.lower()
            if (
                target == alias_lower
                or (len(target) >= 3 and len(words) == 1 and alias_lower.startswith(target))
                or (len(words) <= 2 and alias_lower in words)
            ):
                return CommandRoute(
                    intent=CommandIntent.APP_LAUNCH,
                    raw_text=raw,
                    normalized_text=text,
                    action_name="launch_app",
                    parameters={"app_name": app_alias, "executable": app_exec},
                    confidence=0.95,
                    matched_rule="app_launch",
                )

        # Single-word unknown target (e.g. "open dangerous_game") -> flag as unregistered app
        if len(words) == 1 and target not in ("it", "this", "that", "one", "up"):
            return CommandRoute(
                intent=CommandIntent.APP_LAUNCH,
                raw_text=raw,
                normalized_text=text,
                action_name="launch_app",
                parameters={"app_name": target, "is_allowed": False},
                confidence=0.8,
                matched_rule="unregistered_app_launch",
            )

        return None

    def _check_web_open(self, text: str, raw: str) -> CommandRoute | None:
        # Strip explicit trailing browser directive (e.g. "in brave", "using chrome")
        stripped, browser = extract_browser_directive(text)

        # 1. Explicit URL/domain: "go to github.com", "open https://python.org", "open youtube.com in brave"
        match = re.match(
            r"^(?:go\s+to|open|navigate\s+to)\s+((?:https?:\/\/)?(?:[a-zA-Z0-9\-]+\.)+[a-zA-Z]{2,}(?:\/[^\s]*)?)$",
            stripped,
        )
        if match:
            url = match.group(1).strip()
            if not url.startswith("http://") and not url.startswith("https://"):
                url = f"https://{url}"
            params: dict[str, Any] = {"url": url}
            if browser:
                params["browser"] = browser
            return CommandRoute(
                intent=CommandIntent.WEB_OPEN,
                raw_text=raw,
                normalized_text=text,
                action_name="open_website",
                parameters=params,
                confidence=0.95,
                matched_rule="direct_web_open",
            )

        # 2. Well-known bare site names: "open youtube", "open youtube in brave", "go to github"
        site_match = re.match(
            r"^(?:go\s+to|open|navigate\s+to)\s+(?:the\s+)?([a-zA-Z0-9\s]+?)(?:\s+website|\s+site)?$",
            stripped,
        )
        if site_match:
            site_name = site_match.group(1).strip().lower()
            if site_name in WELL_KNOWN_SITES:
                params = {"url": WELL_KNOWN_SITES[site_name]}
                if browser:
                    params["browser"] = browser
                return CommandRoute(
                    intent=CommandIntent.WEB_OPEN,
                    raw_text=raw,
                    normalized_text=text,
                    action_name="open_website",
                    parameters=params,
                    confidence=0.95,
                    matched_rule="known_site_web_open",
                )

        return None

    def _check_web_search(self, text: str, raw: str) -> CommandRoute | None:
        # Matches: "search the web for python", "search for quantum computing in brave", "google machine learning"
        stripped, browser = extract_browser_directive(text)
        match = re.match(
            r"^(?:search(?:\s+(?:the\s+web|google))?(?:\s+for)?|look\s+up|google)\s+(.+)$",
            stripped,
        )
        if match:
            query = match.group(1).strip()
            if not query:
                return None
            params: dict[str, Any] = {"query": query}
            if browser:
                params["browser"] = browser
            return CommandRoute(
                intent=CommandIntent.WEB_SEARCH,
                raw_text=raw,
                normalized_text=text,
                action_name="web_search",
                parameters=params,
                confidence=0.95,
                matched_rule="web_search",
            )
        return None

    def _check_system_info(self, text: str, raw: str) -> CommandRoute | None:
        # Matches: "system status", "battery level", "cpu usage", "system info", "how much battery"
        if re.search(r"\b(battery|cpu|ram|memory|system status|system info)\b", text):
            topic = "all"
            if "battery" in text:
                topic = "battery"
            elif "cpu" in text:
                topic = "cpu"
            elif "ram" in text or "memory" in text:
                topic = "memory"
            return CommandRoute(
                intent=CommandIntent.SYSTEM_INFO,
                raw_text=raw,
                normalized_text=text,
                action_name="system_info",
                parameters={"topic": topic},
                confidence=0.9,
                matched_rule="system_info",
            )
        return None

    def _check_volume_control(self, text: str, raw: str) -> CommandRoute | None:
        """Matches volume adjustment commands: set volume, volume up/down, mute, unmute, status."""
        # 1. Mute / Unmute
        if re.search(
            r"\b(?:unmute|un-mute)(?:\s+(?:the\s+)?(?:volume|sound|audio|speaker))?\b", text
        ):
            return CommandRoute(
                intent=CommandIntent.VOLUME_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name="volume_control",
                parameters={"action": "unmute"},
                confidence=0.98,
                matched_rule="volume_unmute",
            )
        if re.search(r"\b(?:mute)(?:\s+(?:the\s+)?(?:volume|sound|audio|speaker))?\b", text):
            return CommandRoute(
                intent=CommandIntent.VOLUME_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name="volume_control",
                parameters={"action": "mute"},
                confidence=0.98,
                matched_rule="volume_mute",
            )

        # 2. Set volume to specific level: "set volume to 50 percent", "set volume 50%", "volume 75", "turn volume to 40"
        m_set = re.search(
            r"(?:set|turn|change|put)?\s*(?:the\s+)?volume\s+(?:to\s+)?(\d{1,3})\s*(?:%|percent)?",
            text,
        )
        if m_set:
            val = float(m_set.group(1))
            return CommandRoute(
                intent=CommandIntent.VOLUME_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name="volume_control",
                parameters={"action": "set", "level": val},
                confidence=0.98,
                matched_rule="volume_set",
            )

        # 3. Increase volume: "increase volume", "volume up", "turn up the volume", "turn it up", "raise volume"
        m_inc = re.search(
            r"(?:increase|raise|turn\s+up|pump\s+up)\s*(?:the\s+)?(?:volume|sound|audio)?(?:\s+by\s+(\d{1,2})\s*(?:%|percent)?)?|"
            r"(?:volume|sound|audio)\s+up(?:\s+by\s+(\d{1,2})\s*(?:%|percent)?)?",
            text,
        )
        if m_inc and any(kw in text for kw in ("volume", "sound", "audio", "turn up", "pump up")):
            step_str = m_inc.group(1) or m_inc.group(2)
            step = float(step_str) if step_str else 10.0
            return CommandRoute(
                intent=CommandIntent.VOLUME_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name="volume_control",
                parameters={"action": "increase", "level": step},
                confidence=0.95,
                matched_rule="volume_increase",
            )

        # 4. Decrease volume: "decrease volume", "volume down", "turn down the volume", "turn it down", "lower volume"
        m_dec = re.search(
            r"(?:decrease|lower|reduce|turn\s+down)\s*(?:the\s+)?(?:volume|sound|audio)?(?:\s+by\s+(\d{1,2})\s*(?:%|percent)?)?|"
            r"(?:volume|sound|audio)\s+down(?:\s+by\s+(\d{1,2})\s*(?:%|percent)?)?",
            text,
        )
        if m_dec and any(kw in text for kw in ("volume", "sound", "audio", "turn down", "lower")):
            step_str = m_dec.group(1) or m_dec.group(2)
            step = float(step_str) if step_str else 10.0
            return CommandRoute(
                intent=CommandIntent.VOLUME_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name="volume_control",
                parameters={"action": "decrease", "level": step},
                confidence=0.95,
                matched_rule="volume_decrease",
            )

        # 5. Query volume: "what is the volume", "current volume", "get volume", "check volume"
        if (
            re.search(
                r"\b(?:what(?:\s+is)?|get|check|tell\s+me)\s+(?:the\s+)?(?:current\s+)?(?:volume|sound\s+level)\b",
                text,
            )
            or text == "volume"
        ):
            return CommandRoute(
                intent=CommandIntent.VOLUME_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name="volume_control",
                parameters={"action": "get"},
                confidence=0.95,
                matched_rule="volume_get",
            )

        return None

    def _check_brightness_control(self, text: str, raw: str) -> CommandRoute | None:
        """Matches brightness adjustment commands: set brightness, up/down, max/min, status."""
        # 1. Max / Min brightness
        if re.search(
            r"\b(?:max|maximum|full)\s+(?:the\s+)?brightness\b|set\s+(?:the\s+)?brightness\s+to\s+(?:max|maximum|full)",
            text,
        ):
            return CommandRoute(
                intent=CommandIntent.BRIGHTNESS_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name="brightness_control",
                parameters={"action": "max"},
                confidence=0.98,
                matched_rule="brightness_max",
            )
        if re.search(
            r"\b(?:min|minimum|lowest)\s+(?:the\s+)?brightness\b|set\s+(?:the\s+)?brightness\s+to\s+(?:min|minimum|lowest)",
            text,
        ):
            return CommandRoute(
                intent=CommandIntent.BRIGHTNESS_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name="brightness_control",
                parameters={"action": "min"},
                confidence=0.98,
                matched_rule="brightness_min",
            )

        # 2. Set brightness to specific level: "set brightness to 50 percent", "set brightness 80%", "brightness 60"
        m_set = re.search(
            r"(?:set|turn|change|put)?\s*(?:the\s+)?brightness\s+(?:to\s+)?(\d{1,3})\s*(?:%|percent)?",
            text,
        )
        if m_set:
            val = float(m_set.group(1))
            return CommandRoute(
                intent=CommandIntent.BRIGHTNESS_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name="brightness_control",
                parameters={"action": "set", "level": val},
                confidence=0.98,
                matched_rule="brightness_set",
            )

        # 3. Increase brightness: "increase brightness", "brightness up", "brighter", "turn up brightness"
        m_inc = re.search(
            r"(?:increase|raise|turn\s+up|make\s+it\s+more)\s*(?:the\s+)?brightness(?:\s+by\s+(\d{1,2})\s*(?:%|percent)?)?|"
            r"brightness\s+up(?:\s+by\s+(\d{1,2})\s*(?:%|percent)?)?|\bbrighter\b",
            text,
        )
        if m_inc:
            step_str = m_inc.group(1) or m_inc.group(2)
            step = float(step_str) if step_str else 10.0
            return CommandRoute(
                intent=CommandIntent.BRIGHTNESS_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name="brightness_control",
                parameters={"action": "increase", "level": step},
                confidence=0.95,
                matched_rule="brightness_increase",
            )

        # 4. Decrease brightness: "decrease brightness", "brightness down", "dim screen", "dimmer", "turn down brightness"
        m_dec = re.search(
            r"(?:decrease|lower|reduce|turn\s+down)\s*(?:the\s+)?brightness(?:\s+by\s+(\d{1,2})\s*(?:%|percent)?)?|"
            r"brightness\s+down(?:\s+by\s+(\d{1,2})\s*(?:%|percent)?)?|\b(?:dim|dimmer)\s*(?:screen)?\b",
            text,
        )
        if m_dec:
            step_str = m_dec.group(1) or m_dec.group(2)
            step = float(step_str) if step_str else 10.0
            return CommandRoute(
                intent=CommandIntent.BRIGHTNESS_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name="brightness_control",
                parameters={"action": "decrease", "level": step},
                confidence=0.95,
                matched_rule="brightness_decrease",
            )

        # 5. Query brightness: "what is the brightness", "current brightness", "check brightness"
        if (
            re.search(
                r"\b(?:what(?:\s+is)?|get|check|tell\s+me)\s+(?:the\s+)?(?:current\s+)?brightness\b",
                text,
            )
            or text == "brightness"
        ):
            return CommandRoute(
                intent=CommandIntent.BRIGHTNESS_CONTROL,
                raw_text=raw,
                normalized_text=text,
                action_name="brightness_control",
                parameters={"action": "get"},
                confidence=0.95,
                matched_rule="brightness_get",
            )

        return None

    def _check_file_operations(self, text: str, raw: str) -> CommandRoute | None:
        # Matches: "inspect file report.txt", "check file notes.md", "view file readme.txt"
        inspect_match = re.match(r"^(?:inspect|check|view)\s+(?:the\s+)?file\s+(.+)$", text)
        if inspect_match:
            target_file = inspect_match.group(1).strip()
            return CommandRoute(
                intent=CommandIntent.FILE_OPERATION,
                raw_text=raw,
                normalized_text=text,
                action_name="inspect_file",
                parameters={"path": target_file},
                confidence=0.9,
                matched_rule="file_inspection",
            )

        # Matches: "list files", "show files in documents", "view files"
        match = re.match(r"^(?:list|show|view)\s+(?:the\s+)?files(?:\s+in\s+(.+))?$", text)
        if match:
            target_dir = match.group(1).strip() if match.group(1) else ""
            return CommandRoute(
                intent=CommandIntent.FILE_OPERATION,
                raw_text=raw,
                normalized_text=text,
                action_name="list_files",
                parameters={"directory": target_dir},
                confidence=0.9,
                matched_rule="file_listing",
            )
        return None

    def _is_conversational_query(self, text: str) -> bool:
        question_words = ("what", "who", "why", "when", "where", "how", "tell", "explain", "help")
        return any(text.startswith(word) for word in question_words)

    # ------------------------------------------------------------------
    # Dispatch & Event Handlers
    # ------------------------------------------------------------------

    def dispatch(self, route: CommandRoute, origin: str = "voice") -> None:
        """Dispatch a resolved command route to tools, vocal confirmation, or event bus."""
        logger.info(
            "Dispatching route [%s] (origin=%s) - Action: %s - Params: %s",
            route.intent.value,
            origin,
            route.action_name,
            route.parameters,
        )

        if not self.event_bus:
            return

        if route.intent == CommandIntent.SYSTEM_CONTROL:
            self.event_bus.publish(
                SpeechOutputRequestedEvent(text="Stopping EAGLE.", origin=origin)
            )
            self.event_bus.publish(StateChangedEvent(old_state="ACTIVE", new_state="IDLE"))
            return

        if route.intent == CommandIntent.APP_LAUNCH:
            app_name = route.parameters.get("app_name", "")
            if route.parameters.get("is_allowed") is False:
                # If AI orchestrator is available, let AI reasoning handle it instead of rigid rejection
                if self.ai_orchestrator and self.ai_orchestrator.is_available():
                    logger.info("Unregistered app launch '%s' forwarded to AI reasoning.", app_name)
                    self.ai_orchestrator.process_query(route.raw_text, origin=origin)
                    return

                msg = f"Application '{app_name}' is not in the approved applications list."
                self.event_bus.publish(AIResponseGeneratedEvent(text=msg))
                self.event_bus.publish(SpeechOutputRequestedEvent(text=msg, origin=origin))
            else:
                self.event_bus.publish(
                    SpeechOutputRequestedEvent(text=f"Opening {app_name}.", origin=origin)
                )
                self.event_bus.publish(
                    ToolExecutionRequestedEvent(
                        tool_name="launch_app",
                        arguments=route.parameters,
                        origin=origin,
                    )
                )
            return

        if route.intent == CommandIntent.WEB_SEARCH:
            query = route.parameters.get("query", "")
            browser = route.parameters.get("browser")
            tool_args: dict[str, Any] = {"query": query}
            if browser:
                tool_args["browser"] = browser
            suffix = f" in {browser}" if browser else ""
            self.event_bus.publish(
                SpeechOutputRequestedEvent(text=f"Searching for {query}{suffix}.", origin=origin)
            )
            self.event_bus.publish(
                ToolExecutionRequestedEvent(
                    tool_name="web_search",
                    arguments=tool_args,
                    origin=origin,
                )
            )
            return

        if route.intent == CommandIntent.WEB_OPEN:
            url = route.parameters.get("url", "")
            browser = route.parameters.get("browser")
            tool_args = {"url": url}
            if browser:
                tool_args["browser"] = browser
            suffix = f" in {browser}" if browser else ""
            self.event_bus.publish(
                SpeechOutputRequestedEvent(text=f"Navigating to {url}{suffix}.", origin=origin)
            )
            self.event_bus.publish(
                ToolExecutionRequestedEvent(
                    tool_name="open_website",
                    arguments=tool_args,
                    origin=origin,
                )
            )
            return

        if route.intent == CommandIntent.SYSTEM_INFO:
            topic = route.parameters.get("topic", "all")
            if topic == "battery":
                msg = "Checking battery level."
            elif topic == "cpu":
                msg = "Checking CPU usage."
            elif topic == "memory":
                msg = "Checking memory usage."
            else:
                msg = "Checking system status."
            self.event_bus.publish(SpeechOutputRequestedEvent(text=msg, origin=origin))
            self.event_bus.publish(
                ToolExecutionRequestedEvent(
                    tool_name="system_info",
                    arguments=route.parameters,
                    origin=origin,
                )
            )
            return

        if route.intent == CommandIntent.VOLUME_CONTROL:
            self.event_bus.publish(
                ToolExecutionRequestedEvent(
                    tool_name="volume_control",
                    arguments=route.parameters,
                    origin=origin,
                )
            )
            return

        if route.intent == CommandIntent.BRIGHTNESS_CONTROL:
            self.event_bus.publish(
                ToolExecutionRequestedEvent(
                    tool_name="brightness_control",
                    arguments=route.parameters,
                    origin=origin,
                )
            )
            return

        if route.intent == CommandIntent.FILE_OPERATION:
            action = route.action_name or "list_files"
            if action == "open_folder":
                folder_path = route.parameters.get("folder_path", "")
                folder_name = route.parameters.get("folder_name", "Folder")
                if folder_path and Path(folder_path).exists():
                    try:
                        subprocess.Popen(["explorer.exe", str(folder_path)])
                        self.event_bus.publish(
                            SpeechOutputRequestedEvent(
                                text=f"Opening {folder_name} in File Explorer.",
                                origin=origin,
                            )
                        )
                    except Exception as exc:
                        logger.error("Failed to open folder %s: %s", folder_path, exc)
                        msg = f"Could not open {folder_name}."
                        self.event_bus.publish(AIResponseGeneratedEvent(text=msg))
                        self.event_bus.publish(
                            SpeechOutputRequestedEvent(text=msg, origin=origin)
                        )
                else:
                    msg = f"{folder_name} directory not found."
                    self.event_bus.publish(AIResponseGeneratedEvent(text=msg))
                    self.event_bus.publish(SpeechOutputRequestedEvent(text=msg, origin=origin))
                return

            if action == "inspect_file":
                path = route.parameters.get("path", "")
                self.event_bus.publish(
                    SpeechOutputRequestedEvent(text=f"Inspecting file {path}.", origin=origin)
                )
            else:
                target_dir = route.parameters.get("directory", "")
                dir_desc = f" in {target_dir}" if target_dir else ""
                self.event_bus.publish(
                    SpeechOutputRequestedEvent(text=f"Listing files{dir_desc}.", origin=origin)
                )

            self.event_bus.publish(
                ToolExecutionRequestedEvent(
                    tool_name=action,
                    arguments=route.parameters,
                    origin=origin,
                )
            )
            return

        if route.intent == CommandIntent.CONVERSATION:
            if self.ai_orchestrator and self.ai_orchestrator.is_available():
                logger.debug(
                    "Forwarding conversational command to AI reasoning: '%s'", route.raw_text
                )
                self.ai_orchestrator.process_query(route.raw_text, origin=origin)
            else:
                msg = (
                    "EAGLE AI reasoning is currently unavailable. "
                    "Please configure an API key in Settings (⚙️) or switch to a local AI provider. "
                    "Supported direct commands (e.g. open notepad, list files, volume, brightness) remain active."
                )
                self.event_bus.publish(AIResponseGeneratedEvent(text=msg))
                self.event_bus.publish(SpeechOutputRequestedEvent(text=msg, origin=origin))
            return

    def handle_message(self, raw_text: str, origin: str = "text") -> CommandRoute:
        """Unified entry point for GUI text, voice transcription, and CLI messages.

        Routing policy:
        1. Unambiguous safety/exit system controls are dispatched immediately.
        2. If the configured AI orchestrator is available, every other message goes
           through AI reasoning and structured tool calling.
        3. When AI is unavailable, approved deterministic local commands still execute;
           all other inputs receive an explicit status/guidance message.
        """
        cleaned = raw_text.strip()
        if not cleaned:
            return CommandRoute(
                intent=CommandIntent.UNKNOWN,
                raw_text=raw_text,
                normalized_text="",
                confidence=0.0,
                matched_rule="empty_input",
            )

        route = self.route(cleaned)
        logger.info(
            "Unified message routing (origin=%s): %s (Action: %s)",
            origin,
            route.intent.value,
            route.action_name,
        )

        # 1. Unambiguous, safety-critical system controls
        if (
            route.intent == CommandIntent.SYSTEM_CONTROL
            and route.action_name in SAFETY_CONTROL_ACTIONS
        ):
            self.dispatch(route, origin=origin)
            return route

        # 2. Primary generative AI reasoning pipeline
        if self.ai_orchestrator and self.ai_orchestrator.is_available():
            self.ai_orchestrator.process_query(cleaned, origin=origin)
            return route

        # 3. Deterministic approved local fallback when AI is unavailable
        if route.is_actionable and route.parameters.get("is_allowed", True) is not False:
            self.dispatch(route, origin=origin)
            return route

        # 4. AI unavailable and not an approved local action
        if self.event_bus:
            if (
                route.intent == CommandIntent.APP_LAUNCH
                and route.parameters.get("is_allowed") is False
            ):
                app_name = route.parameters.get("app_name", "")
                msg = f"Application '{app_name}' is not in the approved applications list."
            else:
                msg = (
                    "EAGLE AI reasoning is currently unavailable. "
                    "Please configure an API key in Settings (⚙️) or ensure your local AI provider is running. "
                    "Supported direct commands (e.g. open notepad, list files, volume, brightness) remain active."
                )
            self.event_bus.publish(AIResponseGeneratedEvent(text=msg))
            self.event_bus.publish(SpeechOutputRequestedEvent(text=msg, origin=origin))
        return route

    def process_and_dispatch(self, text: str, origin: str = "voice") -> CommandRoute:
        """Route and dispatch a command via the unified conversation pipeline."""
        return self.handle_message(text, origin=origin)

    def _handle_speech_transcribed(self, event: SpeechTranscribedEvent) -> None:
        """EventBus callback for transcribed voice speech."""
        if event.is_final and event.text.strip():
            logger.info("CommandRouter received voice transcription: '%s'", event.text)
            self.handle_message(event.text, origin="voice")

    def _handle_text_command(self, event: TextCommandReceivedEvent) -> None:
        """EventBus callback for fallback text input."""
        if event.text.strip():
            logger.info("CommandRouter received text command: '%s'", event.text)
            self.handle_message(event.text, origin="text")
