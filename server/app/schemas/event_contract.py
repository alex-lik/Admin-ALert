"""Versioned, offline JSON Schema export for the actual IncomingEvent model.

No API, database or notifier invocation. Run from server/:
    python -m app.schemas.event_contract
    python -m app.schemas.event_contract --check ../docs/api/incoming-event.v1.schema.json
"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.schemas.events import IncomingEvent

SCHEMA_ID = "urn:adminalert:incoming-event:v1"
SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"


def schema_document() -> dict[str, Any]:
    """Derive the published structural contract, not a second hand-written model."""
    return {
        "$schema": SCHEMA_DIALECT,
        "$id": SCHEMA_ID,
        "$comment": (
            "Generated from IncomingEvent.model_json_schema(mode='validation'). "
            "Runtime Pydantic validators and authenticated ingestion remain authoritative."
        ),
        **IncomingEvent.model_json_schema(mode="validation"),
    }


def schema_text() -> str:
    return json.dumps(schema_document(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def schema_matches(contents: str) -> bool:
    """Exact deterministic text is required; regenerate and review intentional drift."""
    return contents == schema_text()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export the IncomingEvent v1 JSON Schema")
    parser.add_argument("--check", type=Path, metavar="PATH", help="Read and check stored schema")
    args = parser.parse_args(argv)
    if args.check is None:
        sys.stdout.write(schema_text())
        return 0
    try:
        contents = args.check.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        print("Cannot read the schema artifact.", file=sys.stderr)
        return 1
    if not schema_matches(contents):
        print("IncomingEvent schema drift; regenerate and review the artifact.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
