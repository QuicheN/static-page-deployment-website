import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def run_script(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "scripts/export_openapi.py", *args],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        check=False,
    )


def test_frontend_schema_matches_the_backend() -> None:
    """If this fails, run `uv run python scripts/export_openapi.py` and commit the result."""
    result = run_script("--check")
    assert result.returncode == 0, result.stderr


def test_every_documented_endpoint_has_a_typed_response() -> None:
    from app.main import app

    schema = app.openapi()
    untyped = []
    for path, methods in schema["paths"].items():
        for method, op in methods.items():
            if path in {"/auth/github/login", "/auth/github/callback", "/health"}:
                continue  # redirects and a health probe
            if path.endswith("/events"):
                continue  # a stream, described by its own docs
            ok = (
                op["responses"].get("200")
                or op["responses"].get("201")
                or op["responses"].get("204")
            )
            content = (ok or {}).get("content", {}).get("application/json", {}).get("schema")
            if ok and "content" in ok and not content:
                untyped.append(f"{method.upper()} {path}")
    assert untyped == []
