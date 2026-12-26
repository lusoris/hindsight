"""CrewAI StorageBackend powered by Hindsight.

Implements CrewAI's unified memory ``StorageBackend`` protocol (sync and async)
on top of Hindsight's document and memory APIs: one CrewAI ``MemoryRecord``
maps to one Hindsight document (``document_id = record.id``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from importlib import metadata
from typing import Any

from crewai.memory.types import MemoryRecord, ScopeInfo
from crewai.memory.utils import normalize_scope_path

from ._compat import call_async, call_async_write, call_sync, call_sync_long_read, call_sync_write
from .config import HindsightCrewAIConfig, get_config
from .errors import HindsightError, describe_error
from .text_encoder import decode_text

logger = logging.getLogger(__name__)

try:
    _VERSION = metadata.version("hindsight-crewai")
except metadata.PackageNotFoundError:
    _VERSION = "0.0.0"
_USER_AGENT = f"hindsight-crewai/{_VERSION}"

_PAGE_SIZE = 100

# Bound on one HTTP request. The document and tag calls take it per call: they ignore the
# client's own timeout and would otherwise wait five minutes.
_REQUEST_TIMEOUT_SECONDS = 30.0

# Bound on one retain or bank delete, the client's own default. The server extracts the facts of
# all records of a save with an LLM before it answers, and deletes a bank with everything in it.
# With the 30 seconds above, both failed for the caller while the server went on.
_LONG_REQUEST_TIMEOUT_SECONDS = 300.0

# Fact types that carry the document they were extracted from.
_RECORD_FACT_TYPES = ("world", "experience")

# Score of the best-ranked record. It has to stay below CrewAI's default
# ``consolidation_threshold`` (0.85), see ``_score_records``.
_TOP_RANK_SCORE = 0.8

_GET_DOCUMENT_CONCURRENCY = 8

_SCOPE_TAG_PREFIX = "crewai:scope:"
_CATEGORY_TAG_PREFIX = "crewai:category:"
_SOURCE_TAG_PREFIX = "crewai:source:"
_PRIVATE_TAG = "crewai:private"

_META_SOURCE_MARKER = "source"
_META_SCOPE = "crewai_scope"
_META_CATEGORIES = "crewai_categories"
_META_IMPORTANCE = "crewai_importance"
_META_RECORD_SOURCE = "crewai_record_source"
_META_PRIVATE = "crewai_private"
_META_CREATED_AT = "crewai_created_at"
_META_LAST_ACCESSED = "crewai_last_accessed"
_META_USER_JSON = "crewai_metadata"

_INTERNAL_META_KEYS = frozenset(
    {
        _META_SOURCE_MARKER,
        _META_SCOPE,
        _META_CATEGORIES,
        _META_IMPORTANCE,
        _META_RECORD_SOURCE,
        _META_PRIVATE,
        _META_CREATED_AT,
        _META_LAST_ACCESSED,
        _META_USER_JSON,
    }
)

_STRICT_MATCH_MAP: dict[str, str] = {
    "any": "any_strict",
    "all": "all_strict",
}


@dataclass(frozen=True)
class _RecordAttributes:
    """Typed CrewAI record attributes reconstructed from Hindsight metadata and tags."""

    scope: str
    categories: list[str]
    importance: float
    source: str | None
    private: bool
    created_at: datetime
    last_accessed: datetime
    user_metadata: dict[str, Any]

    def to_sdk_metadata(self) -> dict[str, str]:
        """Serialize into Hindsight's document metadata, which only takes string values."""
        meta: dict[str, str] = {
            _META_SOURCE_MARKER: "crewai",
            _META_SCOPE: self.scope,
            _META_CATEGORIES: json.dumps(self.categories),
            _META_IMPORTANCE: str(self.importance),
            _META_PRIVATE: "true" if self.private else "false",
            _META_CREATED_AT: _to_utc_aware(self.created_at).isoformat(),
            _META_LAST_ACCESSED: _to_utc_aware(self.last_accessed).isoformat(),
            _META_USER_JSON: json.dumps(self.user_metadata, default=str),
        }
        if self.source is not None:
            meta[_META_RECORD_SOURCE] = self.source
        return meta


@dataclass(frozen=True)
class _RetainItem:
    """One ``Hindsight.retain_batch`` item built from a CrewAI record."""

    content: str
    document_id: str
    attrs: _RecordAttributes
    tags: list[str]

    def to_sdk(self) -> dict[str, Any]:
        """Serialize into the dict that ``Hindsight.retain_batch`` takes."""
        item: dict[str, Any] = {
            "content": self.content,
            "document_id": self.document_id,
            "timestamp": _to_utc_aware(self.attrs.created_at),
            "context": f"crewai:{self.attrs.scope}",
            "metadata": self.attrs.to_sdk_metadata(),
            "tags": self.tags,
        }
        if self.attrs.private:
            # Keep private observations scoped to the item's full tag set so private
            # facts never consolidate into shared untagged observations.
            item["observation_scopes"] = "combined"
        return item


@dataclass(frozen=True)
class _DocumentHeader:
    """A listed Hindsight document ID paired with its reconstructed record attributes."""

    doc_id: str
    attrs: _RecordAttributes


@dataclass
class _MergedFactGroup:
    """Accumulator merging multiple recalled facts that share one ``document_id``."""

    record_id: str
    texts: list[str] = field(default_factory=list)
    raw_metadata: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    fallback_created_at: str | None = None


@dataclass(frozen=True)
class _TagGroup:
    """One tag condition; its fields are named as in Hindsight's ``tag_groups``."""

    tags: list[str]
    match: str


