"""Test configuration and fake Hindsight client for hindsight-crewai tests."""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

# Configure CrewAI runtime flags before importing `crewai` in test modules so
# import-time listener initialization stays offline and inside a writable temp dir.
_CREWAI_TEST_STORAGE_DIR = tempfile.mkdtemp(prefix="hindsight-crewai-test-")
atexit.register(shutil.rmtree, _CREWAI_TEST_STORAGE_DIR, True)

os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")
os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("CREWAI_STORAGE_DIR", _CREWAI_TEST_STORAGE_DIR)

import crewai_core.auth.token as _crewai_token  # noqa: E402


def _disabled_auth_token(*, refresh: bool = True) -> str:
    """Prevent CrewAI's import-time trace batch manager from touching user token storage."""
    raise _crewai_token.AuthError("disabled in unit tests")


_crewai_token.get_auth_token = _disabled_auth_token

from hindsight_client_api.exceptions import (  # noqa: E402
    BadRequestException,
    NotFoundException,
    ServiceException,
)
from hindsight_client_api.models.bank_profile_response import BankProfileResponse  # noqa: E402
from hindsight_client_api.models.delete_document_response import DeleteDocumentResponse  # noqa: E402
from hindsight_client_api.models.document_list_item import DocumentListItem  # noqa: E402
from hindsight_client_api.models.document_response import DocumentResponse  # noqa: E402
from hindsight_client_api.models.list_documents_response import ListDocumentsResponse  # noqa: E402
from hindsight_client_api.models.list_tags_response import ListTagsResponse  # noqa: E402
from hindsight_client_api.models.recall_request import RecallRequest  # noqa: E402
from hindsight_client_api.models.recall_response import RecallResponse  # noqa: E402
from hindsight_client_api.models.recall_result import RecallResult  # noqa: E402
from hindsight_client_api.models.retain_response import RetainResponse  # noqa: E402
from hindsight_client_api.models.tag_item import TagItem  # noqa: E402

from hindsight_crewai import _compat  # noqa: E402


def not_found(detail: str) -> NotFoundException:
    """Build the client error for a 404 whose ``detail`` is ``detail``, in the server's own format."""
    return NotFoundException(status=404, reason="Not Found", body=json.dumps({"detail": detail}))


@dataclass(frozen=True)
class TagGroup:
    """One entry of ``tag_groups``; the storage sends no nested groups."""

    tags: list[str]
    match: str


@dataclass(frozen=True)
class RetainItem:
    """One item of a ``retain_batch`` call; an unknown or missing key is a ``TypeError``."""

    content: str
    document_id: str
    timestamp: datetime
    context: str
    metadata: dict[str, str]
    tags: list[str]
    observation_scopes: str | None = None


@dataclass(frozen=True)
class RetainParams:
    """The retain arguments the server keeps with a document."""

    context: str
    metadata: dict[str, str]
    timestamp: str
    observation_scopes: str | None


@dataclass
class StoredDocument:
    """In-memory representation of a retained Hindsight document."""

    id: str
    bank_id: str
    original_text: str | None
    created_at: str
    updated_at: str
    tags: list[str]
    document_metadata: dict[str, str]
    retain_params: RetainParams
    observation_scopes: str | None = None


@dataclass
class StoredFact:
    """In-memory representation of a Hindsight memory unit / observation."""

    id: str
    text: str
    fact_type: str = "world"
    document_id: str | None = None
    context: str | None = None
    mentioned_at: str | None = None
    metadata: dict[str, str] | None = None
    tags: list[str] = field(default_factory=list)


@dataclass
class StoredBank:
    """In-memory Hindsight bank holding documents and extracted facts."""

    bank_id: str
    name: str
    mission: str | None = None
    documents: dict[str, StoredDocument] = field(default_factory=dict)
    facts: list[StoredFact] = field(default_factory=list)


