"""Lossless text-in-vector encoder for CrewAI's StorageBackend interface.

CrewAI's ``StorageBackend.search`` receives only an embedding vector, not the
original query text, while Hindsight executes its own server-side semantic,
BM25, graph, temporal, and reranking retrieval over text queries.

``HindsightTextEncoder`` carries UTF-8 text losslessly inside a float32-exact
vector:
- 256 leading components of ``+-2**20`` encoding the SHA-256 bits of the UTF-8
  bytes, dominating vector magnitude so distinct strings have near-zero cosine
  similarity and are never dropped by CrewAI's 0.98 intra-batch deduplication
  (e.g. ``"Revenue 2024"`` vs ``"Revenue 2025"``), while identical strings
  retain cosine 1.0.
- The UTF-8 bytes themselves as exact floats ``0.0..255.0``.
"""

from __future__ import annotations

import hashlib
import hmac
import math
from collections.abc import Sequence
from typing import Any

from .errors import HindsightError

_DIGEST_BYTES = 32
_DIGEST_BITS = _DIGEST_BYTES * 8
# 2**20 (1048576.0) is an exact power of two in IEEE-754 float32 and dominates
# UTF-8 byte payloads (<= 255.0) in Euclidean norm.
_HEADER_MAGNITUDE = float(1 << 20)

_FOREIGN_VECTOR_MESSAGE = (
    "Query vector was not produced by HindsightTextEncoder. "
    "Pass embedder=HindsightTextEncoder() to CrewAI Memory or use HindsightMemory."
)


def _encode_single(text: str) -> list[float]:
    """Encode one string into its 256-float SHA-256 header plus UTF-8 byte floats."""
    raw = text.encode("utf-8")
    digest = hashlib.sha256(raw).digest()
    vector: list[float] = [
        _HEADER_MAGNITUDE if (byte >> shift) & 1 else -_HEADER_MAGNITUDE
        for byte in digest
        for shift in range(7, -1, -1)
    ]
    vector.extend(float(byte) for byte in raw)
    return vector


def _coerce_finite_float(value: Any) -> float:
    """Convert a numeric component (including numpy float32) to a finite Python float."""
    if isinstance(value, bool):
        raise HindsightError(_FOREIGN_VECTOR_MESSAGE)
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HindsightError(_FOREIGN_VECTOR_MESSAGE) from exc
    if not math.isfinite(result):
        raise HindsightError(_FOREIGN_VECTOR_MESSAGE)
    return result


def _unpack_digest_header(vector: Sequence[float]) -> bytes:
    """Unpack the leading 256 ``+-2**20`` components into a 32-byte digest."""
    header = bytearray(_DIGEST_BYTES)
    for bit_index in range(_DIGEST_BITS):
        val = _coerce_finite_float(vector[bit_index])
        if val == _HEADER_MAGNITUDE:
            header[bit_index >> 3] |= 1 << (7 - (bit_index & 7))
        elif val != -_HEADER_MAGNITUDE:
            raise HindsightError(_FOREIGN_VECTOR_MESSAGE)
    return bytes(header)


def _unpack_payload_bytes(vector: Sequence[float]) -> bytes:
    """Unpack trailing float components into raw UTF-8 bytes ``0..255``."""
    payload = bytearray()
    for raw_val in vector[_DIGEST_BITS:]:
        val = _coerce_finite_float(raw_val)
        byte_val = int(val)
        if float(byte_val) != val or not (0 <= byte_val <= 255):
            raise HindsightError(_FOREIGN_VECTOR_MESSAGE)
        payload.append(byte_val)
    return bytes(payload)


class HindsightTextEncoder:
    """CrewAI-compatible embedding callable ``(list[str]) -> list[list[float]]``."""

    def __call__(self, texts: list[str]) -> list[list[float]]:
        """Encode each text in ``texts`` into a lossless float32-exact vector."""
        return [_encode_single(text) for text in texts]


def decode_text(vector: Sequence[float]) -> str:
    """Decode and verify a vector produced by ``HindsightTextEncoder``.

    Raises:
        HindsightError: If ``vector`` was not produced by ``HindsightTextEncoder``
            or its SHA-256 digest does not match the payload bytes.
    """
    if isinstance(vector, (str, bytes)):
        raise HindsightError(_FOREIGN_VECTOR_MESSAGE)
    try:
        total_len = len(vector)
    except TypeError as exc:
        raise HindsightError(_FOREIGN_VECTOR_MESSAGE) from exc
    if total_len < _DIGEST_BITS:
        raise HindsightError(_FOREIGN_VECTOR_MESSAGE)

    expected_digest = _unpack_digest_header(vector)
    raw_bytes = _unpack_payload_bytes(vector)
    actual_digest = hashlib.sha256(raw_bytes).digest()
    if not hmac.compare_digest(expected_digest, actual_digest):
        raise HindsightError(_FOREIGN_VECTOR_MESSAGE)

    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HindsightError(_FOREIGN_VECTOR_MESSAGE) from exc
