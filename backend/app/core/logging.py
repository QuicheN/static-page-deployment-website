import logging
from collections.abc import Iterable

import structlog

from app.core.config import Settings, get_settings
from app.core.redaction import make_redaction_processor


def configured_secrets(settings: Settings | None = None) -> Iterable[str]:
    """The actual secret values from settings, so they can be scrubbed wherever they appear."""
    s = settings or get_settings()
    return (
        s.secret_encryption_key,
        s.session_secret,
        s.github_client_secret,
        s.model_api_key,
        s.e2b_api_key,
        s.s3_secret_key,
        s.netlify_test_token,
        s.sentry_dsn,
    )


def configure_logging(level: int = logging.INFO) -> None:
    # httpx logs full request URLs at INFO, which can carry tokens in query strings.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            # Last before rendering, so exception text and every field are scrubbed.
            make_redaction_processor(configured_secrets),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        cache_logger_on_first_use=True,
    )
