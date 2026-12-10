"""Monitor state persistence — tracks byte offsets for each session.

Persists TrackedSession records (session_id, file_path, last_byte_offset)
to ~/.telegram-agent-bot/monitor_state.json so the session monitor can resume
incremental reading after restarts without re-sending old messages.

Key classes: MonitorState, TrackedSession.
"""

import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class TrackedSession:
    """State for a tracked Codex session."""

    session_id: str
    file_path: str  # Path to .jsonl file
    last_byte_offset: int = 0  # Byte offset for incremental reading

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for JSON serialization."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TrackedSession":
        """Create from dict."""
        return cls(
            session_id=data.get("session_id", ""),
            file_path=data.get("file_path", ""),
            last_byte_offset=data.get("last_byte_offset", 0),
        )


@dataclass
class MonitorState:
    """Persistent state for the session monitor.

    Stores tracking information for all monitored sessions
    to prevent duplicate notifications after restarts.
    """

    state_file: Path
    tracked_sessions: dict[str, TrackedSession] = field(default_factory=dict)
    durable_store: Any | None = None
    _dirty: bool = field(default=False, repr=False)

    def load(self) -> None:
        """Load state from SQLite when bound, or from the legacy JSON file."""
        data: dict[str, Any] | None = None
        if self.durable_store is not None:
            try:
                data = self.durable_store.load_state_document(
                    "monitor_state",
                    fallback_path=self.state_file,
                )
            except Exception as e:
                logger.warning("Failed to load monitor state from SQLite: %s", e)
        if data is None:
            if not self.state_file.exists():
                logger.debug(f"State file does not exist: {self.state_file}")
                return
            try:
                loaded = json.loads(self.state_file.read_text())
                data = loaded if isinstance(loaded, dict) else {}
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Failed to load state file: {e}")
                self.tracked_sessions = {}
                return

        try:
            sessions = data.get("tracked_sessions", {})
            self.tracked_sessions = {
                k: TrackedSession.from_dict(v) for k, v in sessions.items()
            }
            logger.info(
                f"Loaded {len(self.tracked_sessions)} tracked sessions from state"
            )
        except (KeyError, TypeError, AttributeError) as e:
            logger.warning(f"Failed to load state file: {e}")
            self.tracked_sessions = {}

    def save(self) -> None:
        """Save state to SQLite (when bound) and the compatibility JSON mirror."""
        from .utils import atomic_write_json

        data = {
            "tracked_sessions": {
                k: v.to_dict() for k, v in self.tracked_sessions.items()
            }
        }

        durable_ok = True
        if self.durable_store is not None:
            try:
                self.durable_store.save_state_document("monitor_state", data)
            except Exception as e:
                durable_ok = False
                logger.warning("Failed to save monitor state to SQLite: %s", e)
        try:
            atomic_write_json(self.state_file, data)
            if durable_ok:
                self._dirty = False
            logger.debug(
                "Saved %d tracked sessions to state", len(self.tracked_sessions)
            )
        except OSError as e:
            logger.error("Failed to save state file: %s", e)

    def get_session(self, session_id: str) -> TrackedSession | None:
        """Get tracked session by ID."""
        return self.tracked_sessions.get(session_id)

    def update_session(self, session: TrackedSession) -> None:
        """Update or add a tracked session."""
        self.tracked_sessions[session.session_id] = session
        self._dirty = True

    def remove_session(self, session_id: str) -> None:
        """Remove a tracked session."""
        if session_id in self.tracked_sessions:
            del self.tracked_sessions[session_id]
            self._dirty = True

    def save_if_dirty(self) -> None:
        """Save state only if it has been modified."""
        if self._dirty:
            self.save()
