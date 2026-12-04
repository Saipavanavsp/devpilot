"""Finding and redacting credentials, and refusing files that usually hold them.

Two pattern sets. TOKEN_PATTERNS match provider-issued formats with few false positives and are
redacted everywhere: logs, tool output sent to a model, the index and the database. The assignment
pattern (password = "...") is only used for review findings, because redacting it would change
ordinary source code that an agent has to edit.
"""

import math
import re
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import PurePath
from typing import Any

REDACTED = "[REDACTED]"

TOKEN_PATTERNS: dict[str, re.Pattern[str]] = {
    "GitHub token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})"),
    "Anthropic API key": re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    "OpenAI API key": re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}"),
    "Google API key": re.compile(r"\bAIza[A-Za-z0-9_-]{35}"),
    "AWS access key": re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "Slack token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    "Stripe key": re.compile(r"\b[sr]k_live_[A-Za-z0-9]{20,}"),
    "Private key": re.compile(
        r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----[\s\S]*?"
        r"(?:-----END (?:[A-Z]+ )*PRIVATE KEY-----|\Z)"
    ),
    "Authorization header": re.compile(
        r"(?i)\bauthorization: (?:basic|bearer) [A-Za-z0-9+/=._-]{16,}"
    ),
    "URL password": re.compile(r"\b[a-z][a-z0-9+]*://[^\s/:@'\"]+:[^\s/@'\"]+@", re.IGNORECASE),
}

ASSIGNMENT = re.compile(
    r"""(?ix)\b[\w.]*(?:password|passwd|secret|api_?key|auth_?token|access_?token|private_?key)\w*
    ["']?\s*[:=]\s*["'](?P<value>[^"'\s]{8,})["']"""
)
PLACEHOLDER = re.compile(
    r"(?i)(example|placeholder|changeme|change-me|your[-_]|dummy|fake|xxx|test|\*\*\*|<.*>|\$\{|\{\{|redacted)"
)
MIN_ASSIGNMENT_ENTROPY = 2.8

SECRET_FILES = [
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "id_rsa*",
    "id_dsa*", "id_ecdsa*", "id_ed25519*", ".netrc", ".pypirc", ".npmrc", ".htpasswd",
    "credentials", "credentials.json", "secrets.json", "secrets.yml", "secrets.yaml",
    "service-account*.json", ".git-credentials",
]  # fmt: skip
SAFE_ENV_FILES = {".env.example", ".env.sample", ".env.template", ".env.dist"}


@dataclass(frozen=True)
class SecretMatch:
    kind: str
    line: int


def is_secret_file(path: str | PurePath) -> bool:
    """True for files that normally hold credentials, whose contents agents never see."""
    name = PurePath(path).name.lower()
    if name in SAFE_ENV_FILES:
        return False
    return any(fnmatch(name, pattern) for pattern in SECRET_FILES)


def redact(text: str) -> str:
    for kind, pattern in TOKEN_PATTERNS.items():
        if kind == "URL password":
            text = pattern.sub(lambda m: m.group(0).split("://")[0] + f"://{REDACTED}@", text)
        else:
            # Newlines are kept so that line numbers in redacted source stay correct.
            text = pattern.sub(lambda m: REDACTED + "\n" * m.group(0).count("\n"), text)
    return text


def redact_value(value: Any) -> Any:
    """Redact every string inside a JSON-like structure."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: redact_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [redact_value(item) for item in value]
    return value


def _entropy(text: str) -> float:
    counts = [text.count(char) for char in set(text)]
    return -sum(count / len(text) * math.log2(count / len(text)) for count in counts)


def scan(text: str) -> list[SecretMatch]:
    """Report credentials by kind and line. The secret itself is never part of the result."""
    found: list[SecretMatch] = []
    for kind, pattern in TOKEN_PATTERNS.items():
        for match in pattern.finditer(text):
            found.append(SecretMatch(kind, text.count("\n", 0, match.start()) + 1))
    for match in ASSIGNMENT.finditer(text):
        value = match["value"]
        if PLACEHOLDER.search(value) or _entropy(value) < MIN_ASSIGNMENT_ENTROPY:
            continue
        line = text.count("\n", 0, match.start()) + 1
        if not any(item.line == line for item in found):
            found.append(SecretMatch("Hardcoded credential", line))
    return sorted(found, key=lambda item: item.line)
