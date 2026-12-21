"""Error types shared by every integration (GitHub, hosting providers, sandboxes).

Integrations are deterministic code, so they report failures as one of a few stable codes
that the orchestrator and UI can act on without parsing messages.
"""

from enum import StrEnum


class IntegrationErrorCode(StrEnum):
    AUTH_EXPIRED = "auth_expired"
    RATE_LIMITED = "rate_limited"
    QUOTA_EXCEEDED = "quota_exceeded"
    INVALID_CONFIG = "invalid_config"
    UNKNOWN = "unknown"


class IntegrationError(Exception):
    """A failed call to an outside service. Messages must never contain tokens."""

    def __init__(
        self,
        code: IntegrationErrorCode,
        message: str,
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after_seconds = retry_after_seconds

    @property
    def retryable(self) -> bool:
        return self.code in {IntegrationErrorCode.RATE_LIMITED, IntegrationErrorCode.UNKNOWN}
