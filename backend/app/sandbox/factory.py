from app.core.config import Settings
from app.sandbox.base import SandboxError, SandboxProvider
from app.sandbox.e2b import E2BProvider
from app.sandbox.local_docker import LocalDockerProvider


def get_sandbox_provider(settings: Settings) -> SandboxProvider:
    """`SANDBOX_PROVIDER=local_docker` (dev, own repos only) or `e2b` (anything else)."""
    match settings.sandbox_provider:
        case "local_docker":
            return LocalDockerProvider()
        case "e2b":
            return E2BProvider(settings.e2b_api_key)
        case other:
            raise SandboxError(f"unknown SANDBOX_PROVIDER {other!r}")
