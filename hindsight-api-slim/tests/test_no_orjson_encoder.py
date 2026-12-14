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
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from enum import Enum, IntEnum
from pathlib import Path

import pytest

from hindsight_api import compact_json
from hindsight_api.api.http import _graph_json
from hindsight_api.engine.audit import _safe_json

_PACKAGE = Path(__file__).resolve().parent.parent / "hindsight_api"


class _Level(Enum):
    HIGH = "high"
    LOW = 1


class _Rank(IntEnum):
    FIRST = 1


@dataclass
class _Row:
    level: _Level
    at: date
    _hidden: int = 0


# The shapes the advisories name: strings followed by numbers in one list, nested arrays.
_CRAFTED = {"tags": ["x" * 4096, "é" * 512, 1, 2.5, 3], "nested": [[[[[1]]]], [["a", 2]]]}


# What the package may take from orjson. Everything else counts as a use of the encoder.
_DECODER = {"loads", "JSONDecodeError"}
_MODULE_NAME = re.compile(r"orjson(\.\w+)*")


def _encoder_uses(source: str) -> list[int]:
    """Lines that reach orjson other than through its decoder.

    An allow-list, so a spelling nobody thought of fails instead of passing: the module may be
    bound by ``import orjson [as x]`` and then only read as ``x.loads`` (or the getattr form),
    or ``loads`` imported from it. Rebinding the module, passing it on, reaching it through
    another module, naming it in a string or using FastAPI's ORJSONResponse is an offence.
    """
    tree = ast.parse(source)
    modules = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "orjson"
    }
    decoder_reads: set[ast.AST] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _DECODER:
            decoder_reads.add(node.value)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
            match node.args:
                case [target, ast.Constant(value=str(name)), *_] if name in _DECODER:
                    decoder_reads.add(target)
    lines = set()
    for node in ast.walk(tree):
        match node:
            case ast.Import(names=names):
                bad = any(alias.name.startswith("orjson.") for alias in names)
            case ast.ImportFrom(module=module, names=names):
                taken = {alias.name for alias in names}
                if _MODULE_NAME.fullmatch(module or ""):
                    bad = not taken <= _DECODER
                else:
                    bad = bool(taken & {"orjson", "ORJSONResponse"})
            case ast.Name(id=name):
                bad = name == "ORJSONResponse" or (name in modules and node not in decoder_reads)
            case ast.Attribute(attr=attr):
                bad = attr in {"orjson", "ORJSONResponse"}
            case ast.Constant(value=str(text)):
                bad = _MODULE_NAME.fullmatch(text) is not None
            case _:
                bad = False
        if bad:
            lines.add(node.lineno)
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
        "import orjson\nx = orjson\nx.dumps(a)\n",
        "import orjson.orjson\n",
        "import orjson\norjson.__dict__['dumps'](a)\n",
        "import orjson\npartial(getattr, orjson)('dumps')(a)\n",
        "import importlib\nimportlib.import_module('orjson').dumps(a)\n",
        "__import__('orjson').dumps(a)\n",
        "from hindsight_api.engine import embeddings\nembeddings.orjson.dumps(a)\n",
        "from hindsight_api.engine.embeddings import orjson\norjson.loads(a)\n",
        "from fastapi.responses import ORJSONResponse\n",
        "from fastapi import responses\nresponses.ORJSONResponse(a)\n",
    ],
)
def test_guard_catches_every_spelling_of_the_encoder(source: str) -> None:
    assert _encoder_uses(source) != []


def test_guard_allows_the_decoder() -> None:
    source = (
        "import orjson as oj\noj.loads(b'{}')\ngetattr(oj, 'loads')(b'{}')\nfrom orjson import loads\n"
        "try:\n    pass\nexcept oj.JSONDecodeError:\n    pass\n"
    )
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


@pytest.mark.parametrize("encode", [_safe_json, lambda data: _graph_json(data).decode()], ids=["audit", "graph"])
def test_types_orjson_encodes_itself_keep_its_spelling(encode) -> None:
    # Expected text read off orjson 3.13.0 for the same values.
    data = {
        "enum": [_Level.HIGH, _Level.LOW, _Rank.FIRST],
        "row": _Row(_Level.HIGH, date(2026, 12, 14)),
        "time": time(1, 2, 3),
    }
    assert encode(data) == '{"enum":["high",1,1],"row":{"level":"high","at":"2026-12-14"},"time":"01:02:03"}'
    assert encode({_Level.HIGH: 1, _Level.LOW: 2}) == '{"high":1,"1":2}'
    assert encode({"nan": _Row(math.nan, date(2026, 1, 1))}) == '{"nan":{"level":null,"at":"2026-01-01"}}'
