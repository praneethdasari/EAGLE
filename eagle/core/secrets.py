"""Shared secret-detection and redaction rules (single source of truth).

Used consistently across logging (`eagle.core.logging`), persistent memory storage
(`eagle.services.memory`), and web search safeguards (`eagle.tools.web`).
"""

from __future__ import annotations

import re

REDACTED_REPLACEMENT = "[REDACTED]"

# Canonical ordered rules: (non-sensitive label, compiled regex, replacement template).
# Matched secret values MUST never be included in logs or error messages.
SECRET_RULES: list[tuple[str, re.Pattern[str], str]] = [
    (
        "openai_or_generic_sk_key",
        re.compile(r"sk-[a-zA-Z0-9_-]{20,}", re.IGNORECASE),
        REDACTED_REPLACEMENT,
    ),
    (
        "groq_api_key",
        re.compile(r"gsk_[a-zA-Z0-9_-]{20,}", re.IGNORECASE),
        REDACTED_REPLACEMENT,
    ),
    (
        "anthropic_api_key",
        re.compile(r"sk-ant-[a-zA-Z0-9_-]{20,}", re.IGNORECASE),
        REDACTED_REPLACEMENT,
    ),
    (
        "google_api_key",
        re.compile(r"AIza[0-9A-Za-z-_]{35}"),
        REDACTED_REPLACEMENT,
    ),
    (
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
        REDACTED_REPLACEMENT,
    ),
    (
        "slack_token",
        re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
        REDACTED_REPLACEMENT,
    ),
    (
        "aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        REDACTED_REPLACEMENT,
    ),
    (
        "private_key_block",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        "private_key_header",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        "api_key_assignment",
        re.compile(r"(api[_-]?key\s*[:=]\s*['\"]?)([a-zA-Z0-9_\-]{16,})(['\"]?)", re.IGNORECASE),
        r"\1[REDACTED]\3",
    ),
    (
        "bearer_token",
        re.compile(r"(bearer\s+)([a-zA-Z0-9_\-\.]{20,})", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
    (
        "token_assignment",
        re.compile(r"(token\s*[:=]\s*['\"]?)([a-zA-Z0-9_\-]{16,})(['\"]?)", re.IGNORECASE),
        r"\1[REDACTED]\3",
    ),
    (
        "credential_assignment",
        re.compile(
            r"\b(password|passwd|pwd|passphrase|client_secret|access_key|private_key|secret)"
            r"(\s*[:=]\s*['\"]?)([^\s'\",;]{4,})(['\"]?)",
            re.IGNORECASE,
        ),
        r"\1\2[REDACTED]\4",
    ),
    (
        "spoken_credential",
        re.compile(
            r"\b((?:my\s+|the\s+)?(?:password|passwd|passphrase|api[\s_-]?key|access[\s_-]?token|secret)"
            r"\s+is\s+['\"]?)([^\s'\",;.]{4,})(['\"]?)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]\3",
    ),
]

# Backward-compatible (pattern, replacement) view used by logging callers.
SENSITIVE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (pattern, replacement) for _label, pattern, replacement in SECRET_RULES
]

# Field names whose values must always be masked when logging structured dicts (e.g. tool args).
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


def detect_secret_reason(text: str) -> str | None:
    """Return a non-sensitive rule label if text appears to contain a secret, else None."""
    if not text:
        return None
    for label, pattern, _replacement in SECRET_RULES:
        if pattern.search(text):
            return label
    return None


def contains_secret(text: str) -> bool:
    """Return True if text matches any known secret/credential pattern."""
    return detect_secret_reason(text) is not None


def redact_secrets(text: str) -> str:
    """Replace all matched sensitive secrets while preserving surrounding labels."""
    if not text:
        return text
    sanitized = text
    for _label, pattern, replacement in SECRET_RULES:
        sanitized = pattern.sub(replacement, sanitized)
    return sanitized
