"""Write the committed /v1 OpenAPI document: ``uv run python scripts/write_openapi.py``.

The document comes from the route definitions alone, so no timetable or network is needed.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from meetup.api_v1 import v1_openapi  # noqa: E402
from meetup.app import app  # noqa: E402

OUT = Path(__file__).resolve().parent.parent / "docs" / "api" / "v1.openapi.json"


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(v1_openapi(app), indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
