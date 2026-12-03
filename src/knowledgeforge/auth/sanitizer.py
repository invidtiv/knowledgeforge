"""Output filtering for the KnowledgeForge A2A facade.

The A2A surface is deliberately narrower than the raw REST/MCP APIs.  It
returns search-derived context only after path allowlisting and secret
redaction have been applied.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any


@dataclass
class SanitizationReport:
    """Structured redaction metadata for audit logging."""

    blocked_paths: list[str] = field(default_factory=list)
    redactions: dict[str, int] = field(default_factory=dict)

    def add_redaction(self, kind: str, count: int = 1) -> None:
        if count <= 0:
            return
        self.redactions[kind] = self.redactions.get(kind, 0) + count

    def as_dict(self) -> dict[str, Any]:
        return {
            "blocked_paths": self.blocked_paths,
            "redactions": self.redactions,
        }


BLOCKED_PATH_PARTS = {
    ".env",
    ".env.local",
    ".env.production",
    ".env.prod",
    ".envrc",
    "secrets",
    "secret",
    "credentials",
    "credential",
    "private",
    "keys",
    "tokens",
}

BLOCKED_SUFFIXES = {
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".crt",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".dump",
    ".sql",
}

BLOCKED_PATH_FRAGMENTS = (
    "/config/private/",
    "/.aws/",
    "/.ssh/",
    "/.gnupg/",
)

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL)),
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{60,}\b")),
    ("telegram_bot_token", re.compile(r"\b\d{7,12}:[A-Za-z0-9_-]{30,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("connection_string", re.compile(r"\b(?:postgres|postgresql|mysql|mongodb|redis)://[^\s'\"<>]+", re.IGNORECASE)),
]

HIGH_ENTROPY_RE = re.compile(r"\b[A-Za-z0-9_/-]{36,}\b")


def is_blocked_path(path: str) -> bool:
    """Return True when a source path should never be exposed."""
    if not path:
        return False

    normalized = path.replace("\\", "/")
    lowered = normalized.lower()
    if any(fragment in lowered for fragment in BLOCKED_PATH_FRAGMENTS):
        return True

    try:
        parts = [part.lower() for part in PurePosixPath(lowered).parts]
    except Exception:
        parts = lowered.split("/")

    if any(part in BLOCKED_PATH_PARTS for part in parts):
        return True

    return any(lowered.endswith(suffix) for suffix in BLOCKED_SUFFIXES)


def sanitize_text(text: str, report: SanitizationReport | None = None) -> str:
    """Redact recognizable secrets from free text."""
    if not text:
        return text

    clean = text
    for kind, pattern in SECRET_PATTERNS:
        clean, count = pattern.subn(f"[REDACTED:{kind}]", clean)
        if report:
            report.add_redaction(kind, count)

    def _entropy_replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if _looks_like_secret_token(token):
            if report:
                report.add_redaction("high_entropy_token")
            return "[REDACTED:high_entropy_token]"
        return token

    return HIGH_ENTROPY_RE.sub(_entropy_replace, clean)


def sanitize_value(value: Any, report: SanitizationReport | None = None) -> Any:
    """Recursively sanitize string values in JSON-like structures."""
    if isinstance(value, str):
        return sanitize_text(value, report)
    if isinstance(value, list):
        return [sanitize_value(item, report) for item in value]
    if isinstance(value, dict):
        return {str(key): sanitize_value(item, report) for key, item in value.items()}
    return value


def _looks_like_secret_token(token: str) -> bool:
    """Conservative entropy check for unclassified token-like strings."""
    if len(token) < 36:
        return False
    if not re.search(r"[A-Za-z]", token) or not re.search(r"\d", token):
        return False
    if "/" in token and token.count("/") > 1:
        return False
    return _shannon_entropy(token) >= 4.2


def _shannon_entropy(value: str) -> float:
    counts = {char: value.count(char) for char in set(value)}
    length = len(value)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())
