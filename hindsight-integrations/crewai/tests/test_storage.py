"""Tests for HindsightStorage against CrewAI's StorageBackend protocol."""

from __future__ import annotations

import asyncio
import copy
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import pytest
from crewai.memory.storage.backend import StorageBackend
from crewai.memory.types import MemoryConfig, MemoryRecord
from hindsight_client_api.exceptions import NotFoundException, ServiceException

from hindsight_crewai import (
    HindsightError,
    HindsightStorage,
    HindsightTextEncoder,
    _compat,
    configure,
    reset_config,
)

from .conftest import FakeHindsightClient, StoredFact, attach_fake_client, not_found, saves_waiting_for_the_server


def _enc(text: str) -> list[float]:
    """Encode a query string into a HindsightTextEncoder vector."""
    return HindsightTextEncoder()([text])[0]


class TestHindsightStorage:
    """Unit and protocol tests for HindsightStorage."""

    def setup_method(self) -> None:
        """Configure default local Hindsight URL before each test."""
        reset_config()
        configure(hindsight_api_url="http://localhost:8888")

    def teardown_method(self) -> None:
        """Reset global Hindsight configuration after each test."""
        reset_config()

    def _make_storage(
        self,
        fake: FakeHindsightClient,
        **kwargs: object,
    ) -> HindsightStorage:
        """Create a HindsightStorage wired to the given in-memory client."""
        # With a mission the constructor already calls the server, before a fake can be attached.
        with patch.object(HindsightStorage, "_get_client", lambda self, timeout=None: fake):
            storage = HindsightStorage(bank_id="test-bank", **kwargs)  # type: ignore[arg-type]
        attach_fake_client(storage, fake)
        return storage

    def test_implements_crewai_storage_backend_protocol(self) -> None:
        """Verify HindsightStorage satisfies CrewAI's runtime_checkable StorageBackend."""
        storage = self._make_storage(FakeHindsightClient())
        assert isinstance(storage, StorageBackend)

    def test_removed_per_agent_arguments_are_rejected(self) -> None:
        """Verify removed per_agent_banks and bank_resolver arguments raise TypeError."""
        removed: dict[str, Any] = {"per_agent_banks": True, "bank_resolver": lambda bank, agent: bank}
        for name, value in removed.items():
            with pytest.raises(TypeError, match=name):
                HindsightStorage(bank_id="test", **{name: value})

    def test_config_resolution_and_overrides(self) -> None:
        """Verify global config fallback and per-instance constructor overrides."""
        configure(
            hindsight_api_url="http://configured:8888",
            api_key="cfg-key",
            budget="low",
            max_tokens=1024,
            tags=["env:cfg"],
            recall_tags=["rt:cfg"],
            recall_tags_match="all",
            verbose=True,
        )
        defaulted = HindsightStorage(bank_id="b1")
        assert defaulted._api_url == "http://configured:8888"
        assert defaulted._api_key == "cfg-key"
        assert defaulted._budget == "low"
        assert defaulted._max_tokens == 1024
        assert defaulted._tags == ["env:cfg"]
        assert defaulted._recall_tags == ["rt:cfg"]
        assert defaulted._recall_tags_match == "all"
        assert defaulted._verbose is True

        overridden = HindsightStorage(
            bank_id="b2",
            hindsight_api_url="http://override:8888",
            api_key="ovr-key",
            budget="high",
            max_tokens=8192,
            tags=["env:ovr"],
            recall_tags=["rt:ovr"],
            recall_tags_match="exact",
            verbose=False,
        )
        assert overridden._api_url == "http://override:8888"
        assert overridden._api_key == "ovr-key"
        assert overridden._budget == "high"
        assert overridden._max_tokens == 8192
        assert overridden._tags == ["env:ovr"]
        assert overridden._recall_tags == ["rt:ovr"]
        assert overridden._recall_tags_match == "exact"
        assert overridden._verbose is False

    def test_round_trip_unicode_long_text_tags_metadata_and_update(self) -> None:
        """Verify save, ancestor tags, metadata round trip, and update replacement."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake, tags=["env:prod"])
        created = datetime(2026, 5, 10, 14, 30, 0)
        accessed = datetime(2026, 5, 10, 15, 45, 0)
        long_unicode = "Architecture note — café 🚀 日本語 — " + ("detail " * 1500)

        rec = MemoryRecord(
            id="rec-unicode-1",
            content=long_unicode,
            scope="/company/engineering/platform",
            categories=["arch", " unicode-cat "],
            metadata={"count": 42, "nested": {"ok": True}, "source": "user-custom-key"},
            importance=0.85,
            created_at=created,
            last_accessed=accessed,
            source="session-99",
            private=False,
        )
        storage.save([rec])

        stored_doc = fake.banks["test-bank"].documents["rec-unicode-1"]
        assert stored_doc.tags == [
            "env:prod",
            "crewai:scope:/company",
            "crewai:scope:/company/engineering",
            "crewai:scope:/company/engineering/platform",
            "crewai:category:arch",
            "crewai:category: unicode-cat ",
        ]
        assert stored_doc.observation_scopes is None

        fetched = storage.get_record("rec-unicode-1")
        assert fetched is not None
        assert fetched.id == "rec-unicode-1"
        assert fetched.content == long_unicode
        assert fetched.scope == "/company/engineering/platform"
        assert fetched.categories == ["arch", " unicode-cat "]
        assert fetched.metadata == {"count": 42, "nested": {"ok": True}, "source": "user-custom-key"}
        assert fetched.importance == pytest.approx(0.85)
        assert fetched.source == "session-99"
        assert fetched.private is False
        assert fetched.created_at == created
        assert fetched.created_at.tzinfo is None
        assert fetched.last_accessed == accessed
        assert fetched.last_accessed.tzinfo is None

        # Update replaces the same Hindsight document ID
        updated = rec.model_copy(update={"content": "Updated content", "categories": ["arch"]})
        storage.update(updated)
        after_update = storage.get_record("rec-unicode-1")
        assert after_update is not None
        assert after_update.content == "Updated content"
        assert after_update.categories == ["arch"]
        assert storage.count() == 1

    def test_root_scope_adds_no_scope_tag(self) -> None:
        """Verify root scope '/' emits no crewai:scope:* tag."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        storage.save([MemoryRecord(id="root-1", content="Root fact", scope="/")])
        assert fake.banks["test-bank"].documents["root-1"].tags == []

    def test_foreign_vector_and_blank_or_empty_search_guards(self) -> None:
        """Verify foreign vectors fail while empty/blank queries and non-positive limits short-circuit."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        storage.save([MemoryRecord(id="r1", content="hello")])

        with pytest.raises(HindsightError, match="HindsightTextEncoder"):
            storage.search([0.1, 0.2, 0.3, 0.4])

        recall_calls_before = sum(1 for name, _ in fake.operations if name == "recall")
        assert storage.search([]) == []
        assert storage.search(_enc("   \t\n  ")) == []
        assert storage.search(_enc("hello"), limit=0) == []
        assert storage.search(_enc("hello"), limit=-3) == []
        recall_calls_after = sum(1 for name, _ in fake.operations if name == "recall")
        assert recall_calls_after == recall_calls_before

    def test_scope_prefix_boundary_never_matches_sibling_prefix(self) -> None:
        """Verify /a never matches /ab or /A across search, counts, listings, and reset."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        storage.save(
            [
                MemoryRecord(id="in-a", content="alpha item", scope="/a", categories=["c1"]),
                MemoryRecord(id="in-a-sub", content="alpha child", scope="/a/sub", categories=["c2"]),
                MemoryRecord(id="in-ab", content="sibling ab", scope="/ab", categories=["c3"]),
                MemoryRecord(id="in-ab-sub", content="sibling ab child", scope="/ab/sub", categories=["c3"]),
                MemoryRecord(id="in-upper", content="upper case A", scope="/A/upper", categories=["c4"]),
            ]
        )

        # search
        hits = storage.search(_enc("alpha sibling"), scope_prefix="/a")
        assert {rec.id for rec, _ in hits} == {"in-a", "in-a-sub"}

        # count, list_categories, get_scope_info, list_records
        assert storage.count("/a") == 2
        assert storage.list_categories("/a") == {"c1": 1, "c2": 1}
        info = storage.get_scope_info("/a")
        assert info.path == "/a"
        assert info.record_count == 2
        assert info.categories == ["c1", "c2"]
        assert info.child_scopes == ["/a/sub"]
        assert {r.id for r in storage.list_records(scope_prefix="/a")} == {"in-a", "in-a-sub"}

        # list_scopes uses list_tags (case-insensitive on server) and filters exact case + boundary client-side
        assert storage.list_scopes("/a") == ["/a/sub"]
        assert storage.list_scopes("/") == ["/A", "/a", "/ab"]
        assert any(name == "list_tags" for name, _ in fake.operations)

        # reset("/a") deletes only /a and /a/sub, leaving /ab, /ab/sub, /A/upper intact
        storage.reset("/a")
        assert {r.id for r in storage.list_records()} == {"in-ab", "in-ab-sub", "in-upper"}

    def test_search_tag_modes_plain_vs_tag_groups_with_categories_and_recall_tags(self) -> None:
        """Verify unscoped search uses plain tags while scoped/categorized search uses strict tag_groups."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake, recall_tags=["tenant:acme"], recall_tags_match="any")
        storage.save(
            [
                MemoryRecord(
                    id="tagged-1",
                    content="Rust memory safety",
                    scope="/eng",
                    categories=["lang"],
                ),
                MemoryRecord(
                    id="wrong-cat",
                    content="Rust build times",
                    scope="/eng",
                    categories=["ops"],
                ),
            ]
        )
        # Also add configured recall tag to tagged-1 and inject an older untagged legacy fact.
        fake.banks["test-bank"].facts[0].tags.append("tenant:acme")
        fake.banks["test-bank"].facts[1].tags.append("tenant:acme")
        fake.inject_facts(
            "test-bank",
            [
                StoredFact(
                    id="legacy-untagged-fact",
                    text="Rust legacy untagged note",
                    document_id="legacy-untagged-doc",
                    metadata=None,
                    tags=[],
                )
            ],
        )

        # 1) No scope (None or "/") and no categories -> plain tags / tags_match="any", so untagged stays visible
        unscoped = storage.search(_enc("Rust"))
        unscoped_ids = [rec.id for rec, _ in unscoped]
        assert "tagged-1" in unscoped_ids
        assert "legacy-untagged-doc" in unscoped_ids

        last_recall = [kw for name, kw in fake.operations if name == "recall"][-1]
        assert last_recall["tags"] == ["tenant:acme"]
        assert last_recall["tags_match"] == "any"
        assert last_recall["tag_groups"] is None

        # 2) Scope + categories + configured recall_tags -> strict tag_groups (exclusive with tags)
        scoped = storage.search(_enc("Rust"), scope_prefix="/eng", categories=["lang", "ml"])
        assert [rec.id for rec, _ in scoped] == ["tagged-1"]

        scoped_recall = [kw for name, kw in fake.operations if name == "recall"][-1]
        assert scoped_recall["tags"] is None
        assert scoped_recall["tag_groups"] == [
            {"tags": ["crewai:scope:/eng"], "match": "all_strict"},
            {"tags": ["crewai:category:lang", "crewai:category:ml"], "match": "any_strict"},
            {"tags": ["tenant:acme"], "match": "any_strict"},
        ]

    def test_search_merges_facts_per_document_and_scores_by_rank(self) -> None:
        """Verify facts merge by document_id and scores fall evenly from 0.8 with the rank."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        fake.create_bank("test-bank")
        fake.inject_facts(
            "test-bank",
            [
                StoredFact(
                    id="f1",
                    document_id="doc-alpha",
                    text="Alpha fact one",
                    metadata={"crewai_scope": "/s"},
                    tags=["crewai:scope:/s"],
                ),
                StoredFact(
                    id="f2",
                    document_id="doc-beta",
                    text="Beta fact",
                    metadata={"crewai_scope": "/s"},
                    tags=["crewai:scope:/s"],
                ),
                StoredFact(
                    id="f3",
                    document_id="doc-alpha",
                    text="Alpha fact two",
                    metadata={"crewai_scope": "/s"},
                    tags=["crewai:scope:/s"],
                ),
                StoredFact(
                    id="f4",
                    document_id="doc-gamma",
                    text="Gamma fact",
                    metadata=None,
                    tags=["crewai:scope:/s"],
                ),
            ],
        )

        # Query with no word overlap preserves fake's rank order: doc-alpha (rank 0), doc-beta (rank 1), doc-gamma (rank 2)
        results = storage.search(_enc("zzzz"), scope_prefix="/s", limit=10)
        assert [rec.id for rec, _ in results] == ["doc-alpha", "doc-beta", "doc-gamma"]
        assert results[0][0].content == "Alpha fact one\nAlpha fact two"

        scores = [score for _, score in results]
        assert scores == pytest.approx([0.8, 0.8 * 2 / 3, 0.8 / 3])

        filtered = storage.search(_enc("zzzz"), scope_prefix="/s", min_score=0.5)
        assert [rec.id for rec, _ in filtered] == ["doc-alpha", "doc-beta"]

    @pytest.mark.parametrize("matches", [1, 6, 50])
    def test_scores_stay_below_crewai_consolidation_threshold(self, matches: int) -> None:
        """Verify no number of matches lifts a rank score to CrewAI's default similarity threshold."""
        storage = self._make_storage(FakeHindsightClient())
        storage.save([MemoryRecord(id=f"r{i}", content=f"Note {i}", scope="/s") for i in range(matches)])

        scores = [score for _, score in storage.search(_enc("zzzz"), limit=matches)]

        assert len(scores) == matches
        assert scores == sorted(set(scores), reverse=True)
        assert max(scores) < MemoryConfig().consolidation_threshold
        assert min(scores) > 0.0

    def test_search_returns_only_records_the_other_operations_can_find(self) -> None:
        """Verify observations and facts without a document never surface as records."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        storage.save([MemoryRecord(id="doc-1", content="Launch date is November 12", scope="/s")])
        tags = ["crewai:scope:/s"]
        fake.banks["test-bank"].facts[:0] = [
            StoredFact(id="obs-1", fact_type="observation", text="Launch date is in November", tags=tags),
            StoredFact(id="loose-1", fact_type="world", text="Launch date is fixed", tags=tags),
        ]

        hits = storage.search(_enc("launch date"), limit=1)

        assert [record.id for record, _ in hits] == ["doc-1"]
        assert storage.get_record("doc-1") is not None
        recall = [kwargs for op, kwargs in fake.operations if op == "recall"][-1]
        assert recall["types"] == ["world", "experience"]

    def test_failed_bank_creation_is_tried_again_on_the_next_save(self) -> None:
        """Verify the mission still reaches the bank after a first create_bank failure."""
        fake = FakeHindsightClient()
        fake.set_failure("create_bank")
        storage = self._make_storage(fake, mission="Track decisions")
        storage.save([MemoryRecord(id="a", content="First", scope="/s")])
        assert fake.banks["test-bank"].mission is None

        fake.clear_failures()
        storage.save([MemoryRecord(id="b", content="Second", scope="/s")])
        assert fake.banks["test-bank"].mission == "Track decisions"

        creations = len([op for op, _ in fake.operations if op == "create_bank"])
        storage.save([MemoryRecord(id="c", content="Third", scope="/s")])
        assert len([op for op, _ in fake.operations if op == "create_bank"]) == creations

    def test_deleting_a_large_bank_outlasts_the_single_call_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Verify a slow delete finishes and reports its count instead of failing while it goes on."""
        monkeypatch.setattr(_compat, "_CALL_TIMEOUT_SECONDS", 0.2)
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        for batch in ("sync", "async"):
            storage.save([MemoryRecord(id=f"{batch}-{i}", content=f"Note {i}", scope="/s") for i in range(5)])
            fake.delete_delay_seconds = 0.08

            deleted = storage.delete() if batch == "sync" else asyncio.run(storage.adelete())

            assert deleted == 5
            assert fake.banks["test-bank"].documents == {}

        bounded = [kwargs for op, kwargs in fake.operations if op in ("delete_document", "list_documents")]
        assert {kwargs["request_timeout"] for kwargs in bounded} == {30.0}

    def test_slow_save_and_reset_outlast_the_single_call_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Verify a slow save or bank reset ends normally instead of failing while the server goes on."""
        monkeypatch.setattr(_compat, "_CALL_TIMEOUT_SECONDS", 0.1)
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        fake.worker_delay_seconds = 0.3
        fake.delete_delay_seconds = 0.3

        storage.save([MemoryRecord(id="sync", content="First", scope="/s")])
        asyncio.run(storage.asave([MemoryRecord(id="async", content="Second", scope="/s")]))
        assert set(fake.banks["test-bank"].documents) == {"sync", "async"}

        storage.reset()
        assert "test-bank" not in fake.banks

    def test_only_retain_and_bank_delete_use_the_long_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Verify saves and bank deletes get 300 seconds per request, all else 30, and clients are reused."""
        fake = FakeHindsightClient()
        created: list[float] = []
        long_calls: list[tuple[str, float]] = []

        class _Client:
            def __init__(self, *, timeout: float, **_: object) -> None:
                created.append(timeout)
                self._timeout = timeout

            def __getattr__(self, name: str) -> Any:
                if name in ("retain_batch", "delete_bank"):
                    long_calls.append((name, self._timeout))
                return getattr(fake, name)

        monkeypatch.setattr("hindsight_client.Hindsight", _Client)
        storage = HindsightStorage(bank_id="test-bank")
        # Called directly, not through save(): clients are kept per thread, and this is one thread.
        for _ in range(2):
            storage._save_in_worker([MemoryRecord(id="a", content="First", scope="/s")])
        storage._reset_bank_in_worker()

        assert long_calls == [("retain_batch", 300.0), ("retain_batch", 300.0), ("delete_bank", 300.0)]
        assert sorted(created) == [30.0, 300.0]

    def test_a_call_that_timed_out_in_the_queue_never_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Verify a queued call is dropped once its caller got the timeout."""
        monkeypatch.setattr(_compat, "_CALL_TIMEOUT_SECONDS", 0.1)
        release = threading.Event()
        workers = _compat._thread_pool._max_workers
        blockers = [_compat._thread_pool.submit(release.wait, 10) for _ in range(workers)]
        ran: list[str] = []
        try:
            with pytest.raises(TimeoutError):
                _compat.call_sync(ran.append, "sync")
            with pytest.raises(TimeoutError):
                asyncio.run(_compat.call_async(ran.append, "async"))
        finally:
            release.set()
        for blocker in blockers:
            blocker.result(timeout=10)
        # Every worker is free again: a call that was still queued would run before these.
        for _ in range(workers):
            _compat.call_sync(lambda: None)
        assert ran == []

    @pytest.mark.parametrize(
        "read",
        [
            lambda storage: storage.search(_enc("anything")),
            lambda storage: storage.get_record("a"),
            lambda storage: storage.list_records(),
            lambda storage: storage.get_scope_info("/"),
            lambda storage: storage.list_scopes("/"),
            lambda storage: storage.list_categories(),
            lambda storage: storage.count(),
        ],
        ids=["search", "get_record", "list_records", "get_scope_info", "list_scopes", "list_categories", "count"],
    )
    def test_waiting_saves_do_not_hold_up_a_read(self, read: Callable[[HindsightStorage], object]) -> None:
        """Verify every read answers while more saves wait for the server than there are workers."""
        storage = self._make_storage(FakeHindsightClient())
        with saves_waiting_for_the_server() as gave_up:
            read(storage)
            assert not gave_up.is_set()

    def test_error_message_names_a_timeout(self) -> None:
        """Verify an exception without text still tells the caller what went wrong."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        fake.set_failure("retain_batch", TimeoutError())
        with pytest.raises(HindsightError, match="Failed to store memory records: TimeoutError$"):
            storage.save([MemoryRecord(id="a", content="First")])

    def test_records_without_stored_text_are_refused(self) -> None:
        """Verify a server that keeps no document texts gives an error, not an empty record."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        storage.save([MemoryRecord(id="a", content="First", scope="/s")])
        fake.banks["test-bank"].documents["a"].original_text = None

        with pytest.raises(HindsightError, match="Record a has no text"):
            storage.get_record("a")
        with pytest.raises(HindsightError, match="Record a has no text"):
            storage.list_records()
        assert storage.count() == 1

    def test_privacy_round_trip_from_metadata_and_from_tags_only(self) -> None:
        """Verify private/source fields rebuild from either metadata or privacy tags."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        private_rec = MemoryRecord(
            id="priv-doc",
            content="Secret launch date is November 12",
            scope="/exec",
            categories=["launch"],
            source="agent-ceo",
            private=True,
        )
        storage.save([private_rec])

        doc = fake.banks["test-bank"].documents["priv-doc"]
        assert "crewai:private" in doc.tags
        assert "crewai:source:agent-ceo" in doc.tags
        assert doc.observation_scopes == "combined"

        loaded = storage.get_record("priv-doc")
        assert loaded is not None
        assert loaded.private is True
        assert loaded.source == "agent-ceo"

        # A fact may carry only the scope/privacy tags and no metadata.
        fake.banks["test-bank"].facts = [
            StoredFact(
                id="tag-only",
                document_id="priv-doc",
                text="Secret launch date is November 12",
                metadata=None,
                tags=["crewai:scope:/exec", "crewai:private", "crewai:source:agent-ceo"],
            )
        ]
        hits = storage.search(_enc("launch date"), scope_prefix="/exec")
        assert len(hits) == 1
        rebuilt, _ = hits[0]
        assert rebuilt.private is True
        assert rebuilt.source == "agent-ceo"
        assert rebuilt.scope == "/exec"

    def test_metadata_filter_in_search_and_delete(self) -> None:
        """Verify client-side metadata equality in search and multi-criteria delete."""
        storage = self._make_storage(FakeHindsightClient())
        t_old = datetime(2025, 1, 1, 12, 0, 0)
        t_new = datetime(2026, 6, 1, 12, 0, 0)
        storage.save(
            [
                MemoryRecord(
                    id="m1",
                    content="Project mercury report",
                    scope="/proj",
                    categories=["rep"],
                    metadata={"tier": 1, "env": "prod"},
                    created_at=t_old,
                ),
                MemoryRecord(
                    id="m2",
                    content="Project mercury draft",
                    scope="/proj",
                    categories=["rep"],
                    metadata={"tier": 2, "env": "prod"},
                    created_at=t_old,
                ),
                MemoryRecord(
                    id="m3",
                    content="Project mercury recent",
                    scope="/proj",
                    categories=["rep"],
                    metadata={"tier": 1, "env": "prod"},
                    created_at=t_new,
                ),
            ]
        )

        found = storage.search(_enc("mercury"), metadata_filter={"tier": 1, "env": "prod"})
        assert {rec.id for rec, _ in found} == {"m1", "m3"}

        # Combined delete: record_ids + scope_prefix + categories + older_than + metadata_filter (ALL must hold)
        deleted = storage.delete(
            scope_prefix="/proj",
            categories=["rep"],
            record_ids=["m1", "m2", "m3", "nonexistent"],
            older_than=datetime(2026, 1, 1, 0, 0, 0),
            metadata_filter={"tier": 1},
        )
        assert deleted == 1
        assert {r.id for r in storage.list_records()} == {"m2", "m3"}

    def test_paging_past_one_page_and_collect_before_delete(self) -> None:
        """Verify multi-page listing, bounded get_document concurrency, and collect-before-delete."""
        # 135 records spans 2 pages at _PAGE_SIZE=100 (or 5 pages with max_page_size=30).
        fake = FakeHindsightClient(max_page_size=30)
        storage = self._make_storage(fake)
        base_time = datetime(2026, 1, 1, 0, 0, 0)
        records = [
            MemoryRecord(
                id=f"doc-{i:03d}",
                content=f"Paged memory content {i}",
                scope=f"/team/sub-{i % 5}",
                categories=[f"cat-{i % 3}"],
                created_at=base_time + timedelta(minutes=i),
            )
            for i in range(135)
        ]
        storage.save(records)
        storage.save([MemoryRecord(id="outside", content="Other", scope="/team-other", categories=["cat-x"])])

        assert storage.count("/team") == 135
        cat_counts = storage.list_categories("/team")
        assert cat_counts == {"cat-0": 45, "cat-1": 45, "cat-2": 45}

        scope_info = storage.get_scope_info("/team")
        assert scope_info.record_count == 135
        assert scope_info.oldest_record == base_time
        assert scope_info.newest_record == base_time + timedelta(minutes=134)
        assert scope_info.child_scopes == [f"/team/sub-{k}" for k in range(5)]

        # list_records orders newest first and caps concurrency
        fake.get_delay_seconds = 0.005
        fake.max_concurrent_gets = 0
        listed = storage.list_records(scope_prefix="/team", limit=25, offset=10)
        assert [r.id for r in listed] == [f"doc-{134 - (10 + k):03d}" for k in range(25)]
        assert 1 <= fake.max_concurrent_gets <= 8
        fake.get_delay_seconds = 0.0

        # list_scopes paging when > 30 distinct child scope tags exist
        many_scopes = [
            MemoryRecord(id=f"sc-{i:02d}", content="scope child", scope=f"/many/s-{i:02d}") for i in range(35)
        ]
        storage.save(many_scopes)
        assert len(storage.list_scopes("/many")) == 35

        # Filtered delete across multiple pages collects all IDs BEFORE issuing the first delete_document
        fake.operations.clear()
        removed = storage.delete(scope_prefix="/team")
        assert removed == 135
        op_names = [name for name, _ in fake.operations]
        last_list_idx = max(i for i, name in enumerate(op_names) if name == "list_documents")
        first_delete_idx = min(i for i, name in enumerate(op_names) if name == "delete_document")
        assert last_list_idx < first_delete_idx
        assert storage.count("/team") == 0
        assert storage.get_record("outside") is not None

    def test_delete_by_ids_404_and_no_criteria_deletes_all_like_lancedb(self) -> None:
        """Verify 404 counts 0 on ID delete and no-criteria delete clears all records like LanceDB."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        storage.save(
            [
                MemoryRecord(id="d1", content="one"),
                MemoryRecord(id="d2", content="two"),
                MemoryRecord(id="d3", content="three"),
            ]
        )

        # 404 counts as 0 deleted
        assert storage.delete(record_ids=["d1", "missing-id", "d1"]) == 1
        assert storage.get_record("missing-id") is None
        assert storage.delete(record_ids=[]) == 0

        # delete() with no criteria deletes all remaining records and keeps the bank alive
        assert storage.delete() == 2
        assert storage.count() == 0
        assert "test-bank" in fake.banks

    def test_a_deep_copy_is_the_same_storage(self) -> None:
        """Verify the locks and clients of a storage do not stop CrewAI from copying a memory."""
        storage = self._make_storage(FakeHindsightClient())
        assert copy.deepcopy({"storage": storage})["storage"] is storage

    def test_uncreated_bank_reads_and_reset_semantics(self) -> None:
        """Verify mission recreation on reset and 404 tolerance on uncreated banks."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake, mission="Keep engineering decisions")
        assert fake.banks["test-bank"].mission == "Keep engineering decisions"

        storage.save([MemoryRecord(id="x1", content="decision")])
        storage.reset()
        # Bank was deleted and recreated with its mission
        assert "test-bank" in fake.banks
        assert fake.banks["test-bank"].mission == "Keep engineering decisions"
        assert storage.count() == 0

        # Without mission, the bank stays uncreated; reads and reset handle 404 cleanly
        plain_fake = FakeHindsightClient()
        plain = self._make_storage(plain_fake)
        assert plain.get_record("any") is None
        assert plain.count() == 0
        assert plain.list_records() == []
        assert plain.list_scopes() == []
        assert plain.list_categories() == {}
        assert plain.search(_enc("anything")) == []
        plain_fake.set_failure("delete_bank", not_found("Bank 'test-bank' not found"))
        plain.reset()

    @pytest.mark.parametrize(
        "body",
        ['{"detail": "Not Found"}', "<html>404 page not found", '["x not found"]', '{"detail": null}', "", None],
        ids=["unknown-path", "not-json", "not-an-object", "no-detail", "empty", "no-body"],
    )
    def test_a_404_that_names_nothing_is_an_error(self, body: str | None) -> None:
        """Verify a wrong base URL does not look like an empty bank or a finished reset."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        operations: list[tuple[str, Callable[[], Any]]] = [
            ("list_documents", storage.count),
            ("list_documents", storage.list_records),
            ("list_documents", storage.delete),
            ("list_tags", storage.list_scopes),
            ("get_document", lambda: storage.get_record("x1")),
            ("recall", lambda: storage.search(_enc("anything"))),
            ("delete_bank", storage.reset),
        ]
        for operation, call in operations:
            fake.set_failure(operation, NotFoundException(status=404, reason="Not Found", body=body))
            with pytest.raises(HindsightError):
                call()

    def test_failed_bank_reset_raises_and_keeps_memories(self) -> None:
        """Verify a bank delete that fails is reported, since the memories are still there."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        storage.save([MemoryRecord(id="kept", content="still here")])
        boom = ServiceException(status=503, reason="Service Unavailable")
        fake.set_failure("delete_bank", boom)

        for scope in (None, "/"):
            with pytest.raises(HindsightError) as exc_info:
                storage.reset(scope)
            assert exc_info.value.__cause__ is boom
        assert storage.count() == 1

    def test_a_delete_that_fails_halfway_says_how_far_it_got(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Verify the error of a half-done delete names what is gone, since that cannot be undone."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        storage.save([MemoryRecord(id=f"r{i}", content=f"text {i}") for i in range(3)])
        delete_document = fake.documents.delete_document

        async def fail_after_the_first(*args: Any, **kwargs: Any) -> Any:
            """Delete one document, then answer every further request with a server error."""
            if len(fake.banks["test-bank"].documents) < 3:
                raise ServiceException(status=503, reason="Service Unavailable")
            return await delete_document(*args, **kwargs)

        monkeypatch.setattr(fake.documents, "delete_document", fail_after_the_first)
        with pytest.raises(HindsightError, match="after 1 of 3 were deleted"):
            storage.delete()
        assert storage.count() == 2

    def test_api_failures_raise_hindsight_error_with_cause(self) -> None:
        """Verify non-404 API failures raise HindsightError with __cause__ on every operation."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)
        storage.save([MemoryRecord(id="ok-1", content="existing", scope="/s")])

        boom = ServiceException(status=503, reason="Service Unavailable")

        fake.set_failure("retain_batch", boom)
        with pytest.raises(HindsightError) as exc_info:
            storage.save([MemoryRecord(id="fail-1", content="x")])
        assert exc_info.value.__cause__ is boom
        fake.clear_failures()

        fake.set_failure("recall", boom)
        with pytest.raises(HindsightError) as exc_info:
            storage.search(_enc("existing"))
        assert exc_info.value.__cause__ is boom
        fake.clear_failures()

        fake.set_failure("get_document", boom)
        with pytest.raises(HindsightError) as exc_info:
            storage.get_record("ok-1")
        assert exc_info.value.__cause__ is boom
        fake.clear_failures()

        fake.set_failure("list_documents", boom)
        for call in (
            lambda: storage.count(),
            lambda: storage.list_categories(),
            lambda: storage.get_scope_info("/s"),
            lambda: storage.list_records(),
            lambda: storage.delete(scope_prefix="/s"),
            lambda: storage.reset("/s"),
        ):
            with pytest.raises(HindsightError) as exc_info:
                call()
            assert exc_info.value.__cause__ is boom
        fake.clear_failures()

        fake.set_failure("delete_document", boom)
        with pytest.raises(HindsightError) as exc_info:
            storage.delete(record_ids=["ok-1"])
        assert exc_info.value.__cause__ is boom
        fake.clear_failures()

        fake.set_failure("list_tags", boom)
        with pytest.raises(HindsightError) as exc_info:
            storage.list_scopes("/")
        assert exc_info.value.__cause__ is boom
        fake.clear_failures()

    def test_aware_timestamps_round_trip_as_naive_utc(self) -> None:
        """Verify timezone-aware timestamps round-trip as naive UTC datetimes."""
        storage = self._make_storage(FakeHindsightClient())
        tz_plus_2 = timezone(timedelta(hours=2))
        created_local = datetime(2026, 8, 15, 14, 0, 0, tzinfo=tz_plus_2)
        accessed_local = datetime(2026, 8, 15, 15, 30, 0, tzinfo=tz_plus_2)

        storage.save(
            [
                MemoryRecord(
                    id="tz-1",
                    content="Timezone test",
                    scope="/tz",
                    created_at=created_local,
                    last_accessed=accessed_local,
                )
            ]
        )

        rec = storage.get_record("tz-1")
        assert rec is not None
        assert rec.created_at.tzinfo is None
        assert rec.last_accessed.tzinfo is None
        assert rec.created_at == datetime(2026, 8, 15, 12, 0, 0)
        assert rec.last_accessed == datetime(2026, 8, 15, 13, 30, 0)
        # CrewAI subtracts created_at from naive datetime.utcnow()
        _ = (datetime.utcnow() - rec.created_at).total_seconds()

        search_rec, _ = storage.search(_enc("Timezone"), scope_prefix="/tz")[0]
        assert search_rec.created_at.tzinfo is None
        assert search_rec.created_at == datetime(2026, 8, 15, 12, 0, 0)

        info = storage.get_scope_info("/tz")
        assert info.oldest_record is not None and info.oldest_record.tzinfo is None

    def test_sync_and_nonblocking_async_calls_inside_running_event_loop(self) -> None:
        """Verify sync calls work inside an active loop and async calls do not block it."""
        fake = FakeHindsightClient()
        storage = self._make_storage(fake)

        async def _exercise() -> None:
            # Sync methods work safely even when called inside a running asyncio event loop.
            storage.save([MemoryRecord(id="sync-in-loop", content="Sync inside loop", scope="/loop")])
            got = storage.get_record("sync-in-loop")
            assert got is not None and got.content == "Sync inside loop"
            assert len(storage.search(_enc("Sync inside loop"), scope_prefix="/loop")) == 1

            # Async methods do not block the caller's event loop while waiting on the worker thread.
            fake.worker_delay_seconds = 0.06
            ticks = 0
            done = False

            async def _ticker() -> None:
                nonlocal ticks
                while not done:
                    await asyncio.sleep(0.01)
                    ticks += 1

            ticker_task = asyncio.create_task(_ticker())
            try:
                await storage.asave([MemoryRecord(id="async-1", content="Async record", scope="/loop")])
                hits = await storage.asearch(_enc("Async record"), scope_prefix="/loop")
                assert any(r.id == "async-1" for r, _ in hits)
                deleted = await storage.adelete(record_ids=["async-1"])
                assert deleted == 1
            finally:
                done = True
                fake.worker_delay_seconds = 0.0
                await ticker_task

            assert ticks >= 3

        asyncio.run(_exercise())