def _match_tags_leaf(item_tags: list[str], filter_tags: list[str], match_mode: str) -> bool:
    """Evaluate Hindsight's tag leaf semantics (including untagged handling)."""
    tag_set = set(item_tags)
    wanted = set(filter_tags)
    is_untagged = len(tag_set) == 0

    if match_mode == "exact":
        return tag_set == wanted
    if match_mode == "any":
        return is_untagged or bool(tag_set & wanted)
    if match_mode == "all":
        return is_untagged or wanted.issubset(tag_set)
    if match_mode == "any_strict":
        return not is_untagged and bool(tag_set & wanted)
    if match_mode == "all_strict":
        return not is_untagged and wanted.issubset(tag_set)
    raise ValueError(f"Unsupported tags_match mode: {match_mode}")


def _wildcard_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile Hindsight's case-insensitive ``*`` tag wildcard pattern."""
    parts = [re.escape(part) for part in pattern.split("*")]
    return re.compile("^" + ".*".join(parts) + "$", re.IGNORECASE)


class FakeDocumentsApi:
    """Async ``client.documents`` double backed by ``FakeHindsightClient``."""

    def __init__(self, root: FakeHindsightClient) -> None:
        """Bind to the parent ``FakeHindsightClient``."""
        self._root = root

    async def get_document(self, bank_id: str, document_id: str, *, _request_timeout: float) -> DocumentResponse:
        """Return ``DocumentResponse`` or raise ``NotFoundException`` (404)."""
        self._root._record_op(
            "get_document", bank_id=bank_id, document_id=document_id, request_timeout=_request_timeout
        )
        self._root._maybe_fail("get_document")

        with self._root._lock:
            self._root._in_flight_gets += 1
            self._root.max_concurrent_gets = max(self._root.max_concurrent_gets, self._root._in_flight_gets)

        try:
            if self._root.get_delay_seconds > 0:
                await asyncio.sleep(self._root.get_delay_seconds)
            with self._root._lock:
                bank = self._root.banks.get(bank_id)
                if bank is None or document_id not in bank.documents:
                    raise not_found("Document not found")
                doc = bank.documents[document_id]
                unit_count = sum(1 for f in bank.facts if f.document_id == document_id)
                return DocumentResponse(
                    id=doc.id,
                    bank_id=doc.bank_id,
                    original_text=doc.original_text,
                    content_hash=None,
                    created_at=doc.created_at,
                    updated_at=doc.updated_at,
                    memory_unit_count=unit_count,
                    tags=list(doc.tags),
                    document_metadata=dict(doc.document_metadata),
                    retain_params=asdict(doc.retain_params),
                )
        finally:
            with self._root._lock:
                self._root._in_flight_gets -= 1

    async def delete_document(
        self, bank_id: str, document_id: str, *, _request_timeout: float
    ) -> DeleteDocumentResponse:
        """Delete a document and its extracted facts, or raise 404 if missing."""
        self._root._record_op(
            "delete_document", bank_id=bank_id, document_id=document_id, request_timeout=_request_timeout
        )
        self._root._maybe_fail("delete_document")
        if self._root.delete_delay_seconds > 0:
            await asyncio.sleep(self._root.delete_delay_seconds)

        with self._root._lock:
            bank = self._root.banks.get(bank_id)
            if bank is None or document_id not in bank.documents:
                raise not_found("Document not found")
            del bank.documents[document_id]
            before = len(bank.facts)
            bank.facts = [f for f in bank.facts if f.document_id != document_id]
            removed = before - len(bank.facts)
            return DeleteDocumentResponse(
                success=True,
                message="Deleted",
                document_id=document_id,
                memory_units_deleted=removed,
            )

    async def list_documents(
        self,
        bank_id: str,
        q: str | None = None,
        tags: list[str] | None = None,
        tags_match: str | None = None,
        time_field: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
        *,
        _request_timeout: float,
    ) -> ListDocumentsResponse:
        """Page documents in ``bank_id`` with tag filtering, raising 404 if bank is missing."""
        self._root._record_op(
            "list_documents",
            bank_id=bank_id,
            tags=tags,
            tags_match=tags_match,
            limit=limit,
            offset=offset,
            request_timeout=_request_timeout,
        )
        self._root._maybe_fail("list_documents")

        with self._root._lock:
            bank = self._root.banks.get(bank_id)
            if bank is None:
                raise not_found(f"Bank '{bank_id}' not found")

            docs = list(bank.documents.values())
            docs.sort(key=lambda d: d.updated_at, reverse=True)
            if tags:
                mode = tags_match or "any_strict"
                docs = [d for d in docs if _match_tags_leaf(d.tags, tags, mode)]

            effective_limit = self._root.max_page_size if limit is None else min(limit, self._root.max_page_size)
            effective_offset = offset or 0
            sliced = docs[effective_offset : effective_offset + effective_limit]

            items = [
                DocumentListItem(
                    id=d.id,
                    bank_id=d.bank_id,
                    created_at=d.created_at,
                    updated_at=d.updated_at,
                    text_length=len(d.original_text or ""),
                    memory_unit_count=sum(1 for f in bank.facts if f.document_id == d.id),
                    document_metadata=dict(d.document_metadata),
                    retain_params=asdict(d.retain_params),
                    tags=list(d.tags),
                )
                for d in sliced
            ]
            return ListDocumentsResponse(
                items=items,
                total=len(docs),
                limit=effective_limit,
                offset=effective_offset,
            )


