import json

import pytest
import structlog

from app.core.config import Settings
from app.core.logging import configure_logging, configured_secrets
from app.core.redaction import REDACTED, is_sensitive_key, redact

# ---- key-based --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "token",
        "github_token",
        "GITHUB_CLIENT_SECRET",
        "password",
        "Authorization",
        "api_key",
        "MODEL_API_KEY",
        "set-cookie",
        "encrypted_token",
        "session_secret",
        "sentry_dsn",
        "s3_access_key",
        "private_key",
    ],
)
def test_sensitive_keys_detected(key: str) -> None:
    assert is_sensitive_key(key)


@pytest.mark.parametrize(
    "key",
    [
        "run_id",
        "repo",
        "message",
        "input_tokens",
        "output_tokens",
        "max_output_tokens",
        "token_hint",
    ],
)
def test_ordinary_keys_not_flagged(key: str) -> None:
    assert not is_sensitive_key(key)


def test_sensitive_fields_are_hidden_at_any_depth() -> None:
    out = redact(
        {
            "run_id": "r1",
            "token": "abc",
            "nested": {"Password": "p", "ok": 1, "deeper": [{"api_key": "k", "n": 2}]},
            "input_tokens": 120,
        }
    )
    assert out == {
        "run_id": "r1",
        "token": REDACTED,
        "nested": {"Password": REDACTED, "ok": 1, "deeper": [{"api_key": REDACTED, "n": 2}]},
        "input_tokens": 120,
    }


def test_none_secret_fields_stay_none() -> None:
    assert redact({"token": None}) == {"token": None}  # nothing to hide, and shows it is unset


def test_input_is_not_mutated() -> None:
    original = {"token": "abc", "nested": {"password": "p"}}
    redact(original)
    assert original == {"token": "abc", "nested": {"password": "p"}}


# ---- pattern-based ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "cloning https://x-access-token:ghs_abcdefghijklmnopqrstuvwxyz0123@github.com/o/r.git",
        "token is ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "github_pat_11ABCDEFG0abcdefghijklmnopqrstuvwxyz",
        "Authorization: Bearer abcdef1234567890.tokenvalue",
        "key sk-abcdefghijklmnopqrstuvwxyz123456",
        "aws AKIAABCDEFGHIJKLMNOP",
        "stored gAAAAABabcdefghijklmnopqrstuvwxyz0123456789==",
    ],
)
def test_secret_shaped_strings_are_scrubbed_under_innocent_field_names(text: str) -> None:
    out = redact({"message": text})["message"]
    assert REDACTED in out
    for fragment in [
        "ghs_abc",
        "ghp_abc",
        "github_pat_11",
        "tokenvalue",
        "sk-abc",
        "AKIAABC",
        "gAAAAAB",
    ]:
        assert fragment not in out


def test_url_without_credentials_is_untouched() -> None:
    assert redact({"url": "https://github.com/o/r.git"}) == {"url": "https://github.com/o/r.git"}


def test_url_credentials_scrubbed_but_host_kept() -> None:
    out = redact({"u": "https://user:hunter2@example.com/path"})["u"]
    assert out == f"https://{REDACTED}@example.com/path"


# ---- exact values -----------------------------------------------------------------------------


def test_known_secret_values_scrubbed_anywhere() -> None:
    out = redact({"message": "failed with key s3cr3t-value-123 here"}, secrets=["s3cr3t-value-123"])
    assert out["message"] == f"failed with key {REDACTED} here"


def test_short_or_empty_secrets_do_not_scrub_ordinary_text() -> None:
    out = redact({"message": "a an and the"}, secrets=["", "a", "an"])
    assert out["message"] == "a an and the"


def test_bytes_are_never_logged() -> None:
    assert redact({"blob": b"\x00ciphertext"}) == {"blob": REDACTED}


def test_collections_are_walked() -> None:
    out = redact({"items": ["ghp_abcdefghijklmnopqrstuvwxyz0123", ("ok", "Bearer abcdefgh12345")]})
    assert REDACTED in out["items"][0]
    assert out["items"][1][0] == "ok" and "abcdefgh12345" not in out["items"][1][1]


# ---- end to end through structlog -------------------------------------------------------------


@pytest.fixture
def real_logging():
    structlog.reset_defaults()
    configure_logging()
    yield
    structlog.reset_defaults()


def test_configured_secrets_come_from_settings() -> None:
    s = Settings.model_validate({"model_api_key": "key-from-settings", "e2b_api_key": "e2b-xyz-12"})
    assert {"key-from-settings", "e2b-xyz-12"} <= set(configured_secrets(s))


def test_logger_output_contains_no_secrets(
    capsys: pytest.CaptureFixture[str], real_logging
) -> None:
    log = structlog.get_logger()
    try:
        raise RuntimeError(
            "clone failed for https://x-access-token:ghs_abcdefghijklmnopqrstuvwxyz0123@github.com/o/r"
        )
    except RuntimeError:
        log.error(
            "request failed",
            run_id="r1",
            github_token="ghp_abcdefghijklmnopqrstuvwxyz0123456789",
            headers={"Authorization": "Bearer abcdef1234567890", "accept": "json"},
            input_tokens=5,
            exc_info=True,
        )
    out = capsys.readouterr().out
    record = json.loads(out.strip().splitlines()[-1])
    assert record["run_id"] == "r1" and record["input_tokens"] == 5
    assert record["github_token"] == REDACTED
    assert record["headers"] == {"Authorization": REDACTED, "accept": "json"}
    for leaked in ["ghp_abc", "ghs_abc", "abcdef1234567890", "x-access-token:"]:
        assert leaked not in out  # including inside the rendered traceback
    assert "RuntimeError" in out  # the useful part of the error survives
