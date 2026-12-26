"""Hindsight-CrewAI error types."""


class HindsightError(Exception):
    """Exception raised when a Hindsight memory operation fails."""

    pass


def describe_error(exc: BaseException) -> str:
    """Return the type and text of ``exc``; a timeout has no text and would leave a message blank."""
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__
