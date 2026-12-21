"""Errors the gateway raises. Failed calls to the model service are `IntegrationError`s, the same
type the hosting adapters use, so steps handle both the same way."""


class LlmError(Exception):
    """Base class for gateway errors that are not a failed call to the model service."""


class LlmConfigError(LlmError):
    """models.yaml, a prompt file or a role name is wrong. Retrying will not help."""


class BudgetExceeded(LlmError):
    """The run has used its token budget."""

    def __init__(self, used: int, limit: int) -> None:
        super().__init__(f"This run has used {used} of its {limit} model tokens.")
        self.used = used
        self.limit = limit


class AgentOutputInvalid(LlmError):
    """The model's answer did not match the schema, even after one retry with the error."""

    def __init__(self, role: str, detail: str) -> None:
        super().__init__(f"The {role} answer did not match the expected format: {detail}")
        self.role = role
        self.detail = detail
