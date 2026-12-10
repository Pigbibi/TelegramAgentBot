"""Structured protocol transport abstractions (no tmux scraping required)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from ..session_monitor import NewMessage


class AgentEventKind(StrEnum):
    """Normalized event kinds emitted by structured agent transports."""

    TEXT = "text"
    THINKING = "thinking"
    TOOL_USE = "tool_use"
    TOOL_RESULT = "tool_result"
    APPROVAL_REQUEST = "approval_request"
    TURN_COMPLETE = "turn_complete"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class AgentEvent:
    """One normalized event emitted by a structured CLI protocol."""

    kind: AgentEventKind
    session_id: str = ""
    text: str = ""
    tool_name: str | None = None
    tool_use_id: str | None = None
    is_complete: bool = True
    error_code: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


def event_to_new_message(event: AgentEvent) -> NewMessage | None:
    """Bridge a structured AgentEvent into the bot's existing NewMessage pipeline."""
    if event.kind == AgentEventKind.TEXT and event.text:
        return NewMessage(
            session_id=event.session_id,
            text=event.text,
            is_complete=event.is_complete,
            content_type="text",
            role="assistant",
        )
    if event.kind == AgentEventKind.THINKING and event.text:
        return NewMessage(
            session_id=event.session_id,
            text=event.text,
            is_complete=event.is_complete,
            content_type="thinking",
            role="assistant",
        )
    if event.kind == AgentEventKind.TOOL_USE:
        return NewMessage(
            session_id=event.session_id,
            text=event.text,
            is_complete=event.is_complete,
            content_type="tool_use",
            tool_use_id=event.tool_use_id,
            tool_name=event.tool_name,
            role="assistant",
        )
    if event.kind == AgentEventKind.TOOL_RESULT:
        return NewMessage(
            session_id=event.session_id,
            text=event.text,
            is_complete=event.is_complete,
            content_type="tool_result",
            tool_use_id=event.tool_use_id,
            tool_name=event.tool_name,
            role="user",
        )
    if event.kind == AgentEventKind.ERROR and event.text:
        return NewMessage(
            session_id=event.session_id,
            text=event.text,
            is_complete=True,
            content_type="text",
            role="assistant",
            error_code=event.error_code or "agent_error",
        )
    return None


class StructuredTransport(Protocol):
    """Protocol for structured, non-scraping agent CLI transports."""

    def run_turn(
        self,
        prompt: str,
        *,
        cwd: str,
        session_id: str = "",
    ) -> AsyncIterator[AgentEvent]: ...

    async def cancel(self) -> None: ...

    async def close(self) -> None: ...
