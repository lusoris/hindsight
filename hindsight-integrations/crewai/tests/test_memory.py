"""Integration tests for HindsightMemory with real CrewAI classes."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest
from crewai import Agent, Crew, Task
from crewai.llms.base_llm import BaseLLM
from crewai.memory.types import MemoryRecord
from crewai.memory.unified_memory import Memory
from pydantic import ValidationError

from hindsight_crewai import (
    HindsightError,
    HindsightMemory,
    HindsightStorage,
    HindsightTextEncoder,
    configure,
    reset_config,
)

from .conftest import FakeHindsightClient, StoredFact, attach_fake_client, saves_waiting_for_the_server


class TrapLLM(BaseLLM):
    """LLM double that fails the test immediately if CrewAI attempts an LLM call."""

    def __init__(self) -> None:
        """Initialize stub BaseLLM."""
        super().__init__(model="trap-llm")
        self.calls = 0

    def call(
        self,
        messages: Any,
        tools: Any = None,
        callbacks: Any = None,
        available_functions: Any = None,
        from_task: Any = None,
        from_agent: Any = None,
        response_model: Any = None,
    ) -> str:
        """Fail if invoked."""
        self.calls += 1
        raise AssertionError("Unexpected LLM call during explicit-field remember or shallow recall")


@dataclass(frozen=True)
class MemorySetup:
    """A HindsightMemory with the storage and the fake client behind it."""

    memory: HindsightMemory
    storage: HindsightStorage
    client: FakeHindsightClient


class TestHindsightMemory:
    """Integration tests for HindsightMemory with CrewAI Memory, Agent, and Crew."""

    def setup_method(self) -> None:
        """Configure default local Hindsight URL before each test."""
        reset_config()
        configure(hindsight_api_url="http://localhost:8888")

    def teardown_method(self) -> None:
        """Reset global Hindsight configuration after each test."""
        reset_config()

    def _make_memory(self, **kwargs: Any) -> MemorySetup:
        """Create a HindsightMemory backed by FakeHindsightClient."""
        fake = FakeHindsightClient()
        storage = HindsightStorage(bank_id="crew-bank")
        attach_fake_client(storage, fake)
        return MemorySetup(HindsightMemory(storage=storage, **kwargs), storage, fake)

    def test_defaults_and_caller_overrides(self) -> None:
        """Verify HindsightMemory defaults and explicit caller overrides."""
        memory = self._make_memory().memory
        assert isinstance(memory.embedder, HindsightTextEncoder)
        assert memory.semantic_weight == 1.0
        assert memory.recency_weight == 0.0
        assert memory.importance_weight == 0.0
        assert memory.consolidation_threshold == 1.0
        assert memory.consolidation_limit == 1

        custom_embedder = lambda texts: [[1.0] for _ in texts]  # noqa: E731
        overridden = self._make_memory(
            embedder=custom_embedder,
            semantic_weight=0.7,
            recency_weight=0.2,
            importance_weight=0.1,
            consolidation_threshold=0.9,
            consolidation_limit=3,
        ).memory
        assert overridden.embedder is custom_embedder
        assert overridden.semantic_weight == pytest.approx(0.7)
        assert overridden.recency_weight == pytest.approx(0.2)
        assert overridden.importance_weight == pytest.approx(0.1)
        assert overridden.consolidation_threshold == pytest.approx(0.9)
        assert overridden.consolidation_limit == 3

    def test_storage_is_required(self) -> None:
        """Verify a forgotten storage is an error, not a local database beside Hindsight."""
        with pytest.raises(ValidationError, match="storage"):
            HindsightMemory()

    def test_crew_and_agent_accept_hindsight_memory(self) -> None:
        """Verify real CrewAI Crew and Agent models accept HindsightMemory instances."""
        crew_memory = self._make_memory().memory
        agent_memory = self._make_memory().memory
        llm = TrapLLM()

        researcher = Agent(
            role="Researcher",
            goal="Research facts",
            backstory="Careful analyst",
            llm=llm,
            memory=agent_memory,
        )
        writer = Agent(
            role="Writer",
            goal="Summarize facts",
            backstory="Clear writer",
            llm=llm,
        )
        task = Task(
            description="Investigate Rust adoption",
            expected_output="Short report",
            agent=researcher,
        )
        crew = Crew(
            agents=[researcher, writer],
            tasks=[task],
            memory=crew_memory,
        )

        assert researcher.memory is agent_memory
        assert crew.memory is crew_memory
        assert crew._memory is crew_memory
        assert llm.calls == 0
        crew_memory.close()
        agent_memory.close()

    def test_remember_drain_writes_and_recall_through_crewai_with_zero_llm_calls(self) -> None:
        """Verify remember, remember_many, drain_writes, and recall run through CrewAI with 0 LLM calls."""
        trap_llm = TrapLLM()
        memory = self._make_memory(llm=trap_llm).memory

        created = memory.remember(
            "Hindsight stores facts, entities, and observations.",
            scope="/engineering/memory",
            categories=["architecture"],
            metadata={"owner": "platform"},
            importance=0.9,
        )
        assert created is not None
        assert created.scope == "/engineering/memory"

        # Near-identical strings in remember_many must NOT be dropped by CrewAI's 0.98 batch dedup.
        memory.remember_many(
            ["Revenue 2024: $12M", "Revenue 2025: $19M"],
            scope="/finance/annual",
            categories=["metrics"],
            importance=0.8,
        )
        memory.drain_writes()

        arch_matches = memory.recall("facts and observations", scope="/engineering")
        assert len(arch_matches) == 1
        assert arch_matches[0].record.content == "Hindsight stores facts, entities, and observations."
        assert arch_matches[0].record.metadata == {"owner": "platform"}
        # semantic_weight=1, recency_weight=0, importance_weight=0 -> composite equals the storage score of the top rank
        assert arch_matches[0].score == pytest.approx(0.8)

        fin_matches = memory.recall("Revenue", scope="/finance")
        assert {m.record.content for m in fin_matches} == {"Revenue 2024: $12M", "Revenue 2025: $19M"}

        async_matches = asyncio.run(memory.arecall("Revenue", scope="/finance"))
        assert len(async_matches) == 2

        assert trap_llm.calls == 0
        memory.close()

    def test_crewai_privacy_filtering_works_end_to_end(self) -> None:
        """Verify CrewAI's source-based privacy filter works over HindsightStorage records."""
        trap_llm = TrapLLM()
        setup = self._make_memory(llm=trap_llm)
        memory = setup.memory

        memory.remember(
            "Alice's private API quota note",
            scope="/notes",
            categories=["quota"],
            importance=0.7,
            source="alice",
            private=True,
        )
        memory.remember(
            "Public team quota policy",
            scope="/notes",
            categories=["quota"],
            importance=0.7,
            source="alice",
            private=False,
        )
        memory.drain_writes()

        # Default caller and another source see only the public record.
        assert [m.record.content for m in memory.recall("quota", scope="/notes")] == ["Public team quota policy"]
        assert [m.record.content for m in memory.recall("quota", scope="/notes", source="bob")] == [
            "Public team quota policy"
        ]

        # Matching source and include_private=True both see the private record too.
        alice_view = {m.record.content for m in memory.recall("quota", scope="/notes", source="alice")}
        assert alice_view == {"Alice's private API quota note", "Public team quota policy"}

        admin_view = {m.record.content for m in memory.recall("quota", scope="/notes", include_private=True)}
        assert admin_view == {"Alice's private API quota note", "Public team quota policy"}

        # A fact that carries only tags also respects CrewAI's privacy filter.
        setup.client.banks["crew-bank"].facts = [
            StoredFact(
                id="tag-only",
                document_id="alice-note",
                text="Private quota fact",
                metadata=None,
                tags=["crewai:scope:/notes", "crewai:private", "crewai:source:alice"],
            )
        ]
        assert memory.recall("quota", scope="/notes", source="bob") == []
        assert len(memory.recall("quota", scope="/notes", source="alice")) == 1
        assert trap_llm.calls == 0
        memory.close()

    def test_deep_recall_does_not_wait_for_the_saves_of_other_memories(self) -> None:
        """Verify CrewAI's deep recall, which lists scopes first, answers while saves wait."""
        trap_llm = TrapLLM()
        setup = self._make_memory(llm=trap_llm)
        memory = setup.memory
        setup.storage.save([MemoryRecord(id="a", content="The launch is in May", scope="/plans/launch")])

        with saves_waiting_for_the_server() as gave_up:
            matches = memory.scope("/plans").recall("The launch is in May")
            assert not gave_up.is_set()

        assert [match.record.id for match in matches] == ["a"]
        assert trap_llm.calls == 0
        memory.close()

    @pytest.mark.parametrize(
        ("waiting_call", "run"),
        [
            ("recall", lambda memory: memory.arecall("launch")),
            ("retain_batch", lambda memory: memory.aremember("x", scope="/s", categories=["c"], importance=0.5)),
        ],
        ids=["arecall", "aremember"],
    )
    def test_async_calls_leave_the_event_loop_free(
        self,
        waiting_call: str,
        run: Callable[[HindsightMemory], Awaitable[object]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Verify other tasks of the loop go on while an async recall or save waits for the server."""
        setup = self._make_memory(llm=TrapLLM())
        answer = getattr(setup.client, waiting_call)
        entered, release, gave_up = threading.Event(), threading.Event(), threading.Event()

        def _wait_then_answer(**kwargs: Any) -> object:
            entered.set()
            if not release.wait(3):
                gave_up.set()
            return answer(**kwargs)

        monkeypatch.setattr(setup.client, waiting_call, _wait_then_answer)

        async def _run_beside_another_task() -> None:
            waiting = asyncio.ensure_future(run(setup.memory))
            while not entered.is_set():
                await asyncio.sleep(0.001)
            # Only a free loop gets here while the server still has not answered.
            release.set()
            await waiting

        asyncio.run(asyncio.wait_for(_run_beside_another_task(), timeout=30))
        assert not gave_up.is_set()
        setup.memory.close()

    def test_plain_memory_saves_beside_unrelated_records_without_consolidating_them(self) -> None:
        """Verify CrewAI's default consolidation never takes a rank score for near-identical content."""
        trap_llm = TrapLLM()
        fake = FakeHindsightClient()
        storage = HindsightStorage(bank_id="crew-bank")
        attach_fake_client(storage, fake)
        plain_memory = Memory(storage=storage, embedder=HindsightTextEncoder(), llm=trap_llm)
        storage.save([MemoryRecord(id=f"old-{i}", content=f"Unrelated note {i}", scope="/notes") for i in range(20)])
        before = {doc_id: doc.original_text for doc_id, doc in fake.banks["crew-bank"].documents.items()}

        created = plain_memory.remember("Zebra crossing", scope="/notes", categories=["road"], importance=0.5)
        plain_memory.drain_writes()

        assert trap_llm.calls == 0
        assert created is not None
        after = {doc_id: doc.original_text for doc_id, doc in fake.banks["crew-bank"].documents.items()}
        assert after == {**before, created.id: "Zebra crossing"}
        plain_memory.close()

    def test_plain_memory_without_hindsight_text_encoder_raises_hindsight_error(self) -> None:
        """Verify plain CrewAI Memory without HindsightTextEncoder raises HindsightError."""
        fake = FakeHindsightClient()
        storage = HindsightStorage(bank_id="crew-bank")
        attach_fake_client(storage, fake)

        plain_memory = Memory(
            storage=storage,
            embedder=lambda texts: [[0.25, 0.5, 0.75] for _ in texts],
        )
        with pytest.raises(HindsightError, match="HindsightTextEncoder"):
            plain_memory.recall("anything", depth="shallow")
        plain_memory.close()
