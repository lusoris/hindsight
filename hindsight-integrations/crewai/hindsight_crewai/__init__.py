"""Hindsight-CrewAI: Persistent memory for AI agent crews.

Provides a Hindsight-backed ``StorageBackend`` and ``HindsightMemory`` for
CrewAI's unified memory system, giving crews and individual agents long-term
memory across runs.

Basic usage::

    from crewai import Crew
    from hindsight_crewai import HindsightMemory, HindsightStorage, configure

    configure(
        hindsight_api_url="https://api.hindsight.vectorize.io",
        api_key="hsk_...",
    )

    crew = Crew(
        agents=[...],
        tasks=[...],
        memory=HindsightMemory(
            storage=HindsightStorage(bank_id="my-crew")
        ),
    )

Per-agent banks::

    from crewai import Agent

    researcher = Agent(
        role="Researcher",
        goal="Find information",
        backstory="...",
        memory=HindsightMemory(
            storage=HindsightStorage(bank_id="my-crew-researcher")
        ),
    )
"""

from .config import (
    HindsightCrewAIConfig,
    configure,
    get_config,
    reset_config,
)
from .errors import HindsightError
from .memory import HindsightMemory
from .storage import HindsightStorage
from .text_encoder import HindsightTextEncoder, decode_text
from .tools import HindsightReflectTool

__version__ = "0.1.0"

__all__ = [
    "HindsightCrewAIConfig",
    "HindsightError",
    "HindsightMemory",
    "HindsightReflectTool",
    "HindsightStorage",
    "HindsightTextEncoder",
    "configure",
    "decode_text",
    "get_config",
    "reset_config",
]