class FakeMemoryApi:
    """Async ``client.memory`` double backed by ``FakeHindsightClient``."""

    def __init__(self, root: FakeHindsightClient) -> None:
        """Bind to the parent ``FakeHindsightClient``."""
        self._root = root

    async def list_tags(
        self,
        bank_id: str,
        q: str | None = None,
        source: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
        *,
        _request_timeout: float,
    ) -> ListTagsResponse:
        """List tags across memory units using case-insensitive wildcard matching (like Hindsight)."""
        self._root._record_op(
            "list_tags", bank_id=bank_id, q=q, limit=limit, offset=offset, request_timeout=_request_timeout
        )
        self._root._maybe_fail("list_tags")

        with self._root._lock:
            bank = self._root.banks.get(bank_id)
            if bank is None:
                raise not_found(f"Bank '{bank_id}' not found")

            counts: dict[str, int] = {}
            for fact in bank.facts:
                for tag in fact.tags:
                    counts[tag] = counts.get(tag, 0) + 1

            pattern = _wildcard_to_regex(q) if q else None
            matched_tags = sorted(tag for tag in counts if pattern is None or pattern.match(tag))

            effective_limit = self._root.max_page_size if limit is None else min(limit, self._root.max_page_size)
            effective_offset = offset or 0
            page = matched_tags[effective_offset : effective_offset + effective_limit]

            return ListTagsResponse(
                items=[TagItem(tag=t, count=counts[t]) for t in page],
                total=len(matched_tags),
                limit=effective_limit,
                offset=effective_offset,
            )


