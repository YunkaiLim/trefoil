"""Secret redaction. Runs on raw transcript text before any parsing or analysis."""

from __future__ import annotations

import re

# Replacements contain no quote or backslash, and no pattern can match one, so a
# redacted JSON line is still valid JSON.
_SAFE = r"[^\s\"'\\,;&|<>()\[\]{}]"

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL)),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("api-key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("aws-key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("google-key", re.compile(r"\bAIza[A-Za-z0-9_-]{30,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("bearer", re.compile(r"(?i)(?<=\bbearer )[A-Za-z0-9._~+/-]{16,}=*")),
    ("url-password", re.compile(r"(?<=://)[^\s:/@\"'\\]+:[^\s@/\"'\\]+(?=@)")),
)
_NAME = r"(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|auth[_-]?key|credential)[A-Za-z0-9_-]*"
# Counts and JSON constants are not secrets ("input_tokens": 1234 must stay valid JSON).
_VALUE = rf"(?!\[REDACTED)(?!(?:\d+(?:\.\d+)?|true|false|null)(?![A-Za-z0-9_-]))({_SAFE}{{4,}})"
_ASSIGNMENTS = (
    # name = value, name: value, "name": "value"
    re.compile(rf"(?i)({_NAME}(?:\\?[\"'])?\s*[=:]\s*(?:\\?[\"'])?){_VALUE}"),
    # --name value
    re.compile(rf"(?i)(--{_NAME}\s+(?:\\?[\"'])?){_VALUE}"),
)


def redact(text: str) -> tuple[str, int]:
    """Replace anything that looks like a secret. Returns the text and how many were replaced."""
    total = 0
    for kind, pattern in _PATTERNS:
        text, count = pattern.subn(f"[REDACTED:{kind}]", text)
        total += count
    for pattern in _ASSIGNMENTS:
        text, count = pattern.subn(lambda match: match.group(1) + "[REDACTED:value]", text)
        total += count
    return text, total