@dataclass(frozen=True)
class _RecallTagFilter:
    """Exclusive ``tags`` or ``tag_groups`` arguments for ``Hindsight.recall``."""

    tags: list[str] | None = None
    tags_match: str = "any"
    tag_groups: list[_TagGroup] | None = None


def _utcnow_naive() -> datetime:
    """Return the current UTC timestamp as a naive ``datetime`` (matching CrewAI)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _to_utc_aware(dt: datetime) -> datetime:
    """Normalize a naive (assumed UTC) or timezone-aware ``datetime`` to aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _strip_tz_to_utc(dt: datetime) -> datetime:
    """Convert a ``datetime`` to naive UTC."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo is not None else dt


def _to_naive_utc(value: datetime | str | None, fallback: datetime | None = None) -> datetime:
    """Parse an ISO string or ``datetime`` into a naive UTC ``datetime``.

    CrewAI's ``compute_composite_score`` subtracts ``record.created_at`` from
    ``datetime.utcnow()``, so aware datetimes would raise ``TypeError``.
    """
    if isinstance(value, datetime):
        return _strip_tz_to_utc(value)
    if isinstance(value, str) and value.strip():
        try:
            return _strip_tz_to_utc(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
        except ValueError:
            pass
    return fallback if fallback is not None else _utcnow_naive()


def _is_not_found(exc: BaseException) -> bool:
    """Return True when the server answered that a bank or document does not exist.

    The status alone is not enough. A wrong base URL answers 404 to every request, and reading
    that as "not there" made an unreachable bank look empty and ``reset()`` look done. The server
    names the missing thing in ``detail``, as in ``Document not found``; an unknown path only
    gives ``Not Found``.
    """
    from hindsight_client_api.exceptions import ApiException

    if not isinstance(exc, ApiException) or exc.status != 404:
        return False
    try:
        body = json.loads(exc.body or "")
    except ValueError:
        return False
    detail = body.get("detail") if isinstance(body, dict) else None
    return isinstance(detail, str) and detail.endswith(" not found")


def _ancestor_scope_tags(norm_scope: str) -> list[str]:
    """Build ``crewai:scope:<path>`` tags for every non-root ancestor and ``norm_scope`` itself."""
    if norm_scope == "/":
        return []
    parts = [part for part in norm_scope.split("/") if part]
    return [f"{_SCOPE_TAG_PREFIX}/{'/'.join(parts[:idx])}" for idx in range(1, len(parts) + 1)]


def _scope_matches(record_scope: str, scope_prefix: str | None) -> bool:
    """Return True when ``record_scope`` equals ``scope_prefix`` or sits beneath ``scope_prefix/``.

    Enforces strict path component boundaries so ``/a`` never matches ``/ab``.
    """
    if scope_prefix is None:
        return True
    norm_prefix = normalize_scope_path(scope_prefix)
    if norm_prefix == "/":
        return True
    norm_record = normalize_scope_path(record_scope)
    return norm_record == norm_prefix or norm_record.startswith(f"{norm_prefix}/")


def _build_item_tags(record: MemoryRecord, norm_scope: str, base_tags: list[str] | None) -> list[str]:
    """Assemble deduplicated Hindsight tags for a ``MemoryRecord``."""
    tags: list[str] = list(base_tags) if base_tags else []
    tags.extend(_ancestor_scope_tags(norm_scope))
    for category in record.categories:
        tags.append(f"{_CATEGORY_TAG_PREFIX}{category}")
    if record.private:
        tags.append(_PRIVATE_TAG)
        if record.source is not None:
            tags.append(f"{_SOURCE_TAG_PREFIX}{record.source}")
    return list(dict.fromkeys(tags))


def _build_retain_item(record: MemoryRecord, base_tags: list[str] | None) -> _RetainItem:
    """Convert one ``MemoryRecord`` into a retain item."""
    norm_scope = normalize_scope_path(record.scope)
    return _RetainItem(
        content=record.content,
        document_id=record.id,
        attrs=_RecordAttributes(
            scope=norm_scope,
            categories=list(record.categories),
            importance=record.importance,
            source=record.source,
            private=record.private,
            created_at=record.created_at,
            last_accessed=record.last_accessed,
            user_metadata=record.metadata,
        ),
        tags=_build_item_tags(record, norm_scope, base_tags),
    )


def _parse_scope_from_meta_or_tags(raw_meta: Mapping[str, Any], tags: Sequence[str]) -> str:
    """Recover normalized scope from metadata or the deepest ``crewai:scope:`` tag."""
    meta_scope = raw_meta.get(_META_SCOPE)
    if isinstance(meta_scope, str) and meta_scope.strip():
        return normalize_scope_path(meta_scope)
    scope_paths = [
        normalize_scope_path(tag[len(_SCOPE_TAG_PREFIX) :])
        for tag in tags
        if tag.startswith(_SCOPE_TAG_PREFIX) and tag[len(_SCOPE_TAG_PREFIX) :].strip()
    ]
    if not scope_paths:
        return "/"
    return max(scope_paths, key=lambda path: (path.count("/"), len(path)))


def _parse_categories_from_meta_or_tags(raw_meta: Mapping[str, Any], tags: Sequence[str]) -> list[str]:
    """Recover category list from JSON metadata or ``crewai:category:`` tags."""
    raw_cats = raw_meta.get(_META_CATEGORIES)
    if isinstance(raw_cats, str):
        try:
            parsed = json.loads(raw_cats)
            if isinstance(parsed, list):
                return [str(cat) for cat in parsed]
        except json.JSONDecodeError:
            pass
    from_tags = [tag[len(_CATEGORY_TAG_PREFIX) :] for tag in tags if tag.startswith(_CATEGORY_TAG_PREFIX)]
    return list(dict.fromkeys(from_tags))


def _parse_importance(raw_meta: Mapping[str, Any]) -> float:
    """Recover clamped ``[0.0, 1.0]`` importance score from metadata."""
    raw_val = raw_meta.get(_META_IMPORTANCE)
    if raw_val is not None:
        try:
            return min(1.0, max(0.0, float(raw_val)))
        except (TypeError, ValueError):
            pass
    return 0.5


def _parse_source(raw_meta: Mapping[str, Any], tags: Sequence[str]) -> str | None:
    """Recover ``MemoryRecord.source`` from metadata or ``crewai:source:<source>`` tag."""
    raw_src = raw_meta.get(_META_RECORD_SOURCE)
    if raw_src is not None:
        return str(raw_src)
    for tag in tags:
        if tag.startswith(_SOURCE_TAG_PREFIX):
            return tag[len(_SOURCE_TAG_PREFIX) :]
    return None


def _parse_user_metadata(raw_meta: Mapping[str, Any]) -> dict[str, Any]:
    """Recover user metadata from ``crewai_metadata`` JSON, or non-internal keys on legacy items."""
    raw_json = raw_meta.get(_META_USER_JSON)
    if isinstance(raw_json, str):
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {key: val for key, val in raw_meta.items() if key not in _INTERNAL_META_KEYS}


def _reconstruct_attributes(
    raw_meta: Mapping[str, Any] | None,
    tags: Sequence[str] | None,
    fallback_created_at: str | None = None,
    fallback_updated_at: str | None = None,
) -> _RecordAttributes:
    """Rebuild ``_RecordAttributes`` from Hindsight document/fact metadata and tags."""
    meta: Mapping[str, Any] = raw_meta or {}
    tag_list: Sequence[str] = tags or ()

    private = str(meta.get(_META_PRIVATE, "")).lower() == "true" or (_PRIVATE_TAG in tag_list)
    created_at = _to_naive_utc(meta.get(_META_CREATED_AT) or fallback_created_at)
    last_accessed = _to_naive_utc(meta.get(_META_LAST_ACCESSED) or fallback_updated_at, fallback=created_at)

    return _RecordAttributes(
        scope=_parse_scope_from_meta_or_tags(meta, tag_list),
        categories=_parse_categories_from_meta_or_tags(meta, tag_list),
        importance=_parse_importance(meta),
        source=_parse_source(meta, tag_list),
        private=private,
        created_at=created_at,
        last_accessed=last_accessed,
        user_metadata=_parse_user_metadata(meta),
    )


def _record_from_attributes(record_id: str, content: str, attrs: _RecordAttributes) -> MemoryRecord:
    """Construct a CrewAI ``MemoryRecord`` from ``record_id``, ``content``, and ``attrs``."""
    return MemoryRecord(
        id=record_id,
        content=content,
        scope=attrs.scope,
        categories=attrs.categories,
        metadata=attrs.user_metadata,
        importance=attrs.importance,
        created_at=attrs.created_at,
        last_accessed=attrs.last_accessed,
        source=attrs.source,
        private=attrs.private,
    )


def _record_from_document(doc: Any) -> MemoryRecord:
    """Convert a Hindsight ``DocumentResponse`` into a ``MemoryRecord``."""
    if doc.original_text is None:
        # An empty record would look valid, and CrewAI's ``Memory.update`` saves the content it
        # read back: the empty text would replace the document and its facts.
        raise HindsightError(
            f"Record {doc.id} has no text: this Hindsight server or bank does not keep document texts "
            "(store_document_text is off)"
        )
    attrs = _reconstruct_attributes(
        raw_meta=_extract_doc_metadata(doc),
        tags=doc.tags,
        fallback_created_at=doc.created_at,
        fallback_updated_at=doc.updated_at,
    )
    return _record_from_attributes(doc.id, doc.original_text, attrs)


def _extract_doc_metadata(doc: Any) -> Mapping[str, Any]:
    """Read metadata dict off a ``DocumentResponse`` or ``DocumentListItem``."""
    doc_meta = getattr(doc, "document_metadata", None)
    if isinstance(doc_meta, Mapping):
        return doc_meta
    retain_params = getattr(doc, "retain_params", None)
    if isinstance(retain_params, Mapping):
        nested = retain_params.get("metadata")
        if isinstance(nested, Mapping):
            return nested
    return {}


def _build_recall_tag_filter(
    norm_scope: str,
    categories: list[str] | None,
    recall_tags: list[str] | None,
    recall_tags_match: str,
) -> _RecallTagFilter:
    """Build either plain ``tags`` (keeps untagged legacy facts visible) or strict ``tag_groups``."""
    has_scope = norm_scope != "/"
    has_categories = bool(categories)
    if not has_scope and not has_categories:
        if recall_tags:
            return _RecallTagFilter(tags=list(recall_tags), tags_match=recall_tags_match)
        return _RecallTagFilter()

    groups: list[_TagGroup] = []
    if has_scope:
        groups.append(_TagGroup(tags=[f"{_SCOPE_TAG_PREFIX}{norm_scope}"], match="all_strict"))
    if categories:
        groups.append(_TagGroup(tags=[f"{_CATEGORY_TAG_PREFIX}{cat}" for cat in categories], match="any_strict"))
    if recall_tags:
        strict_mode = _STRICT_MATCH_MAP.get(recall_tags_match, recall_tags_match)
        groups.append(_TagGroup(tags=list(recall_tags), match=strict_mode))
    return _RecallTagFilter(tag_groups=groups)


def _absorb_fact_into_group(group: _MergedFactGroup, fact: Any) -> None:
    """Fold one recalled ``fact``'s text, metadata, and tags into ``group``."""
    text = getattr(fact, "text", None)
    if isinstance(text, str) and text and text not in group.texts:
        group.texts.append(text)

    fact_meta = getattr(fact, "metadata", None)
    if isinstance(fact_meta, Mapping):
        for meta_key, meta_val in fact_meta.items():
            group.raw_metadata.setdefault(meta_key, meta_val)

    for tag in getattr(fact, "tags", None) or ():
        if tag not in group.tags:
            group.tags.append(tag)