class FakeHindsightClient:
    """Thread-safe in-memory double of ``hindsight_client.Hindsight`` using real OpenAPI models."""

    def __init__(self, max_page_size: int = 100) -> None:
        """Initialize empty bank state and operation log."""
        self._lock = threading.Lock()
        self.banks: dict[str, StoredBank] = {}
        self.operations: list[tuple[str, dict[str, Any]]] = []
        self.failures: dict[str, BaseException] = {}
        self.max_page_size = max_page_size
        self.get_delay_seconds: float = 0.0
        self.worker_delay_seconds: float = 0.0
        self.delete_delay_seconds: float = 0.0
        self._in_flight_gets = 0
        self.max_concurrent_gets = 0
        self._fact_counter = 0
        self.documents = FakeDocumentsApi(self)
        self.memory = FakeMemoryApi(self)

    def _record_op(self, op_name: str, **kwargs: Any) -> None:
        """Append an operation entry under lock."""
        with self._lock:
            self.operations.append((op_name, kwargs))

    def _maybe_fail(self, op_name: str) -> None:
        """Raise any configured failure for ``op_name``."""
        with self._lock:
            exc = self.failures.get(op_name)
        if exc is not None:
            raise exc

    def set_failure(self, op_name: str, exc: BaseException | None = None) -> None:
        """Configure ``op_name`` to raise ``exc`` (defaults to HTTP 500 ``ServiceException``)."""
        with self._lock:
            self.failures[op_name] = exc or ServiceException(status=500, reason="Internal Server Error")

    def clear_failures(self) -> None:
        """Remove all configured failures."""
        with self._lock:
            self.failures.clear()

    def create_bank(
        self,
        bank_id: str,
        name: str | None = None,
        mission: str | None = None,
        **_: Any,
    ) -> BankProfileResponse:
        """Create or update a bank synchronously."""
        self._record_op("create_bank", bank_id=bank_id, name=name, mission=mission)
        self._maybe_fail("create_bank")
        with self._lock:
            bank = self.banks.get(bank_id)
            if bank is None:
                bank = StoredBank(bank_id=bank_id, name=name or bank_id, mission=mission)
                self.banks[bank_id] = bank
            else:
                if name is not None:
                    bank.name = name
                if mission is not None:
                    bank.mission = mission
            return BankProfileResponse(
                bank_id=bank.bank_id,
                name=bank.name,
                disposition={"skepticism": 3, "literalism": 3, "empathy": 3},
                mission=bank.mission or "",
            )

    def delete_bank(self, bank_id: str) -> None:
        """Delete ``bank_id`` synchronously, raising 404 if absent."""
        self._record_op("delete_bank", bank_id=bank_id)
        self._maybe_fail("delete_bank")
        if self.delete_delay_seconds > 0:
            time.sleep(self.delete_delay_seconds)
        with self._lock:
            if bank_id not in self.banks:
                raise not_found(f"Bank '{bank_id}' not found")
            del self.banks[bank_id]

    def retain_batch(
        self,
        bank_id: str,
        items: list[dict[str, Any]],
        retain_async: bool = False,
    ) -> RetainResponse:
        """Store or replace documents and extracted facts synchronously."""
        if self.worker_delay_seconds > 0:
            time.sleep(self.worker_delay_seconds)
        self._record_op("retain_batch", bank_id=bank_id, items=items, retain_async=retain_async)
        self._maybe_fail("retain_batch")
        if retain_async:
            raise AssertionError("HindsightStorage.save must call retain_batch synchronously (retain_async=False)")

        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            bank = self.banks.setdefault(bank_id, StoredBank(bank_id=bank_id, name=bank_id))
            for item in (RetainItem(**raw) for raw in items):
                for mk, mv in item.metadata.items():
                    if not isinstance(mk, str) or not isinstance(mv, str):
                        raise TypeError(f"Hindsight metadata must be dict[str, str], got {mk!r}: {mv!r}")

                self._fact_counter += 1
                ts_iso = item.timestamp.isoformat()
                existing = bank.documents.get(item.document_id)
                bank.documents[item.document_id] = StoredDocument(
                    id=item.document_id,
                    bank_id=bank_id,
                    original_text=item.content,
                    created_at=existing.created_at if existing is not None else now_iso,
                    updated_at=now_iso,
                    tags=list(item.tags),
                    document_metadata=dict(item.metadata),
                    retain_params=RetainParams(
                        context=item.context,
                        metadata=dict(item.metadata),
                        timestamp=ts_iso,
                        observation_scopes=item.observation_scopes,
                    ),
                    observation_scopes=item.observation_scopes,
                )
                bank.facts = [f for f in bank.facts if f.document_id != item.document_id]
                bank.facts.append(
                    StoredFact(
                        id=f"fact-{self._fact_counter}",
                        text=item.content,
                        fact_type="world",
                        document_id=item.document_id,
                        context=item.context,
                        mentioned_at=ts_iso,
                        metadata=dict(item.metadata),
                        tags=list(item.tags),
                    )
                )
            return RetainResponse(
                success=True,
                bank_id=bank_id,
                items_count=len(items),
                var_async=False,
            )

    def inject_facts(self, bank_id: str, facts: list[StoredFact]) -> None:
        """Replace or append custom facts (multi-fact docs, untagged legacy facts, observations)."""
        with self._lock:
            bank = self.banks.setdefault(bank_id, StoredBank(bank_id=bank_id, name=bank_id))
            bank.facts.extend(facts)

    def recall(
        self,
        bank_id: str,
        query: str,
        types: list[str] | None = None,
        max_tokens: int = 4096,
        budget: str = "mid",
        tags: list[str] | None = None,
        tags_match: str = "any",
        tag_groups: list[dict[str, Any]] | None = None,
        **_: Any,
    ) -> RecallResponse:
        """Recall facts matching tag filters, validating ``tag_groups`` with the real SDK model."""
        if self.worker_delay_seconds > 0:
            time.sleep(self.worker_delay_seconds)
        self._record_op(
            "recall",
            bank_id=bank_id,
            query=query,
            types=types,
            budget=budget,
            max_tokens=max_tokens,
            tags=tags,
            tags_match=tags_match,
            tag_groups=tag_groups,
        )
        self._maybe_fail("recall")

        if tags and tag_groups is not None:
            raise BadRequestException(
                status=400,
                reason="'tags' and 'tag_groups' are mutually exclusive.",
            )
        if tag_groups is not None:
            # Validate through the request model: the generated class of one tag group
            # is renamed between client releases.
            RecallRequest.from_dict({"query": query, "tag_groups": tag_groups})

        with self._lock:
            bank = self.banks.get(bank_id)
            if bank is None:
                raise not_found(f"Bank '{bank_id}' not found")
            candidates = [f for f in bank.facts if types is None or f.fact_type in types]

        if tag_groups is not None:
            groups = [TagGroup(**group) for group in tag_groups]
            candidates = [f for f in candidates if all(_match_tags_leaf(f.tags, g.tags, g.match) for g in groups)]
        elif tags:
            candidates = [f for f in candidates if _match_tags_leaf(f.tags, tags, tags_match)]

        query_terms = {tok for tok in re.findall(r"\w+", query.lower()) if tok}
        if query_terms:
            scored_candidates: list[tuple[int, int, StoredFact]] = []
            for idx, fact in enumerate(candidates):
                fact_terms = set(re.findall(r"\w+", fact.text.lower()))
                overlap = len(query_terms & fact_terms)
                scored_candidates.append((overlap, -idx, fact))
            if any(overlap > 0 for overlap, _, _ in scored_candidates):
                scored_candidates.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
                candidates = [entry[2] for entry in scored_candidates if entry[0] > 0]

        return RecallResponse(
            results=[
                RecallResult(
                    id=f.id,
                    text=f.text,
                    type=f.fact_type,
                    context=f.context,
                    mentioned_at=f.mentioned_at,
                    document_id=f.document_id,
                    metadata=dict(f.metadata) if f.metadata is not None else None,
                    tags=list(f.tags) if f.tags else None,
                )
                for f in candidates
            ]
        )


