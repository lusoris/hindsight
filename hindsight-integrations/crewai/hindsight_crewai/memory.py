"""CrewAI unified Memory subclass pre-configured for HindsightStorage."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from crewai.memory.types import MemoryMatch, MemoryRecord
from crewai.memory.unified_memory import Memory
from pydantic import Field

from .text_encoder import HindsightTextEncoder


class HindsightMemory(Memory):
    """CrewAI ``Memory`` with defaults tailored for Hindsight-backed storage.

    Hindsight already performs server-side fact extraction, consolidation,
    multi-strategy retrieval (semantic, BM25, graph, temporal), and reranking.
    ``HindsightMemory`` therefore defaults to:
    - ``embedder=HindsightTextEncoder()`` so query text reaches Hindsight intact
    - ``recall(..., depth="shallow")`` so recall executes a single Hindsight
      query without redundant client-side LLM query distillation
    - ``semantic_weight=1.0, recency_weight=0.0, importance_weight=0.0`` so
      Hindsight's ranking is preserved directly
    - ``consolidation_threshold=1.0, consolidation_limit=1`` so CrewAI skips
      client-side LLM consolidation on save

    Every field and ``recall`` argument remains overridable by callers.
    """

    # Required, unlike in CrewAI: its default writes to a local LanceDB, so leaving the storage out
    # would keep every memory away from Hindsight without a word.
    storage: Any = Field(description="The HindsightStorage that holds the memories.")
    embedder: Any = Field(
        default_factory=HindsightTextEncoder,
        description="Lossless text encoder for HindsightStorage (overridable).",
    )
    semantic_weight: float = Field(
        default=1.0,
        description="Weight for Hindsight's relevance rank in composite scoring.",
    )
    recency_weight: float = Field(
        default=0.0,
        description="Weight for client-side recency decay (0.0 defers to Hindsight).",
    )
    importance_weight: float = Field(
        default=0.0,
        description="Weight for client-side importance (0.0 defers to Hindsight).",
    )
    consolidation_threshold: float = Field(
        default=1.0,
        description="Disables CrewAI client-side consolidation by default (storage scores never reach 1.0).",
    )
    consolidation_limit: int = Field(
        default=1,
        description="Minimum candidate count (CrewAI MemoryConfig requires ge=1).",
    )

    def recall(
        self,
        query: str,
        scope: str | None = None,
        categories: list[str] | None = None,
        limit: int = 10,
        depth: Literal["shallow", "deep"] = "shallow",
        source: str | None = None,
        include_private: bool = False,
    ) -> list[MemoryMatch]:
        """Retrieve relevant memories, defaulting ``depth`` to ``"shallow"``."""
        return super().recall(
            query,
            scope=scope,
            categories=categories,
            limit=limit,
            depth=depth,
            source=source,
            include_private=include_private,
        )

    async def arecall(
        self,
        query: str,
        scope: str | None = None,
        categories: list[str] | None = None,
        limit: int = 10,
        depth: Literal["shallow", "deep"] = "shallow",
        source: str | None = None,
        include_private: bool = False,
    ) -> list[MemoryMatch]:
        """Retrieve relevant memories without blocking the caller's event loop.

        CrewAI's own ``arecall`` calls ``recall`` on the loop, and that waits for the pending saves
        and for the server. CrewAI has no async recall to await, so this one runs in a thread.
        """
        return await asyncio.to_thread(
            self.recall,
            query,
            scope=scope,
            categories=categories,
            limit=limit,
            depth=depth,
            source=source,
            include_private=include_private,
        )

    async def aremember(
        self,
        content: str,
        scope: str | None = None,
        categories: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        importance: float | None = None,
        source: str | None = None,
        private: bool = False,
    ) -> MemoryRecord | None:
        """Store one memory without blocking the caller's event loop.

        CrewAI's own ``aremember`` waits for the save on the loop, as ``arecall`` does. Its
        ``aremember_many`` needs no such step: it hands the save to CrewAI's background thread.
        """
        return await asyncio.to_thread(
            self.remember,
            content,
            scope=scope,
            categories=categories,
            metadata=metadata,
            importance=importance,
            source=source,
            private=private,
        )