def _merge_recall_results(recall_results: Sequence[Any]) -> list[MemoryRecord]:
    """Merge recalled facts sharing a ``document_id`` in best-rank order.

    A fact without a document is dropped. It used to become a record under its own fact ID,
    which ``get_record``, ``update`` and ``delete`` could then not find.
    """
    groups: dict[str, _MergedFactGroup] = {}
    for fact in recall_results:
        doc_id = getattr(fact, "document_id", None)
        if not doc_id:
            continue
        key = str(doc_id)
        group = groups.get(key)
        if group is None:
            fallback_ts = getattr(fact, "mentioned_at", None) or getattr(fact, "occurred_start", None)
            group = _MergedFactGroup(record_id=key, fallback_created_at=fallback_ts)
            groups[key] = group
        _absorb_fact_into_group(group, fact)

    return [
        _record_from_attributes(
            group.record_id,
            "\n".join(group.texts),
            _reconstruct_attributes(group.raw_metadata, group.tags, fallback_created_at=group.fallback_created_at),
        )
        for group in groups.values()
    ]


def _record_matches_search_filters(
    record: MemoryRecord,
    norm_scope: str,
    categories: list[str] | None,
    metadata_filter: Mapping[str, Any] | None,
) -> bool:
    """Verify client-side scope boundary, categories, and metadata equality on a recalled record."""
    if norm_scope != "/" and not _scope_matches(record.scope, norm_scope):
        return False
    if categories and not any(cat in record.categories for cat in categories):
        return False
    if metadata_filter and not all(record.metadata.get(k) == v for k, v in metadata_filter.items()):
        return False
    return True