def attach_fake_client(storage: Any, fake: FakeHindsightClient) -> Callable[[], FakeHindsightClient]:
    """Bind ``fake`` to ``storage`` across all worker threads and return the getter."""
    getter = lambda timeout=None: fake  # noqa: E731
    storage._get_client = getter
    return getter


@contextmanager
def saves_waiting_for_the_server() -> Iterator[threading.Event]:
    """Occupy every write worker, and one more place in the queue, until the block ends.

    The block starts once that is so. Starting the threads alone does not mean it: a read could
    then finish before the saves were in its way.

    The yielded event is set once a save gave up waiting: a caller that finds it set was held up.
    """
    release = threading.Event()
    gave_up = threading.Event()
    entered = threading.Semaphore(0)
    pool = _compat._write_thread_pool

    def _save() -> None:
        entered.release()
        # Set on the worker itself, before it takes the next call from the queue.
        if not release.wait(3):
            gave_up.set()

    saves = [
        threading.Thread(target=_compat.call_sync_write, args=(_save,), daemon=True)
        for _ in range(pool._max_workers + 1)
    ]
    for save in saves:
        save.start()
    try:
        for _ in range(pool._max_workers):
            assert entered.acquire(timeout=2), "a write worker did not start its save"
        deadline = time.monotonic() + 2
        while pool._work_queue.empty():
            assert time.monotonic() < deadline, "the extra save was not queued"
            time.sleep(0.001)
        yield gave_up
    finally:
        release.set()
        for save in saves:
            save.join(timeout=10)
