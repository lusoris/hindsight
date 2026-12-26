# hindsight-crewai

Persistent memory for AI agent crews via Hindsight. Give your CrewAI crews and agents long-term memory with fact extraction, entity tracking, and temporal awareness.

## Features

- **Unified Memory Integration** - Implements CrewAI's `StorageBackend` protocol paired with `HindsightMemory`
- **Automatic Memory Flow** - CrewAI automatically stores task memories and recalls relevant context
- **Scoped, Categorized & Private Memories** - Preserves CrewAI scopes, categories, metadata, and source-scoped privacy in Hindsight
- **Per-Agent Memory Banks** - Assign separate `HindsightMemory` instances directly to individual `Agent`s
- **Reflect Tool** - Agents can explicitly reason over memories with disposition-aware synthesis
- **Simple Configuration** - Configure once, use everywhere

## Installation

```bash
pip install hindsight-crewai
```

Requires Python 3.10 to 3.13, like CrewAI 1.15.42.

## Quick Start

> ✨ **Recommended: [Hindsight Cloud](https://ui.hindsight.vectorize.io)** — free tier, no self-hosting required. Sign up and grab an API key in under a minute.

```python
from crewai import Agent, Crew, Task
from hindsight_crewai import HindsightMemory, HindsightStorage, configure

# Step 1: Point CrewAI at Hindsight Cloud
configure(
    hindsight_api_url="https://api.hindsight.vectorize.io",
    api_key="hsk_...",  # or set HINDSIGHT_API_KEY env var
)

# Step 2: Create crew with Hindsight-backed unified memory
crew = Crew(
    agents=[
        Agent(role="Researcher", goal="Find information", backstory="..."),
        Agent(role="Writer", goal="Write reports", backstory="..."),
    ],
    tasks=[
        Task(description="Research AI trends", expected_output="Report"),
    ],
    memory=HindsightMemory(
        storage=HindsightStorage(bank_id="my-crew")
    ),
)

crew.kickoff()
```

CrewAI will automatically query memories before tasks and persist learned memories to Hindsight across runs.

### Self-hosting (local development)

If you're running Hindsight locally with `./scripts/dev/start-api.sh`, point at your local server instead:

```python
configure(hindsight_api_url="http://localhost:8888")
```

See the [Hindsight installation guide](https://hindsight.vectorize.io/developer/installation) for self-hosting setup.

## Per-Agent Memory Banks

Give each agent its own isolated Hindsight bank by passing a `HindsightMemory` directly to `Agent(memory=...)`:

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

Agents without an explicit `memory=` fall back to the `Crew(memory=...)` bank.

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

## Bank Missions

Set a mission to guide how Hindsight processes and organizes memories:

```python
storage = HindsightStorage(
    bank_id="my-crew",
    mission="Track software architecture decisions, technical debt, and team preferences.",
)
```

## Configuration

### Global Configuration

```python
from hindsight_crewai import configure

configure(
    hindsight_api_url="https://api.hindsight.vectorize.io",  # Hindsight Cloud (default)
    api_key="your-api-key",                     # Or set HINDSIGHT_API_KEY env var
    budget="mid",                               # Recall budget: low/mid/high
    max_tokens=4096,                            # Max tokens for recall results
    tags=["env:prod"],                          # Tags for stored memories
    recall_tags=["scope:global"],               # Tags to filter recall
    recall_tags_match="any",                    # Tag match mode: any/all/any_strict/all_strict
    verbose=True,                               # Enable logging
)
```

### Per-Storage Overrides

Constructor arguments override global configuration:

```python
storage = HindsightStorage(
    bank_id="my-crew",
    budget="high",       # Override global budget
    max_tokens=8192,     # Override global max_tokens
    tags=["team:alpha"], # Override global tags
)
```

### Using CrewAI `Memory` Directly

`HindsightMemory` subclasses CrewAI's `Memory` with defaults tuned for Hindsight (`embedder=HindsightTextEncoder()`, shallow recall, semantic weight 1.0, client-side consolidation disabled). Every setting remains overridable. You can also pass `HindsightStorage` and `HindsightTextEncoder` directly to CrewAI's `Memory`; keep its consolidation off then, because it compares storage scores as similarities and they are rank positions here (see [Limits](#limits)):

```python
from crewai.memory.unified_memory import Memory
from hindsight_crewai import HindsightStorage, HindsightTextEncoder

memory = Memory(
    storage=HindsightStorage(bank_id="my-crew"),
    embedder=HindsightTextEncoder(),
    consolidation_threshold=1.0,  # Hindsight consolidates on the server
)
```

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

1. **Replace `ExternalMemory` with `HindsightMemory` on `Crew(..., memory=...)`:**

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

2. **Remove `per_agent_banks` and `bank_resolver` from `HindsightStorage`:**

   Both `per_agent_banks` and `bank_resolver` have been removed from `HindsightStorage` because CrewAI's `StorageBackend` interface does not pass an agent identifier to storage operations. Instead, pass a dedicated `HindsightMemory` to each `Agent` that needs its own isolated bank:

   ```python
   agent = Agent(
       role="Researcher",
       goal="...",
       backstory="...",
       memory=HindsightMemory(storage=HindsightStorage(bank_id="my-crew-researcher")),
   )
   ```

## Examples

See the [CrewAI memory example](https://github.com/vectorize-io/hindsight-cookbook/tree/main/applications/crewai-memory) in the Hindsight Cookbook for a complete working demo with a Researcher + Writer crew.

## Configuration Reference

| Parameter | Default | Description |
|---|---|---|
| `hindsight_api_url` | Hindsight Cloud (`https://api.hindsight.vectorize.io`) | Hindsight API URL |
| `api_key` | `HINDSIGHT_API_KEY` env | API key for authentication |
| `budget` | `"mid"` | Recall budget level (low/mid/high) |
| `max_tokens` | `4096` | Maximum tokens for recall results |
| `tags` | `None` | Tags applied when storing memories |
| `recall_tags` | `None` | Tags to filter when searching |
| `recall_tags_match` | `"any"` | Tag matching mode |
| `mission` | `None` | Bank mission for memory organization |
| `verbose` | `False` | Enable verbose logging |
