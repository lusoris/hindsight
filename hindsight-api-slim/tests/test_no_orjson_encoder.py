"""Client-reachable JSON encoding stays off orjson while its encoder is unfixed.

Every orjson release through 3.13.0 overflows its output buffer in ``dumps`` on crafted
lists (GHSA-gxwc-9pfr-x84p, GHSA-x24x-6cph-g679). The audit writer encodes API request
bodies and the graph route encodes retained text, so both go through
``hindsight_api.compact_json`` on the stdlib encoder; these tests hold the output to what
orjson produced and keep the encoder from coming back.
"""

import ast
import json
import math
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hindsight_api import compact_json
from hindsight_api.api.http import _graph_json
from hindsight_api.engine.audit import _safe_json

_PACKAGE = Path(__file__).resolve().parent.parent / "hindsight_api"

# The shapes the advisories name: strings followed by numbers in one list, nested arrays.
_CRAFTED = {"tags": ["x" * 4096, "é" * 512, 1, 2.5, 3], "nested": [[[[[1]]]], [["a", 2]]]}


def _encoder_uses(source: str) -> list[int]:
    """Lines that reach orjson's encoder: orjson.dumps under any alias, or dumps imported from it."""
    tree = ast.parse(source)
    modules = {"orjson"}
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {alias.asname or alias.name for alias in node.names if alias.name == "orjson"}
        elif isinstance(node, ast.ImportFrom) and node.module == "orjson":
            lines += [node.lineno for alias in node.names if alias.name in {"dumps", "*"}]
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "dumps":
            if isinstance(node.value, ast.Name) and node.value.id in modules:
                lines.append(node.lineno)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
            target = node.args[0] if node.args else None
            name = node.args[1] if len(node.args) > 1 else None
            # A literal attribute other than dumps (getattr(oj, "loads")) selects the decoder;
            # a computed one could be dumps, so it counts as a use.
            literal = isinstance(name, ast.Constant) and isinstance(name.value, str)
            if isinstance(target, ast.Name) and target.id in modules and (not literal or name.value == "dumps"):
                lines.append(node.lineno)
    return sorted(lines)


@pytest.mark.parametrize(
    "source",
    [
        "import orjson\norjson.dumps(x)\n",
        "import orjson as oj\noj.dumps(x)\n",
        "from orjson import dumps\n",
        "from orjson import dumps as encode\n",
        "from orjson import *\n",
        "import orjson as oj\ngetattr(oj, 'dumps')(x)\n",
        "import orjson as oj\ngetattr(oj, name)(x)\n",
        "import orjson\nencode = orjson.dumps\n",
    ],
)
def test_guard_catches_every_spelling_of_the_encoder(source: str) -> None:
    assert _encoder_uses(source) != []


def test_guard_allows_the_decoder() -> None:
    source = "import orjson as oj\noj.loads(b'{}')\ngetattr(oj, 'loads')(b'{}')\nfrom orjson import loads\n"
    assert _encoder_uses(source) == []


def test_package_never_calls_the_orjson_encoder() -> None:
    offenders = [
        f"{path.relative_to(_PACKAGE)}:{line}"
        for path in sorted(_PACKAGE.rglob("*.py"))
        for line in _encoder_uses(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_audit_json_is_compact_utf8_and_round_trips_crafted_lists() -> None:
    encoded = _safe_json(_CRAFTED)
    assert encoded == json.dumps(_CRAFTED, separators=(",", ":"), ensure_ascii=False)
    assert json.loads(encoded) == _CRAFTED


def test_audit_json_keeps_non_string_keys_and_values() -> None:
    key = uuid.UUID("12345678-1234-5678-1234-567812345678")
    when = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
    encoded = _safe_json({key: when, 7: {"at": when}, "ids": {key}})
    assert encoded == (
        '{"12345678-1234-5678-1234-567812345678":"2026-12-14T00:00:00+00:00",'
        '"7":{"at":"2026-12-14T00:00:00+00:00"},"ids":["12345678-1234-5678-1234-567812345678"]}'
    )


def test_audit_json_spells_keys_as_orjson_did() -> None:
    key = uuid.UUID("12345678-1234-5678-1234-567812345678")
    encoded = _safe_json({key: 1, True: 2, False: 3, None: 4, 1.5: 5})
    assert encoded == '{"12345678-1234-5678-1234-567812345678":1,"true":2,"false":3,"null":4,"1.5":5}'


def test_audit_json_writes_non_finite_floats_as_null() -> None:
    # A recall body with min_scores {"semantic": 1e400} parses to infinity; "Infinity" is not
    # JSON and PostgreSQL's jsonb cast rejects it, which used to drop the audit row.
    body = {"query": "x", "min_scores": {"semantic": math.inf}, "w": [math.nan, -math.inf, 0.5]}
    encoded = _safe_json(body)
    assert encoded == '{"query":"x","min_scores":{"semantic":null},"w":[null,null,0.5]}'


def test_non_finite_floats_inside_default_output_become_null() -> None:
    assert compact_json.dumps({"s": {math.inf}}, lambda o: list(o)) == '{"s":[null]}'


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


def test_graph_json_writes_non_finite_floats_as_null() -> None:
    assert _graph_json({"edges": [{"weight": math.nan}]}) == b'{"edges":[{"weight":null}]}'


def test_graph_json_rejects_unknown_values_like_orjson() -> None:
    with pytest.raises(TypeError):
        _graph_json({"x": object()})


def test_graph_json_round_trips_crafted_lists() -> None:
    assert json.loads(_graph_json(_CRAFTED)) == _CRAFTED
