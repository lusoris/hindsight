"""Unit tests for HindsightTextEncoder and decode_text."""

from __future__ import annotations

import math
import struct

import numpy as np
import pytest
from crewai.memory.types import embed_text, embed_texts

import hindsight_crewai as hc
from hindsight_crewai.errors import HindsightError
from hindsight_crewai.text_encoder import HindsightTextEncoder, decode_text


def _cosine(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    return dot / (norm_a * norm_b)


class TestHindsightTextEncoder:
    """Unit tests for HindsightTextEncoder and decode_text."""

    def test_round_trip_ascii_empty_unicode_and_long_text(self) -> None:
        """Verify lossless UTF-8 round trip across empty, ASCII, Unicode, and long inputs."""
        encoder = HindsightTextEncoder()
        long_text = ("Quarterly architecture decision record — café 🚀 東京\n" * 600).strip()
        samples = [
            "",
            "simple query",
            "Café résumé naïve — 日本語と絵文字 🧠✨ — Кириллица",
            long_text,
        ]

        vectors = encoder(samples)
        assert len(vectors) == len(samples)
        for original, vec in zip(samples, vectors, strict=True):
            assert len(vec) == 256 + len(original.encode("utf-8"))
            assert decode_text(vec) == original

    def test_float32_and_numpy_round_trip_is_exact(self) -> None:
        """Verify every encoded component survives IEEE-754 float32 packing and numpy float32."""
        encoder = HindsightTextEncoder()
        text = "Float32 exactness check: €12,345.67 — αβγ"
        vec = encoder([text])[0]

        packed = struct.pack(f"<{len(vec)}f", *vec)
        unpacked = list(struct.unpack(f"<{len(vec)}f", packed))
        assert unpacked == vec
        assert decode_text(unpacked) == text

        np_vec = np.asarray(vec, dtype=np.float32)
        assert decode_text(np_vec) == text

    def test_similar_texts_have_near_zero_cosine_avoiding_batch_dedup(self) -> None:
        """Verify distinct similar texts stay near zero cosine while duplicates stay 1.0."""
        encoder = HindsightTextEncoder()
        v_2024, v_2025 = encoder(["Revenue 2024", "Revenue 2025"])
        assert abs(_cosine(v_2024, v_2025)) < 0.35

        # Even long texts differing by a single trailing character stay far below 0.98.
        long_a = "Shared prefix " * 1000 + "A"
        long_b = "Shared prefix " * 1000 + "B"
        va, vb = encoder([long_a, long_b])
        assert abs(_cosine(va, vb)) < 0.35

        # Exact duplicates still have cosine 1.0.
        v_dup = encoder(["Revenue 2024"])[0]
        assert _cosine(v_2024, v_dup) == pytest.approx(1.0)

    def test_package_alias_and_crewai_embed_helpers(self) -> None:
        """Verify encoder and decoder work through package exports and CrewAI embed helpers."""
        encoder = hc.HindsightTextEncoder()
        vec = embed_text(encoder, "via crewai embed_text")
        assert hc.decode_text(vec) == "via crewai embed_text"

        batch = embed_texts(encoder, ["first", "", "third"])
        assert hc.decode_text(batch[0]) == "first"
        assert batch[1] == []
        assert hc.decode_text(batch[2]) == "third"

    def test_foreign_vectors_raise_actionable_hindsight_error(self) -> None:
        """Verify foreign, short, tampered, or non-finite vectors raise HindsightError."""
        encoder = HindsightTextEncoder()
        valid = encoder(["hello world"])[0]

        # Typical dense embedding vector from OpenAI / sentence-transformers
        openai_like = [0.01 * ((i % 17) - 8) for i in range(1536)]
        with pytest.raises(HindsightError, match="HindsightTextEncoder") as exc_info:
            decode_text(openai_like)
        assert "HindsightMemory" in str(exc_info.value)

        # Empty or too-short vectors
        with pytest.raises(HindsightError, match="HindsightTextEncoder"):
            decode_text([])
        with pytest.raises(HindsightError, match="HindsightTextEncoder"):
            decode_text([float(1 << 20)] * 255)

        # Tampered digest bit
        flipped_header = list(valid)
        flipped_header[0] = -flipped_header[0]
        with pytest.raises(HindsightError, match="HindsightTextEncoder"):
            decode_text(flipped_header)

        # Tampered payload byte
        tampered_payload = list(valid)
        tampered_payload[256] = float((int(tampered_payload[256]) + 1) % 256)
        with pytest.raises(HindsightError, match="HindsightTextEncoder"):
            decode_text(tampered_payload)

        # Invalid byte values: fractional, negative, > 255, NaN, Inf, bool, string
        for bad_val in (65.5, -1.0, 256.0, float("nan"), float("inf")):
            bad_vec = list(valid)
            bad_vec[256] = bad_val
            with pytest.raises(HindsightError):
                decode_text(bad_vec)

        bool_vec = [True] * 256
        with pytest.raises(HindsightError):
            decode_text(bool_vec)  # type: ignore[arg-type]

        with pytest.raises(HindsightError):
            decode_text("not-a-vector")  # type: ignore[arg-type]
