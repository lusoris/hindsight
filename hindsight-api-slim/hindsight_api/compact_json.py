"""Compact JSON shaped like the orjson encoder's output, built on the stdlib encoder.

Client-reachable payloads (audit request bodies, the graph route) stay off orjson's
encoder while it is unfixed: every orjson release through 3.13.0 overflows its output
buffer in ``dumps`` on crafted lists (GHSA-gxwc-9pfr-x84p, GHSA-x24x-6cph-g679). Fork
divergence from upstream, which encodes both with orjson for CPU; orjson is no dependency here until a
fixed release exists.

The stdlib encoder differs from orjson in four ways this module closes:

- separators and escaping: orjson writes ``{"a":1}`` in UTF-8; the stdlib default writes
  ``{"a": 1}`` and escapes non-ASCII. Compact separators and ``ensure_ascii=False`` match it.
- non-finite floats: orjson writes ``null``; the stdlib writes ``NaN``/``Infinity``, which
  is not JSON, and PostgreSQL's ``jsonb`` cast rejects it (the audit row was dropped).
- non-string keys: orjson's ``OPT_NON_STR_KEYS`` writes ``true``/``false``/``null`` and
  numbers in their JSON spelling and other keys through ``default``; the stdlib raises.
- native types: orjson writes datetimes, dates, times, UUIDs, enums (their value) and
  dataclasses (their public fields) itself and asks ``default`` only about the rest; the
  stdlib asks ``default`` about all of them.

Small floats keep the stdlib spelling (``1e-07``, orjson ``1e-7``), the same value to any parser.

The fast path is one stdlib call; only a payload that hits a non-finite float or a
non-string key pays for the normalising walk.
"""

import dataclasses
import json
import math
import uuid
from collections.abc import Callable
from datetime import date, time
from enum import Enum
from typing import Any

Default = Callable[[Any], Any]


def _with_native_types(default: Default) -> Default:
    """default, asked only about values orjson does not encode itself."""

    def native(obj: Any) -> Any:
        if isinstance(obj, date | time):  # datetime is a date
            return obj.isoformat()
        if isinstance(obj, uuid.UUID):
            return str(obj)
        if isinstance(obj, Enum):
            return obj.value
        if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
            return {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj) if not f.name.startswith("_")}
        return default(obj)

    return native


def _key(key: Any, default: Default) -> str:
    if isinstance(key, str):
        return key
    if key is True:
        return "true"
    if key is False:
        return "false"
    if key is None:
        return "null"
    if isinstance(key, int | float):
        return json.dumps(key if math.isfinite(key) else None)
    if isinstance(key, Enum):
        return _key(key.value, default)
    return str(default(key))


def _normalise(obj: Any, default: Default) -> Any:
    """Copy of obj with orjson's spellings for keys and non-finite floats; other values untouched."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        # Two keys that spell the same (True and "true") keep the last value, as orjson's
        # duplicate keys did once PostgreSQL's jsonb kept the last one.
        return {_key(k, default): _normalise(v, default) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_normalise(v, default) for v in obj]
    return obj


def dumps(data: Any, default: Default) -> str:
    """Compact UTF-8 JSON text; raises TypeError when default rejects a value, like orjson."""
    default = _with_native_types(default)

    def encode(value: Any, fn: Default) -> str:
        return json.dumps(value, default=fn, separators=(",", ":"), ensure_ascii=False, allow_nan=False)

    try:
        return encode(data, default)
    except ValueError:
        pass  # a non-finite float, possibly inside a value default returned
    except TypeError:
        pass  # a non-string key, or a value default rejects (raised again below)

    # default may return containers (a set becomes a list) that hold floats or dicts of
    # their own, so normalise what it returns as well.
    def normalised_default(value: Any) -> Any:
        return _normalise(default(value), default)

    return encode(_normalise(data, default), normalised_default)
