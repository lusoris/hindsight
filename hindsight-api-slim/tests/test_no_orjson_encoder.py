"""Client-reachable JSON encoding stays off orjson while its encoder is unfixed.

Every orjson release through 3.13.0 overflows its output buffer in ``dumps`` on crafted
lists (GHSA-gxwc-9pfr-x84p, GHSA-x24x-6cph-g679). The audit writer encodes API request
bodies and the graph route encodes retained text, so both use the stdlib encoder; these
tests hold the output to what orjson produced and keep the encoder from coming back.
"""

import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from hindsight_api.api.http import _graph_json
from hindsight_api.engine.audit import _safe_json

_PACKAGE = Path(__file__).resolve().parent.parent / "hindsight_api"

# The shapes the advisories name: strings followed by numbers in one list, nested arrays.
_CRAFTED = {"tags": ["x" * 4096, "é" * 512, 1, 2.5, 3], "nested": [[[[[1]]]], [["a", 2]]]}


def test_package_never_calls_the_orjson_encoder() -> None:
    offenders = [
        f"{path.relative_to(_PACKAGE)}:{number}"
        for path in sorted(_PACKAGE.rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if re.search(r"\borjson\s*\.\s*dumps\b|from\s+orjson\s+import\s+[^#\n]*\bdumps\b", line)
    ]
    assert offenders == []


def test_audit_json_round_trips_crafted_lists() -> None:
    encoded = _safe_json(_CRAFTED)
    assert encoded is not None
    assert json.loads(encoded) == _CRAFTED


def test_audit_json_keeps_non_string_keys_and_values() -> None:
    key = uuid.UUID("12345678-1234-5678-1234-567812345678")
    when = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
    encoded = _safe_json({key: when, 7: {"at": when}, "ids": {key}})
    assert encoded is not None
    assert json.loads(encoded) == {
        str(key): when.isoformat(),
        "7": {"at": when.isoformat()},
        "ids": [str(key)],
    }


def test_graph_json_is_compact_utf8_with_datetimes_and_uuids() -> None:
    node_id = uuid.UUID("87654321-4321-8765-4321-876543218765")
    when = datetime(2026, 12, 14, 1, 2, 3, 456789, tzinfo=UTC)
    data = {"nodes": [{"id": node_id, "text": "café", "created_at": when, "tags": ["a", 1]}], "edges": []}
    body = _graph_json(data)
    assert (
        body
        == (
            '{"nodes":[{"id":"87654321-4321-8765-4321-876543218765","text":"café",'
            '"created_at":"2026-12-14T01:02:03.456789+00:00","tags":["a",1]}],"edges":[]}'
        ).encode()
    )


def test_graph_json_round_trips_crafted_lists() -> None:
    assert json.loads(_graph_json(_CRAFTED)) == _CRAFTED
