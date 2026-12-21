"""Keeps secrets out of logs (and anything else built from `redact`).

Three layers, because no single one is enough:
1. Key names: any field whose name looks sensitive (token, password, authorization, ...) is hidden.
2. Patterns: well-known secret shapes (GitHub tokens, bearer headers, credentials in URLs, ...)
   are scrubbed from every string, whatever the field is called.
3. Exact values: the actual secrets from settings are scrubbed wherever they appear.
"""

import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import structlog.typing

REDACTED = "[REDACTED]"

_SENSITIVE_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "encryption_key",
    "authorization",
    "cookie",
    "credential",
    "dsn",
    "ciphertext",
)
# Names that contain a sensitive word but are safe and useful to log (LLM usage counts, hints).
_SAFE_KEYS = frozenset({"token_hint", "token_count"})

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"), REDACTED),  # https://user:pass@host
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), REDACTED),  # GitHub tokens
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), REDACTED),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), REDACTED),  # common API key shape
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED),  # AWS access key id
    (re.compile(r"\bgAAAA[A-Za-z0-9_=-]{20,}"), REDACTED),  # Fernet ciphertext
)

_MIN_SECRET_LENGTH = 6  # shorter "secrets" would scrub ordinary words out of every log line


def is_sensitive_key(key: object) -> bool:
    name = str(key).lower()
    if name in _SAFE_KEYS or name.endswith("tokens"):  # input_tokens, max_output_tokens, ...
        return False
    return any(part in name for part in _SENSITIVE_KEY_PARTS)


def redact(value: Any, secrets: Iterable[str] = ()) -> Any:
    """A copy of `value` with secrets removed. Handles nested dicts, lists, tuples and strings."""
    known = tuple(s for s in secrets if s and len(s) >= _MIN_SECRET_LENGTH)
    return _redact(value, known)


def _redact(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, Mapping):
        return {
            k: REDACTED if is_sensitive_key(k) and v is not None else _redact(v, secrets)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v, secrets) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact(v, secrets) for v in value)
    if isinstance(value, set | frozenset):
        return [_redact(v, secrets) for v in value]  # sets are not JSON; log them as lists
    if isinstance(value, bytes | bytearray):
        return REDACTED  # raw bytes in a log line are never something we want to see
    if isinstance(value, str):
        return _scrub_string(value, secrets)
    return value


def _scrub_string(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def make_redaction_processor(
    secrets_source: Callable[[], Iterable[str]],
) -> structlog.typing.Processor:
    """A structlog processor. `secrets_source` is called per event so rotated keys are covered."""

    def processor(
        _logger: Any, _method: str, event_dict: structlog.typing.EventDict
    ) -> structlog.typing.EventDict:
        return redact(event_dict, secrets_source())

    return processor
