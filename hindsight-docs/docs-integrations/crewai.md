---
sidebar_position: 5
title: "CrewAI Persistent Memory with Hindsight | Integration Guide"
description: "Add long-term memory to your CrewAI agent crews. Hindsight provides fact extraction, entity tracking, and temporal awareness — persisted automatically across all crew runs."
---

# CrewAI

Persistent memory for AI agent crews via [CrewAI](https://github.com/crewAIInc/crewAI). Give your crews and agents long-term memory with fact extraction, entity tracking, and temporal awareness.

[View Changelog →](/changelog/integrations/crewai)

## Features

- **Unified Memory Integration** - Implements CrewAI's `StorageBackend` protocol paired with `HindsightMemory`
- **Automatic Memory Flow** - CrewAI automatically stores task memories and retrieves relevant context
- **Scoped, Categorized & Private Memories** - Maps CrewAI scopes, categories, metadata, and source-scoped privacy into Hindsight documents and tags
- **Per-Agent Memory Banks** - Give any `Agent` its own isolated memory bank via `Agent(memory=HindsightMemory(...))`
- **Reflect Tool** - Agents can explicitly reason over memories with disposition-aware synthesis
- **Simple Configuration** - Configure once, use everywhere

## Installation

```bash
pip install hindsight-crewai
```

Requires Python 3.10 to 3.13, like CrewAI 1.15.42.

## Quick Start

:::tip Recommended: Hindsight Cloud
[Sign up free](https://ui.hindsight.vectorize.io) and grab an API key — no self-hosting required.
:::

```python
from crewai import Agent, Crew, Task
from hindsight_crewai import HindsightMemory, HindsightStorage, configure

configure(
    hindsight_api_url="https://api.hindsight.vectorize.io",
    api_key="hsk_...",  # or set HINDSIGHT_API_KEY env var
)

crew = Crew(
    agents=[Agent(role="Researcher", goal="Find information", backstory="...")],
    tasks=[Task(description="Research AI trends", expected_output="Report")],
    memory=HindsightMemory(
        storage=HindsightStorage(bank_id="my-crew")
    ),
)

crew.kickoff()
```

That's it. CrewAI will automatically:
- **Query memories** at the start of each task
- **Store learned memories** to Hindsight as tasks complete

Memories persist across crew runs, so your crew learns over time.

### Self-hosting (local development)

If you're running Hindsight locally with `./scripts/dev/start-api.sh`, swap the URL:

```python
configure(hindsight_api_url="http://localhost:8888")
```

See the [installation guide](/developer/installation) for self-hosting setup.

## How It Works

CrewAI's unified `Memory` passes query embeddings to its `StorageBackend`. `HindsightMemory` pairs `HindsightStorage` with `HindsightTextEncoder`, which carries UTF-8 query text losslessly inside a float32-exact vector so Hindsight can run its full server-side retrieval pipeline.

| CrewAI `StorageBackend` | Hindsight API | What happens |
|-------------------------|---------------|--------------|
| `save(records)` / `update(record)` | `retain_batch(bank_id, items)` | Each `MemoryRecord` is stored as one Hindsight document (`document_id = record.id`) with scope, category, and privacy tags plus structured metadata. |
| `search(query_embedding, ...)` | `recall(bank_id, query, ...)` | Decodes the query text, runs semantic search, BM25, graph traversal, temporal retrieval, and reranking, and merges facts per `document_id`. |
| `get_record` / `list_records` / `delete` | `documents.*` | Reads, pages, and deletes documents directly while preserving scope prefix boundaries and metadata filters. |
| `list_scopes` | `memory.list_tags` | Lists immediate child scopes under a parent scope path. |
| `reset(scope_prefix)` | `delete_bank` or scoped `delete` | Deletes and optionally recreates the bank for root resets, or deletes documents within a subscope. |

`HindsightMemory` subclasses CrewAI's `Memory` with defaults tailored for Hindsight (`embedder=HindsightTextEncoder()`, shallow recall depth, `semantic_weight=1.0`, `recency_weight=0.0`, `importance_weight=0.0`, and `consolidation_threshold=1.0` so Hindsight owns extraction, ranking, and consolidation). Callers can override any setting.

## Configuration Options

```python
from hindsight_crewai import configure

configure(
    hindsight_api_url="https://api.hindsight.vectorize.io",  # Hindsight Cloud (default)
    api_key="your-api-key",                     # Or set HINDSIGHT_API_KEY env var
    budget="mid",                               # Recall budget: "low", "mid", "high"
    max_tokens=4096,                            # Max tokens for recall results
    tags=["env:prod"],                          # Tags for stored memories
    recall_tags=["scope:global"],               # Tags to filter recall
    recall_tags_match="any",                    # Tag match: any/all/any_strict/all_strict
    verbose=True,                               # Enable logging
)
```

### Per-Storage Overrides

Constructor arguments override global configuration:

```python
storage = HindsightStorage(
    bank_id="my-crew",
    budget="high",
    max_tokens=8192,
    tags=["team:alpha"],
)
```

## Bank Missions

Set a mission to guide how Hindsight processes and organizes memories:

```python
storage = HindsightStorage(
    bank_id="my-crew",
    mission="Track software architecture decisions, technical debt, and team preferences.",
)
```

## Per-Agent Memory Banks

Give individual agents their own isolated memory bank by passing `memory=HindsightMemory(...)` directly to `Agent`:

```python
researcher = Agent(
    role="Researcher",
    goal="Find information",
    backstory="...",
    memory=HindsightMemory(
        storage=HindsightStorage(bank_id="my-crew-researcher")
    ),
)

writer = Agent(
    role="Writer",
    goal="Write reports",
    backstory="...",
    memory=HindsightMemory(
        storage=HindsightStorage(bank_id="my-crew-writer")
    ),
)
```

Agents without an explicit `memory` inherit the `Crew(memory=...)` instance, isolating both reads and writes cleanly when per-agent banks are configured.

## Reflect Tool

To give agents explicit access to Hindsight's `reflect` (disposition-aware memory synthesis), add `HindsightReflectTool`:

```python
from hindsight_crewai import HindsightReflectTool

reflect_tool = HindsightReflectTool(
    bank_id="my-crew",
    budget="mid",
    reflect_context="You are helping a software team track decisions.",
)

agent = Agent(
    role="Analyst",
    goal="Analyze project history",
    backstory="...",
    tools=[reflect_tool],
)
```

When the agent calls this tool, it gets a synthesized, contextual answer based on all relevant memories rather than raw fact snippets.

## Limits

- **Search returns extracted facts.** The content of a found record is what Hindsight extracted from the saved text, not the text itself. `get_record` and `list_records` return the saved text, and raise `HindsightError` when the server or bank does not keep document texts (`store_document_text` off). A text from which the server extracts no fact is saved, but a search cannot find it, and its scope is missing from `list_scopes` unless another memory there has facts.
- **Scores are rank positions.** The best match always scores 0.8 and the rest fall evenly towards 0, so a score or `min_score` says nothing about how relevant a record is.
- **Recall is bounded.** `max_tokens` caps the result, so a search can return fewer records than `limit`. A `metadata_filter` is applied to that result and can miss matches outside it. The server shortens very long queries.
- **Observations are not records.** Hindsight consolidates them across documents, so `search` leaves them out. `HindsightReflectTool` uses them.
- **Only CrewAI's recall hides private records.** `Memory.recall` leaves out private records of another source. `HindsightReflectTool` answers from everything in its bank, and `list_records` returns private records too. Use separate banks where one agent must not learn what another stored.
- **Deleting covers the whole bank.** `reset()` deletes the bank, and `delete()` without criteria deletes every document in it, including data that other applications stored there. Their documents count as scope `/`, so `forget(older_than=...)` without a scope deletes their old ones as well. Give CrewAI its own bank.
- **CrewAI uses an LLM of its own on save.** Before a memory reaches Hindsight, CrewAI extracts statements from a task's output and picks scope, categories and importance with the `llm` of the memory, not with the one of the agent. Set it with `HindsightMemory(storage=..., llm=...)`.
- **A failed save does not fail the task.** A crew saves in the background, and CrewAI reports a failure only as its `MemorySaveFailedEvent`.
- **A script must wait for its own saves.** CrewAI saves in the background. A crew waits for its saves at the end of its run, and a flow waits for those of its own `memory`. With `stream=True` the run goes on while you read, so read the stream to its end. An agent run without a crew (`agent.kickoff()`) does not wait, not even inside a flow, and `remember_many` and `aremember_many` return at once when you call them yourself. After those, call `drain_writes()` or `close()` on the `Memory` object before the script exits. If you are not sure, call `drain_writes()`: with nothing left to save it returns at once. Both calls block, so async code should use `await asyncio.to_thread(memory.drain_writes)`. A scope from `memory.scope(...)` has neither method, so call it on the memory the scope came from. Without this wait, memories can be lost, and you may see no error.
- **A save waits for the server.** The server extracts the facts before it answers, for up to 300 seconds per save, and a bank delete gets the same time. After a timeout the server may still store the records, and remembering the same text again creates new ones. Cancelling an async save or delete stops the waiting, not the work.
- **A recall waits for pending saves.** CrewAI finishes the background saves of a memory before it recalls from it. `arecall` and `aremember` do their waiting in a thread, so the event loop goes on. Searches, counts and listings of other memories go on, although CrewAI also searches once for every record it saves, and those searches share two workers with yours. Deletes of this process queue behind two or more waiting saves.
- **Scopes and slices recall deeply.** `memory.scope(...)` and `memory.slice(...)` use CrewAI's `depth="deep"`, which can call an LLM and lists scopes first. Pass `depth="shallow"` to their `recall` for a single Hindsight query.
- **Checkpoints cannot hold the memory.** CrewAI cannot write a storage object as JSON, its own LanceDB storage included, so `model_dump_json()` fails on a crew or agent with this memory.
- **Counting and deleting read page by page.** Records saved or changed by others meanwhile can be missed or counted twice, and a record that others change after it was matched is still deleted. Deletes go record by record, so a failed one can leave part of them done; the error says how many.

## Migrating from ExternalMemory

CrewAI 1.10 removed `ExternalMemory` and `crewai.memory.storage.interface.Storage` in favor of unified `Memory` and `StorageBackend`. This package requires CrewAI 1.15.42 or later, the first release that installs without `chromadb`.

1. **Switch from `external_memory=ExternalMemory(...)` to `memory=HindsightMemory(...)`:**

   ```python
   # Before
   from crewai.memory.external.external_memory import ExternalMemory
   from hindsight_crewai import HindsightStorage

   crew = Crew(
       agents=[...],
       tasks=[...],
       external_memory=ExternalMemory(storage=HindsightStorage(bank_id="my-crew")),
   )

   # After
   from hindsight_crewai import HindsightMemory, HindsightStorage

   crew = Crew(
       agents=[...],
       tasks=[...],
       memory=HindsightMemory(storage=HindsightStorage(bank_id="my-crew")),
   )
   ```

   If you instantiate CrewAI's `Memory` directly instead of `HindsightMemory`, pass `embedder=HindsightTextEncoder()`.

2. **Remove `per_agent_banks` and `bank_resolver` from `HindsightStorage`:**

   The `per_agent_banks` and `bank_resolver` arguments have been removed from `HindsightStorage` because CrewAI's `StorageBackend` protocol never passes an agent identifier to storage calls. Instead, configure one `HindsightMemory` per `Agent` (`Agent(..., memory=HindsightMemory(storage=HindsightStorage(bank_id="my-crew-researcher")))`), which isolates both reads and writes for that agent.

## Full Example

A research crew that remembers findings across runs:

```python
from crewai import Agent, Crew, Task
from hindsight_crewai import (
    HindsightMemory,
    HindsightReflectTool,
    HindsightStorage,
    configure,
)

configure(
    hindsight_api_url="https://api.hindsight.vectorize.io",
    api_key="hsk_...",
)

storage = HindsightStorage(
    bank_id="research-crew",
    mission="Track technology research findings and comparisons.",
)

reflect_tool = HindsightReflectTool(bank_id="research-crew", budget="mid")

researcher = Agent(
    role="Researcher",
    goal="Research topics, building on prior knowledge.",
    backstory="Before starting, use hindsight_reflect to check what you already know.",
    tools=[reflect_tool],
)

writer = Agent(
    role="Writer",
    goal="Write summaries incorporating prior findings.",
    backstory="Use hindsight_reflect to recall prior research.",
    tools=[reflect_tool],
)

crew = Crew(
    agents=[researcher, writer],
    tasks=[
        Task(description="Research the benefits of Rust", expected_output="Analysis", agent=researcher),
        Task(description="Write an executive summary", expected_output="Summary", agent=writer),
    ],
    memory=HindsightMemory(storage=storage),
)

# Run 1: researches Rust, stores findings
crew.kickoff()

# Run 2: recalls Rust research when comparing with Go
crew.tasks[0].description = "Compare Rust with Go"
crew.kickoff()
```

## API Reference

### Configuration

| Function | Description |
|----------|-------------|
| `configure(...)` | Set global connection and default settings |
| `get_config()` | Get current configuration |
| `reset_config()` | Reset configuration to None |

### Memory

| Class / Function | Description |
|------------------|-------------|
| `HindsightMemory(storage=..., ...)` | Subclass of CrewAI `Memory` pre-configured with `HindsightTextEncoder`, shallow recall, and Hindsight-native scoring |
| `HindsightTextEncoder()` | Callable `(list[str]) -> list[list[float]]` embedder for CrewAI `Memory` |
| `decode_text(vector)` | Decodes and verifies a `HindsightTextEncoder` vector |

### Storage (`HindsightStorage`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `bank_id` | required | Hindsight memory bank ID |
| `hindsight_api_url` | from config | Override API URL |
| `api_key` | from config | Override API key |
| `budget` | `"mid"` | Recall budget (low/mid/high) |
| `max_tokens` | `4096` | Max tokens for recall results |
| `tags` | `None` | Tags applied when storing |
| `recall_tags` | `None` | Tags to filter when searching |
| `recall_tags_match` | `"any"` | Tag matching mode |
| `mission` | `None` | Bank mission for memory organization |
| `verbose` | `False` | Enable verbose logging |

### Reflect Tool (`HindsightReflectTool`)

| Parameter | Default | Description |
|-----------|---------|-------------|
| `bank_id` | required | Hindsight memory bank ID |
| `budget` | `"mid"` | Reflect budget (low/mid/high) |
| `reflect_context` | `None` | Additional context for reasoning |
| `hindsight_api_url` | from config | Override API URL |
| `api_key` | from config | Override API key |

## Requirements

- Python >= 3.10
- crewai >= 1.15.42, < 2
- hindsight-client >= 1.0.0
- A running Hindsight API server