def _score_records(
    records: Sequence[MemoryRecord],
    limit: int,
    min_score: float,
) -> list[tuple[MemoryRecord, float]]:
    """Assign strictly descending rank scores ``0.8 * (1 - i / n)`` and apply ``min_score``.

    The score is a rank position: Hindsight returns records in relevance order.
    """
    # CrewAI reads a storage score as similarity: from ``consolidation_threshold`` (0.85 by
    # default) up, a save hands the found records to an LLM that may rewrite or delete them.
    # The first version scored ``1 - (i + 1) / (n + 1)``, which passes 0.85 as soon as six
    # records match, however unrelated they are. Rank positions must stay below that threshold.
    total = len(records)
    scored: list[tuple[MemoryRecord, float]] = []
    for idx, record in enumerate(records):
        score = _TOP_RANK_SCORE * (1.0 - idx / total)
        if score < min_score:
            break
        scored.append((record, score))
        if len(scored) >= limit:
            break
    return scored


def _attrs_match_filters(
    attrs: _RecordAttributes,
    *,
    scope_prefix: str | None = None,
    categories: list[str] | None = None,
    older_than: datetime | None = None,
    metadata_filter: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when ``attrs`` satisfies every supplied filter criterion."""
    if not _scope_matches(attrs.scope, scope_prefix):
        return False
    if categories and not any(cat in attrs.categories for cat in categories):
        return False
    if older_than is not None and attrs.created_at >= _to_naive_utc(older_than):
        return False
    if metadata_filter and not all(attrs.user_metadata.get(k) == v for k, v in metadata_filter.items()):
        return False
    return True


def _immediate_child_scope(norm_parent: str, child_scope: str) -> str | None:
    """Return the immediate child scope path under ``norm_parent`` for ``child_scope``, or None."""
    child_prefix = "/" if norm_parent == "/" else f"{norm_parent}/"
    if not child_scope.startswith(child_prefix) or child_scope == norm_parent:
        return None
    rest = child_scope[len(child_prefix) :]
    first_component = rest.split("/", 1)[0]
    if not first_component:
        return None
    return f"/{first_component}" if norm_parent == "/" else f"{norm_parent}/{first_component}"


def _child_scope_from_tag(tag: str, exact_prefix: str, norm_parent: str) -> str | None:
    """Extract an immediate child scope path from a ``crewai:scope:*`` tag with exact case check."""
    if not tag.startswith(exact_prefix):
        return None
    first_component = tag[len(exact_prefix) :].split("/", 1)[0]
    if not first_component:
        return None
    return f"/{first_component}" if norm_parent == "/" else f"{norm_parent}/{first_component}"


def _resolve_tag_list(override: list[str] | None, configured: list[str] | None) -> list[str] | None:
    """Return a defensive copy of ``override`` if given, otherwise ``configured``."""
    chosen = override if override is not None else configured
    return list(chosen) if chosen is not None else None


def _document_query_tags(norm_scope: str, categories: list[str] | None) -> list[str] | None:
    """Choose server-side ``list_documents`` tag filter for ``norm_scope`` or ``categories``."""
    if norm_scope != "/":
        return [f"{_SCOPE_TAG_PREFIX}{norm_scope}"]
    if categories:
        return [f"{_CATEGORY_TAG_PREFIX}{cat}" for cat in categories]
    return None


class HindsightStorage:
    """CrewAI ``StorageBackend`` implementation persisting memories to Hindsight.

    Args:
        bank_id: Hindsight memory bank ID for this storage instance.
        hindsight_api_url: Override the configured Hindsight API URL.
        api_key: Override the configured Hindsight API key.
        budget: Recall budget level (``"low"``, ``"mid"``, ``"high"``).
        max_tokens: Maximum recall tokens.
        tags: Default tags applied when retaining memories.
        recall_tags: Default tags used to filter ``search`` recalls.
        recall_tags_match: Tag match mode for ``recall_tags``.
        mission: Optional bank mission applied via ``create_bank``.
        verbose: Enable informational logging.
    """

    def __init__(
        self,
        bank_id: str,
        hindsight_api_url: str | None = None,
        api_key: str | None = None,
        budget: str | None = None,
        max_tokens: int | None = None,
        tags: list[str] | None = None,
        recall_tags: list[str] | None = None,
        recall_tags_match: str | None = None,
        mission: str | None = None,
        verbose: bool | None = None,
    ) -> None:
        """Initialize ``HindsightStorage`` with optional per-instance config overrides."""
        self._bank_id = bank_id
        self._mission = mission
        self._local = threading.local()
        self._created_banks: set[str] = set()
        self._bank_lock = threading.Lock()

        cfg = get_config() or HindsightCrewAIConfig()
        self._api_url = hindsight_api_url or cfg.hindsight_api_url
        self._api_key = api_key or cfg.api_key
        self._budget = budget or cfg.budget
        self._max_tokens = cfg.max_tokens if max_tokens is None else max_tokens
        self._tags = _resolve_tag_list(tags, cfg.tags)
        self._recall_tags = _resolve_tag_list(recall_tags, cfg.recall_tags)
        self._recall_tags_match = recall_tags_match or cfg.recall_tags_match
        self._verbose = cfg.verbose if verbose is None else verbose

        if mission:
            self._ensure_bank(self._bank_id)

    def __deepcopy__(self, memo: dict[int, Any]) -> HindsightStorage:
        """Return this storage itself.

        CrewAI deep-copies a ``Memory`` with its storage. The locks and per-thread clients here
        cannot be copied, and a copy would talk to the same bank anyway.
        """
        return self

    def _get_client(self, timeout: float = _REQUEST_TIMEOUT_SECONDS) -> Any:
        """Get or create the current worker thread's Hindsight client for ``timeout``.

        The client takes its timeout once, for all of its calls, so the long requests need their own client.
        """
        clients: dict[float, Any] | None = getattr(self._local, "clients", None)
        if clients is None:
            clients = self._local.clients = {}
        client = clients.get(timeout)
        if client is None:
            from hindsight_client import Hindsight

            client = Hindsight(
                base_url=self._api_url,
                api_key=self._api_key,
                timeout=timeout,
                user_agent=_USER_AGENT,
            )
            clients[timeout] = client
        return client

    def _ensure_bank_in_worker(self, bank_id: str) -> None:
        """Create ``bank_id`` on the current worker thread if not yet initialized in this session."""
        with self._bank_lock:
            if bank_id in self._created_banks:
                return

        try:
            self._get_client().create_bank(
                bank_id=bank_id,
                name=bank_id,
                mission=self._mission,
            )
            if self._verbose:
                logger.info("Created/updated bank: %s", bank_id)
        except Exception as exc:
            # Not fatal: retain creates a missing bank, but the mission is then not set. The bank
            # stays unmarked so the next save tries again; marking it here lost the mission for good.
            logger.warning("Bank creation for %s failed: %s", bank_id, exc)
            return
        with self._bank_lock:
            self._created_banks.add(bank_id)

    def _ensure_bank(self, bank_id: str) -> None:
        """Ensure ``bank_id`` exists by running ``create_bank`` on the worker thread pool."""
        with self._bank_lock:
            if bank_id in self._created_banks:
                return
        call_sync(self._ensure_bank_in_worker, bank_id)

    def _save_in_worker(self, records: list[MemoryRecord]) -> None:
        """Retain ``records`` synchronously on the worker thread via ``retain_batch``."""
        self._ensure_bank_in_worker(self._bank_id)
        items = [_build_retain_item(record, self._tags).to_sdk() for record in records]
        self._get_client(_LONG_REQUEST_TIMEOUT_SECONDS).retain_batch(
            bank_id=self._bank_id,
            items=items,
            retain_async=False,
        )
        if self._verbose:
            logger.info("Stored %d memory record(s) to bank %s", len(records), self._bank_id)

    def save(self, records: list[MemoryRecord]) -> None:
        """Persist ``records`` to Hindsight synchronously via ``retain_batch``."""
        if not records:
            return
        try:
            call_sync_write(self._save_in_worker, records)
        except HindsightError:
            raise
        except Exception as exc:
            logger.error("Failed to store memory records: %s", describe_error(exc))
            raise HindsightError(f"Failed to store memory records: {describe_error(exc)}") from exc

    async def asave(self, records: list[MemoryRecord]) -> None:
        """Persist ``records`` to Hindsight without blocking the caller's event loop."""
        if not records:
            return
        try:
            await call_async_write(self._save_in_worker, records)
        except HindsightError:
            raise
        except Exception as exc:
            logger.error("Failed to store memory records: %s", describe_error(exc))
            raise HindsightError(f"Failed to store memory records: {describe_error(exc)}") from exc

    def update(self, record: MemoryRecord) -> None:
        """Replace an existing record in Hindsight by re-retaining ``document_id = record.id``."""
        self.save([record])

    def _search_in_worker(
        self,
        query: str,
        scope_prefix: str | None,
        categories: list[str] | None,
        metadata_filter: dict[str, Any] | None,
        limit: int,
        min_score: float,
    ) -> list[tuple[MemoryRecord, float]]:
        """Execute a single ``recall`` on the worker thread and score merged records."""
        norm_scope = normalize_scope_path(scope_prefix) if scope_prefix is not None else "/"
        tag_filter = _build_recall_tag_filter(
            norm_scope=norm_scope,
            categories=categories,
            recall_tags=self._recall_tags,
            recall_tags_match=self._recall_tags_match,
        )
        groups = tag_filter.tag_groups

        try:
            response = self._get_client().recall(
                bank_id=self._bank_id,
                query=query,
                budget=self._budget,
                max_tokens=self._max_tokens,
                # Observations are consolidated across documents, so they belong to no single record.
                types=list(_RECORD_FACT_TYPES),
                tags=tag_filter.tags,
                tags_match=tag_filter.tags_match,
                tag_groups=None if groups is None else [asdict(group) for group in groups],
            )
        except Exception as exc:
            # Hindsight 1.0+ returns 404 on bank-scoped reads before the first retain creates the bank.
            if _is_not_found(exc):
                return []
            raise

        merged = _merge_recall_results(getattr(response, "results", None) or [])
        matched = [
            rec for rec in merged if _record_matches_search_filters(rec, norm_scope, categories, metadata_filter)
        ]
        scored = _score_records(matched, limit=limit, min_score=min_score)

        if self._verbose:
            logger.info("Recalled %d memory record(s) from bank %s", len(scored), self._bank_id)
        return scored

    def search(
        self,
        query_embedding: list[float],
        scope_prefix: str | None = None,
        categories: list[str] | None = None,
        metadata_filter: dict[str, Any] | None = None,
        limit: int = 10,
        min_score: float = 0.0,
    ) -> list[tuple[MemoryRecord, float]]:
        """Decode ``query_embedding`` and recall matching records from Hindsight."""
        if not query_embedding or limit <= 0:
            return []
        query = decode_text(query_embedding)
        if not query.strip():
            return []
        try:
            return call_sync(
                self._search_in_worker,
                query,
                scope_prefix,
                categories,
                metadata_filter,
                limit,
                min_score,
            )
        except HindsightError:
            raise
        except Exception as exc:
            logger.error("Failed to search memories: %s", describe_error(exc))
            raise HindsightError(f"Failed to search memories: {describe_error(exc)}") from exc

    async def asearch(
        self,
        query_embedding: list[float],
        scope_prefix: str | None = None,
        categories: list[str] | None = None,
        metadata_filter: dict[str, Any] | None = None,
        limit: int = 10,
        min_score: float = 0.0,
    ) -> list[tuple[MemoryRecord, float]]:
        """Asynchronously decode ``query_embedding`` and recall matching records."""
        if not query_embedding or limit <= 0:
            return []
        query = decode_text(query_embedding)
        if not query.strip():
            return []
        try:
            return await call_async(
                self._search_in_worker,
                query,
                scope_prefix,
                categories,
                metadata_filter,
                limit,
                min_score,
            )
        except HindsightError:
            raise
        except Exception as exc:
            logger.error("Failed to search memories: %s", describe_error(exc))
            raise HindsightError(f"Failed to search memories: {describe_error(exc)}") from exc

    async def _get_record_in_worker(self, record_id: str) -> MemoryRecord | None:
        """Fetch one document by ID on the worker thread's persistent event loop."""
        try:
            doc = await self._get_client().documents.get_document(
                self._bank_id, record_id, _request_timeout=_REQUEST_TIMEOUT_SECONDS
            )
        except Exception as exc:
            if _is_not_found(exc):
                return None
            raise
        return _record_from_document(doc)

    def get_record(self, record_id: str) -> MemoryRecord | None:
        """Return the ``MemoryRecord`` for ``record_id``, or ``None`` if not found (HTTP 404)."""
        if not record_id:
            return None
        try:
            return call_sync(self._get_record_in_worker, record_id)
        except HindsightError:
            raise
        except Exception as exc:
            logger.error("Failed to get record %s: %s", record_id, describe_error(exc))
            raise HindsightError(f"Failed to get record {record_id}: {describe_error(exc)}") from exc

    async def _fetch_all_document_items(self, query_tags: list[str] | None) -> list[Any]:
        """Page through ``client.documents.list_documents`` until all matching rows are read."""
        client = self._get_client()
        raw_items: list[Any] = []
        offset = 0
        while True:
            kwargs: dict[str, Any] = {
                "limit": _PAGE_SIZE,
                "offset": offset,
                "_request_timeout": _REQUEST_TIMEOUT_SECONDS,
            }
            if query_tags is not None:
                kwargs["tags"] = query_tags
                kwargs["tags_match"] = "any_strict"
            try:
                resp = await client.documents.list_documents(self._bank_id, **kwargs)
            except Exception as exc:
                if _is_not_found(exc):
                    return []
                raise
            batch = list(resp.items or [])
            if not batch:
                break
            raw_items.extend(batch)
            offset += len(batch)
            if resp.total is not None and offset >= resp.total:
                break
        return raw_items

    async def _page_document_headers(
        self,
        scope_prefix: str | None = None,
        categories: list[str] | None = None,
    ) -> list[_DocumentHeader]:
        """Page through ``list_documents`` and reconstruct matching ``_DocumentHeader`` items."""
        norm_scope = normalize_scope_path(scope_prefix) if scope_prefix is not None else "/"
        raw_items = await self._fetch_all_document_items(_document_query_tags(norm_scope, categories))

        headers: list[_DocumentHeader] = []
        for item in raw_items:
            attrs = _reconstruct_attributes(
                raw_meta=_extract_doc_metadata(item),
                tags=item.tags,
                fallback_created_at=item.created_at,
                fallback_updated_at=item.updated_at,
            )
            if _attrs_match_filters(attrs, scope_prefix=scope_prefix, categories=categories):
                headers.append(_DocumentHeader(doc_id=item.id, attrs=attrs))
        return headers

    async def _delete_doc_ids(self, doc_ids: Sequence[str]) -> int:
        """Delete each document ID sequentially; an absent one counts as 0 deleted.

        The server has no call that deletes several documents at once, so a failure can leave some
        of them deleted. The error then says how many.
        """
        client = self._get_client()
        deleted = 0
        for doc_id in doc_ids:
            try:
                await client.documents.delete_document(self._bank_id, doc_id, _request_timeout=_REQUEST_TIMEOUT_SECONDS)
                deleted += 1
            except Exception as exc:
                if _is_not_found(exc):
                    continue
                message = f"Failed to delete memories after {deleted} of {len(doc_ids)} were deleted"
                logger.error("%s: %s", message, describe_error(exc))
                raise HindsightError(f"{message}: {describe_error(exc)}") from exc
        return deleted

    async def _delete_in_worker(
        self,
        scope_prefix: str | None,
        categories: list[str] | None,
        record_ids: list[str] | None,
        older_than: datetime | None,
        metadata_filter: dict[str, Any] | None,
    ) -> int:
        """Collect matching document IDs and delete them on the worker thread's loop.

        When called with no criteria at all, deletes every document in the bank
        and returns the deleted count (matching CrewAI's ``LanceDBStorage.delete()``).
        """
        if record_ids is not None and not record_ids:
            return 0

        norm_scope = normalize_scope_path(scope_prefix) if scope_prefix is not None else "/"
        has_filters = any((norm_scope != "/", categories, older_than is not None, metadata_filter))

        if record_ids is not None and not has_filters:
            return await self._delete_doc_ids(list(dict.fromkeys(record_ids)))

        allowed_ids = set(record_ids) if record_ids is not None else None
        headers = await self._page_document_headers(scope_prefix=scope_prefix, categories=categories)
        ids_to_delete = [
            header.doc_id
            for header in headers
            if (allowed_ids is None or header.doc_id in allowed_ids)
            and _attrs_match_filters(
                header.attrs,
                scope_prefix=scope_prefix,
                categories=categories,
                older_than=older_than,
                metadata_filter=metadata_filter,
            )
        ]
        return await self._delete_doc_ids(ids_to_delete)

    def delete(
        self,
        scope_prefix: str | None = None,
        categories: list[str] | None = None,
        record_ids: list[str] | None = None,
        older_than: datetime | None = None,
        metadata_filter: dict[str, Any] | None = None,
    ) -> int:
        """Delete records matching all supplied criteria and return the deleted count."""
        try:
            return call_sync_write(
                self._delete_in_worker,
                scope_prefix,
                categories,
                record_ids,
                older_than,
                metadata_filter,
            )
        except HindsightError:
            raise
        except Exception as exc:
            logger.error("Failed to delete memories: %s", describe_error(exc))
            raise HindsightError(f"Failed to delete memories: {describe_error(exc)}") from exc

    async def adelete(
        self,
        scope_prefix: str | None = None,
        categories: list[str] | None = None,
        record_ids: list[str] | None = None,
        older_than: datetime | None = None,
        metadata_filter: dict[str, Any] | None = None,
    ) -> int:
        """Asynchronously delete records matching all supplied criteria."""
        try:
            return await call_async_write(
                self._delete_in_worker,
                scope_prefix,
                categories,
                record_ids,
                older_than,
                metadata_filter,
            )
        except HindsightError:
            raise
        except Exception as exc:
            logger.error("Failed to delete memories: %s", describe_error(exc))
            raise HindsightError(f"Failed to delete memories: {describe_error(exc)}") from exc

    async def _list_records_in_worker(
        self,
        scope_prefix: str | None,
        limit: int,
        offset: int,
    ) -> list[MemoryRecord]:
        """List records newest-first, fetching document texts with bounded concurrency."""
        headers = await self._page_document_headers(scope_prefix=scope_prefix)
        headers.sort(key=lambda h: h.attrs.created_at, reverse=True)
        page = headers[offset : offset + limit]
        if not page:
            return []

        # Create the semaphore inside the coroutine so it binds strictly to this loop.
        semaphore = asyncio.Semaphore(_GET_DOCUMENT_CONCURRENCY)
        client = self._get_client()

        async def _fetch_full(header: _DocumentHeader) -> MemoryRecord | None:
            async with semaphore:
                try:
                    doc = await client.documents.get_document(
                        self._bank_id, header.doc_id, _request_timeout=_REQUEST_TIMEOUT_SECONDS
                    )
                except Exception as exc:
                    if _is_not_found(exc):
                        return None
                    raise
                return _record_from_document(doc)

        fetched = await asyncio.gather(*(_fetch_full(header) for header in page))
        return [rec for rec in fetched if rec is not None]

    def list_records(
        self,
        scope_prefix: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[MemoryRecord]:
        """List records in ``scope_prefix``, ordered by ``created_at`` descending."""
        if limit <= 0 or offset < 0:
            return []
        try:
            return call_sync_long_read(self._list_records_in_worker, scope_prefix, limit, offset)
        except HindsightError:
            raise
        except Exception as exc:
            logger.error("Failed to list records: %s", describe_error(exc))
            raise HindsightError(f"Failed to list records: {describe_error(exc)}") from exc

    async def _get_scope_info_in_worker(self, scope: str) -> ScopeInfo:
        """Aggregate record count, categories, date range, and child scopes for ``scope``."""
        norm_scope = normalize_scope_path(scope)
        headers = await self._page_document_headers(scope_prefix=norm_scope)
        if not headers:
            return ScopeInfo(
                path=norm_scope,
                record_count=0,
                categories=[],
                oldest_record=None,
                newest_record=None,
                child_scopes=[],
            )

        categories_set: set[str] = set()
        oldest: datetime | None = None
        newest: datetime | None = None
        children: set[str] = set()

        for header in headers:
            categories_set.update(header.attrs.categories)
            created = header.attrs.created_at
            oldest = created if oldest is None else min(oldest, created)
            newest = created if newest is None else max(newest, created)
            child = _immediate_child_scope(norm_scope, header.attrs.scope)
            if child is not None:
                children.add(child)

        return ScopeInfo(
            path=norm_scope,
            record_count=len(headers),
            categories=sorted(categories_set),
            oldest_record=oldest,
            newest_record=newest,
            child_scopes=sorted(children),
        )

    def get_scope_info(self, scope: str) -> ScopeInfo:
        """Return ``ScopeInfo`` summarizing records under ``scope``."""
        try:
            return call_sync_long_read(self._get_scope_info_in_worker, scope)
        except HindsightError:
            raise
        except Exception as exc:
            logger.error("Failed to get scope info for %s: %s", scope, describe_error(exc))
            raise HindsightError(f"Failed to get scope info for {scope}: {describe_error(exc)}") from exc

    async def _fetch_all_tags(self, wildcard: str) -> list[str]:
        """Page through ``client.memory.list_tags`` for ``wildcard`` and return raw tag strings."""
        client = self._get_client()
        tags: list[str] = []
        offset = 0
        while True:
            try:
                resp = await client.memory.list_tags(
                    self._bank_id,
                    q=wildcard,
                    limit=_PAGE_SIZE,
                    offset=offset,
                    _request_timeout=_REQUEST_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                if _is_not_found(exc):
                    return []
                raise
            batch = list(resp.items or [])
            if not batch:
                break
            tags.extend(item.tag for item in batch)
            offset += len(batch)
            if resp.total is not None and offset >= resp.total:
                break
        return tags

    async def _list_scopes_in_worker(self, parent: str) -> list[str]:
        """List immediate child scopes via ``client.memory.list_tags`` with exact case filtering."""
        norm_parent = normalize_scope_path(parent)
        base = "" if norm_parent == "/" else norm_parent
        exact_prefix = f"{_SCOPE_TAG_PREFIX}{base}/"
        raw_tags = await self._fetch_all_tags(f"{exact_prefix}*")

        children: set[str] = set()
        for tag in raw_tags:
            # Server-side `q` matching is case-insensitive; enforce exact case and boundary here.
            child = _child_scope_from_tag(tag, exact_prefix, norm_parent)
            if child is not None:
                children.add(child)
        return sorted(children)

    def list_scopes(self, parent: str = "/") -> list[str]:
        """Return sorted immediate child scope paths directly under ``parent``."""
        try:
            return call_sync_long_read(self._list_scopes_in_worker, parent)
        except HindsightError:
            raise
        except Exception as exc:
            logger.error("Failed to list scopes under %s: %s", parent, describe_error(exc))
            raise HindsightError(f"Failed to list scopes under {parent}: {describe_error(exc)}") from exc

    async def _list_categories_in_worker(self, scope_prefix: str | None) -> dict[str, int]:
        """Count category occurrences across documents matching ``scope_prefix``."""
        headers = await self._page_document_headers(scope_prefix=scope_prefix)
        counts: dict[str, int] = {}
        for header in headers:
            for category in header.attrs.categories:
                counts[category] = counts.get(category, 0) + 1
        return counts

    def list_categories(self, scope_prefix: str | None = None) -> dict[str, int]:
        """Return category-to-record-count mapping within ``scope_prefix``."""
        try:
            return call_sync_long_read(self._list_categories_in_worker, scope_prefix)
        except HindsightError:
            raise
        except Exception as exc:
            logger.error("Failed to list categories: %s", describe_error(exc))
            raise HindsightError(f"Failed to list categories: {describe_error(exc)}") from exc

    async def _count_in_worker(self, scope_prefix: str | None) -> int:
        """Count documents matching ``scope_prefix``."""
        headers = await self._page_document_headers(scope_prefix=scope_prefix)
        return len(headers)

    def count(self, scope_prefix: str | None = None) -> int:
        """Return total number of records in ``scope_prefix`` (and subscopes)."""
        try:
            return call_sync_long_read(self._count_in_worker, scope_prefix)
        except HindsightError:
            raise
        except Exception as exc:
            logger.error("Failed to count records: %s", describe_error(exc))
            raise HindsightError(f"Failed to count records: {describe_error(exc)}") from exc

    def _reset_bank_in_worker(self) -> None:
        """Delete the entire bank and recreate it if ``mission`` is configured.

        A bank that does not exist is already empty, so that answer is not a failure.
        """
        try:
            self._get_client(_LONG_REQUEST_TIMEOUT_SECONDS).delete_bank(self._bank_id)
        except Exception as exc:
            if not _is_not_found(exc):
                raise
        with self._bank_lock:
            self._created_banks.discard(self._bank_id)
        if self._verbose:
            logger.info("Reset bank: %s", self._bank_id)
        if self._mission:
            self._ensure_bank_in_worker(self._bank_id)

    def reset(self, scope_prefix: str | None = None) -> None:
        """Reset all memories (bank delete for ``None``/``"/"``) or delete one scope.

        Raises ``HindsightError`` when the bank could not be deleted, so a caller
        never takes a bank that still holds its memories for an empty one.
        """
        norm_scope = normalize_scope_path(scope_prefix) if scope_prefix is not None else "/"
        if norm_scope != "/":
            self.delete(scope_prefix=norm_scope)
            return
        try:
            call_sync_write(self._reset_bank_in_worker)
        except Exception as exc:
            logger.error("Failed to reset bank: %s", describe_error(exc))
            raise HindsightError(f"Failed to reset bank: {describe_error(exc)}") from exc
