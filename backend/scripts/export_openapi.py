"""Write the API's OpenAPI schema to frontend/src/api/schema.json.

    uv run python scripts/export_openapi.py          # regenerate the file
    uv run python scripts/export_openapi.py --check  # exit 1 if the file is out of date (CI)

The frontend generates its typed client from this file, so it must match the backend.
"""

import json
import sys
from pathlib import Path

from app.main import app

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "frontend" / "src" / "api" / "schema.json"


def render() -> str:
    return json.dumps(app.openapi(), indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    expected = render()
    if "--check" in argv:
        current = SCHEMA_PATH.read_text() if SCHEMA_PATH.exists() else ""
        if current != expected:
            print(
                f"{SCHEMA_PATH.relative_to(SCHEMA_PATH.parents[3])} is out of date.\n"
                "Run `cd backend && uv run python scripts/export_openapi.py` and commit it.",
                file=sys.stderr,
            )
            return 1
        print("OpenAPI schema is up to date.")
        return 0
    SCHEMA_PATH.parent.mkdir(parents=True, exist_ok=True)
    SCHEMA_PATH.write_text(expected)
    print(f"Wrote {SCHEMA_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
