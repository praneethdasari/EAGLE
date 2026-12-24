"""Structured logging subsystem with automatic secret redaction for EAGLE."""

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

from eagle.core.paths import get_logs_dir

# Regex patterns matching potential API keys, tokens, passwords, and secrets
SENSITIVE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"sk-[a-zA-Z0-9_-]{20,}", re.IGNORECASE), "[REDACTED]"),  # OpenAI & generic sk-
    (re.compile(r"gsk_[a-zA-Z0-9_-]{20,}", re.IGNORECASE), "[REDACTED]"),  # Groq keys
    (re.compile(r"sk-ant-[a-zA-Z0-9_-]{20,}", re.IGNORECASE), "[REDACTED]"),  # Anthropic keys
    (re.compile(r"AIza[0-9A-Za-z-_]{35}"), "[REDACTED]"),  # Google API keys
    (
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
        "[REDACTED]",
    ),  # GitHub tokens
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "[REDACTED]"),  # Slack tokens
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),  # AWS access keys
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (
        re.compile(r"(api[_-]?key\s*[:=]\s*['\"]?)([a-zA-Z0-9_\-]{16,})(['\"]?)", re.IGNORECASE),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(r"(bearer\s+)([a-zA-Z0-9_\-\.]{20,})", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(token\s*[:=]\s*['\"]?)([a-zA-Z0-9_\-]{16,})(['\"]?)", re.IGNORECASE),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(
            r"\b(password|passwd|pwd|passphrase|client_secret|access_key|private_key|secret)"
            r"(\s*[:=]\s*['\"]?)([^\s'\",;]{4,})(['\"]?)",
            re.IGNORECASE,
        ),
        r"\1\2[REDACTED]\4",
    ),
    (
        re.compile(
            r"\b((?:my\s+|the\s+)?(?:password|passwd|passphrase|api[\s_-]?key|access[\s_-]?token|secret)"
            r"\s+is\s+['\"]?)([^\s'\",;.]{4,})(['\"]?)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]\3",
    ),
]

REDACTED_REPLACEMENT = "[REDACTED]"

# Field names whose values must always be masked when logging structured dicts (e.g. tool args)
SENSITIVE_FIELD_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "password",
        "passwd",
        "pwd",
        "passphrase",
        "token",
        "access_token",
        "refresh_token",
        "secret",
        "client_secret",
        "access_key",
        "private_key",
        "authorization",
    }
)


def sanitize_for_log(value: object) -> object:
    """Recursively redact secrets and sensitive field values for safe structured logging."""
    if isinstance(value, str):
        return RedactingFilter.redact(value)
    if isinstance(value, dict):
        sanitized: dict[object, object] = {}
        for k, v in value.items():
            if isinstance(k, str) and k.strip().lower() in SENSITIVE_FIELD_NAMES:
                sanitized[k] = REDACTED_REPLACEMENT
            else:
                sanitized[k] = sanitize_for_log(v)
        return sanitized
    if isinstance(value, list):
        return [sanitize_for_log(item) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize_for_log(item) for item in value)
    return value


class RedactingFilter(logging.Filter):
    """Logging filter that scrubs sensitive keys and tokens from all log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self.redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: self._sanitize_value(v) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(self._sanitize_value(v) for v in record.args)
        if record.exc_text:
            record.exc_text = self.redact(record.exc_text)
        return True

    @classmethod
    def redact(cls, text: str) -> str:
        """Replace all matched sensitive secrets with REDACTED_REPLACEMENT while keeping labels."""
        sanitized = text
        for pattern, replacement in SENSITIVE_PATTERNS:
            sanitized = pattern.sub(replacement, sanitized)
        return sanitized

    @classmethod
    def _sanitize_value(cls, val: object) -> object:
        return sanitize_for_log(val)


class RedactingFormatter(logging.Formatter):
    """Formatter guaranteeing secrets in messages and formatted tracebacks are always redacted."""

    def format(self, record: logging.LogRecord) -> str:
        return RedactingFilter.redact(super().format(record))


def setup_logging(
    level: str = "INFO",
    log_dir: Path | str | None = None,
    log_file_name: str = "eagle.log",
    max_bytes: int = 5 * 1024 * 1024,  # 5 MB
    backup_count: int = 3,
    enable_console: bool = True,
) -> logging.Logger:
    """Configures the root logger for EAGLE with console and rotating file output.

    Args:
        level: Log level name (e.g. DEBUG, INFO, WARNING, ERROR).
        log_dir: Directory where log files are stored. Defaults to ./logs.
        log_file_name: Base filename for the log.
        max_bytes: Max size in bytes before rotating.
        backup_count: Number of rotated log archives to keep.
        enable_console: Whether to emit logs to stderr/stdout.

    Returns:
        The configured root EAGLE logger.
    """
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    root_logger = logging.getLogger("eagle")
    root_logger.setLevel(numeric_level)

    # Avoid duplicate handlers if setup_logging is called multiple times
    if root_logger.handlers:
        root_logger.handlers.clear()

    redactor = RedactingFilter()
    formatter = RedactingFormatter(
        fmt="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Console Handler
    if enable_console:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(numeric_level)
        console_handler.setFormatter(formatter)
        console_handler.addFilter(redactor)
        root_logger.addHandler(console_handler)

    # Rotating File Handler
    if log_dir is not None:
        target_dir = Path(log_dir)
    else:
        target_dir = get_logs_dir()

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        file_path = target_dir / log_file_name
        file_handler = RotatingFileHandler(
            filename=str(file_path),
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(numeric_level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redactor)
        root_logger.addHandler(file_handler)
    except (OSError, PermissionError) as exc:
        # If AppData logging directory cannot be created, fallback to local workspace logs/
        try:
            local_dir = Path("logs")
            local_dir.mkdir(parents=True, exist_ok=True)
            file_path = local_dir / log_file_name
            file_handler = RotatingFileHandler(
                filename=str(file_path),
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            file_handler.setLevel(numeric_level)
            file_handler.setFormatter(formatter)
            file_handler.addFilter(redactor)
            root_logger.addHandler(file_handler)
        except Exception:
            root_logger.warning("Failed to initialize file logger in %s: %s", target_dir, exc)

    return root_logger


def get_logger(subsystem_name: str) -> logging.Logger:
    """Return a namespaced logger under the 'eagle' hierarchy.

    Args:
        subsystem_name: Subsystem identifier (e.g., 'core.config', 'tools.files').
    """
    if subsystem_name.startswith("eagle."):
        return logging.getLogger(subsystem_name)
    return logging.getLogger(f"eagle.{subsystem_name}")
