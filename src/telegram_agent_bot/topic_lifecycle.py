"""Explicit finite state machine for Telegram topic session lifecycles.

Replaces scattered boolean flags and ad-hoc recovery checks with a small,
validated phase model persisted through ``DurableRuntimeStore`` when attached.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .durable_state import DurableRuntimeStore


class TopicPhase(StrEnum):
    """Lifecycle phases for one Telegram topic's bound agent session."""

    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    HIBERNATED = "hibernated"
    CLOSED = "closed"


ALLOWED_TRANSITIONS: dict[TopicPhase, frozenset[TopicPhase]] = {
    TopicPhase.IDLE: frozenset(
        {
            TopicPhase.IDLE,
            TopicPhase.STARTING,
            TopicPhase.RUNNING,
            TopicPhase.HIBERNATED,
            TopicPhase.CLOSED,
        }
    ),
    TopicPhase.STARTING: frozenset(
        {
            TopicPhase.STARTING,
            TopicPhase.IDLE,
            TopicPhase.RUNNING,
            TopicPhase.WAITING_APPROVAL,
            TopicPhase.CLOSED,
        }
    ),
    TopicPhase.RUNNING: frozenset(
        {
            TopicPhase.RUNNING,
            TopicPhase.IDLE,
            TopicPhase.WAITING_APPROVAL,
            TopicPhase.HIBERNATED,
            TopicPhase.CLOSED,
        }
    ),
    TopicPhase.WAITING_APPROVAL: frozenset(
        {
            TopicPhase.WAITING_APPROVAL,
            TopicPhase.RUNNING,
            TopicPhase.IDLE,
            TopicPhase.CLOSED,
        }
    ),
    TopicPhase.HIBERNATED: frozenset(
        {
            TopicPhase.HIBERNATED,
            TopicPhase.STARTING,
            TopicPhase.IDLE,
            TopicPhase.CLOSED,
        }
    ),
    TopicPhase.CLOSED: frozenset({TopicPhase.CLOSED, TopicPhase.STARTING}),
}


class InvalidTopicTransitionError(ValueError):
    """Raised when a strict topic lifecycle transition is not permitted."""


@dataclass(frozen=True, slots=True)
class TopicLifecycleRecord:
    """Current lifecycle phase for one (user_id, thread_id) topic."""

    user_id: int
    thread_id: int
    phase: TopicPhase
    window_id: str = ""
    reason: str = ""
    updated_at_epoch: float = 0.0


class TopicLifecycleTracker:
    """In-memory + optional SQLite-backed tracker for topic session phases."""

    def __init__(self, store: DurableRuntimeStore | None = None) -> None:
        self._store = store
        self._records: dict[tuple[int, int], TopicLifecycleRecord] = {}
        if store is not None:
            for record in store.list_topic_lifecycles():
                self._records[(record.user_id, record.thread_id)] = record

    def get(self, user_id: int, thread_id: int | None) -> TopicLifecycleRecord:
        """Return the current record for a topic, defaulting to IDLE."""
        key = (user_id, thread_id or 0)
        existing = self._records.get(key)
        if existing is not None:
            return existing
        return TopicLifecycleRecord(
            user_id=user_id,
            thread_id=thread_id or 0,
            phase=TopicPhase.IDLE,
        )

    def transition(
        self,
        user_id: int,
        thread_id: int | None,
        target: TopicPhase,
        *,
        window_id: str = "",
        reason: str = "",
        strict: bool = False,
        now: float | None = None,
    ) -> TopicLifecycleRecord:
        """Move one topic to ``target`` phase and persist when a store is bound."""
        tid = thread_id or 0
        current = self.get(user_id, tid)
        allowed = ALLOWED_TRANSITIONS[current.phase]
        if target not in allowed and strict:
            raise InvalidTopicTransitionError(
                f"Invalid topic transition {current.phase.value!r} -> {target.value!r}"
            )
        record = TopicLifecycleRecord(
            user_id=user_id,
            thread_id=tid,
            phase=target,
            window_id=window_id or current.window_id,
            reason=reason,
            updated_at_epoch=time.time() if now is None else now,
        )
        self._records[(user_id, tid)] = record
        if self._store is not None:
            self._store.save_topic_lifecycle(record)
        return record

    def clear(self, user_id: int, thread_id: int | None) -> None:
        """Remove a topic's tracked lifecycle record."""
        tid = thread_id or 0
        self._records.pop((user_id, tid), None)
        if self._store is not None:
            self._store.delete_topic_lifecycle(user_id, tid)
